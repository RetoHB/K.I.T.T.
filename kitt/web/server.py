"""Headless setup & control web interface (aiohttp)."""

from __future__ import annotations

import asyncio
import hashlib
import hmac
import json
import logging
import time
from pathlib import Path

from aiohttp import WSMsgType, web

from .. import __version__, system
from ..audio import list_devices, tone
from ..config import DATA_DIR
from ..events import ring_log
from ..wakeword import available_models

log = logging.getLogger("web")
STATIC = Path(__file__).parent / "static"
COOKIE = "kitt_session"
PUBLIC = {"/", "/api/auth/status", "/api/auth/login", "/api/auth/setup", "/favicon.ico"}

OPENAI_VOICES = ["cedar", "marin", "ash", "ballad", "echo", "verse", "sage", "alloy", "coral", "shimmer"]
GEMINI_VOICES = ["Charon", "Orus", "Fenrir", "Puck", "Iapetus", "Algenib", "Rasalgethi", "Schedar", "Sadaltager",
                 "Alnilam", "Enceladus", "Umbriel", "Algieba", "Achird", "Zubenelgenubi", "Kore", "Aoede", "Leda",
                 "Zephyr", "Callirrhoe", "Autonoe", "Despina", "Erinome", "Laomedeia", "Achernar", "Gacrux",
                 "Pulcherrima", "Vindemiatrix", "Sadachbia", "Sulafat"]


def _sign(secret: str, payload: str) -> str:
    return hmac.new(secret.encode(), payload.encode(), hashlib.sha256).hexdigest()


class WebUI:
    def __init__(self, assistant, events, updater=None):
        self.a = assistant
        self.cfg = assistant.cfg
        self.events = events
        self.updater = updater or system.Updater()
        self.app = web.Application(middlewares=[self.auth_mw], client_max_size=20 * 1024 * 1024)
        r = self.app.router
        r.add_get("/", self.index)
        r.add_static("/static", STATIC)
        r.add_get("/api/auth/status", self.auth_status)
        r.add_post("/api/auth/login", self.login)
        r.add_post("/api/auth/setup", self.setup_password)
        r.add_post("/api/auth/logout", self.logout)
        r.add_post("/api/auth/password", self.change_password)
        r.add_get("/api/status", self.status)
        r.add_get("/api/config", self.get_config)
        r.add_post("/api/config", self.set_config)
        r.add_get("/api/options", self.options)
        r.add_post("/api/talk", self.talk)
        r.add_post("/api/stop", self.stop)
        r.add_post("/api/say", self.say)
        r.add_post("/api/test_provider", self.test_provider)
        r.add_post("/api/test_sound", self.test_sound)
        r.add_post("/api/test_leds", self.test_leds)
        r.add_get("/api/memory", self.get_memory)
        r.add_post("/api/memory", self.set_memory)
        r.add_post("/api/wakeword/upload", self.upload_wakeword)
        r.add_get("/api/wifi", self.wifi)
        r.add_post("/api/wifi/connect", self.wifi_connect)
        r.add_get("/api/wifi/saved", self.wifi_saved)
        r.add_post("/api/wifi/saved", self.wifi_add)
        r.add_post("/api/wifi/saved/{uuid}/priority", self.wifi_priority)
        r.add_delete("/api/wifi/saved/{uuid}", self.wifi_delete)
        r.add_get("/api/logs", self.logs)
        r.add_post("/api/system/{action}", self.system_action)
        r.add_get("/api/update/status", self.update_status)
        r.add_post("/api/update/check", self.update_check)
        r.add_post("/api/update/run/{kind}", self.update_run)
        r.add_get("/api/events", self.ws_events)

    # ---- auth --------------------------------------------------------------
    def _token(self) -> str:
        exp = str(int(time.time()) + 30 * 86400)
        return exp + "." + _sign(self.cfg["web"]["session_secret"], exp + self.cfg["web"]["password_hash"])

    def _valid(self, token: str | None) -> bool:
        if not token or "." not in token:
            return False
        exp, sig = token.split(".", 1)
        good = _sign(self.cfg["web"]["session_secret"], exp + self.cfg["web"]["password_hash"])
        return hmac.compare_digest(sig, good) and exp.isdigit() and int(exp) > time.time()

    @web.middleware
    async def auth_mw(self, request: web.Request, handler):
        path = request.path
        if path.startswith("/static/"):
            resp = await handler(request)
            resp.headers["Cache-Control"] = "no-cache"
            return resp
        if path in PUBLIC:
            return await handler(request)
        if not self.cfg.has_password:
            return web.json_response({"error": "setup required"}, status=401)
        if not self._valid(request.cookies.get(COOKIE)):
            return web.json_response({"error": "login required"}, status=401)
        return await handler(request)

    def _login_response(self, data: dict) -> web.Response:
        resp = web.json_response(data)
        resp.set_cookie(COOKIE, self._token(), max_age=30 * 86400, httponly=True, samesite="Strict")
        return resp

    async def auth_status(self, request):
        return web.json_response({"needs_setup": not self.cfg.has_password,
                                  "logged_in": self._valid(request.cookies.get(COOKIE)),
                                  "version": __version__})

    async def setup_password(self, request):
        if self.cfg.has_password:
            return web.json_response({"error": "password already set"}, status=403)
        pw = (await request.json()).get("password", "")
        if len(pw) < 6:
            return web.json_response({"error": "use at least 6 characters"}, status=400)
        self.cfg.set_password(pw)
        return self._login_response({"ok": True})

    async def login(self, request):
        pw = (await request.json()).get("password", "")
        if not self.cfg.check_password(pw):
            await asyncio.sleep(1.0)
            return web.json_response({"error": "wrong password"}, status=403)
        return self._login_response({"ok": True})

    async def logout(self, request):
        resp = web.json_response({"ok": True})
        resp.del_cookie(COOKIE)
        return resp

    async def change_password(self, request):
        d = await request.json()
        if not self.cfg.check_password(d.get("old", "")):
            return web.json_response({"error": "wrong password"}, status=403)
        if len(d.get("new", "")) < 6:
            return web.json_response({"error": "use at least 6 characters"}, status=400)
        self.cfg.set_password(d["new"])
        return self._login_response({"ok": True})

    # ---- pages / status ------------------------------------------------------
    async def index(self, request):
        # Version the script/style URLs with their file times, so a browser never runs an old
        # app.js against a new page after an update.
        html = (STATIC / "index.html").read_text()
        for name in ("app.js", "style.css"):
            v = int((STATIC / name).stat().st_mtime)
            html = html.replace(f"/static/{name}\"", f"/static/{name}?v={v}\"")
        return web.Response(text=html, content_type="text/html", headers={"Cache-Control": "no-cache"})

    async def status(self, request):
        return web.json_response({**self.a.status(), "version": __version__})

    async def get_config(self, request):
        return web.json_response(self.cfg.public())

    async def set_config(self, request):
        patch = await request.json()
        before = json.dumps(self.cfg.data, sort_keys=True)
        old_audio = dict(self.cfg["audio"])
        old_ww = dict(self.cfg["wakeword"])
        self.cfg.update(patch)
        if json.dumps(self.cfg.data, sort_keys=True) == before:
            return web.json_response({"ok": True, "changed": False})
        what = {"tools"}
        audio_keys = ("input_device", "output_device", "echo_cancel", "mic_gain")
        if any(old_audio.get(k) != self.cfg["audio"].get(k) for k in audio_keys):
            what.add("audio")
        if old_ww != self.cfg["wakeword"]:
            what.add("wakeword")
        if any(old_audio.get(k) != self.cfg["audio"].get(k) for k in ("hw_output_level", "hw_input_level")):
            what.add("levels")
        await self.a.reload(what)
        return web.json_response({"ok": True, "changed": True})

    async def options(self, request):
        return web.json_response({
            "openai_voices": OPENAI_VOICES, "gemini_voices": GEMINI_VOICES,
            "openai_models": ["gpt-realtime-2.1", "gpt-realtime-2", "gpt-realtime", "gpt-realtime-mini"],
            "gemini_models": ["gemini-3.8-live", "gemini-3.8-live-extended-thinking",
                              "gemini-live-2.5-flash-native-audio"],
            "wakewords": available_models(DATA_DIR / "models"),
            "devices": list_devices(),
        })

    # ---- actions -------------------------------------------------------------
    async def talk(self, request):
        asyncio.create_task(self.a.wake())
        return web.json_response({"ok": True})

    async def stop(self, request):
        await self.a.go_sleep()
        return web.json_response({"ok": True})

    async def say(self, request):
        text = (await request.json()).get("text", "").strip()[:500]
        if text:
            asyncio.create_task(self.a.say(text))
        return web.json_response({"ok": True})

    async def test_provider(self, request):
        ok, msg = await self.a.test_provider()
        return web.json_response({"ok": ok, "message": msg})

    async def test_sound(self, request):
        if not self.a.player:
            return web.json_response({"ok": False, "message": "no speaker"})
        self.a.player.play_fx(tone([(440, 0.25), (554, 0.25), (659, 0.4)], 0.35))
        return web.json_response({"ok": True})

    async def test_leds(self, request):
        self.a.leds.set_mode("test")
        return web.json_response({"ok": True, "present": self.a.box.present})

    async def get_memory(self, request):
        m = self.a.memory
        return web.json_response({"notes": m.notes, "transcript": m.transcript[-40:]})

    async def set_memory(self, request):
        d = await request.json()
        m = self.a.memory
        if "notes" in d:
            m.notes = [n.strip() for n in d["notes"] if n.strip()]
        if d.get("clear_transcript"):
            m.transcript = []
        m.save()
        return web.json_response({"ok": True})

    async def upload_wakeword(self, request):
        reader = await request.multipart()
        field = await reader.next()
        name = Path(field.filename or "").name
        if not name.endswith(".onnx"):
            return web.json_response({"ok": False, "message": "please upload an openWakeWord .onnx file"})
        stem = "".join(c for c in Path(name).stem if c.isalnum() or c in "_-")[:40] or "custom"
        dest = DATA_DIR / "models" / f"{stem}.onnx"
        dest.parent.mkdir(parents=True, exist_ok=True)
        with open(dest, "wb") as f:
            while chunk := await field.read_chunk():
                f.write(chunk)
        return web.json_response({"ok": True, "model": stem})

    async def wifi(self, request):
        st = await system.wifi_status()
        nets = await system.wifi_scan() if request.query.get("scan") else []
        return web.json_response({**st, "networks": nets})

    async def wifi_connect(self, request):
        d = await request.json()
        ok, msg = await system.wifi_connect(d.get("ssid", ""), d.get("password", ""))
        return web.json_response({"ok": ok, "message": msg})

    async def wifi_saved(self, request):
        return web.json_response({"networks": await system.wifi_saved()})

    async def wifi_add(self, request):
        d = await request.json()
        ok, msg = await system.wifi_add(d.get("ssid", ""), d.get("password", ""),
                                        int(d.get("priority") or 0), bool(d.get("hidden")))
        return web.json_response({"ok": ok, "message": msg})

    async def wifi_priority(self, request):
        d = await request.json()
        ok, msg = await system.wifi_set_priority(request.match_info["uuid"], int(d.get("priority") or 0))
        return web.json_response({"ok": ok, "message": msg})

    async def wifi_delete(self, request):
        ok, msg = await system.wifi_delete(request.match_info["uuid"])
        return web.json_response({"ok": ok, "message": msg})

    async def logs(self, request):
        return web.json_response({"lines": list(ring_log.buffer)[-400:]})

    async def system_action(self, request):
        action = request.match_info["action"]
        if action == "restart":
            asyncio.get_running_loop().call_later(0.5, lambda: asyncio.ensure_future(self._exit()))
            return web.json_response({"ok": True})
        if action == "reboot":
            asyncio.create_task(system.reboot())
            return web.json_response({"ok": True})
        return web.json_response({"error": "unknown action"}, status=404)

    # ---- updates ---------------------------------------------------------------
    async def update_status(self, request):
        return web.json_response({"job": self.updater.job, "check": self.updater.last_check,
                                  "reboot_required": system.reboot_required()})

    async def update_check(self, request):
        return web.json_response(await self.updater.check())

    async def update_run(self, request):
        kind = request.match_info["kind"]
        if self.updater.job["running"]:
            return web.json_response({"ok": False, "message": "an update is already running"})

        async def job():
            if kind == "app":
                if await self.updater.update_app():
                    self.updater.job["log"].append("Restarting service…")
                    await asyncio.sleep(2)
                    await self._exit()
            elif kind == "os":
                await self.a.go_sleep(sound=False)
                await self.updater.update_os()

        if kind not in ("app", "os"):
            return web.json_response({"error": "unknown"}, status=404)
        asyncio.create_task(job())
        return web.json_response({"ok": True})

    async def _exit(self):
        # systemd (Restart=always) brings us back up
        import os
        import signal

        os.kill(os.getpid(), signal.SIGTERM)

    async def ws_events(self, request):
        ws = web.WebSocketResponse(heartbeat=20)
        await ws.prepare(request)
        q = self.events.subscribe()
        for msg in self.events.last.values():
            await ws.send_json(msg)

        async def levels():
            while True:
                await asyncio.sleep(0.15)
                await ws.send_json({"type": "level", "mic": round(self.a.mic.level, 4) if self.a.mic else 0,
                                    "ww": round(self.a.ww.last_score, 3) if self.a.ww else 0})

        lt = asyncio.create_task(levels())
        try:
            reader = asyncio.create_task(ws.receive())
            while not ws.closed:
                getter = asyncio.create_task(q.get())
                done, _ = await asyncio.wait({getter, reader}, return_when=asyncio.FIRST_COMPLETED)
                if reader in done:
                    getter.cancel()
                    msg = reader.result()
                    if msg.type in (WSMsgType.CLOSE, WSMsgType.CLOSED, WSMsgType.ERROR):
                        break
                    reader = asyncio.create_task(ws.receive())
                    continue
                await ws.send_json(getter.result())
        except (ConnectionResetError, asyncio.CancelledError):
            pass
        finally:
            lt.cancel()
            self.events.unsubscribe(q)
        return ws

    async def start(self, port: int) -> web.AppRunner:
        runner = web.AppRunner(self.app, access_log=None)
        await runner.setup()
        for p in (port, 8080):
            try:
                site = web.TCPSite(runner, "0.0.0.0", p)
                await site.start()
                log.info("web interface on port %d", p)
                break
            except OSError as e:
                log.warning("cannot bind port %d: %s", p, e)
        return runner
