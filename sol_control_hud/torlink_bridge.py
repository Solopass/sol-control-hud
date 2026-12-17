"""Send .torrent files or magnet links from SOL Control HUD to Tor Link on Pop!_OS."""

from __future__ import annotations

import base64
import binascii
import json
import re
import shlex
import subprocess
import threading
import time
from pathlib import Path

from .data.collectors import linux_servers

MAX_TORRENT_BYTES = 16 * 1024 * 1024
MAX_MAGNET_LEN = 8192
REMOTE_TORRENTS_DIR = "~/docker/torlink/config/torrents"
CONTAINER_TORRENTS_DIR = "/config/torrents"
TORLINK_SCRIPT = "/home/jake/bin/torlink.sh"

_SAFE_NAME_RE = re.compile(r"[^a-zA-Z0-9._-]+")
_INFOHASH_HEX_RE = re.compile(r"^[0-9a-fA-F]{40}$")
_INFOHASH_B32_RE = re.compile(r"^[A-Z2-7]{32}$")
_NO_WINDOW = 0x08000000


def popos_ssh_target() -> str:
    """Return the SSH target for Pop!_OS from linux-servers.json, defaulting to 'popos'."""
    for srv in linux_servers.load_servers_config():
        if srv.get("id") == "popos" and srv.get("ssh_target"):
            return str(srv["ssh_target"])
    return "popos"


def sanitize_filename(name: str) -> str:
    """Return a safe single-segment .torrent filename."""
    base = Path(str(name or "").replace("\\", "/")).name.strip()
    cleaned = _SAFE_NAME_RE.sub("_", base).strip("._")
    if not cleaned:
        cleaned = "download"
    if not cleaned.lower().endswith(".torrent"):
        cleaned = f"{cleaned}.torrent"
    if len(cleaned) > 120:
        cleaned = f"{cleaned[:112]}.torrent"
    return cleaned


def decode_torrent_b64(torrent_b64: str) -> bytes:
    """Decode and size-check a base64-encoded .torrent payload."""
    raw_str = str(torrent_b64 or "").strip()
    if raw_str.startswith("data:") and "," in raw_str:
        raw_str = raw_str.split(",", 1)[1]
    if not raw_str:
        raise ValueError("missing .torrent payload")
    try:
        data = base64.b64decode(raw_str, validate=True)
    except (binascii.Error, ValueError) as exc:
        raise ValueError("invalid base64 .torrent payload") from exc
    if not data:
        raise ValueError("empty .torrent file")
    if len(data) > MAX_TORRENT_BYTES:
        raise ValueError(".torrent file exceeds 16 MiB limit")
    return data


def validate_magnet(magnet: str) -> str:
    """Validate and normalize a magnet URI or bare infohash."""
    val = str(magnet or "").strip()
    if not val:
        raise ValueError("missing magnet link")
    if len(val) > MAX_MAGNET_LEN or any(c in val for c in ("\r", "\n", "\x00")):
        raise ValueError("invalid magnet link")
    if val.lower().startswith("magnet:?"):
        return val
    if _INFOHASH_HEX_RE.match(val) or _INFOHASH_B32_RE.match(val.upper()):
        return f"magnet:?xt=urn:btih:{val}"
    raise ValueError("expected a magnet:? link or 40-char/32-char info hash")


def _ssh_run(ssh_target: str, remote_cmd: str, *, stdin_bytes: bytes | None = None,
             timeout: float = 8.0, run=subprocess.run) -> tuple[int, str, str]:
    r = run(
        ["ssh", "-o", "BatchMode=yes", "-o", "ConnectTimeout=3", ssh_target, remote_cmd],
        input=stdin_bytes,
        capture_output=True,
        timeout=timeout,
        creationflags=_NO_WINDOW,
    )
    out = (r.stdout or b"").decode("utf-8", errors="replace").strip()
    err = (r.stderr or b"").decode("utf-8", errors="replace").strip()
    return r.returncode, out, err


def _launch_torlink_cmd(arg: str | None = None) -> str:
    """Build the remote shell command to open Tor Link on Pop!_OS's desktop."""
    inner = f"{TORLINK_SCRIPT} {shlex.quote(arg)}" if arg else TORLINK_SCRIPT
    return f"DISPLAY=:0 nohup xfce4-terminal -x {inner} >/dev/null 2>&1 &"


def send_torrent(filename: str, torrent_b64: str, *, run=subprocess.run) -> dict:
    """Upload a .torrent file to Pop!_OS and open Tor Link with it."""
    try:
        data = decode_torrent_b64(torrent_b64)
    except ValueError as exc:
        return {"ok": False, "why": str(exc)}

    safe_name = sanitize_filename(filename)
    ssh_target = popos_ssh_target()
    remote_path = f"{REMOTE_TORRENTS_DIR}/{safe_name}"
    container_path = f"{CONTAINER_TORRENTS_DIR}/{safe_name}"

    try:
        rc, _, err = _ssh_run(
            ssh_target,
            f"mkdir -p {REMOTE_TORRENTS_DIR} && cat > {remote_path}",
            stdin_bytes=data,
            timeout=10.0,
            run=run,
        )
        if rc != 0:
            return {"ok": False, "why": f"Pop!_OS upload failed: {err or f'ssh exit {rc}'}"}

        rc2, _, err2 = _ssh_run(ssh_target, _launch_torlink_cmd(container_path), timeout=6.0, run=run)
        if rc2 != 0:
            return {"ok": False, "why": f"Tor Link launch failed: {err2 or f'ssh exit {rc2}'}"}
    except subprocess.TimeoutExpired:
        return {"ok": False, "why": "Pop!_OS SSH timed out (is it awake?)"}
    except OSError as exc:
        return {"ok": False, "why": f"SSH error: {exc}"}

    return {"ok": True, "why": f"Sent {safe_name} to Tor Link on Pop!_OS", "filename": safe_name}


def send_magnet(magnet: str, *, run=subprocess.run) -> dict:
    """Open Tor Link on Pop!_OS with a magnet link or info hash."""
    try:
        norm = validate_magnet(magnet)
    except ValueError as exc:
        return {"ok": False, "why": str(exc)}

    ssh_target = popos_ssh_target()
    try:
        rc, _, err = _ssh_run(ssh_target, _launch_torlink_cmd(norm), timeout=6.0, run=run)
        if rc != 0:
            return {"ok": False, "why": f"Tor Link launch failed: {err or f'ssh exit {rc}'}"}
    except subprocess.TimeoutExpired:
        return {"ok": False, "why": "Pop!_OS SSH timed out (is it awake?)"}
    except OSError as exc:
        return {"ok": False, "why": f"SSH error: {exc}"}

    return {"ok": True, "why": "Sent magnet link to Tor Link on Pop!_OS"}


def open_torlink(*, run=subprocess.run) -> dict:
    """Open Tor Link on Pop!_OS without a file."""
    ssh_target = popos_ssh_target()
    try:
        rc, _, err = _ssh_run(ssh_target, _launch_torlink_cmd(), timeout=6.0, run=run)
        if rc != 0:
            return {"ok": False, "why": f"Tor Link launch failed: {err or f'ssh exit {rc}'}"}
    except subprocess.TimeoutExpired:
        return {"ok": False, "why": "Pop!_OS SSH timed out (is it awake?)"}
    except OSError as exc:
        return {"ok": False, "why": f"SSH error: {exc}"}

    return {"ok": True, "why": "Opened Tor Link on Pop!_OS"}


_DL_CACHE_TTL = 55.0
_dl_cache_lock = threading.Lock()
_dl_cache: dict = {"at": 0.0, "res": None}

_REMOTE_DOWNLOADS_PY = r"""
import json, os, subprocess, time
qpath = os.path.expanduser("~/docker/torlink/config/.local/share/torlink/queue.json")
spath = "/tmp/torlink_hud_prev.json"
if not os.path.isfile(qpath):
    print("[]")
    raise SystemExit(0)
with open(qpath, "r", encoding="utf-8") as f:
    items = json.load(f)
if not isinstance(items, list):
    print("[]")
    raise SystemExit(0)
try:
    with open(spath, "r", encoding="utf-8") as f:
        prev_map = json.load(f)
    if not isinstance(prev_map, dict):
        prev_map = {}
except Exception:
    prev_map = {}
now = time.time()
next_map = {}
out = []
for it in items:
    if not isinstance(it, dict):
        continue
    tid = str(it.get("id") or "")
    name = str(it.get("name") or tid or "torrent")
    key = tid or name
    status = str(it.get("status") or "unknown")
    total = int(it.get("totalBytes") or 0)
    dl = int(it.get("downloadedBytes") or 0)
    cdir = str(it.get("dir") or "/config/Downloads/torlink")
    host_dir = cdir.replace("/config/Downloads", os.path.expanduser("~/Share/Media"), 1)
    target = os.path.join(host_dir, name)
    if os.path.exists(target):
        try:
            r = subprocess.run(["du", "-sB1", target], capture_output=True, text=True, timeout=2.0)
            if r.returncode == 0 and r.stdout:
                disk = int(r.stdout.split()[0])
                if disk > dl:
                    dl = disk
        except Exception:
            pass
    if total > 0 and dl > total:
        dl = total
    avg_1m = None
    prev = prev_map.get(key)
    if isinstance(prev, list) and len(prev) == 2:
        dt = now - float(prev[0])
        if dt >= 5.0:
            avg_1m = max(0.0, (dl - int(prev[1])) / dt)
    next_map[key] = [now, dl]
    pct = round(dl * 100.0 / total, 1) if total > 0 else round(float(it.get("progress") or 0) * 100.0, 1)
    out.append({
        "id": tid,
        "name": name,
        "status": status,
        "totalBytes": total,
        "downloadedBytes": dl,
        "pct": min(100.0, max(0.0, pct)),
        "speed": float(it.get("speed") or 0),
        "avgSpeed1m": avg_1m,
        "peers": int(it.get("peers") or 0),
    })
try:
    with open(spath, "w", encoding="utf-8") as f:
        json.dump(next_map, f)
except Exception:
    pass
print(json.dumps(out))
"""


def get_downloads(*, force: bool = False, run=subprocess.run) -> dict:
    """Return active Tor Link queue items and progress from Pop!_OS (cached ~55s)."""
    now = time.monotonic()
    with _dl_cache_lock:
        if not force and _dl_cache["res"] is not None and (now - _dl_cache["at"]) < _DL_CACHE_TTL:
            return _dl_cache["res"]

    ssh_target = popos_ssh_target()
    remote_cmd = f"python3 -c {shlex.quote(_REMOTE_DOWNLOADS_PY)}"
    try:
        rc, out, err = _ssh_run(ssh_target, remote_cmd, timeout=6.0, run=run)
        if rc != 0:
            res = {"ok": False, "why": err or f"ssh exit {rc}", "downloads": [], "fetched_at": time.time()}
        else:
            items = json.loads(out or "[]")
            res = {"ok": True, "downloads": items if isinstance(items, list) else [], "fetched_at": time.time()}
    except subprocess.TimeoutExpired:
        res = {"ok": False, "why": "Pop!_OS SSH timed out", "downloads": [], "fetched_at": time.time()}
    except (OSError, ValueError) as exc:
        res = {"ok": False, "why": str(exc), "downloads": [], "fetched_at": time.time()}

    with _dl_cache_lock:
        _dl_cache["at"] = time.monotonic()
        _dl_cache["res"] = res
    return res

