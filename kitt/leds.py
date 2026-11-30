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
import time

log = logging.getLogger("leds")

IODIRA, IODIRB, IOCON, GPIOA, GPIOB = 0x00, 0x01, 0x0A, 0x12, 0x13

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
        try:
            self.bus.write_byte_data(self.addr1, GPIOA, regs[0])
            self.bus.write_byte_data(self.addr1, GPIOB, regs[1])
            self.bus.write_byte_data(self.addr2, GPIOA, regs[2])
            self.bus.write_byte_data(self.addr2, GPIOB, regs[3])
            self._last_regs = regs
        except OSError as e:
            log.debug("i2c write failed: %s", e)

    def off(self) -> None:
        self.set(0, 0, 0)


class Animator:
    """Runs at ~40 fps and renders the current mode. Modes:
    boot, idle, wake, listening, thinking, speaking, error, setup, off, test
    """

    def __init__(self, box: VoiceBox, bus=None, heartbeat: bool = True):
        self.box = box
        self.events = bus
        self.mode = "boot"
        self.mode_since = time.monotonic()
        self.heartbeat = heartbeat
        self.voice_level = 0.0  # 0..1 from the audio player (RMS, already normalised)
        self.mic_level = 0.0
        self._env = 0.0
        self._peak = 0.05
        self._task: asyncio.Task | None = None
        self._last_emit = 0.0
        self._last_state = None

    def set_mode(self, mode: str) -> None:
        if mode != self.mode:
            self.mode = mode
            self.mode_since = time.monotonic()

    def start(self) -> None:
        self._task = asyncio.create_task(self._run())

    async def stop(self) -> None:
        if self._task:
            self._task.cancel()
        self.box.off()

    async def _run(self) -> None:
        while True:
            try:
                state = self._frame(time.monotonic() - self.mode_since)
                self.box.set(*state)
                now = time.monotonic()
                if self.events and state != self._last_state and now - self._last_emit > 0.05:
                    self.events.emit("leds", c=state[0], l=state[1], r=state[2])
                    self._last_emit = now
                    self._last_state = state
            except Exception:
                log.exception("animation error")
            await asyncio.sleep(0.025)

    # ------------------------------------------------------------------
    def _vu(self) -> tuple[int, int, int]:
        lvl = self.voice_level
        # simple auto-gain: track a slowly decaying peak, like the original per-file max
        self._peak = max(lvl, self._peak * 0.998, 0.02)
        target = min(1.0, lvl / self._peak)
        # fast attack, slower release
        self._env = target if target > self._env else self._env * 0.80 + target * 0.20
        return vu_levels(round(self._env * 10))

    def _frame(self, t: float) -> tuple[int, int, int]:
        m = self.mode
        if m == "off":
            return 0, 0, 0
        if m == "boot":  # two full sweeps up and down, then idle
            if t > 2.4:
                self.set_mode("idle")
                return 0, 0, 0
            phase = (t % 1.2) / 1.2
            v = round(10 * (1 - abs(2 * phase - 1)))
            return vu_levels(v)
        if m == "idle":
            if self.heartbeat and (t % 5.0) < 0.12:
                return 1, 0, 0
            return 0, 0, 0
        if m == "wake":  # one quick fill/empty "scanner" pulse, then listening
            if t > 0.6:
                self.set_mode("listening")
            phase = min(1.0, t / 0.6)
            return vu_levels(round(10 * math.sin(math.pi * phase)))
        if m == "listening":
            # centre glows low; mirrors the user's voice a little so you see it hears you
            mic = min(1.0, self.mic_level * 4)
            c = 1 + round(mic * 3)
            return c, 0, 0
        if m == "thinking":
            # side columns alternate, centre ticks – a "processing" look
            step = int(t * 6) % 4
            side = 2 if step in (0, 2) else 0
            return 2 + (step % 2), side if step < 2 else 0, side if step >= 2 else 0
        if m == "speaking":
            return self._vu()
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
