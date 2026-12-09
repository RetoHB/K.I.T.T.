"""Conversation state machine: wake word -> realtime session -> back to sleep."""

from __future__ import annotations

import asyncio
import collections
import logging
import random
import time
from zoneinfo import ZoneInfo

import numpy as np

from . import system
from .audio import MIC_RATE, Microphone, PitchShifter, Player, Sounds, _resampler
from .config import DATA_DIR, Config
from .events import EventBus
from .leds import Animator, VoiceBox
from .providers import create_provider
from .tools import Memory, Tools, now_in
from .wakeword import WakeWord

log = logging.getLogger("assistant")

SLEEPING, CONNECTING, CONVERSING = "sleeping", "connecting", "conversing"


class Assistant:
    def __init__(self, cfg: Config, events: EventBus):
        self.cfg = cfg
        self.events = events
        self.state = SLEEPING
        self.memory = Memory(DATA_DIR / "memory.json")
        self.tools = Tools(self)
        self.sounds = Sounds(DATA_DIR)
        lc = cfg["leds"]
        self.box = VoiceBox(lc["i2c_bus"], lc["addr_center"], lc["addr_sides"], lc["enabled"])
        self.leds = Animator(self.box, events, lc["idle_heartbeat"], lc.get("show_listening", False),
                             lc.get("brightness_test_on_boot", True), lc.get("vu_style", "log"),
                             lc.get("vu_sensitivity", 1.4))
        self.pitch = PitchShifter(cfg["audio"].get("voice_pitch", 0))
        self.mic: Microphone | None = None
        self.player: Player | None = None
        self.ww: WakeWord | None = None
        self.ww_error = ""
        self.provider = None
        self.aec = False
        self.setup_mode = False
        self.last_error = ""

        self._preroll: collections.deque = collections.deque(maxlen=6)  # ~0.5 s before wake
        self._pending: list[np.ndarray] = []
        self._to24 = None
        self._ww_cooldown = 0.0
        self._last_activity = 0.0
        self._session_start = 0.0
        self._user_speaking = False
        self._awaiting_reply = False
        self._tool_running = 0
        self._sleep_requested = False
        self._item_start: dict[str, int] = {}
        self._current_item: str | None = None
        self._assistant_partial = ""
        self._wake_lock = asyncio.Lock()
        self._tasks: list[asyncio.Task] = []

    # ---- helpers ----------------------------------------------------------
    @property
    def tz(self):
        try:
            return ZoneInfo(self.cfg["assistant"]["timezone"])
        except Exception:
            return None

    def now(self):
        return now_in(self.cfg["assistant"]["timezone"])

    @property
    def barge_in(self) -> bool:
        mode = self.cfg["audio"]["barge_in"]
        return mode == "on" or (mode == "auto" and self.aec)

    def _set_state(self, s: str) -> None:
        if s != self.state:
            self.state = s
            log.info("state -> %s", s)
            self.events.emit("state", state=s)

    def status(self) -> dict:
        return {
            "state": self.state, "provider": self.cfg["provider"], "aec": self.aec, "barge_in": self.barge_in,
            "wakeword": self.ww.name if self.ww else None, "wakeword_error": self.ww_error,
            "wakeword_score": round(self.ww.last_score, 3) if self.ww else 0,
            "leds_present": self.box.present, "leds": self.box.state, "setup_mode": self.setup_mode,
            "volume": self.cfg["audio"]["volume"], "last_error": self.last_error,
            "mic_level": round(self.mic.level, 4) if self.mic else 0,
            "audio_ok": self.mic is not None and self.player is not None,
            "timers": len(self.tools.timers),
        }

    # ---- lifecycle --------------------------------------------------------
    async def start(self) -> None:
        self.leds.start()
        await system.set_hw_levels(self.cfg["audio"].get("hw_output_level", 100),
                                   self.cfg["audio"].get("hw_input_level", 100))
        if self.cfg["audio"]["echo_cancel"]:
            self.aec = await system.setup_echo_cancel()
        self._load_wakeword()
        await self._start_audio()
        self._tasks += [asyncio.create_task(self._mic_loop()), asyncio.create_task(self._watchdog()),
                        asyncio.create_task(self._net_watch())]
        if self.player:
            self.player.play_fx(self.sounds.ready)

    async def stop(self) -> None:
        await self.go_sleep(sound=False)
        for t in self._tasks:
            t.cancel()
        if self.mic:
            self.mic.stop()
        if self.player:
            self.player.stop()
        await self.leds.stop()

    def _load_wakeword(self) -> None:
        wc = self.cfg["wakeword"]
        try:
            self.ww = WakeWord(DATA_DIR / "models", wc["model"], wc["threshold"], wc.get("patience", 1))
            self.ww_error = ""
        except Exception as e:
            self.ww = None
            self.ww_error = str(e)
            log.error("wake word unavailable: %s (use the web interface 'Talk' button)", e)

    async def _start_audio(self) -> None:
        await self._open_audio()
        self.leds.player = self.player

    async def _open_audio(self) -> None:
        ac = self.cfg["audio"]
        if self.mic:
            self.mic.stop()
        if self.player:
            self.player.stop()
        try:
            self.player = Player(ac["output_device"], ac["volume"])
            self.player.start()
        except Exception as e:
            self.player = None
            self.last_error = f"speaker: {e}"
            log.error("cannot open speaker: %s", e)
        try:
            old_q = self.mic.queue if self.mic else None
            self.mic = Microphone(ac["input_device"], ac.get("mic_gain", 1.0))
            if old_q is not None:
                self.mic.queue = old_q
            self.mic.start()
        except Exception as e:
            self.mic = None
            self.last_error = f"microphone: {e}"
            log.error("cannot open microphone: %s", e)
        if self.mic is None or self.player is None:
            if "PortAudio library not found" in self.last_error:
                self.last_error += " – run: sudo apt install libportaudio2 (or re-run deploy/install.sh)"

    async def reload(self, what: set[str] | None = None) -> None:
        """Apply new settings from the web UI."""
        what = what or {"all"}
        await self.go_sleep(sound=False)
        self.tools.reload()
        if what & {"all", "wakeword"}:
            self._load_wakeword()
        if what & {"all", "audio", "levels"}:
            await system.set_hw_levels(self.cfg["audio"].get("hw_output_level", 100),
                                       self.cfg["audio"].get("hw_input_level", 100))
        if what & {"all", "audio"}:
            if self.cfg["audio"]["echo_cancel"]:
                self.aec = await system.setup_echo_cancel()
            await self._start_audio()
        if self.player:
            self.player.volume = self.cfg["audio"]["volume"]
        self.leds.heartbeat = self.cfg["leds"]["idle_heartbeat"]
        self.leds.show_listening = self.cfg["leds"].get("show_listening", False)
        self.leds.vu_style = self.cfg["leds"].get("vu_style", "log")
        self.leds.vu_sensitivity = self.cfg["leds"].get("vu_sensitivity", 1.4)
        self.pitch = PitchShifter(self.cfg["audio"].get("voice_pitch", 0))

    def set_volume(self, vol: int) -> None:
        self.cfg.update({"audio": {"volume": vol}})
        if self.player:
            self.player.volume = vol
        self.events.emit("volume", volume=vol)

    # ---- microphone loop --------------------------------------------------
    async def _mic_loop(self) -> None:
        while True:
            if not self.mic:
                await asyncio.sleep(0.5)
                continue
            block = await self.mic.queue.get()
            now = time.monotonic()
            self._preroll.append(block)

            if self.ww:
                try:
                    detected = self.ww.process(block)
                except Exception as e:
                    log.error("wake word error: %s", e)
                    detected = False
                if detected and now > self._ww_cooldown:
                    self._ww_cooldown = now + 2.0
                    await self._on_wakeword()
                    continue

            if self.state == CONNECTING:
                self._pending.append(block)
            elif self.state == CONVERSING and self.provider and self.provider.connected:
                if not self.barge_in and self.player and self.player.is_speaking(tail=0.35):
                    continue  # half-duplex: don't let KITT hear itself
                await self._send_mic(block)

    async def _send_mic(self, block: np.ndarray) -> None:
        if self.provider.input_rate != MIC_RATE:
            if self._to24 is None:
                self._to24 = _resampler(MIC_RATE, self.provider.input_rate)
            block = self._to24(block)
        await self.provider.send_audio(block.astype(np.int16).tobytes())

    async def _on_wakeword(self) -> None:
        log.info("wake word detected (score %.2f)", self.ww.last_score if self.ww else 0)
        self.events.emit("wakeword", score=self.ww.last_score if self.ww else 0)
        if self.state == SLEEPING:
            asyncio.create_task(self.wake())
        elif self.state == CONVERSING and self.cfg["wakeword"]["interrupt_while_speaking"]:
            if self.player and self.player.is_speaking():
                await self.interrupt()
            self._last_activity = time.monotonic()

    # ---- conversation -----------------------------------------------------
    def build_instructions(self) -> str:
        a = self.cfg["assistant"]
        lang = a.get("language", "auto")
        if not lang or lang == "auto":
            lang_rule = ("Always answer in the language the user is speaking (for example German or English); "
                         "if the user speaks Swiss German, answer in standard German.")
        else:
            lang_rule = f"Always answer in {lang}, unless the user explicitly asks for another language."
        now = self.now()
        farewell = (a.get("farewell") or "Ok, bye.").strip()
        max_words = int(a.get("max_words") or 0)
        length_rule = (f"Keep replies under about {max_words} words" if max_words else "Keep replies short")
        parts = [a["persona"].strip(), "", "# How to talk",
                 f"- This is a live spoken conversation through a speaker. {length_rule} and natural, "
                 "unless the user explicitly asks for detail, a story or an explanation.",
                 "- Never use markdown, lists, emojis or URLs. Say numbers, times and units the way people speak.",
                 "- If you did not understand something, ask briefly. If the user interrupts you, stop and listen.",
                 f"- {lang_rule}",
                 f"- Voice and delivery: {a.get('voice_style', '').strip()}" if a.get("voice_style") else "",
                 "- Use your tools when they help (weather, timers, web search, home actions). Before a slow tool, "
                 "say a very short filler like 'One moment'.",
                 f"- When the user says goodbye or no longer needs you, say only \"{farewell}\" – nothing more – "
                 "and call end_conversation.",
                 "", "# Context",
                 f"- Current date and time: {now:%A, %d %B %Y, %H:%M} ({a['timezone']}).",
                 f"- The user is located in {a['location']}."]
        if self.memory.notes:
            parts += ["", "# Things you know about the user"] + [f"- {n}" for n in self.memory.notes]
        recent = self.memory.recent(a.get("context_minutes", 30))
        if recent:
            parts += ["", f"# Earlier conversation (last {a.get('context_minutes', 30)} minutes, for context only)"]
            name = a.get("name", "KITT")
            for t in recent:
                parts.append(f"{'User' if t['role'] == 'user' else name}: {t['text']}")
        # Rules placed last so they win over anything said in the earlier conversation
        # (settings may have changed since then).
        final = []
        if a.get("self_intro", "").strip():
            final.append(f"- If you are asked who or what you are, answer with exactly this phrase: "
                         f"\"{a['self_intro'].strip()}\"")
        final.append(f"- When the conversation ends, say only \"{farewell}\".")
        parts += ["", "# Current settings (these override anything in the earlier conversation)"] + final
        return "\n".join(p for p in parts if p is not None)

    async def wake(self, silent: bool = False) -> bool:
        async with self._wake_lock:
            if self.state != SLEEPING:
                return self.state == CONVERSING
            self._set_state(CONNECTING)
            wake_time = time.monotonic()
            # Only audio *after* the wake word is sent, so the model doesn't answer "Hey KITT" itself.
            self._pending = []
            self._sleep_requested = False
            self._awaiting_reply = False
            self._user_speaking = False
            self._tool_running = 0
            self._to24 = None
            self.leds.set_mode("wake")
            if self.player and not silent and self.cfg["audio"]["wake_sound"]:
                self.player.play_fx(self.sounds.wake)
            self.provider = create_provider(self.cfg, self.tools, self)
            try:
                await self.provider.connect(self.build_instructions())
            except Exception as e:
                self.last_error = str(e)
                log.error("could not start session: %s", e)
                self.events.emit("error", message=str(e))
                await self.provider.close()
                self.provider = None
                self._pending = []
                self._set_state(SLEEPING)
                self.leds.set_mode("error")
                if self.player:
                    self.player.play_fx(self.sounds.error)
                return False
            self.last_error = ""
            # flush audio captured while connecting (in order; the mic loop keeps appending)
            while self._pending:
                b = self._pending.pop(0)
                if not silent:
                    await self._send_mic(b)
            self._session_start = self._last_activity = time.monotonic()
            self._set_state(CONVERSING)
            if self.cfg["assistant"].get("greeting") and not silent:
                asyncio.create_task(self._greet_if_quiet(wake_time))
            return True

    async def _greet_if_quiet(self, wake_time: float) -> None:
        """Like the original: answer the wake word with a short phrase – but only if the user
        pauses. 'Hey KITT, what's the weather?' in one breath goes straight to the answer."""
        await asyncio.sleep(max(0.0, wake_time + 0.9 - time.monotonic()))
        quiet = (self.mic is None or self.mic.level < 0.02)
        if (self.state != CONVERSING or not self.provider or self._user_speaking or not quiet
                or self.provider.responding or self._awaiting_reply):
            return
        phrases = [p for p in self.cfg["assistant"].get("wake_phrases", []) if p.strip()]
        if not phrases:
            return
        phrase = random.choice(phrases)
        await self.provider.send_text(
            f"[The user activated you with your wake word and is waiting. Say exactly: \"{phrase}\" – "
            "nothing else – then listen.]")
        self._awaiting_reply = True

    async def go_sleep(self, sound: bool = True) -> None:
        if self.state == SLEEPING and not self.provider:
            return
        prov, self.provider = self.provider, None
        self._set_state(SLEEPING)
        if self._assistant_partial:
            self.memory.add_turn("assistant", self._assistant_partial)
            self._assistant_partial = ""
        if prov:
            await prov.close()
        if self.player:
            self._flush_voice()
            if sound and self.cfg["audio"]["sleep_sound"]:
                self.player.play_fx(self.sounds.sleep)
        self.leds.set_mode("setup" if self.setup_mode else "idle")

    def request_sleep(self) -> None:
        self._sleep_requested = True

    async def interrupt(self) -> None:
        """Stop KITT talking (wake word / web button) and listen again."""
        played = self._played_ms()
        if self.player:
            self._flush_voice()
        if self.provider:
            await self.provider.cancel_response(played)
        self._last_activity = time.monotonic()

    async def announce(self, text: str, alarm: bool = False) -> None:
        if alarm and self.player:
            self.player.play_fx(self.sounds.alarm)
            await self.player.wait_fx_done()
        if self.state != CONVERSING:
            if not await self.wake(silent=True):
                return
        await self.provider.send_text(f"[System notice, not spoken by the user] {text}")
        self._awaiting_reply = True
        self._last_activity = time.monotonic()

    async def say(self, text: str) -> None:
        """Voice preview from the web UI."""
        await self.announce(f"Say exactly the following sentence and nothing else: {text}")

    async def test_provider(self) -> tuple[bool, str]:
        class Sink:  # swallow events
            def __getattr__(self, name):
                return lambda *a, **k: None

        p = create_provider(self.cfg, self.tools, Sink())
        try:
            await p.connect("You are a connection test.")
            return True, f"Connected to {self.cfg['provider']} ({self.cfg[self.cfg['provider']].get('model')})."
        except Exception as e:
            return False, str(e)
        finally:
            await p.close()

    def _flush_voice(self) -> None:
        if self.player:
            self.player.clear_voice()
        self.pitch.reset()

    def _played_ms(self) -> int | None:
        if not self.player or self._current_item is None:
            return None
        start = self._item_start.get(self._current_item, 0)
        return int(max(0, self.player.voice_played_total - start) / 24)

    # ---- provider callbacks -----------------------------------------------
    def on_audio(self, pcm24: bytes, item_id: str | None) -> None:
        if self.state != CONVERSING or not self.player:
            return
        if item_id and item_id != self._current_item:
            self._current_item = item_id
            self._item_start[item_id] = self.player.voice_queued_total
        self.player.play_voice(self.pitch.process(pcm24))
        self._awaiting_reply = False
        self._last_activity = time.monotonic()

    def on_user_speech_started(self) -> None:
        self._user_speaking = True
        self._last_activity = time.monotonic()
        if self.player and self.player.is_speaking() and self.barge_in:
            played = self._played_ms()
            self._flush_voice()
            if self.provider and hasattr(self.provider, "truncate"):
                asyncio.create_task(self.provider.truncate(played))
            log.info("barge-in")

    def on_user_speech_stopped(self) -> None:
        self._user_speaking = False
        self._awaiting_reply = True
        self._last_activity = time.monotonic()

    def on_interrupted(self) -> None:
        if self.player:
            self._flush_voice()
        self._last_activity = time.monotonic()

    def on_user_transcript(self, text: str) -> None:
        if text.strip():
            self.memory.add_turn("user", text)
            self.events.emit("transcript", role="user", text=text.strip())

    def on_assistant_transcript(self, text: str, final: bool) -> None:
        if final:
            self._assistant_partial = ""
            if text.strip():
                self.memory.add_turn("assistant", text)
                self.events.emit("transcript", role="assistant", text=text.strip())
        else:
            self._assistant_partial += text
            self.events.emit("transcript_delta", role="assistant", text=text)

    def on_response_done(self) -> None:
        self._awaiting_reply = False
        self._last_activity = time.monotonic()

    def on_tool_call(self, name: str) -> None:
        self._awaiting_reply = True
        self._last_activity = time.monotonic()

    def on_error(self, message: str, fatal: bool) -> None:
        self.last_error = message
        self.events.emit("error", message=message)
        if fatal:
            asyncio.create_task(self.go_sleep())

    def on_closed(self) -> None:
        if self.state != SLEEPING:
            log.warning("session closed by server")
            asyncio.create_task(self.go_sleep())

    # ---- background loops -------------------------------------------------
    async def _watchdog(self) -> None:
        while True:
            await asyncio.sleep(0.05)
            p = self.player
            speaking = bool(p and p.is_speaking())
            self.leds.mic_level = self.mic.level if self.mic else 0.0
            if self.state == CONVERSING:
                if speaking:
                    self.leds.set_mode("speaking")
                elif self._awaiting_reply or (self.provider and self.provider.responding):
                    self.leds.set_mode("thinking")
                elif self.leds.mode != "wake":
                    self.leds.set_mode("listening")
                busy = speaking or self._user_speaking or (self.provider and self.provider.responding)
                if busy:
                    self._last_activity = time.monotonic()
                idle_for = time.monotonic() - self._last_activity
                if self._sleep_requested and not busy and not self._awaiting_reply:
                    await asyncio.sleep(0.3)
                    await self.go_sleep()
                elif idle_for > self.cfg["assistant"]["followup_timeout"] and not self._awaiting_reply:
                    log.info("no follow-up – going to sleep")
                    await self.go_sleep()
                elif self._awaiting_reply and idle_for > 30:
                    log.warning("no reply for 30 s – going to sleep")
                    await self.go_sleep()
                elif (time.monotonic() - self._session_start > self.cfg["assistant"]["max_session_minutes"] * 60
                      and not busy):
                    await self.go_sleep()

    async def _net_watch(self) -> None:
        while True:
            st = await system.wifi_status()
            setup = bool(st.get("hotspot"))
            if setup != self.setup_mode:
                self.setup_mode = setup
                self.events.emit("setup_mode", active=setup)
                if self.state == SLEEPING:
                    self.leds.set_mode("setup" if setup else "idle")
            await asyncio.sleep(10)
