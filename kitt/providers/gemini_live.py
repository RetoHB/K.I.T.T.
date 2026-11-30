"""Google Gemini Live API (native audio) over WebSocket.

Input 16 kHz PCM, output 24 kHz PCM. Gemini's automatic activity detection handles
turn taking and barge-in (serverContent.interrupted). Supports session resumption
when the server announces a goAway.
"""

from __future__ import annotations

import asyncio
import base64
import json
import logging

from .base import Provider

log = logging.getLogger("gemini")

URL = ("wss://generativelanguage.googleapis.com/ws/"
       "google.ai.generativelanguage.v1beta.GenerativeService.BidiGenerateContent?key={key}")


def _gemini_schema(schema: dict) -> dict:
    """Convert a JSON schema to Gemini's OpenAPI subset (upper-case type enums)."""
    out = {}
    for k, v in schema.items():
        if k == "type" and isinstance(v, str):
            out[k] = v.upper()
        elif k == "properties" and isinstance(v, dict):
            out[k] = {pk: _gemini_schema(pv) for pk, pv in v.items()}
        elif k == "items" and isinstance(v, dict):
            out[k] = _gemini_schema(v)
        elif k == "required" and not v:
            continue
        else:
            out[k] = v
    return out


class GeminiLive(Provider):
    input_rate = 16000

    def __init__(self, cfg, tools, events):
        super().__init__(cfg, tools, events)
        self.c = cfg["gemini"]
        self._ready = asyncio.Event()
        self._error: str | None = None
        self._instructions = ""
        self._resume_handle: str | None = None
        self._go_away = False
        self._drop_audio = False
        self._user_text = ""
        self._assistant_text = ""
        self._turn_audio = False

    def setup_message(self, instructions: str) -> dict:
        c = self.c
        fdecls = []
        for d in self.tools.definitions():
            f = {"name": d["name"], "description": d["description"]}
            if d["parameters"].get("properties"):
                f["parameters"] = _gemini_schema(d["parameters"])
            fdecls.append(f)
        tools: list[dict] = []
        if fdecls:
            tools.append({"functionDeclarations": fdecls})
        if c.get("google_search"):
            tools.append({"googleSearch": {}})
        model = c["model"] if c["model"].startswith("models/") else "models/" + c["model"]
        setup: dict = {
            "model": model,
            "generationConfig": {
                "responseModalities": ["AUDIO"],
                "speechConfig": {"voiceConfig": {"prebuiltVoiceConfig": {"voiceName": c["voice"]}}},
            },
            "systemInstruction": {"parts": [{"text": instructions}]},
            "tools": tools,
            "inputAudioTranscription": {},
            "outputAudioTranscription": {},
            "contextWindowCompression": {"slidingWindow": {}},
            "sessionResumption": {"handle": self._resume_handle} if self._resume_handle else {},
        }
        aad = {}
        if c.get("vad_start_sensitivity"):
            aad["startOfSpeechSensitivity"] = c["vad_start_sensitivity"]
        if c.get("vad_end_sensitivity"):
            aad["endOfSpeechSensitivity"] = c["vad_end_sensitivity"]
        if c.get("silence_ms"):
            aad["silenceDurationMs"] = int(c["silence_ms"])
        if aad:
            setup["realtimeInputConfig"] = {"automaticActivityDetection": aad}
        return {"setup": setup}

    async def connect(self, instructions: str) -> None:
        from websockets.asyncio.client import connect

        if not self.c.get("api_key"):
            raise RuntimeError("No Gemini API key configured – open the web interface to add one.")
        self._instructions = instructions
        self._ready.clear()
        self._error = None
        self._go_away = False
        self.ws = await asyncio.wait_for(
            connect(URL.format(key=self.c["api_key"]), max_size=None, ping_interval=20, open_timeout=10),
            timeout=12,
        )
        await self._send(self.setup_message(instructions))
        self._reader = asyncio.create_task(self._read())
        try:
            await asyncio.wait_for(self._ready.wait(), timeout=10)
        except asyncio.TimeoutError:
            raise RuntimeError(self._error or "Gemini did not confirm the session")
        if self._error:
            raise RuntimeError(self._error)
        self.connected = True
        log.info("session ready (%s, voice %s)", self.c["model"], self.c["voice"])

    async def send_audio(self, pcm: bytes) -> None:
        await self._send({"realtimeInput": {"audio": {"data": base64.b64encode(pcm).decode(),
                                                      "mimeType": "audio/pcm;rate=16000"}}})

    async def send_text(self, text: str, respond: bool = True) -> None:
        # realtimeInput.text is the Live API's way to inject text into the conversation
        # (clientContent would interrupt any ongoing generation).
        await self._send({"realtimeInput": {"text": text}})

    async def cancel_response(self, played_ms: int | None = None) -> None:
        # The Live API has no explicit cancel; drop the rest of this turn's audio.
        if self.responding:
            self._drop_audio = True

    # ------------------------------------------------------------------
    async def _read(self) -> None:
        ws = self.ws
        close_reason = ""
        try:
            async for raw in ws:
                if isinstance(raw, bytes):
                    raw = raw.decode("utf-8", "ignore")
                try:
                    msg = json.loads(raw)
                except json.JSONDecodeError:
                    continue
                await self._handle(msg)
        except asyncio.CancelledError:
            raise
        except Exception as e:
            close_reason = str(e)
            log.warning("connection lost: %s", e)
        finally:
            if ws is not None and getattr(ws, "close_reason", None):
                close_reason = ws.close_reason
            if not self._ready.is_set():
                self._error = self._error or (f"Gemini closed the connection: {close_reason}"
                                              if close_reason else "Gemini closed the connection")
                self._ready.set()
            was = self.connected
            self.connected = False
            if was and self._go_away and self._resume_handle:
                asyncio.create_task(self._resume())
            elif was:
                self.events.on_closed()

    async def _resume(self) -> None:
        log.info("resuming session after goAway")
        try:
            await self.connect(self._instructions)
        except Exception as e:
            log.error("resume failed: %s", e)
            self.events.on_closed()

    async def _handle(self, msg: dict) -> None:
        if "setupComplete" in msg:
            self._ready.set()
            return
        if "serverContent" in msg:
            sc = msg["serverContent"]
            if sc.get("interrupted"):
                self.responding = False
                self._drop_audio = False
                self._turn_audio = False
                self.events.on_interrupted()
            mt = sc.get("modelTurn")
            if mt:
                for part in mt.get("parts", []):
                    data = part.get("inlineData", {}).get("data")
                    if data and not part.get("thought"):
                        if not self._turn_audio:
                            self._turn_audio = True
                            self.responding = True
                        if not self._drop_audio:
                            self.events.on_audio(base64.b64decode(data), None)
            if sc.get("inputTranscription", {}).get("text"):
                if not self._user_text:
                    self.events.on_user_speech_started()
                self._user_text += sc["inputTranscription"]["text"]
            if sc.get("outputTranscription", {}).get("text"):
                if self._user_text:
                    self._flush_user()
                delta = sc["outputTranscription"]["text"]
                self._assistant_text += delta
                self.events.on_assistant_transcript(delta, False)
            if sc.get("turnComplete"):
                self._flush_user()
                if self._assistant_text:
                    self.events.on_assistant_transcript(self._assistant_text.strip(), True)
                self._assistant_text = ""
                self.responding = False
                self._drop_audio = False
                self._turn_audio = False
                self.events.on_response_done()
            return
        if "toolCall" in msg:
            asyncio.create_task(self._handle_calls(msg["toolCall"].get("functionCalls", [])))
            return
        if "sessionResumptionUpdate" in msg:
            u = msg["sessionResumptionUpdate"]
            if u.get("resumable") and u.get("newHandle"):
                self._resume_handle = u["newHandle"]
            return
        if "goAway" in msg:
            log.info("server goAway (time left %s)", msg["goAway"].get("timeLeft"))
            self._go_away = True
            return
        if "error" in msg:
            err = msg["error"]
            m = err.get("message", str(err)) if isinstance(err, dict) else str(err)
            if not self._ready.is_set():
                self._error = m
                self._ready.set()
            else:
                self.events.on_error(m, False)

    def _flush_user(self) -> None:
        if self._user_text:
            self.events.on_user_speech_stopped()
            self.events.on_user_transcript(self._user_text.strip())
            self._user_text = ""

    async def _handle_calls(self, calls: list[dict]) -> None:
        self._flush_user()
        results = await asyncio.gather(*(self._run_tool(c["name"], c.get("args") or {}) for c in calls))
        responses = []
        for c, res in zip(calls, results):
            responses.append({"id": c.get("id"), "name": c["name"],
                              "response": res if isinstance(res, dict) and set(res) == {"error"} else {"result": res}})
        await self._send({"toolResponse": {"functionResponses": responses}})
