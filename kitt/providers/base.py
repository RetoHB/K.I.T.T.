"""Provider interface shared by OpenAI Realtime and Gemini Live."""

from __future__ import annotations

import abc
import asyncio
import json
import logging
from typing import Any, Protocol

log = logging.getLogger("provider")


class ProviderEvents(Protocol):
    """Callbacks the assistant implements. All are called on the event loop."""

    def on_audio(self, pcm24: bytes, item_id: str | None) -> None: ...
    def on_user_speech_started(self) -> None: ...
    def on_user_speech_stopped(self) -> None: ...
    def on_interrupted(self) -> None: ...
    def on_user_transcript(self, text: str) -> None: ...
    def on_assistant_transcript(self, text: str, final: bool) -> None: ...
    def on_response_done(self) -> None: ...
    def on_tool_call(self, name: str) -> None: ...
    def on_error(self, message: str, fatal: bool) -> None: ...
    def on_closed(self) -> None: ...


class Provider(abc.ABC):
    input_rate: int = 24000  # sample rate expected by send_audio()

    def __init__(self, cfg, tools, events: ProviderEvents):
        self.cfg = cfg
        self.tools = tools
        self.events = events
        self.ws = None
        self._reader: asyncio.Task | None = None
        self.connected = False
        self.responding = False  # model is currently generating a response

    @abc.abstractmethod
    async def connect(self, instructions: str) -> None:
        """Open the session; returns once the server confirmed the configuration."""

    @abc.abstractmethod
    async def send_audio(self, pcm: bytes) -> None:
        """Stream microphone audio (int16 mono at self.input_rate)."""

    @abc.abstractmethod
    async def send_text(self, text: str, respond: bool = True) -> None:
        """Inject a text message (e.g. a timer announcement or the greeting) and optionally get a spoken reply."""

    @abc.abstractmethod
    async def cancel_response(self, played_ms: int | None = None) -> None:
        """Stop the current response (wake word barge-in) and trim the history to what was heard."""

    async def close(self) -> None:
        self.connected = False
        if self._reader:
            self._reader.cancel()
            self._reader = None
        if self.ws is not None:
            try:
                await self.ws.close()
            except Exception:
                pass
            self.ws = None

    async def _send(self, msg: dict) -> None:
        if self.ws is None:
            return
        try:
            await self.ws.send(json.dumps(msg))
        except Exception as e:
            log.debug("send failed: %s", e)

    async def _run_tool(self, name: str, args: Any) -> Any:
        self.events.on_tool_call(name)
        return await self.tools.execute(name, args)
