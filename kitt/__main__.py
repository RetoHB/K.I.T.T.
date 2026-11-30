"""Entry point: python -m kitt"""

from __future__ import annotations

import asyncio
import logging
import os
import signal

from . import __version__, system
from .assistant import Assistant
from .config import Config
from .events import EventBus, setup_logging
from .web.server import WebUI

log = logging.getLogger("kitt")


async def auto_updates(cfg: Config, assistant: Assistant, updater: system.Updater) -> None:
    """Once a night at cfg.updates.hour, while asleep: self-update and/or reboot for OS patches.
    (OS security packages themselves are installed by unattended-upgrades, set up by install.sh.)"""
    last_day = None
    while True:
        await asyncio.sleep(300)
        try:
            uc = cfg["updates"]
            now = assistant.now()
            if now.hour != int(uc.get("hour", 4)) or now.date() == last_day:
                continue
            if assistant.state != "sleeping" or assistant.tools.timers:
                continue
            last_day = now.date()
            if uc.get("auto_app"):
                info = await updater.check()
                if info.get("ok") and info.get("behind", 0) > 0 and not info.get("local_changes"):
                    log.info("auto-update: %d new commit(s)", info["behind"])
                    if await updater.update_app():
                        os.kill(os.getpid(), signal.SIGTERM)  # systemd restarts us
                        return
            if uc.get("auto_os") and system.reboot_required():
                log.info("auto-update: rebooting to finish OS updates")
                await system.reboot()
        except Exception:
            log.exception("auto update failed")


async def main() -> None:
    setup_logging(logging.DEBUG if os.environ.get("KITT_DEBUG") else logging.INFO)
    log.info("K.I.T.T. voicebox %s starting", __version__)
    cfg = Config()
    events = EventBus()
    assistant = Assistant(cfg, events)
    updater = system.Updater()
    web = WebUI(assistant, events, updater)
    runner = await web.start(int(os.environ.get("KITT_PORT", cfg["web"]["port"])))
    await assistant.start()
    auto = asyncio.create_task(auto_updates(cfg, assistant, updater))
    if not cfg.has_password or not cfg[cfg["provider"]]["api_key"]:
        log.warning("setup needed: open http://<this device>/ in a browser")

    stop = asyncio.Event()
    loop = asyncio.get_running_loop()
    for sig in (signal.SIGINT, signal.SIGTERM):
        loop.add_signal_handler(sig, stop.set)
    await stop.wait()
    auto.cancel()
    log.info("shutting down")
    await assistant.stop()
    await runner.cleanup()


if __name__ == "__main__":
    asyncio.run(main())
