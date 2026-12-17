"""Unified status, Docker container controls, web links, and quick commands for LAN Linux servers."""

from __future__ import annotations

import json
import re
import shutil
import socket
import subprocess
import threading
import time
import urllib.request
from pathlib import Path

from ...paths import DATA_DIR
from ...swallow import note as _swallowed

_CONTAINER_RE = re.compile(r"^[a-zA-Z0-9][a-zA-Z0-9_.-]{0,127}$")
_CACHE_TTL = 12.0
_cache: dict[str, tuple[float, dict]] = {}
_cache_lock = threading.Lock()

COMMANDS: dict[str, tuple[str, str]] = {
    "spark_tps": ("Spark TPS", "timeout 6s docker exec mc-create-integrated rcon-cli spark tps"),
    "spark_health": ("Spark Health", "timeout 6s docker exec mc-create-integrated rcon-cli spark health"),
    "mc_logs": ("MC Logs", "docker logs --tail 20 mc-create-integrated 2>&1"),
    "docker_ps": ("Docker PS", "docker ps --format 'table {{.Names}}\t{{.Status}}'"),
    "gpu_temp": ("GPU", "timeout 2s nvidia-smi --query-gpu=name,temperature.gpu,utilization.gpu,memory.used,memory.total --format=csv,noheader"),
    "df_h": ("Disk", "df -h / --output=size,used,avail,pcent"),
    "uptime": ("Uptime", "uptime"),
    "pihole_pause": ("Pause 5m", "__pihole_pause__"),
    "pihole_resume": ("Resume", "__pihole_resume__"),
}


def load_servers_config() -> list[dict]:
    """Read gitignored data/linux-servers.json; return [] when absent."""
    path = DATA_DIR / "linux-servers.json"
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
        servers = raw.get("servers") if isinstance(raw, dict) else None
        return [s for s in servers if isinstance(s, dict) and s.get("id")] if isinstance(servers, list) else []
    except (OSError, ValueError):
        return []


def _tcp_up(host: str, port: int, timeout: float = 0.25) -> bool:
    if not host or not port:
        return False
    try:
        with socket.create_connection((host, port), timeout=timeout):
            return True
    except OSError:
        return False


def _pihole_up(ip: str, timeout: float = 0.6) -> bool:
    from . import network

    return bool(network.pihole_info(ip, timeout=timeout)[0])


def _run_ssh(ssh_target: str, remote_cmd: str, timeout: float = 5.0, stdin_text: str | None = None) -> tuple[int, str, str]:
    r = subprocess.run(
        ["ssh", "-o", "BatchMode=yes", "-o", "ConnectTimeout=2", ssh_target, remote_cmd],
        input=stdin_text,
        capture_output=True,
        text=True,
        timeout=timeout,
        creationflags=0x08000000,
    )
    return r.returncode, (r.stdout or "").strip(), (r.stderr or "").strip()


def _fetch_ssh_telemetry(ssh_target: str) -> dict:
    """Fetch load, RAM, uptime, and running/stopped Docker containers in one SSH call."""
    cmd = (
        "awk '{print $1}' /proc/loadavg; "
        "free -b | awk '/^Mem:/{printf \"%.1f|%.1f\\n\", ($2-$7)/1073741824, $2/1073741824}'; "
        "uptime -p 2>/dev/null | sed 's/^up //'; "
        "echo '---CONTAINERS---'; "
        "timeout 2s docker ps -a --format '{{.Names}}|{{.State}}|{{.Status}}|{{.Ports}}' 2>/dev/null || true"
    )
    try:
        rc, out, _ = _run_ssh(ssh_target, cmd, timeout=3.5)
        if rc != 0 or not out:
            return {}
        lines = out.splitlines()
        info: dict = {"ssh_ok": True, "containers": []}
        try:
            idx = lines.index("---CONTAINERS---")
        except ValueError:
            idx = len(lines)
        if idx >= 1 and lines[0]:
            info["load1"] = lines[0].strip()
        if idx >= 2 and "|" in lines[1]:
            used, total = lines[1].split("|", 1)
            info["mem_used_gb"] = float(used)
            info["mem_total_gb"] = float(total)
        if idx >= 3 and lines[2]:
            info["uptime"] = lines[2].strip()
        for ln in lines[idx + 1 :]:
            parts = ln.split("|", 3)
            if len(parts) >= 3 and parts[0]:
                info["containers"].append({
                    "name": parts[0].strip(),
                    "state": parts[1].strip().lower(),
                    "status": parts[2].strip(),
                    "ports": parts[3].strip() if len(parts) > 3 else "",
                })
        return info
    except Exception:
        _swallowed("linux_servers._fetch_ssh_telemetry")
        return {}


def _collect_logins(srv: dict) -> list[dict]:
    """Normalize configured admin logins and sudo password for the HUD card."""
    logins: list[dict] = []
    for item in srv.get("logins") or []:
        if not isinstance(item, dict):
            continue
        label = str(item.get("label") or "").strip()
        username = str(item.get("username") or "").strip()
        password = str(item.get("password") or "")
        if label or username or password:
            logins.append({
                "label": label or "Login",
                "username": username,
                "password": password,
            })
    sudo_pw = str(srv.get("sudo_password") or "")
    if sudo_pw and not any("sudo" in x["label"].lower() for x in logins):
        logins.append({"label": "sudo", "username": "", "password": sudo_pw})
    return logins


def _probe_server(srv: dict) -> dict:
    sid = str(srv["id"])
    ip = str(srv.get("ip") or srv.get("host") or "")
    ssh_target = str(srv.get("ssh_target") or "")
    dropbear_port = int(srv.get("dropbear_port") or 0)
    is_pihole = bool(srv.get("pihole_api"))

    ssh_port_up = _tcp_up(ip, 22, timeout=0.25)
    locked = (not ssh_port_up) and bool(dropbear_port) and _tcp_up(ip, dropbear_port, timeout=0.2)
    pihole_ok = _pihole_up(ip) if is_pihole else False
    online = ssh_port_up or pihole_ok

    telemetry: dict = {}
    if ssh_port_up and ssh_target:
        now = time.monotonic()
        with _cache_lock:
            cached = _cache.get(sid)
        if cached and (now - cached[0]) < _CACHE_TTL:
            telemetry = cached[1]
        else:
            telemetry = _fetch_ssh_telemetry(ssh_target)
            if telemetry:
                with _cache_lock:
                    _cache[sid] = (now, telemetry)
    else:
        with _cache_lock:
            _cache.pop(sid, None)

    state = "online" if online else ("locked" if locked else "offline")
    cmds = [{"id": cid, "label": COMMANDS[cid][0]} for cid in (srv.get("commands") or []) if cid in COMMANDS]

    return {
        "id": sid,
        "name": str(srv.get("name") or sid),
        "role": str(srv.get("role") or ""),
        "host": str(srv.get("host") or ip),
        "ip": ip,
        "ssh_target": ssh_target,
        "can_wake": bool(srv.get("mac") or dropbear_port),
        "can_sleep": bool(srv.get("can_sleep")),
        "can_moonlight": bool(srv.get("moonlight")),
        "state": state,
        "online": online,
        "locked": locked,
        "load1": telemetry.get("load1"),
        "mem_used_gb": telemetry.get("mem_used_gb"),
        "mem_total_gb": telemetry.get("mem_total_gb"),
        "uptime": telemetry.get("uptime"),
        "containers": telemetry.get("containers", []),
        "links": [lk for lk in (srv.get("links") or []) if isinstance(lk, dict) and lk.get("label")],
        "commands": cmds,
        "logins": _collect_logins(srv),
    }


def get_servers_status() -> dict:
    servers = [_probe_server(s) for s in load_servers_config()]
    return {
        "servers": servers,
        "online_count": sum(1 for s in servers if s["online"]),
        "total": len(servers),
    }


def _find_server(server_id: str) -> dict | None:
    for s in load_servers_config():
        if str(s.get("id")) == server_id:
            return s
    return None


def invalidate_cache(server_id: str = "") -> None:
    with _cache_lock:
        if server_id:
            _cache.pop(server_id, None)
        else:
            _cache.clear()


def wake_server(server_id: str) -> dict:
    srv = _find_server(server_id)
    if not srv:
        return {"ok": False, "why": f"unknown server: {server_id}"}
    if srv.get("id") == "popos":
        from . import sol_pad
        return sol_pad.wake_popos(str(srv.get("mac") or sol_pad.POPOS_MAC))
    mac = str(srv.get("mac") or "")
    if not mac:
        return {"ok": False, "why": f"no MAC address configured for {srv.get('name', server_id)}"}
    from . import sol_pad
    ip = str(srv.get("ip") or "")
    default_bcast = f"{ip.rsplit('.', 1)[0]}.255" if ip.count(".") == 3 else "255.255.255.255"
    broadcast = str(srv.get("broadcast") or default_bcast)
    try:
        sol_pad.send_wol(mac, broadcast=broadcast)
        return {"ok": True, "why": f"sent Wake-on-LAN to {srv.get('name', server_id)}"}
    except OSError as exc:
        return {"ok": False, "why": f"WoL failed: {exc}"}


def power_server(server_id: str, op: str) -> dict:
    if op not in ("sleep", "reboot", "poweroff"):
        return {"ok": False, "why": f"unsupported power action: {op}"}
    srv = _find_server(server_id)
    if not srv:
        return {"ok": False, "why": f"unknown server: {server_id}"}
    if server_id == "popos":
        from . import sol_pad
        if op == "sleep":
            return sol_pad.sleep_popos()
        if op == "reboot":
            return sol_pad.reboot_popos()
        return sol_pad.poweroff_popos()
    ssh_target = str(srv.get("ssh_target") or "")
    if not ssh_target:
        return {"ok": False, "why": f"SSH not configured for {srv.get('name', server_id)}"}
    sys_op = "suspend" if op == "sleep" else op
    sudo_pw = str(srv.get("sudo_password") or "")
    remote_cmd = f"sudo -S -p '' systemctl {sys_op}" if sudo_pw else f"sudo -n systemctl {sys_op}"
    stdin_text = f"{sudo_pw}\n" if sudo_pw else None
    try:
        rc, out, err = _run_ssh(ssh_target, remote_cmd, timeout=6.0, stdin_text=stdin_text)
        if rc != 0:
            return {"ok": False, "why": f"{srv.get('name', server_id)} {op} failed: {err or out or rc}"}
        invalidate_cache(server_id)
        return {"ok": True, "why": f"{op} sent to {srv.get('name', server_id)}"}
    except Exception as exc:
        return {"ok": False, "why": f"{srv.get('name', server_id)} {op} failed: {exc}"}


def open_ssh_terminal(server_id: str) -> dict:
    srv = _find_server(server_id)
    if not srv:
        return {"ok": False, "why": f"unknown server: {server_id}"}
    ssh_target = str(srv.get("ssh_target") or "")
    if not ssh_target:
        return {"ok": False, "why": f"SSH target not configured for {srv.get('name', server_id)}"}
    wt = shutil.which("wt.exe")
    try:
        if wt:
            subprocess.Popen([wt, "new-tab", "ssh", ssh_target], creationflags=0x00000008)
        else:
            subprocess.Popen(["cmd", "/c", "start", "ssh", ssh_target], creationflags=0x00000008)
        return {"ok": True, "why": f"opened SSH terminal to {srv.get('name', server_id)}"}
    except OSError as exc:
        return {"ok": False, "why": f"could not open terminal: {exc}"}


def open_moonlight(server_id: str) -> dict:
    """Launch Moonlight Desktop stream to a configured Linux server."""
    srv = _find_server(server_id)
    if not srv:
        return {"ok": False, "why": f"unknown server: {server_id}"}
    from . import sol_pad
    if server_id == "popos":
        return sol_pad.open_popos_rdp()
    if not sol_pad.MOONLIGHT_EXE.exists():
        return {"ok": False, "why": f"Moonlight not found at {sol_pad.MOONLIGHT_EXE}"}
    host = str(srv.get("moonlight_host") or srv.get("ip") or srv.get("host") or "")
    if not host:
        return {"ok": False, "why": f"no host/IP configured for {srv.get('name', server_id)}"}
    port = 47989
    if not _tcp_up(host, port, timeout=0.35):
        ssh_target = str(srv.get("ssh_target") or "")
        service = str(srv.get("sunshine_service") or "app-dev.lizardbyte.app.Sunshine.service")
        if ssh_target and _CONTAINER_RE.match(service):
            try:
                _run_ssh(ssh_target, f"XDG_RUNTIME_DIR=/run/user/$(id -u) systemctl --user restart {service}", timeout=6.0)
            except Exception:
                _swallowed("linux_servers.open_moonlight")
            deadline = time.monotonic() + 6.0
            while time.monotonic() < deadline:
                if _tcp_up(host, port, timeout=0.35):
                    break
                time.sleep(0.4)
        if not _tcp_up(host, port, timeout=0.35):
            return {"ok": False, "why": f"Sunshine ({host}:{port}) is not responding"}
    try:
        client = sol_pad._launch_desktop_client(host)
        return {"ok": True, "why": f"opened {client} -> {srv.get('name', server_id)} ({host})"}
    except OSError as exc:
        return {"ok": False, "why": f"failed to launch Moonlight: {exc}"}


def control_container(server_id: str, container: str, op: str) -> dict:
    if op not in ("start", "stop", "restart"):
        return {"ok": False, "why": f"unsupported container op: {op}"}
    if not _CONTAINER_RE.match(container or ""):
        return {"ok": False, "why": "invalid container name"}
    srv = _find_server(server_id)
    if not srv:
        return {"ok": False, "why": f"unknown server: {server_id}"}
    ssh_target = str(srv.get("ssh_target") or "")
    if not ssh_target:
        return {"ok": False, "why": f"SSH not configured for {srv.get('name', server_id)}"}
    try:
        rc, out, err = _run_ssh(ssh_target, f"docker {op} {container}", timeout=25.0)
        if rc != 0:
            return {"ok": False, "why": f"{container} {op} failed: {err or out or rc}"}
        invalidate_cache(server_id)
        return {"ok": True, "why": f"{container}: {op} ok", "output": out}
    except Exception as exc:
        return {"ok": False, "why": f"{container} {op} failed: {exc}"}


def run_quick_command(server_id: str, cmd_id: str) -> dict:
    if cmd_id not in COMMANDS:
        return {"ok": False, "why": f"unknown command: {cmd_id}"}
    srv = _find_server(server_id)
    if not srv:
        return {"ok": False, "why": f"unknown server: {server_id}"}
    allowed = srv.get("commands") or []
    if allowed and cmd_id not in allowed:
        return {"ok": False, "why": f"{cmd_id} is not enabled for {srv.get('name', server_id)}"}
    label, remote_cmd = COMMANDS[cmd_id]
    if remote_cmd == "__pihole_pause__":
        from . import network
        return network.pihole_pause(300)
    if remote_cmd == "__pihole_resume__":
        from . import network
        return network.pihole_resume()
    ssh_target = str(srv.get("ssh_target") or "")
    if not ssh_target:
        return {"ok": False, "why": f"SSH not configured for {srv.get('name', server_id)}"}
    try:
        rc, out, err = _run_ssh(ssh_target, remote_cmd, timeout=12.0)
        combined = "\n".join(x for x in (out, err) if x).strip()
        if rc != 0:
            return {"ok": False, "why": f"{label} failed (exit {rc})", "output": combined}
        return {"ok": True, "why": f"{srv.get('name', server_id)} · {label}", "output": combined or "(ok, no output)"}
    except Exception as exc:
        return {"ok": False, "why": f"{label} failed: {exc}", "output": str(exc)}
