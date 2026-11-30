"""Minimal mock OpenAI Realtime / Gemini Live WebSocket servers for offline testing."""

from __future__ import annotations

import asyncio
import base64
import json

import numpy as np
from websockets.asyncio.server import serve


def tone_b64(seconds: float, rate: int = 24000, freq: float = 300) -> list[str]:
    t = np.arange(int(rate * seconds)) / rate
    pcm = (np.sin(2 * np.pi * freq * t) * 8000).astype(np.int16).tobytes()
    chunk = rate // 10 * 2  # 100 ms
    return [base64.b64encode(pcm[i:i + chunk]).decode() for i in range(0, len(pcm), chunk)]


class MockOpenAI:
    """Script: after ~0.5 s of mic audio -> user turn -> tool call (set_timer) -> 2 s spoken answer.
    If barge_in=True, the 'user' talks again 0.6 s into the answer."""

    def __init__(self, barge_in: bool = False):
        self.received: list[dict] = []
        self.barge_in = barge_in
        self.audio_chunks = 0
        self.turn_started = False
        self.server = None
        self.port = 0

    async def start(self):
        self.server = await serve(self.handler, "127.0.0.1", 0)
        self.port = self.server.sockets[0].getsockname()[1]
        return self

    async def handler(self, ws):
        async def send(**ev):
            await ws.send(json.dumps(ev))

        await send(type="session.created", session={})
        async for raw in ws:
            ev = json.loads(raw)
            t = ev["type"]
            if t != "input_audio_buffer.append":
                self.received.append(ev)
            if t == "session.update":
                assert ev["session"]["type"] == "realtime"
                await send(type="session.updated", session=ev["session"])
            elif t == "input_audio_buffer.append":
                self.audio_chunks += 1
                if self.audio_chunks == 6 and not self.turn_started:
                    self.turn_started = True
                    await send(type="input_audio_buffer.speech_started")
                    await asyncio.sleep(0.2)
                    await send(type="input_audio_buffer.speech_stopped")
                    await send(type="conversation.item.input_audio_transcription.completed",
                               transcript="Set a timer for one hour please.")
                    await send(type="response.created", response={})
                    await send(type="response.done", response={"status": "completed", "output": [
                        {"type": "function_call", "name": "set_timer", "call_id": "call_1",
                         "arguments": json.dumps({"seconds": 3600, "label": "tea"})}]})
            elif t == "response.create":
                await send(type="response.created", response={})
                chunks = tone_b64(2.0)
                for i, c in enumerate(chunks):
                    await send(type="response.output_audio.delta", item_id="item_A", delta=c)
                    if i == 0:
                        await send(type="response.output_audio_transcript.delta", delta="Timer set ")
                    await asyncio.sleep(0.01)
                await send(type="response.output_audio_transcript.done", transcript="Timer set for one hour.")
                await send(type="response.done", response={"status": "completed", "output": []})
                if self.barge_in:
                    await asyncio.sleep(0.6)
                    await send(type="input_audio_buffer.speech_started")
                    await asyncio.sleep(0.3)
                    await send(type="input_audio_buffer.speech_stopped")
                    await send(type="response.created", response={})
                    await send(type="response.done", response={"status": "completed", "output": []})


class MockGemini:
    def __init__(self, interrupt: bool = False):
        self.received: list[dict] = []
        self.audio_chunks = 0
        self.turn_started = False
        self.interrupt = interrupt
        self.port = 0

    async def start(self):
        self.server = await serve(self.handler, "127.0.0.1", 0)
        self.port = self.server.sockets[0].getsockname()[1]
        return self

    async def handler(self, ws):
        async def send(msg):
            await ws.send(json.dumps(msg).encode())  # Gemini sends binary frames

        async for raw in ws:
            msg = json.loads(raw)
            if "realtimeInput" not in msg:
                self.received.append(msg)
            if "setup" in msg:
                await send({"setupComplete": {}})
            elif "realtimeInput" in msg:
                if "text" in msg["realtimeInput"]:
                    self.received.append(msg)
                    continue
                self.audio_chunks += 1
                assert msg["realtimeInput"]["audio"]["mimeType"] == "audio/pcm;rate=16000"
                if self.audio_chunks == 6 and not self.turn_started:
                    self.turn_started = True
                    await send({"serverContent": {"inputTranscription": {"text": "Remember that I like "}}})
                    await send({"serverContent": {"inputTranscription": {"text": "espresso."}}})
                    await send({"toolCall": {"functionCalls": [
                        {"id": "fc1", "name": "remember", "args": {"note": "likes espresso"}}]}})
            elif "toolResponse" in msg:
                for c in tone_b64(1.5):
                    await send({"serverContent": {"modelTurn": {"parts": [
                        {"inlineData": {"mimeType": "audio/pcm;rate=24000", "data": c}}]}}})
                    await asyncio.sleep(0.01)
                await send({"serverContent": {"outputTranscription": {"text": "Noted, espresso."}}})
                if self.interrupt:
                    await asyncio.sleep(0.4)
                    await send({"serverContent": {"interrupted": True}})
                await send({"serverContent": {"turnComplete": True}})
