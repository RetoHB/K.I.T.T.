"""Function tools the voice model can call. Provider-neutral JSON-schema definitions."""

from __future__ import annotations

import asyncio
import datetime as dt
import json
import logging
import re
import time
from pathlib import Path
from typing import TYPE_CHECKING, Any, Awaitable, Callable
from zoneinfo import ZoneInfo

import aiohttp

if TYPE_CHECKING:
    from .assistant import Assistant

log = logging.getLogger("tools")

WMO = {
    0: "clear sky", 1: "mainly clear", 2: "partly cloudy", 3: "overcast", 45: "fog", 48: "rime fog",
    51: "light drizzle", 53: "drizzle", 55: "dense drizzle", 61: "light rain", 63: "rain", 65: "heavy rain",
    66: "freezing rain", 67: "heavy freezing rain", 71: "light snow", 73: "snow", 75: "heavy snow",
    77: "snow grains", 80: "light showers", 81: "showers", 82: "violent showers", 85: "snow showers",
    86: "heavy snow showers", 95: "thunderstorm", 96: "thunderstorm with hail", 99: "thunderstorm with heavy hail",
}


class Memory:
    """Long-term notes ('remember that…') and the recent conversation transcript."""

    def __init__(self, path: Path):
        self.path = path
        self.notes: list[str] = []
        self.transcript: list[dict] = []  # {"t", "role", "text"}
        try:
            d = json.loads(path.read_text())
            self.notes = d.get("notes", [])
            self.transcript = d.get("transcript", [])[-60:]
        except Exception:
            pass

    def save(self) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self.path.write_text(json.dumps({"notes": self.notes, "transcript": self.transcript[-60:]}, indent=1))

    def add_turn(self, role: str, text: str) -> None:
        text = text.strip()
        if text:
            self.transcript.append({"t": time.time(), "role": role, "text": text})
            self.save()

    def recent(self, minutes: float, max_turns: int = 24) -> list[dict]:
        cutoff = time.time() - minutes * 60
        return [t for t in self.transcript if t["t"] >= cutoff][-max_turns:]


class Tools:
    def __init__(self, assistant: "Assistant"):
        self.a = assistant
        self.cfg = assistant.cfg
        self._geo_cache: dict[str, tuple[float, float, str]] = {}
        self.timers: dict[int, tuple[asyncio.Task, str, float]] = {}
        self._timer_id = 0
        self._handlers: dict[str, Callable[[dict], Awaitable[Any]]] = {}
        self._defs: list[dict] = []
        self._build()

    # ------------------------------------------------------------------
    def _add(self, name: str, description: str, params: dict, handler) -> None:
        self._defs.append({
            "name": name,
            "description": description,
            "parameters": {"type": "object", "properties": params.get("properties", {}),
                           "required": params.get("required", [])},
        })
        self._handlers[name] = handler

    def _build(self) -> None:
        self._defs.clear()
        self._handlers.clear()
        self._add("get_weather",
                  "Current weather and 3-day forecast. Use the default location unless the user names another place.",
                  {"properties": {"location": {"type": "string", "description": "City name, optional"}}},
                  self.get_weather)
        self._add("set_timer", "Start a countdown timer. KITT will announce it when it expires.",
                  {"properties": {"seconds": {"type": "integer", "description": "Duration in seconds"},
                                  "label": {"type": "string", "description": "What the timer is for"}},
                   "required": ["seconds"]}, self.set_timer)
        self._add("list_timers", "List running timers with remaining time.", {}, self.list_timers)
        self._add("cancel_timer", "Cancel a running timer by id, or all timers if no id is given.",
                  {"properties": {"id": {"type": "integer"}}}, self.cancel_timer)
        self._add("set_volume", "Change the speaker volume.",
                  {"properties": {"level": {"type": "integer", "description": "Absolute volume 0-100"},
                                  "change": {"type": "integer", "description": "Relative change, e.g. 10 or -10"}}},
                  self.set_volume)
        self._add("remember", "Store a long-term note about the user or their preferences (persists across conversations). "
                  "Use only when the user asks you to remember something or clearly states a lasting preference.",
                  {"properties": {"note": {"type": "string"}}, "required": ["note"]}, self.remember)
        self._add("forget", "Delete long-term notes that contain the given text.",
                  {"properties": {"text": {"type": "string"}}, "required": ["text"]}, self.forget)
        self._add("end_conversation",
                  "Call when the user says goodbye, thanks you to finish, or asks you to stop listening. "
                  "Say only the short farewell from your instructions first (e.g. 'Ok, bye.'); "
                  "the device then goes back to sleep.", {}, self.end_conversation)
        # web search runs through the OpenAI key, also when ElevenLabs runs the conversation
        oc = self.cfg["openai"]
        if self.cfg["provider"] in ("openai", "elevenlabs") and oc.get("api_key") and oc.get("web_search_model"):
            self._add("web_search", "Search the web for current information (news, sports results, opening hours, "
                      "prices, anything after your knowledge cutoff). Returns a short answer with facts.",
                      {"properties": {"query": {"type": "string"}}, "required": ["query"]}, self.web_search)
        for act in self.cfg["actions"]:
            name = re.sub(r"[^a-zA-Z0-9_]", "_", act.get("name", "")).strip("_")[:60]
            if not name or not act.get("url"):
                continue
            desc = act.get("description") or f"Run the home action {name}."
            if act.get("confirm"):
                desc += " Always ask the user for confirmation before calling this."
            self._add(name, desc, {}, (lambda a: (lambda args: self.run_action(a)))(act))

    def reload(self) -> None:
        self._build()

    def definitions(self) -> list[dict]:
        return self._defs

    async def execute(self, name: str, args: dict | str | None) -> Any:
        if isinstance(args, str):
            try:
                args = json.loads(args) if args.strip() else {}
            except json.JSONDecodeError:
                args = {}
        args = args or {}
        h = self._handlers.get(name)
        if not h:
            return {"error": f"unknown tool {name}"}
        log.info("tool %s(%s)", name, json.dumps(args, ensure_ascii=False)[:200])
        self.a.events.emit("tool", name=name, args=args)
        try:
            return await asyncio.wait_for(h(args), timeout=25)
        except asyncio.TimeoutError:
            return {"error": "timed out"}
        except Exception as e:
            log.exception("tool %s failed", name)
            return {"error": str(e)}

    # ---- implementations -----------------------------------------------
    async def _geocode(self, name: str) -> tuple[float, float, str]:
        if name in self._geo_cache:
            return self._geo_cache[name]
        q = name.split(",")[0].strip()
        async with aiohttp.ClientSession() as s:
            async with s.get("https://geocoding-api.open-meteo.com/v1/search",
                             params={"name": q, "count": 1, "language": "en"}) as r:
                d = await r.json()
        if not d.get("results"):
            raise ValueError(f"location '{name}' not found")
        g = d["results"][0]
        res = (g["latitude"], g["longitude"], f"{g['name']}, {g.get('country', '')}")
        self._geo_cache[name] = res
        return res

    async def get_weather(self, args: dict) -> dict:
        lat, lon, label = await self._geocode(args.get("location") or self.cfg["assistant"]["location"])
        params = {
            "latitude": lat, "longitude": lon, "timezone": "auto", "forecast_days": 3,
            "current": "temperature_2m,apparent_temperature,relative_humidity_2m,precipitation,weather_code,wind_speed_10m",
            "daily": "weather_code,temperature_2m_max,temperature_2m_min,precipitation_probability_max,sunrise,sunset",
        }
        async with aiohttp.ClientSession() as s:
            async with s.get("https://api.open-meteo.com/v1/forecast", params=params) as r:
                d = await r.json()
        cur = d["current"]
        days = []
        for i, day in enumerate(d["daily"]["time"]):
            days.append({
                "date": day, "summary": WMO.get(d["daily"]["weather_code"][i], "?"),
                "min_c": d["daily"]["temperature_2m_min"][i], "max_c": d["daily"]["temperature_2m_max"][i],
                "rain_probability_pct": d["daily"]["precipitation_probability_max"][i],
                "sunrise": d["daily"]["sunrise"][i][-5:], "sunset": d["daily"]["sunset"][i][-5:],
            })
        return {"location": label, "now": {"summary": WMO.get(cur["weather_code"], "?"),
                "temp_c": cur["temperature_2m"], "feels_like_c": cur["apparent_temperature"],
                "humidity_pct": cur["relative_humidity_2m"], "wind_kmh": cur["wind_speed_10m"]}, "days": days}

    async def set_timer(self, args: dict) -> dict:
        secs = int(args.get("seconds", 0))
        if secs <= 0:
            return {"error": "duration must be positive"}
        label = args.get("label") or "timer"
        self._timer_id += 1
        tid = self._timer_id
        task = asyncio.create_task(self._timer(tid, secs, label))
        self.timers[tid] = (task, label, time.time() + secs)
        return {"ok": True, "id": tid, "ends_at": self.a.now().fromtimestamp(time.time() + secs,
                                                                              self.a.tz).strftime("%H:%M:%S")}

    async def _timer(self, tid: int, secs: int, label: str) -> None:
        try:
            await asyncio.sleep(secs)
            self.timers.pop(tid, None)
            await self.a.announce(f"The timer '{label}' has just finished. Tell the user briefly.", alarm=True)
        except asyncio.CancelledError:
            pass

    async def list_timers(self, args: dict) -> dict:
        now = time.time()
        return {"timers": [{"id": i, "label": l, "remaining_seconds": int(e - now)}
                           for i, (_, l, e) in self.timers.items()]}

    async def cancel_timer(self, args: dict) -> dict:
        ids = [args["id"]] if args.get("id") else list(self.timers)
        for i in ids:
            t = self.timers.pop(int(i), None)
            if t:
                t[0].cancel()
        return {"cancelled": ids}

    async def set_volume(self, args: dict) -> dict:
        vol = self.cfg["audio"]["volume"]
        if args.get("level") is not None:
            vol = int(args["level"])
        elif args.get("change") is not None:
            vol += int(args["change"])
        vol = max(5, min(100, vol))
        self.a.set_volume(vol)
        return {"volume": vol}

    async def remember(self, args: dict) -> dict:
        note = args.get("note", "").strip()
        if note and note not in self.a.memory.notes:
            self.a.memory.notes.append(note)
            self.a.memory.save()
        return {"ok": True, "notes": len(self.a.memory.notes)}

    async def forget(self, args: dict) -> dict:
        t = args.get("text", "").lower()
        before = len(self.a.memory.notes)
        self.a.memory.notes = [n for n in self.a.memory.notes if t not in n.lower()]
        self.a.memory.save()
        return {"removed": before - len(self.a.memory.notes)}

    async def end_conversation(self, args: dict) -> dict:
        self.a.request_sleep()
        return {"ok": True}

    async def web_search(self, args: dict) -> dict:
        oc = self.cfg["openai"]
        body = {
            "model": oc["web_search_model"],
            "tools": [{"type": "web_search"}],
            "instructions": "Answer the query with the key facts in at most 4 short sentences, suitable "
                            f"for being read aloud. The user is in {self.cfg['assistant']['location']}. "
                            f"Today is {self.a.now():%A, %d %B %Y}.",
            "input": args.get("query", ""),
        }
        async with aiohttp.ClientSession() as s:
            async with s.post("https://api.openai.com/v1/responses", json=body,
                              headers={"Authorization": f"Bearer {oc['api_key']}"}) as r:
                d = await r.json()
        if "error" in d and d["error"]:
            return {"error": d["error"].get("message", str(d["error"]))}
        text = d.get("output_text")
        if not text:
            parts = []
            for item in d.get("output", []):
                for c in item.get("content", []) or []:
                    if c.get("type") in ("output_text", "text"):
                        parts.append(c.get("text", ""))
            text = "\n".join(parts)
        return {"answer": text[:1500]}

    async def run_action(self, act: dict) -> dict:
        method = (act.get("method") or "GET").upper()
        headers = act.get("headers") or {}
        data = act.get("body") or None
        timeout = aiohttp.ClientTimeout(total=10)
        async with aiohttp.ClientSession(timeout=timeout) as s:
            async with s.request(method, act["url"], data=data, headers=headers) as r:
                text = await r.text()
        return {"status": r.status, "ok": 200 <= r.status < 300, "response": text[:500]}


def now_in(tzname: str) -> dt.datetime:
    try:
        return dt.datetime.now(ZoneInfo(tzname))
    except Exception:
        return dt.datetime.now()
