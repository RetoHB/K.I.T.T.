"""Driver + animations for the K.I.T.T. voicebox PCB (v1.0).

Hardware (see voicebox_pcb/): two MCP23017 I/O expanders on I2C.
  * 0x20  port B bits 0..7 + port A bits 0..1  -> centre column, 10 levels
  * 0x21  port A bits 0..6 / port B bits 0..6  -> left / right outer columns, 7 levels each
The level mapping is identical to the original vu_display.disp_amp(), so the
classic look (outer columns join in from level 4) is preserved, but the three
columns can now also be driven independently for animations.
"""

from __future__ import annotations

import asyncio
import logging
import math
import random
import threading
import time

log = logging.getLogger("leds")

IODIRA, IODIRB, IOCON, GPIOA, GPIOB = 0x00, 0x01, 0x0A, 0x12, 0x13

VU_FLOOR = 0.005  # RMS below this never lights LEDs (≈ -46 dBFS)
VU_HALF_LIFE = 1.0  # seconds
CENTER_MAX = 10
SIDE_MAX = 7


def bar_bits(center: int, left: int, right: int) -> tuple[int, int, int, int]:
    """Return register values (1A, 1B, 2A, 2B) for the given column levels."""
    center = max(0, min(CENTER_MAX, int(center)))
    left = max(0, min(SIDE_MAX, int(left)))
    right = max(0, min(SIDE_MAX, int(right)))
    set1b = (1 << min(center, 8)) - 1
    set1a = (1 << max(0, center - 8)) - 1
    set2a = (1 << left) - 1
    set2b = (1 << right) - 1
    return set1a, set1b, set2a, set2b


def vu_levels(value: int) -> tuple[int, int, int]:
    """Classic single-value VU mapping (0..10), same as the original disp_amp()."""
    value = max(0, min(10, int(value)))
    side = max(0, min(SIDE_MAX, value - 3)) if value >= 4 else 0
    return value, side, side


class VoiceBox:
    """Low-level writer. Falls back to a virtual display when I2C is unavailable."""

    def __init__(self, bus: int = 1, addr_center: int = 0x20, addr_sides: int = 0x21, enabled: bool = True):
        self.addr1, self.addr2 = addr_center, addr_sides
        self.bus = None
        self.state = (0, 0, 0)
        self._last_regs = None
        if not enabled:
            return
        try:
            from smbus2 import SMBus

            self.bus = SMBus(bus)
            for addr in (self.addr1, self.addr2):
                self.bus.write_byte_data(addr, IOCON, 0x00)
                self.bus.write_byte_data(addr, IODIRA, 0x00)  # all outputs
                self.bus.write_byte_data(addr, IODIRB, 0x00)
                self.bus.write_byte_data(addr, GPIOA, 0x00)
                self.bus.write_byte_data(addr, GPIOB, 0x00)
            log.info("voicebox found on i2c-%d (0x%02x, 0x%02x)", bus, self.addr1, self.addr2)
        except Exception as e:  # no I2C / board not connected: keep running with virtual LEDs
            log.warning("voicebox not available (%s) – using virtual LEDs only", e)
            self.bus = None

    @property
    def present(self) -> bool:
        return self.bus is not None

    def set(self, center: int, left: int, right: int) -> None:
        self.state = (int(center), int(left), int(right))
        regs = bar_bits(*self.state)
        if regs == self._last_regs or self.bus is None:
            self._last_regs = regs
            return
        prev = self._last_regs or (None, None, None, None)
        try:
            for i, (addr, reg) in enumerate(((self.addr1, GPIOA), (self.addr1, GPIOB),
                                             (self.addr2, GPIOA), (self.addr2, GPIOB))):
                if regs[i] != prev[i]:
                    self.bus.write_byte_data(addr, reg, regs[i])
            self._last_regs = regs
        except OSError as e:
            log.debug("i2c write failed: %s", e)

    def off(self) -> None:
        self.set(0, 0, 0)


class Animator:
    """Renders the LED modes in a dedicated thread at ~250 Hz (v1 updated every ~4.5 ms).

    Modes: boot, idle, wake, listening, thinking, speaking, error, setup, off, test.
    'speaking' reproduces v1 exactly: RMS of each 100-sample slice of the audio that is
    audible right now, scaled to 0..10 against the loudest slice of the current utterance,
    no smoothing. The fast, unsmoothed updates are what give the lively flicker and the
    "fading" look of the top segments.
    """

    PERIOD = 0.004

    def __init__(self, box: VoiceBox, bus=None, heartbeat: bool = False, show_listening: bool = False,
                 boot_sweep: bool = True, vu_style: str = "log", vu_sensitivity: float = 1.4):
        self.box = box
        self.events = bus
        self.mode = "boot" if boot_sweep else "idle"
        self.mode_since = time.monotonic()
        self.heartbeat = heartbeat
        self.show_listening = show_listening
        self.player = None  # set by the assistant; provides vu_level(now)
        self.mic_level = 0.0
        self.vu_style = vu_style  # "log" (3 dB per LED step), "linear" or "v1" (exact old behaviour)
        self.vu_sensitivity = vu_sensitivity
        self._utt_max = 0  # v1: max_amp.to_int(1000) of the current utterance
        self._ref = VU_FLOOR  # decaying peak reference for log/linear
        self._ref_t = 0.0
        self._last_heard = 0.0
        self._thread: threading.Thread | None = None
        self._stop = threading.Event()
        self._loop = None
        self._last_emit = 0.0
        self._last_state = None

    def set_mode(self, mode: str) -> None:
        if mode != self.mode:
            self.mode = mode
            self.mode_since = time.monotonic()

    def start(self) -> None:
        try:
            self._loop = asyncio.get_running_loop()
        except RuntimeError:
            self._loop = None
        self._thread = threading.Thread(target=self._run, name="leds", daemon=True)
        self._thread.start()

    async def stop(self) -> None:
        self._stop.set()
        if self._thread:
            self._thread.join(timeout=1)
        self.box.off()

    def _emit(self, state) -> None:
        if self.events and self._loop:
            try:
                self._loop.call_soon_threadsafe(lambda: self.events.emit("leds", c=state[0], l=state[1], r=state[2]))
            except RuntimeError:
                pass

    def _run(self) -> None:
        nxt = time.monotonic()
        while not self._stop.is_set():
            now = time.monotonic()
            try:
                state = self._frame(now - self.mode_since, now)
                self.box.set(*state)
                # the web UI gets a throttled copy (~25 fps)
                if state != self._last_state and now - self._last_emit > 0.04:
                    self._emit(state)
                    self._last_emit = now
                    self._last_state = state
                elif state != self._last_state and state == (0, 0, 0):
                    self._emit(state)
                    self._last_state = state
            except Exception:
                log.exception("animation error")
            nxt += self.PERIOD
            delay = nxt - time.monotonic()
            if delay > 0:
                time.sleep(delay)
            else:
                nxt = time.monotonic()

    # ------------------------------------------------------------------
    def _vu(self, now: float) -> tuple[int, int, int]:
        lvl = self.player.vu_level(now) if self.player else None
        if lvl is None:
            if now - self._last_heard > 0.4:
                self._utt_max = 0  # new utterance -> new reference, like each v1 play_and_vu()
            return 0, 0, 0
        self._last_heard = now
        if self.vu_style == "v1":
            amp = int(lvl * 1000)
            if amp > self._utt_max:
                self._utt_max = amp
            value = int(10.0 / self._utt_max * amp) if self._utt_max > 0 else 0
            return vu_levels(value)
        # reference = loudest recent slice, fading with a 1 s half-life, so a single loud
        # syllable doesn't dim the rest of the answer
        dt = min(5.0, now - self._ref_t) if self._ref_t else 0.0
        self._ref_t = now
        self._ref = max(lvl, self._ref * 0.5 ** (dt / VU_HALF_LIFE), VU_FLOOR)
        gain = max(0.2, float(self.vu_sensitivity))
        if self.vu_style == "linear":
            value = 10.0 * gain * lvl / self._ref
        else:  # log: like an LM3915 bargraph driver, 3 dB per LED step
            db = 20 * math.log10(max(lvl, 1e-6) / self._ref) + 20 * math.log10(gain)
            value = 10 + db / 3.0
        return vu_levels(int(max(0.0, min(10.0, value))))

    def _frame(self, t: float, now: float) -> tuple[int, int, int]:
        m = self.mode
        if m == "speaking":
            return self._vu(now)
        if m in ("off", "idle"):
            if m == "idle" and self.heartbeat and (t % 5.0) < 0.12:
                return 1, 0, 0
            return 0, 0, 0
        if m == "boot":  # two sweeps up and down, then idle
            if t > 2.4:
                self.set_mode("idle")
                return 0, 0, 0
            phase = (t % 1.2) / 1.2
            return vu_levels(round(10 * (1 - abs(2 * phase - 1))))
        if m == "wake":  # v1: disp_amp(10) for 0.2 s, then dark
            if t < 0.2:
                return vu_levels(10)
            self.set_mode("listening")
            return 0, 0, 0
        if m == "listening":
            if not self.show_listening:
                return 0, 0, 0
            return 1 + round(min(1.0, self.mic_level * 4) * 3), 0, 0
        if m == "thinking":
            if not self.show_listening:
                return 0, 0, 0
            step = int(t * 6) % 4
            side = 2 if step in (0, 2) else 0
            return 2 + (step % 2), side if step < 2 else 0, side if step >= 2 else 0
        if m == "error":
            if t > 1.8:
                self.set_mode("idle")
            return (10, 7, 7) if int(t * 5) % 2 == 0 else (0, 0, 0)
        if m == "setup":  # Wi-Fi setup hotspot active: slow left-right alternation
            return (3, 7, 0) if int(t) % 2 == 0 else (3, 0, 7)
        if m == "test":
            if t > 4.5:
                self.set_mode("idle")
            if t < 1.5:
                return vu_levels(round(10 * t / 1.5))
            if t < 3.0:
                return CENTER_MAX, SIDE_MAX, SIDE_MAX
            return random.randint(0, 10), random.randint(0, 7), random.randint(0, 7)
        return 0, 0, 0
