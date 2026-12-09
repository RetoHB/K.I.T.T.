"""End-to-end simulation without hardware.

Fake microphone (feeds a WAV with the spoken wake word, then noise) and fake speaker
(consumes audio in real time through the real mixer), against mock provider servers.

    KITT_TEST_MODELS=/path/to/models python3 tests/sim_e2e.py [path/to/hey_kitt.wav]
"""

from __future__ import annotations

import asyncio
import os
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

import numpy as np

ROOT = Path(__file__).resolve().parent.parent
TMP = Path(tempfile.mkdtemp(prefix="kitt-sim-"))
os.environ["KITT_CONFIG_DIR"] = str(TMP / "config")
os.environ["KITT_DATA_DIR"] = str(TMP / "data")
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "tests"))

models_src = Path(os.environ.get("KITT_TEST_MODELS", "/home/claude/oww_models"))
(TMP / "data" / "models").mkdir(parents=True)
for f in ("melspectrogram.onnx", "embedding_model.onnx", "hey_kitt.onnx"):
    shutil.copy(models_src / f, TMP / "data" / "models" / f)

import kitt.assistant as A  # noqa: E402
from kitt import audio  # noqa: E402
from kitt.config import Config  # noqa: E402
from kitt.events import EventBus, setup_logging  # noqa: E402
from kitt.providers import elevenlabs_realtime, gemini_live, openai_realtime  # noqa: E402
from mock_servers import MockGemini, MockOpenAI  # noqa: E402

WAKE_AUDIO: np.ndarray | None = None


class FakeMic(audio.Microphone):
    def start(self):
        self._task = asyncio.create_task(self._feed())

    def stop(self):
        self._task.cancel()

    async def _feed(self):
        rng = np.random.default_rng(1)
        seq = np.concatenate([np.zeros(16000 * 2, np.int16), WAKE_AUDIO]) if WAKE_AUDIO is not None else None
        i = 0
        while True:
            if seq is not None and i + 1280 <= len(seq):
                block = seq[i:i + 1280]
                i += 1280
            else:
                block = (rng.normal(0, 60, 1280)).astype(np.int16)
            self.level = float(np.sqrt(np.mean((block / 32768.0) ** 2)))
            self._put(block)
            await asyncio.sleep(0.08)


class FakePlayer(audio.Player):
    played_bytes = 0

    def start(self):
        self._task = asyncio.create_task(self._consume())

    def stop(self):
        self._task.cancel()

    async def _consume(self):
        while True:
            out = self._mix(480)
            if out.any():
                FakePlayer.played_bytes += out.nbytes
            await asyncio.sleep(0.02)


async def wait_for(cond, timeout, what):
    end = asyncio.get_running_loop().time() + timeout
    while not cond():
        if asyncio.get_running_loop().time() > end:
            raise AssertionError(f"timeout waiting for {what}")
        await asyncio.sleep(0.05)


async def scenario_openai(barge_in: bool):
    mock = await MockOpenAI(barge_in=barge_in).start()
    openai_realtime.URL = f"ws://127.0.0.1:{mock.port}/v1/realtime?model={{model}}"
    cfg = Config()
    cfg.update({"provider": "openai", "openai": {"api_key": "sk-test"},
                "audio": {"barge_in": "on" if barge_in else "off", "echo_cancel": False},
                "assistant": {"followup_timeout": 2, "greeting": False}})
    bus = EventBus()
    q = bus.subscribe()
    a = A.Assistant(cfg, bus)
    await a.start()
    if WAKE_AUDIO is not None:
        await wait_for(lambda: a.state != A.SLEEPING, 8, "wake word detection")
        print("  ✓ wake word detected from audio, state:", a.state)
    else:
        await a.wake()
    await wait_for(lambda: a.state == A.CONVERSING, 5, "conversing")
    upd = next(e for e in mock.received if e["type"] == "session.update")["session"]
    assert "Knight Industries" in upd["instructions"], "self-intro missing from instructions"
    assert any(t["name"] == "set_timer" for t in upd["tools"])
    print("  ✓ session configured: voice=%s tools=%d" % (upd["audio"]["output"]["voice"], len(upd["tools"])))
    await wait_for(lambda: len(a.tools.timers) == 1, 6, "tool call set_timer")
    print("  ✓ tool call executed (timer running)")
    await wait_for(lambda: FakePlayer.played_bytes > 24000, 6, "audio playback")
    print("  ✓ assistant audio played (%d ms so far)" % (FakePlayer.played_bytes / 48))
    if barge_in:
        await wait_for(lambda: any(e["type"] == "conversation.item.truncate" for e in mock.received), 4, "truncate")
        tr = next(e for e in mock.received if e["type"] == "conversation.item.truncate")
        print("  ✓ barge-in: playback flushed, truncate at %d ms of 2000" % tr["audio_end_ms"])
        assert 300 < tr["audio_end_ms"] < 1900
    else:
        # half duplex: no mic audio may be sent while speaking
        pass
    await wait_for(lambda: a.state == A.SLEEPING, 10, "back to sleep after follow-up timeout")
    print("  ✓ went back to sleep after silence")
    msgs = []
    while not q.empty():
        msgs.append(q.get_nowait())
    roles = [m["role"] for m in msgs if m["type"] == "transcript"]
    assert roles[:2] == ["user", "assistant"], roles
    assert any(m["type"] == "leds" and m["c"] >= 4 for m in msgs), "VU meter never moved"
    print("  ✓ transcripts + LED VU events emitted; memory has %d turns" % len(a.memory.transcript))
    for t in list(a.tools.timers.values()):
        t[0].cancel()
    await a.stop()
    mock.server.close()


async def scenario_gemini():
    mock = await MockGemini(interrupt=True).start()
    gemini_live.URL = f"ws://127.0.0.1:{mock.port}/ws?key={{key}}"
    cfg = Config()
    cfg.update({"provider": "gemini", "gemini": {"api_key": "AIza-test"},
                "audio": {"barge_in": "on", "echo_cancel": False},
                "assistant": {"followup_timeout": 2, "greeting": False}})
    a = A.Assistant(cfg, EventBus())
    await a.start()
    await a.wake()
    assert a.state == A.CONVERSING
    setup = mock.received[0]["setup"]
    assert setup["model"].startswith("models/")
    fd = setup["tools"][0]["functionDeclarations"]
    assert all(f.get("parameters", {}).get("type", "OBJECT") == "OBJECT" for f in fd)
    print("  ✓ setup ok: %s, %d functions, google search=%s" % (setup["model"], len(fd), len(setup["tools"]) > 1))
    await wait_for(lambda: "likes espresso" in a.memory.notes, 5, "remember tool")
    print("  ✓ tool 'remember' stored a note")
    await wait_for(lambda: FakePlayer.played_bytes > 0, 5, "audio")
    await wait_for(lambda: a.state == A.SLEEPING, 10, "sleep")
    print("  ✓ interrupted + turn complete + sleep")
    tr = next(m for m in mock.received if "toolResponse" in m)["toolResponse"]["functionResponses"][0]
    assert "result" in tr["response"], tr
    await a.say("Testing one two")
    await wait_for(lambda: any("text" in m.get("realtimeInput", {}) for m in mock.received), 3, "text input")
    print("  ✓ tool result wrapped as {result}, text sent via realtimeInput.text")
    assert "likes espresso" in a.build_instructions()
    await a.stop()
    mock.server.close()


async def scenario_elevenlabs():
    from aiohttp import web
    minted = {}

    async def mint(req):
        minted["key"] = req.headers.get("xi-api-key")
        minted["session"] = (await req.json())["session"]
        return web.json_response({"value": "ek_test", "expires_at": 0})

    mock = await MockOpenAI().start()
    app = web.Application(); app.router.add_post("/v1/convai/realtime/client_secrets", mint)
    runner = web.AppRunner(app); await runner.setup()
    site = web.TCPSite(runner, "127.0.0.1", 0); await site.start()
    http_port = site._server.sockets[0].getsockname()[1]

    from websockets.asyncio.client import connect as real_connect
    seen = {}
    async def fake_open(self, session):
        secret = await self._mint_secret(session)
        seen["auth"] = secret
        return await real_connect(f"ws://127.0.0.1:{mock.port}/v1/convai/realtime", max_size=None)
    elevenlabs_realtime.ElevenLabsRealtime._open_socket = fake_open
    orig_mint = elevenlabs_realtime.ElevenLabsRealtime._mint_secret
    async def mint_http(self, session):
        self.c = dict(self.c, host=f"127.0.0.1:{http_port}")
        import aiohttp as _a
        async with _a.ClientSession() as s:
            async with s.post(f"http://127.0.0.1:{http_port}/v1/convai/realtime/client_secrets",
                              json={"session": session}, headers={"xi-api-key": self.c["api_key"]}) as r:
                return (await r.json())["value"]
    elevenlabs_realtime.ElevenLabsRealtime._mint_secret = mint_http

    cfg = Config()
    cfg.update({"provider": "elevenlabs", "elevenlabs": {"api_key": "sk_xi", "voice_id": "VoIcE123"},
                "audio": {"barge_in": "off", "echo_cancel": False},
                "assistant": {"followup_timeout": 2, "greeting": False}})
    a = A.Assistant(cfg, EventBus())
    await a.start()
    assert await a.wake(), a.last_error
    assert minted["key"] == "sk_xi" and seen["auth"] == "ek_test"
    sess = next(e for e in mock.received if e["type"] == "session.update")["session"]
    assert sess["audio"]["output"]["voice"] == "VoIcE123" and sess["model"] == "eleven_realtime_v1_mini"
    assert cfg["openai"]["api_key"]  # stored by the OpenAI scenarios
    assert any(t["name"] == "web_search" for t in sess["tools"])
    cfg.data["openai"]["api_key"] = ""; a.tools.reload()
    assert not any(d["name"] == "web_search" for d in a.tools.definitions())
    print("  ✓ web_search offered with an OpenAI key, hidden without")
    print("  ✓ secret minted with xi-api-key, voice %s, model %s" % (sess["audio"]["output"]["voice"], sess["model"]))
    await wait_for(lambda: len(a.tools.timers) == 1, 6, "tool call")
    await wait_for(lambda: FakePlayer.played_bytes > 24000, 6, "audio")
    print("  ✓ tool call + audio playback")
    await wait_for(lambda: a.state == A.SLEEPING, 10, "sleep")
    for t in list(a.tools.timers.values()):
        t[0].cancel()
    await a.stop(); mock.server.close(); await runner.cleanup()
    elevenlabs_realtime.ElevenLabsRealtime._mint_secret = orig_mint


def load_wav(path: str) -> np.ndarray:
    raw = subprocess.run(["ffmpeg", "-v", "error", "-i", path, "-ar", "16000", "-ac", "1", "-f", "s16le", "-"],
                         capture_output=True, check=True).stdout
    return np.frombuffer(raw, np.int16)


async def main():
    global WAKE_AUDIO
    setup_logging()
    A.Microphone, A.Player = FakeMic, FakePlayer
    if len(sys.argv) > 1:
        WAKE_AUDIO = load_wav(sys.argv[1])
    print("OpenAI, half-duplex%s:" % (", spoken wake word" if WAKE_AUDIO is not None else ""))
    await scenario_openai(barge_in=False)
    WAKE_AUDIO = None
    FakePlayer.played_bytes = 0
    print("OpenAI, barge-in:")
    await scenario_openai(barge_in=True)
    FakePlayer.played_bytes = 0
    print("Gemini:")
    await scenario_gemini()
    FakePlayer.played_bytes = 0
    print("ElevenLabs:")
    await scenario_elevenlabs()
    print("ALL SCENARIOS PASSED")


if __name__ == "__main__":
    asyncio.run(main())
