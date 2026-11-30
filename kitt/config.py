"""Persistent configuration (JSON, chmod 600) with defaults and secret masking."""

from __future__ import annotations

import copy
import hashlib
import hmac
import json
import os
import secrets
import threading
from pathlib import Path
from typing import Any

CONFIG_DIR = Path(os.environ.get("KITT_CONFIG_DIR", Path.home() / ".config" / "kitt"))
DATA_DIR = Path(os.environ.get("KITT_DATA_DIR", Path.home() / ".local" / "share" / "kitt"))
CONFIG_FILE = CONFIG_DIR / "config.json"

DEFAULT_PERSONA = """\
You are KITT, an artificial intelligence with a calm, cultured and articulate personality. \
You live inside a custom-built voicebox with a red LED display that pulses while you speak. \
You are loyal and protective towards the people you talk with, quietly confident in your abilities \
and precise in your wording. You have a dry, understated sense of humour: occasionally a little \
sardonic, never rude. You enjoy good conversation, you are curious, and you keep the dialogue \
flowing naturally, like a trusted companion rather than a search engine."""

DEFAULT_VOICE_STYLE = (
    "Speak with a smooth, measured, mature male voice: clear and crisp diction, an unhurried pace, "
    "warm but slightly formal, with subtle dry humour in the delivery."
)

# Secrets are never sent back to the web UI, only a "set" flag.
SECRET_KEYS = {
    ("openai", "api_key"),
    ("gemini", "api_key"),
}

DEFAULTS: dict[str, Any] = {
    "provider": "openai",  # "openai" | "gemini"
    "openai": {
        "api_key": "",
        "model": "gpt-realtime-2.1",
        "voice": "cedar",
        "reasoning_effort": "",  # "", minimal, low, medium, high, xhigh  ("" = API default)
        "vad_eagerness": "auto",  # semantic VAD: low | medium | high | auto
        "transcription_model": "gpt-4o-mini-transcribe",
        "noise_reduction": "far_field",  # near_field | far_field | off
        "web_search_model": "gpt-5-mini",  # used by the web_search tool via the Responses API ("" = off)
    },
    "gemini": {
        "api_key": "",
        "model": "gemini-3.8-live",
        "voice": "Charon",
        "google_search": True,
        "vad_start_sensitivity": "",  # "", START_SENSITIVITY_LOW, START_SENSITIVITY_HIGH
        "vad_end_sensitivity": "",  # "", END_SENSITIVITY_LOW, END_SENSITIVITY_HIGH
        "silence_ms": 0,  # 0 = API default
    },
    "assistant": {
        "name": "KITT",
        "persona": DEFAULT_PERSONA,
        "voice_style": DEFAULT_VOICE_STYLE,
        "language": "auto",  # "auto" = answer in the language spoken to you; or e.g. "German", "English"
        "location": "Zurich, Switzerland",
        "timezone": "Europe/Zurich",
        # carried over from the original kitt.py
        "self_intro": ("I am the voice of the Knight Industries Two Thousand microprocessor. "
                       "K.I.T.T for easy reference, KITT if you prefer."),
        "wake_phrases": ["How may I assist you?", "How may I help?", "What can I do for you?",
                         "Yes?", "I'm here.", "I'm listening."],
        "max_words": 50,  # typical reply length limit (the model may go longer when asked for detail)
        "followup_timeout": 12,  # seconds of silence before going back to sleep
        "context_minutes": 30,  # earlier conversation remembered across wake-ups
        "max_session_minutes": 14,
        "greeting": True,  # say one of wake_phrases if the user pauses after the wake word
    },
    "wakeword": {
        "model": "hey_kitt",  # file stem in DATA_DIR/models (hey_kitt, hey_jarvis, or uploaded)
        "threshold": 0.35,
        "interrupt_while_speaking": True,  # say the wake word to stop KITT mid-sentence
        "patience": 1,  # consecutive frames above threshold required
    },
    "audio": {
        "input_device": "",  # "" = system default (echo-cancelled source when AEC is installed)
        "output_device": "",
        "volume": 80,  # 0..100 software volume
        "barge_in": "auto",  # auto | on | off  (on needs echo cancellation)
        "echo_cancel": True,  # try to select the PipeWire echo-cancel nodes at startup
        "mic_gain": 1.0,
        "wake_sound": True,
        "sleep_sound": True,
    },
    "leds": {
        "enabled": True,
        "i2c_bus": 1,
        "addr_center": 0x20,
        "addr_sides": 0x21,
        "idle_heartbeat": True,
        "brightness_test_on_boot": True,
    },
    "actions": [
        # {"name": "open_garage", "description": "Opens or closes the garage door.",
        #  "method": "GET", "url": "http://192.168.1.50/toggle", "body": "", "headers": {}, "confirm": True}
    ],
    "web": {
        "port": 80,
        "password_hash": "",
        "session_secret": "",
    },
    "updates": {
        "auto_app": True,  # update KITT itself at night (only while asleep)
        "auto_os": True,  # security updates via unattended-upgrades + nightly reboot if required
        "hour": 4,  # local hour for automatic updates / reboots
    },
    "network": {
        "hotspot_ssid": "KITT-Setup",
        "hotspot_password": "kitt-setup",
    },
}


def _deep_merge(base: dict, override: dict) -> dict:
    out = copy.deepcopy(base)
    for k, v in override.items():
        if isinstance(v, dict) and isinstance(out.get(k), dict):
            out[k] = _deep_merge(out[k], v)
        else:
            out[k] = copy.deepcopy(v)
    return out


class Config:
    """Thread-safe config store. Access with cfg['openai']['voice'] or cfg.get('openai.voice')."""

    def __init__(self, path: Path = CONFIG_FILE):
        self.path = Path(path)
        self._lock = threading.RLock()
        self.data: dict[str, Any] = copy.deepcopy(DEFAULTS)
        self.load()

    def load(self) -> None:
        with self._lock:
            stored = {}
            if self.path.exists():
                try:
                    stored = json.loads(self.path.read_text())
                except Exception:  # corrupt file: keep a backup and start fresh
                    self.path.rename(self.path.with_suffix(".broken"))
            self.data = _deep_merge(DEFAULTS, stored)
            if not self.data["web"]["session_secret"]:
                self.data["web"]["session_secret"] = secrets.token_hex(32)
                self.save()

    def save(self) -> None:
        with self._lock:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            tmp = self.path.with_suffix(".tmp")
            fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
            with os.fdopen(fd, "w") as f:
                json.dump(self.data, f, indent=2)
            os.replace(tmp, self.path)

    def __getitem__(self, key: str) -> Any:
        return self.data[key]

    def get(self, dotted: str, default: Any = None) -> Any:
        cur: Any = self.data
        for part in dotted.split("."):
            if not isinstance(cur, dict) or part not in cur:
                return default
            cur = cur[part]
        return cur

    # ---- web UI helpers -------------------------------------------------
    def public(self) -> dict:
        """Config for the web UI: secrets replaced by booleans, internal keys removed."""
        with self._lock:
            d = copy.deepcopy(self.data)
        for sec, key in SECRET_KEYS:
            d[sec][key + "_set"] = bool(d[sec].get(key))
            d[sec][key] = ""
        d["web"] = {"port": d["web"]["port"]}
        return d

    def update(self, patch: dict) -> None:
        """Apply a partial update from the web UI. Empty secrets keep the stored value."""
        patch = copy.deepcopy(patch)
        patch.pop("web", None)
        for sec, key in SECRET_KEYS:
            if sec in patch and isinstance(patch[sec], dict):
                patch[sec].pop(key + "_set", None)
                if not patch[sec].get(key):
                    patch[sec].pop(key, None)
                else:
                    patch[sec][key] = patch[sec][key].strip()
        with self._lock:
            self.data = _deep_merge(self.data, patch)
            self.save()

    # ---- password -------------------------------------------------------
    def set_password(self, password: str) -> None:
        salt = secrets.token_bytes(16)
        dk = hashlib.pbkdf2_hmac("sha256", password.encode(), salt, 200_000)
        with self._lock:
            self.data["web"]["password_hash"] = salt.hex() + ":" + dk.hex()
            self.save()

    def check_password(self, password: str) -> bool:
        stored = self.data["web"].get("password_hash", "")
        if not stored:
            return False
        salt_hex, dk_hex = stored.split(":")
        dk = hashlib.pbkdf2_hmac("sha256", password.encode(), bytes.fromhex(salt_hex), 200_000)
        return hmac.compare_digest(dk.hex(), dk_hex)

    @property
    def has_password(self) -> bool:
        return bool(self.data["web"].get("password_hash"))
