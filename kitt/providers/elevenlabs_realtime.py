"""ElevenLabs Eleven Realtime via its OpenAI-Realtime-compatible WebSocket.

Same client/server events as OpenAI's Realtime API, so everything (barge-in,
truncation, tools, transcripts) is inherited from OpenAIRealtime. Differences:
  * models: eleven_realtime_v1_mini (fast, cheaper) / eleven_realtime_v1_max
  * the voice is an ElevenLabs voice ID (your designed or cloned voice)
  * auth: an ephemeral client secret is minted with the xi-api-key, then used
    as bearer token for wss://<host>/v1/convai/realtime
"""

from __future__ import annotations

import logging

import aiohttp

from .openai_realtime import OpenAIRealtime

log = logging.getLogger("elevenlabs")


class ElevenLabsRealtime(OpenAIRealtime):
    label = "ElevenLabs"

    def __init__(self, cfg, tools, events):
        super().__init__(cfg, tools, events)
        self.c = cfg["elevenlabs"]

    @property
    def host(self) -> str:
        return (self.c.get("host") or "api.elevenlabs.io").strip().removeprefix("https://").rstrip("/")

    def session_config(self, instructions: str) -> dict:
        c = self.c
        if not c.get("voice_id"):
            raise RuntimeError("No ElevenLabs voice ID configured – add it under AI & Voice.")
        # ElevenLabs accepts only low | medium | high (no "auto")
        eagerness = c.get("vad_eagerness") if c.get("vad_eagerness") in ("low", "medium", "high") else "medium"
        turn = {"type": "semantic_vad", "eagerness": eagerness,
                "create_response": True, "interrupt_response": True}
        return {
            "type": "realtime",
            "model": c.get("model") or "eleven_realtime_v1_mini",
            "instructions": instructions,
            "output_modalities": ["audio"],
            "audio": {
                "input": {"format": {"type": "audio/pcm", "rate": 24000}, "turn_detection": turn},
                "output": {"format": {"type": "audio/pcm", "rate": 24000}, "voice": c["voice_id"].strip()},
            },
            "tools": [{"type": "function", **d} for d in self.tools.definitions()],
            "tool_choice": "auto",
        }

    async def _mint_secret(self, session: dict) -> str:
        url = f"https://{self.host}/v1/convai/realtime/client_secrets"
        async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=10)) as s:
            async with s.post(url, json={"session": session},
                              headers={"xi-api-key": self.c["api_key"]}) as r:
                text = await r.text()
                if r.status >= 400:
                    raise RuntimeError(f"ElevenLabs refused the session ({r.status}): {text[:300]}")
                d = await r.json(content_type=None)
        secret = d.get("value") or (d.get("client_secret") or {}).get("value")
        if not secret:
            raise RuntimeError(f"ElevenLabs returned no client secret: {str(d)[:300]}")
        return secret

    async def _open_socket(self, session: dict):
        from websockets.asyncio.client import connect

        secret = await self._mint_secret(session)
        return await connect(f"wss://{self.host}/v1/convai/realtime",
                             additional_headers={"Authorization": f"Bearer {secret}"},
                             max_size=None, ping_interval=20, open_timeout=10)
