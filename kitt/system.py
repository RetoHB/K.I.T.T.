"""OS integration: Wi-Fi (NetworkManager), PipeWire echo cancellation, reboot, update."""

from __future__ import annotations

import asyncio
import logging
import re
import shutil
from pathlib import Path

log = logging.getLogger("system")

REPO_DIR = Path(__file__).resolve().parent.parent
EC_SOURCE = "kitt_ec_source"
EC_SINK = "kitt_ec_sink"
HOTSPOT_CON = "kitt-setup"


async def run(*cmd: str, timeout: float = 30, sudo: bool = False) -> tuple[int, str]:
    if sudo:
        cmd = ("sudo", "-n", *cmd)
    if not shutil.which(cmd[0]):
        return 127, f"{cmd[0]} not found"
    try:
        p = await asyncio.create_subprocess_exec(*cmd, stdout=asyncio.subprocess.PIPE,
                                                 stderr=asyncio.subprocess.STDOUT)
        out, _ = await asyncio.wait_for(p.communicate(), timeout=timeout)
        return p.returncode or 0, out.decode(errors="replace").strip()
    except asyncio.TimeoutError:
        return 124, "timeout"
    except Exception as e:
        return 1, str(e)


# ---- echo cancellation ---------------------------------------------------
async def setup_echo_cancel() -> bool:
    """Make the PipeWire echo-cancel nodes the defaults. Returns True if they exist."""
    rc, out = await run("pactl", "list", "short", "sources", timeout=5)
    if rc != 0 or EC_SOURCE not in out:
        log.info("echo cancellation not available (%s)", "no pactl" if rc else "no kitt_ec_source node")
        return False
    await run("pactl", "set-default-source", EC_SOURCE, timeout=5)
    await run("pactl", "set-default-sink", EC_SINK, timeout=5)
    log.info("echo cancellation active (PipeWire webrtc AEC)")
    return True


async def set_hw_levels(output_pct: int, input_pct: int) -> None:
    """Set the speaker/microphone levels of the real (ALSA) devices via PipeWire.

    USB mics and speakers often come up at 30–60 % hardware level. PipeWire maps the
    first 100 % to the device's hardware mixer and adds software gain above that.
    """
    out_pct = max(10, min(150, int(output_pct)))
    in_pct = max(10, min(150, int(input_pct)))
    rc, sinks = await run("pactl", "list", "short", "sinks", timeout=5)
    if rc != 0:
        log.info("cannot set hardware levels (no pactl)")
        return
    for line in sinks.splitlines():
        name = line.split("\t")[1] if "\t" in line else ""
        if name:  # includes kitt_ec_sink: keep the echo-cancel node at the same level
            await run("pactl", "set-sink-volume", name, f"{out_pct}%", timeout=5)
            await run("pactl", "set-sink-mute", name, "0", timeout=5)
    rc, sources = await run("pactl", "list", "short", "sources", timeout=5)
    for line in sources.splitlines() if rc == 0 else []:
        name = line.split("\t")[1] if "\t" in line else ""
        if name and not name.endswith(".monitor"):
            await run("pactl", "set-source-volume", name, f"{in_pct}%", timeout=5)
            await run("pactl", "set-source-mute", name, "0", timeout=5)
    log.info("hardware levels: speaker %d%%, microphone %d%%", out_pct, in_pct)


# ---- Wi-Fi -----------------------------------------------------------------
def _split(line: str) -> list[str]:
    """Split nmcli -t output (':' separated, '\\:' escaped)."""
    out, cur, esc = [], "", False
    for ch in line:
        if esc:
            cur += ch
            esc = False
        elif ch == "\\":
            esc = True
        elif ch == ":":
            out.append(cur)
            cur = ""
        else:
            cur += ch
    out.append(cur)
    return out


async def wifi_status() -> dict:
    rc, out = await run("nmcli", "-t", "-f", "NAME,TYPE,DEVICE", "connection", "show", "--active", timeout=8)
    active = [_split(l) for l in out.splitlines() if l] if rc == 0 else []
    hotspot = any(a[0] == HOTSPOT_CON for a in active)
    wifi = next((a[0] for a in active if len(a) > 1 and "wireless" in a[1] and a[0] != HOTSPOT_CON), None)
    eth = next((a[0] for a in active if len(a) > 1 and "ethernet" in a[1]), None)
    if wifi:  # show the network name, not the profile name (e.g. "preconfigured")
        rc3, ssid = await run("nmcli", "-g", "802-11-wireless.ssid", "connection", "show", wifi, timeout=5)
        if rc3 == 0 and ssid.strip():
            wifi = ssid.strip()
    rc2, ip = await run("hostname", "-I", timeout=3)
    return {"available": rc == 0, "hotspot": hotspot, "wifi": wifi, "ethernet": eth,
            "ip": ip.split()[0] if rc2 == 0 and ip else ""}


async def wifi_scan() -> list[dict]:
    await run("nmcli", "device", "wifi", "rescan", timeout=15, sudo=True)
    rc, out = await run("nmcli", "-t", "-f", "SSID,SIGNAL,SECURITY,IN-USE", "device", "wifi", "list", timeout=15)
    nets: dict[str, dict] = {}
    for line in out.splitlines() if rc == 0 else []:
        f = _split(line)
        if len(f) < 4 or not f[0]:
            continue
        sig = int(f[1] or 0)
        if f[0] not in nets or nets[f[0]]["signal"] < sig:
            nets[f[0]] = {"ssid": f[0], "signal": sig, "secure": bool(f[2] and f[2] != "--"),
                          "in_use": f[3] == "*"}
    return sorted(nets.values(), key=lambda n: -n["signal"])


async def wifi_connect(ssid: str, password: str) -> tuple[bool, str]:
    await run("nmcli", "connection", "down", HOTSPOT_CON, timeout=15, sudo=True)
    cmd = ["nmcli", "device", "wifi", "connect", ssid]
    if password:
        cmd += ["password", password]
    rc, out = await run(*cmd, timeout=45, sudo=True)
    if rc != 0:
        log.warning("wifi connect failed: %s", out)
    return rc == 0, out


UUID_RE = re.compile(r"^[0-9a-fA-F-]{36}$")


async def wifi_saved() -> list[dict]:
    """Saved Wi-Fi profiles (without the setup hotspot), highest priority first."""
    rc, out = await run("nmcli", "-t", "-f", "NAME,UUID,TYPE,AUTOCONNECT-PRIORITY,ACTIVE",
                        "connection", "show", timeout=8)
    nets = []
    for line in out.splitlines() if rc == 0 else []:
        f = _split(line)
        if len(f) < 5 or "wireless" not in f[2] or f[0] == HOTSPOT_CON:
            continue
        rc2, ssid = await run("nmcli", "-g", "802-11-wireless.ssid", "connection", "show", f[1], timeout=5)
        nets.append({"name": f[0], "uuid": f[1], "ssid": ssid.strip() if rc2 == 0 and ssid.strip() else f[0],
                     "priority": int(f[3]) if f[3].lstrip("-").isdigit() else 0, "active": f[4] == "yes"})
    return sorted(nets, key=lambda n: (-n["priority"], n["ssid"].lower()))


async def wifi_add(ssid: str, password: str, priority: int = 0, hidden: bool = False) -> tuple[bool, str]:
    """Save a network without connecting (works when it's out of range). Updates it if already saved."""
    ssid = ssid.strip()
    if not ssid:
        return False, "SSID missing"
    if password and len(password) < 8:
        return False, "Wi-Fi passwords have at least 8 characters"
    existing = next((n for n in await wifi_saved() if n["ssid"] == ssid), None)
    sec = (["wifi-sec.key-mgmt", "wpa-psk", "wifi-sec.psk", password] if password else [])
    props = ["connection.autoconnect", "yes", "connection.autoconnect-priority", str(int(priority)),
             "802-11-wireless.hidden", "yes" if hidden else "no"]
    if existing:
        rc, out = await run("nmcli", "connection", "modify", existing["uuid"], *props, *sec, timeout=15, sudo=True)
    else:
        rc, out = await run("nmcli", "connection", "add", "type", "wifi", "con-name", ssid, "ssid", ssid,
                            *props, *sec, timeout=15, sudo=True)
    if rc != 0:
        log.warning("saving wifi failed: %s", out)
    return rc == 0, out


async def wifi_set_priority(uuid: str, priority: int) -> tuple[bool, str]:
    if not UUID_RE.match(uuid):
        return False, "invalid id"
    rc, out = await run("nmcli", "connection", "modify", uuid, "connection.autoconnect-priority",
                        str(int(priority)), timeout=10, sudo=True)
    return rc == 0, out


async def wifi_delete(uuid: str) -> tuple[bool, str]:
    if not UUID_RE.match(uuid):
        return False, "invalid id"
    net = next((n for n in await wifi_saved() if n["uuid"] == uuid), None)
    if net and net["active"]:
        return False, "This network is in use right now – connect to another one first."
    rc, out = await run("nmcli", "connection", "delete", uuid, timeout=10, sudo=True)
    return rc == 0, out


# ---- system -----------------------------------------------------------------
async def reboot() -> None:
    await run("systemctl", "reboot", sudo=True)


def reboot_required() -> bool:
    return Path("/var/run/reboot-required").exists()


class Updater:
    """Headless software (git) and operating system (apt) updates with a live log."""

    def __init__(self) -> None:
        self.job: dict = {"running": False, "kind": "", "log": [], "ok": None, "finished": 0.0}
        self.last_check: dict = {}

    async def _stream(self, *cmd: str, timeout: float = 3600) -> int:
        self.job["log"].append("$ " + " ".join(cmd))
        try:
            p = await asyncio.create_subprocess_exec(*cmd, stdout=asyncio.subprocess.PIPE,
                                                     stderr=asyncio.subprocess.STDOUT)
        except Exception as e:
            self.job["log"].append(str(e))
            return 1

        async def pump():
            async for line in p.stdout:
                self.job["log"].append(line.decode(errors="replace").rstrip())
                del self.job["log"][:-600]

        try:
            await asyncio.wait_for(pump(), timeout=timeout)
            return await p.wait()
        except asyncio.TimeoutError:
            p.kill()
            self.job["log"].append("timeout")
            return 124

    async def check(self) -> dict:
        git = ("git", "-C", str(REPO_DIR))
        rc, out = await run(*git, "fetch", "--quiet", "origin", timeout=60)
        _, local = await run(*git, "rev-parse", "--short", "HEAD", timeout=5)
        _, branch = await run(*git, "rev-parse", "--abbrev-ref", "HEAD", timeout=5)
        rc2, behind = await run(*git, "rev-list", "--count", "HEAD..@{u}", timeout=5)
        _, changes = await run(*git, "log", "--oneline", "--no-decorate", "HEAD..@{u}", timeout=5)
        dirty_rc, dirty = await run(*git, "status", "--porcelain", "--untracked-files=no", timeout=5)
        self.last_check = {
            "ok": rc == 0 and rc2 == 0, "error": out if rc else (behind if rc2 else ""),
            "commit": local, "branch": branch, "behind": int(behind) if rc2 == 0 and behind.isdigit() else 0,
            "changes": changes.splitlines()[:30] if rc2 == 0 else [], "local_changes": bool(dirty.strip()),
            "reboot_required": reboot_required(), "checked": asyncio.get_running_loop().time(),
        }
        return self.last_check

    def _begin(self, kind: str) -> bool:
        if self.job["running"]:
            return False
        self.job = {"running": True, "kind": kind, "log": [], "ok": None, "finished": 0.0}
        return True

    def _end(self, ok: bool) -> None:
        import time as _t

        self.job.update(running=False, ok=ok, finished=_t.time())
        self.job["log"].append("✓ done" if ok else "✗ failed")

    async def update_app(self) -> bool:
        """git pull + dependencies (deploy/update.sh). Caller restarts the service on success."""
        if not self._begin("app"):
            return False
        rc = await self._stream("bash", str(REPO_DIR / "deploy" / "update.sh"), timeout=1200)
        self._end(rc == 0)
        return rc == 0

    async def update_os(self) -> bool:
        """apt full-upgrade via a root-owned helper allowed in sudoers."""
        if not self._begin("os"):
            return False
        rc = await self._stream("sudo", "-n", "/usr/local/sbin/kitt-os-update", timeout=3600)
        if reboot_required():
            self.job["log"].append("A reboot is required to finish the update.")
        self._end(rc == 0)
        return rc == 0
