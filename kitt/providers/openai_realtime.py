"""OpenAI Realtime API (speech-to-speech) over WebSocket.

One persistent socket per conversation. Server-side semantic VAD decides when the
user has finished speaking, and barge-in is handled by the server (interrupt_response)
plus a local playback flush and conversation.item.truncate so the model knows what
was actually heard.
"""

from __future__ import annotations

import asyncio
import base64
import json
import logging

from .base import Provider

log = logging.getLogger("openai")

URL = "wss://api.openai.com/v1/realtime?model={model}"


class OpenAIRealtime(Provider):
    input_rate = 24000

    def __init__(self, cfg, tools, events):
        super().__init__(cfg, tools, events)
        self.c = cfg["openai"]
        self._ready = asyncio.Event()
        self._error: str | None = None
        self.current_item: str | None = None
        self.item_audio_ms: dict[str, float] = {}
        self._tool_tasks: set[asyncio.Task] = set()

    def session_config(self, instructions: str) -> dict:
        c = self.c
        turn = {"type": "semantic_vad", "eagerness": c.get("vad_eagerness") or "auto",
                "create_response": True, "interrupt_response": True}
        audio_in: dict = {"format": {"type": "audio/pcm", "rate": 24000}, "turn_detection": turn}
        if c.get("transcription_model"):
            audio_in["transcription"] = {"model": c["transcription_model"]}
        if c.get("noise_reduction") in ("near_field", "far_field"):
            audio_in["noise_reduction"] = {"type": c["noise_reduction"]}
        session: dict = {
            "type": "realtime",
            "model": c["model"],
            "instructions": instructions,
            "output_modalities": ["audio"],
            "audio": {"input": audio_in,
                      "output": {"format": {"type": "audio/pcm", "rate": 24000}, "voice": c["voice"]}},
            "tools": [{"type": "function", **d} for d in self.tools.definitions()],
            "tool_choice": "auto",
        }
        if c.get("reasoning_effort"):
            session["reasoning"] = {"effort": c["reasoning_effort"]}
        return session

    label = "OpenAI"

    async def _open_socket(self, session: dict):
        from websockets.asyncio.client import connect

        return await connect(URL.format(model=self.c["model"]),
                             additional_headers={"Authorization": f"Bearer {self.c['api_key']}"},
                             max_size=None, ping_interval=20, open_timeout=10)

    async def connect(self, instructions: str) -> None:
        if not self.c.get("api_key"):
            raise RuntimeError(f"No {self.label} API key configured – open the web interface to add one.")
        self._ready.clear()
        self._error = None
        session = self.session_config(instructions)
        self.ws = await asyncio.wait_for(self._open_socket(session), timeout=15)
        self._reader = asyncio.create_task(self._read())
        await self._send({"type": "session.update", "session": session})
        try:
            await asyncio.wait_for(self._ready.wait(), timeout=10)
        except asyncio.TimeoutError:
            raise RuntimeError(self._error or f"{self.label} did not confirm the session")
        if self._error:
            raise RuntimeError(self._error)
        self.connected = True
        log.info("session ready (%s, %s, voice %s)", self.label, session.get("model"),
                 session["audio"]["output"].get("voice"))

    async def send_audio(self, pcm: bytes) -> None:
        await self._send({"type": "input_audio_buffer.append", "audio": base64.b64encode(pcm).decode()})

    async def send_text(self, text: str, respond: bool = True) -> None:
        await self._send({"type": "conversation.item.create",
                          "item": {"type": "message", "role": "user",
                                   "content": [{"type": "input_text", "text": text}]}})
        if respond:
            await self._send({"type": "response.create"})

    async def cancel_response(self, played_ms: int | None = None) -> None:
        if self.responding:
            await self._send({"type": "response.cancel"})
        await self.truncate(played_ms)

    async def truncate(self, played_ms: int | None) -> None:
        item = self.current_item
        if not item or played_ms is None:
            return
        total = self.item_audio_ms.get(item, 0)
        ms = int(max(0, min(played_ms, total - 1)))
        if total and ms < total - 50:  # only if something was actually cut off
            await self._send({"type": "conversation.item.truncate", "item_id": item,
                              "content_index": 0, "audio_end_ms": ms})

    # ------------------------------------------------------------------
    async def _read(self) -> None:
        try:
            async for raw in self.ws:
                try:
                    ev = json.loads(raw)
                except json.JSONDecodeError:
                    continue
                await self._handle(ev)
        except asyncio.CancelledError:
            raise
        except Exception as e:
            log.warning("connection lost: %s", e)
        finally:
            was = self.connected
            self.connected = False
            self._ready.set()
            if was:
                self.events.on_closed()

    async def _handle(self, ev: dict) -> None:
        t = ev.get("type", "")
        if t in ("response.output_audio.delta", "response.audio.delta"):
            pcm = base64.b64decode(ev["delta"])
            item = ev.get("item_id")
            if item != self.current_item:
                self.current_item = item
            self.item_audio_ms[item] = self.item_audio_ms.get(item, 0) + len(pcm) / 48.0
            self.events.on_audio(pcm, item)
        elif t in ("response.output_audio_transcript.delta", "response.audio_transcript.delta"):
            self.events.on_assistant_transcript(ev.get("delta", ""), False)
        elif t in ("response.output_audio_transcript.done", "response.audio_transcript.done"):
            self.events.on_assistant_transcript(ev.get("transcript", ""), True)
        elif t == "input_audio_buffer.speech_started":
            self.events.on_user_speech_started()
        elif t == "input_audio_buffer.speech_stopped":
            self.events.on_user_speech_stopped()
        elif t == "conversation.item.input_audio_transcription.completed":
            self.events.on_user_transcript(ev.get("transcript", ""))
        elif t == "response.created":
            self.responding = True
        elif t == "response.done":
            self.responding = False
            resp = ev.get("response", {})
            calls = [o for o in resp.get("output", []) if o.get("type") == "function_call"]
            if resp.get("status") == "cancelled":
                calls = []  # interrupted by the user (server VAD) – don't act on half-made decisions
            if resp.get("status") == "failed":
                err = (resp.get("status_details") or {}).get("error") or {}
                self.events.on_error(err.get("message") or "response failed", False)
            if calls:
                task = asyncio.create_task(self._handle_calls(calls))
                self._tool_tasks.add(task)
                task.add_done_callback(self._tool_tasks.discard)
            else:
                self.events.on_response_done()
        elif t in ("session.updated", "session.created"):
            if t == "session.updated":
                self._ready.set()
        elif t == "error":
            err = ev.get("error", {})
            msg = err.get("message", "unknown error")
            code = err.get("code", "")
            if code in ("response_cancel_not_active",) or "truncat" in msg.lower():
                log.debug("ignored: %s", msg)
                return
            log.error("server error: %s (%s)", msg, code)
            if not self._ready.is_set():
                self._error = msg
                self._ready.set()
            else:
                self.events.on_error(msg, False)
        elif t == "rate_limits.updated":
            pass

    async def _handle_calls(self, calls: list[dict]) -> None:
        results = await asyncio.gather(*(self._run_tool(c["name"], c.get("arguments")) for c in calls))
        for c, res in zip(calls, results):
            await self._send({"type": "conversation.item.create",
                              "item": {"type": "function_call_output", "call_id": c["call_id"],
                                       "output": json.dumps(res, ensure_ascii=False, default=str)}})
        await self._send({"type": "response.create"})
