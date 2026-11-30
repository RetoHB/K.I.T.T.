"""Audio I/O: microphone capture (16 kHz) and a low-latency mixing player (24 kHz).

Both streams first try the requested sample rate (works with PipeWire/Pulse, which
resample for us). If the raw ALSA device refuses it, we open it at its native rate
and resample in-process with soxr.
"""

from __future__ import annotations

import asyncio
import logging
import threading
import time
import wave
from pathlib import Path

import numpy as np

log = logging.getLogger("audio")

MIC_RATE = 16000
MIC_BLOCK = 1280  # 80 ms – exactly one openWakeWord frame
OUT_RATE = 24000


def _resampler(in_rate: int, out_rate: int):
    """Return a streaming int16 resampler function (identity if rates match)."""
    if in_rate == out_rate:
        return lambda x: x
    try:
        import soxr

        rs = soxr.ResampleStream(in_rate, out_rate, 1, dtype="int16", quality="HQ")
        return lambda x: rs.resample_chunk(x)
    except Exception:  # pragma: no cover - soxr missing: linear interpolation
        ratio = out_rate / in_rate

        def lin(x: np.ndarray) -> np.ndarray:
            n = int(round(len(x) * ratio))
            if n == 0 or len(x) == 0:
                return np.zeros(0, np.int16)
            return np.interp(np.linspace(0, len(x) - 1, n), np.arange(len(x)), x).astype(np.int16)

        return lin


def to_rate(pcm: np.ndarray, in_rate: int, out_rate: int) -> np.ndarray:
    if in_rate == out_rate:
        return pcm
    try:
        import soxr

        return soxr.resample(pcm, in_rate, out_rate).astype(np.int16)
    except Exception:  # pragma: no cover
        return _resampler(in_rate, out_rate)(pcm)


def _device(name_or_index: str):
    if name_or_index in ("", None):
        return None
    try:
        return int(name_or_index)
    except ValueError:
        return name_or_index


def list_devices() -> list[dict]:
    try:
        import sounddevice as sd

        out = []
        for i, d in enumerate(sd.query_devices()):
            out.append(
                {
                    "index": i,
                    "name": d["name"],
                    "inputs": d["max_input_channels"],
                    "outputs": d["max_output_channels"],
                    "rate": d["default_samplerate"],
                }
            )
        return out
    except Exception as e:
        log.warning("cannot list audio devices: %s", e)
        return []


class Microphone:
    """Delivers 16 kHz mono int16 blocks of 80 ms to an asyncio queue."""

    def __init__(self, device: str = "", gain: float = 1.0):
        self.device = _device(device)
        self.gain = gain
        self.queue: asyncio.Queue[np.ndarray] = asyncio.Queue(maxsize=100)
        self.level = 0.0
        self._stream = None
        self._loop: asyncio.AbstractEventLoop | None = None
        self._resample = None
        self._pending = np.zeros(0, np.int16)

    def start(self) -> None:
        import sounddevice as sd

        self._loop = asyncio.get_running_loop()
        try:
            self._stream = sd.InputStream(
                samplerate=MIC_RATE, channels=1, dtype="int16", blocksize=MIC_BLOCK,
                device=self.device, callback=self._callback,
            )
            self._resample = None
        except Exception as e:
            info = sd.query_devices(self.device, "input")
            rate = int(info["default_samplerate"])
            log.info("mic does not accept %d Hz (%s); capturing at %d Hz and resampling", MIC_RATE, e, rate)
            self._resample = _resampler(rate, MIC_RATE)
            self._stream = sd.InputStream(
                samplerate=rate, channels=1, dtype="int16", blocksize=int(rate * 0.08),
                device=self.device, callback=self._callback,
            )
        self._stream.start()
        log.info("microphone started (%s)", self._stream.device)

    def stop(self) -> None:
        if self._stream:
            self._stream.stop()
            self._stream.close()
            self._stream = None

    def _callback(self, indata, frames, t, status) -> None:  # audio thread
        x = indata[:, 0].copy()
        if self._resample:
            x = self._resample(x)
        if self.gain != 1.0:
            x = np.clip(x.astype(np.float32) * self.gain, -32768, 32767).astype(np.int16)
        self._pending = np.concatenate((self._pending, x)) if len(self._pending) else x
        while len(self._pending) >= MIC_BLOCK:
            block, self._pending = self._pending[:MIC_BLOCK], self._pending[MIC_BLOCK:]
            self.level = float(np.sqrt(np.mean((block.astype(np.float32) / 32768.0) ** 2)))
            self._loop.call_soon_threadsafe(self._put, block)

    def _put(self, block: np.ndarray) -> None:
        if self.queue.full():
            try:
                self.queue.get_nowait()
            except asyncio.QueueEmpty:
                pass
        self.queue.put_nowait(block)


class Player:
    """Mixes two channels at 24 kHz: 'voice' (assistant speech, drives the VU meter and
    can be flushed on barge-in) and 'fx' (local sound effects)."""

    def __init__(self, device: str = "", volume: int = 80):
        self.device = _device(device)
        self.volume = volume
        self._lock = threading.Lock()
        self._voice = bytearray()
        self._fx = bytearray()
        self.voice_queued_total = 0  # samples ever queued on the voice channel
        self.voice_played_total = 0  # samples ever played on the voice channel
        self.voice_level = 0.0
        self.last_voice_time = 0.0
        self._stream = None
        self._out_rate = OUT_RATE
        self._resample = None
        self._rs_buf = np.zeros(0, np.int16)

    # ---- public API (any thread) ---------------------------------------
    def start(self) -> None:
        import sounddevice as sd

        try:
            self._stream = sd.OutputStream(
                samplerate=OUT_RATE, channels=1, dtype="int16", blocksize=480,
                device=self.device, callback=self._callback, latency="low",
            )
        except Exception as e:
            info = sd.query_devices(self.device, "output")
            self._out_rate = int(info["default_samplerate"])
            log.info("speaker does not accept %d Hz (%s); playing at %d Hz", OUT_RATE, e, self._out_rate)
            self._resample = _resampler(OUT_RATE, self._out_rate)
            self._stream = sd.OutputStream(
                samplerate=self._out_rate, channels=1, dtype="int16",
                blocksize=int(self._out_rate * 0.02), device=self.device,
                callback=self._callback, latency="low",
            )
        self._stream.start()
        log.info("speaker started (%s)", self._stream.device)

    def stop(self) -> None:
        if self._stream:
            self._stream.stop()
            self._stream.close()
            self._stream = None

    def play_voice(self, pcm24: bytes) -> None:
        with self._lock:
            self._voice += pcm24
            self.voice_queued_total += len(pcm24) // 2

    def play_fx(self, pcm24: bytes) -> None:
        with self._lock:
            self._fx += pcm24

    def clear_voice(self) -> None:
        with self._lock:
            dropped = len(self._voice) // 2
            self._voice.clear()
            self.voice_queued_total -= dropped  # keep queued == played after a flush

    def clear_all(self) -> None:
        self.clear_voice()
        with self._lock:
            self._fx.clear()

    @property
    def voice_pending_ms(self) -> float:
        return len(self._voice) / 2 / OUT_RATE * 1000

    def is_speaking(self, tail: float = 0.0) -> bool:
        return len(self._voice) > 0 or (time.monotonic() - self.last_voice_time) < tail

    async def wait_voice_done(self, timeout: float = 60) -> None:
        end = time.monotonic() + timeout
        while self.is_speaking() and time.monotonic() < end:
            await asyncio.sleep(0.05)

    async def wait_fx_done(self, timeout: float = 10) -> None:
        end = time.monotonic() + timeout
        while len(self._fx) and time.monotonic() < end:
            await asyncio.sleep(0.02)

    # ---- audio thread ---------------------------------------------------
    def _mix(self, n: int) -> np.ndarray:
        nbytes = n * 2
        with self._lock:
            v = bytes(self._voice[:nbytes])
            del self._voice[:nbytes]
            f = bytes(self._fx[:nbytes])
            del self._fx[:nbytes]
            self.voice_played_total += len(v) // 2
        out = np.zeros(n, np.float32)
        if v:
            va = np.frombuffer(v, np.int16).astype(np.float32)
            out[: len(va)] += va
            self.voice_level = float(np.sqrt(np.mean((va / 32768.0) ** 2)))
            self.last_voice_time = time.monotonic()
        else:
            self.voice_level = 0.0
        if f:
            fa = np.frombuffer(f, np.int16).astype(np.float32)
            out[: len(fa)] += fa
        gain = (max(0, min(100, self.volume)) / 100.0) ** 2  # perceptual curve
        return np.clip(out * gain, -32768, 32767).astype(np.int16)

    def _callback(self, outdata, frames, t, status) -> None:
        if self._resample is None:
            outdata[:, 0] = self._mix(frames)
            return
        # resampling path: produce enough 24 kHz audio for `frames` output samples
        while len(self._rs_buf) < frames:
            need = max(240, int((frames - len(self._rs_buf)) * OUT_RATE / self._out_rate) + 16)
            self._rs_buf = np.concatenate((self._rs_buf, self._resample(self._mix(need))))
        outdata[:, 0] = self._rs_buf[:frames]
        self._rs_buf = self._rs_buf[frames:]


# ---- sound effects ------------------------------------------------------
def load_wav(path: Path) -> bytes:
    """Load a WAV file as 24 kHz mono int16 PCM bytes."""
    with wave.open(str(path), "rb") as w:
        rate, ch, width = w.getframerate(), w.getnchannels(), w.getsampwidth()
        raw = w.readframes(w.getnframes())
    if width != 2:
        raise ValueError("only 16-bit wav supported")
    a = np.frombuffer(raw, np.int16)
    if ch > 1:
        a = a.reshape(-1, ch).mean(axis=1).astype(np.int16)
    return to_rate(a, rate, OUT_RATE).tobytes()


def tone(freqs: list[tuple[float, float]], volume: float = 0.3) -> bytes:
    """Synthesize a sequence of (frequency Hz, duration s) beeps; 0 Hz = pause."""
    parts = []
    for f, d in freqs:
        t = np.arange(int(OUT_RATE * d)) / OUT_RATE
        if f <= 0:
            parts.append(np.zeros_like(t))
            continue
        env = np.minimum(1, np.minimum(t, d - t) / 0.01)  # 10 ms fades
        parts.append(np.sin(2 * np.pi * f * t) * env * volume)
    return (np.concatenate(parts) * 32767).astype(np.int16).tobytes()


class Sounds:
    def __init__(self, data_dir: Path):
        sdir = data_dir / "sounds"
        self.wake = self._load(sdir / "wake.wav") or tone([(880, 0.08), (1320, 0.12)])
        self.sleep = self._load(sdir / "sleep.wav") or tone([(1320, 0.06), (880, 0.1)], 0.2)
        self.error = tone([(330, 0.18), (0, 0.06), (220, 0.3)], 0.35)
        self.alarm = tone([(1000, 0.15), (0, 0.1)] * 4 + [(0, 0.4)], 0.4)
        self.ready = tone([(660, 0.08), (990, 0.08), (1320, 0.14)], 0.25)

    @staticmethod
    def _load(path: Path) -> bytes | None:
        try:
            return load_wav(path) if path.exists() else None
        except Exception as e:
            log.warning("cannot load %s: %s", path, e)
            return None
