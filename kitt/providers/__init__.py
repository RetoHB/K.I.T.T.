"""Realtime speech-to-speech providers."""

from __future__ import annotations

from .base import Provider, ProviderEvents


def create_provider(cfg, tools, events: "ProviderEvents") -> Provider:
    name = cfg["provider"]
    if name == "gemini":
        from .gemini_live import GeminiLive

        return GeminiLive(cfg, tools, events)
    if name == "elevenlabs":
        from .elevenlabs_realtime import ElevenLabsRealtime

        return ElevenLabsRealtime(cfg, tools, events)
    from .openai_realtime import OpenAIRealtime

    return OpenAIRealtime(cfg, tools, events)


__all__ = ["Provider", "ProviderEvents", "create_provider"]
