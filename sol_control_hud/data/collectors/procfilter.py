"""Classify processes for Process Radar's "My Work" filter.

Includes user projects, downloaded repos, local APIs, dev runtimes, SOL tools, and WSL processes; excludes Windows
system/driver processes, browsers, and games. Caches per-PID metadata for META_TTL_S so `_top_processes_payload`
never queries `psutil.Process` for every process on every 4 s tick.
"""
from __future__ import annotations

import subprocess
import threading
import time
from pathlib import Path

import psutil

META_TTL_S = 30.0
WSL_PROCS_TTL_S = 12.0

_SYSTEM_NAMES = frozenset({
    "system", "system idle process", "registry", "smss.exe", "csrss.exe", "wininit.exe", "services.exe",
    "lsass.exe", "svchost.exe", "winlogon.exe", "explorer.exe", "dwm.exe", "sihost.exe", "taskhostw.exe",
    "runtimebroker.exe", "searchhost.exe", "searchindexer.exe", "shellexperiencehost.exe",
    "startmenuexperiencehost.exe", "textinputhost.exe", "ctfmon.exe", "fontdrvhost.exe", "spoolsv.exe",
    "msmpeng.exe", "nissrv.exe", "securityhealthservice.exe", "securityhealthsystray.exe", "audiodg.exe",
    "conhost.exe", "dllhost.exe", "backgroundtaskhost.exe", "wmiprvse.exe", "dashost.exe",
    "mousocoreworker.exe", "tiworker.exe", "trustedinstaller.exe", "comppkgsrv.exe", "useroobebroker.exe",
    "widgetservice.exe", "widgetboard.exe", "widgets.exe", "phoneexperiencehost.exe",
    "crossdeviceresume.exe", "appactions.exe", "aggregatorhost.exe", "settingsynchost.exe",
    "smartscreen.exe", "applicationframehost.exe", "systemsettings.exe", "lockapp.exe", "logonui.exe",
    "shellhost.exe", "wlanext.exe", "wudfhost.exe", "vmms.exe", "vmcompute.exe", "vmwp.exe",
    "atiesrxx.exe", "atieclxx.exe", "amdrsserv.exe", "amdrssrcext.exe", "amdfendrsr.exe",
    "radeonsoftware.exe", "cncmd.exe", "amdow.exe", "intelcphdcpsvc.exe",
    "intelgraphicssoftware.service.exe", "intelgraphicssoftware.service.graphics.exe",
    "presentmonservice.exe", "rstmwservice.exe", "wmiregistrationservice.exe",
    "defenderaiplatformhost.exe", "defendersessionhelper.exe", "copilotapp.exe", "copilotapphost.exe",
    "windowsterminal.exe", "openconsole.exe", "abletonaudiocpl.exe", "applemobiledeviceservice.exe",
    "gameinputredistservice.exe", "xboxpcappft.exe", "taskmgr.exe", "perfmon.exe", "mmc.exe",
})

_BROWSER_NAMES = frozenset({
    "brave.exe", "bravecrashhandler.exe", "bravecrashhandler64.exe", "chrome.exe", "googleupdate.exe",
    "msedge.exe", "msedgewebview2.exe", "firefox.exe", "opera.exe", "vivaldi.exe", "update_notifier.exe",
    "arc.exe", "waterfox.exe", "tor.exe", "librewolf.exe", "zen.exe",
})

_GAME_NAMES = frozenset({
    "steam.exe", "steamservice.exe", "steamwebhelper.exe", "epicgameslauncher.exe", "epicwebhelper.exe",
    "riotclientservices.exe", "battle.net.exe", "ubisoftconnect.exe", "eaapp.exe", "eadesktop.exe",
    "playnite.desktopapp.exe", "playnite.fullscreenapp.exe", "prismlauncher.exe", "factorio.exe",
    "cs2.exe", "portal2.exe", "terraria.exe", "blackops.exe", "t6mp.exe", "t6zm.exe",
    "retroarch.exe", "dolphin.exe", "losslessscaling.exe",
})

_SKIP_NAMES = _SYSTEM_NAMES | _BROWSER_NAMES | _GAME_NAMES

_WSL_WIN_NAMES = frozenset({
    "wsl.exe", "wslhost.exe", "wslservice.exe", "vmmemwsl", "vmmem", "vmmemcmzygote",
})

_DEV_NAMES = frozenset({
    "python.exe", "pythonw.exe", "python3.exe", "node.exe", "bun.exe", "deno.exe", "uv.exe",
    "uvicorn.exe", "gunicorn.exe", "go.exe", "cargo.exe", "rustc.exe", "esbuild.exe", "vite.exe",
    "tsx.exe", "ruby.exe", "php.exe", "dotnet.exe", "caddy.exe", "nginx.exe", "cloudflared.exe",
    "ngrok.exe", "tailscaled.exe", "tailscale-ipn.exe", "adb.exe", "llama-server.exe",
    "llama-swap.exe", "ollama.exe", "ollama-shim.exe", "docker.exe", "dockerd.exe",
    "com.docker.backend.exe", "git.exe", "ssh.exe", "uvicorn", "gunicorn",
})

_WORK_ROOTS = (
    "d:\\workspace\\",
    "d:\\ai\\",
    "d:\\obvlt\\",
    "d:\\polymatica vault\\",
    "d:\\wsl\\",
    "c:\\tools\\",
)

_WORK_MARKERS = (
    "\\repos\\", "\\projects\\", "\\github\\", "\\.venv\\", "\\venv\\", "\\node_modules\\", "\\.cargo\\",
)

_GAME_PATH_MARKERS = (
    "\\steamlibrary\\", "\\steamapps\\", "\\epic games\\", "\\riot games\\", "\\gog galaxy\\",
    "\\prismlauncher\\", "d:\\games\\",
)

_WSL_NOISE_COMM = frozenset({
    "init", "systemd", "systemd-journald", "systemd-udevd", "systemd-resolved", "systemd-timesyncd",
    "systemd-logind", "agetty", "login", "dbus-daemon", "rsyslogd", "cron", "snapd",
    "unattended-upgr", "ps", "sh", "bash", "zsh", "fish", "wsl-pro-service", "relay",
})

_meta_lock = threading.Lock()
_meta_cache: dict[int, tuple[float, str, bool, str]] = {}   # pid -> (ts, name_lower, is_mine, detail)

_wsl_lock = threading.Lock()
_wsl_cache: tuple[float, list[dict]] = (-1e9, [])


def _norm(s: str) -> str:
    return str(s).replace("/", "\\").lower()


def _extract_detail(paths: list[str], name_low: str) -> str:
    """Short label showing which project / repo / script a process belongs to."""
    for p in paths:
        np = _norm(p)
        if "d:\\workspace\\" in np:
            tail = np.split("d:\\workspace\\", 1)[1].strip("\\")
            if tail:
                return tail.split("\\", 1)[0]
        for root, label in (("d:\\ai\\", "AI"), ("d:\\obvlt\\", "OBVLT"), ("d:\\polymatica vault\\", "Polymatica"),
                            ("d:\\wsl\\", "WSL"), ("c:\\tools\\", "tools")):
            if root in np:
                return label
    if name_low in _WSL_WIN_NAMES:
        return "WSL"
    if name_low.startswith("sol-"):
        return name_low.removesuffix(".exe")
    return ""


def classify_metadata(name: str, exe: str = "", cmdline: list[str] | None = None, cwd: str = "") -> tuple[bool, str]:
    """Pure classification from process name and paths: (is_mine, detail)."""
    name_low = (name or "").strip().lower()
    if not name_low or name_low in _SKIP_NAMES:
        return False, ""

    paths = [p for p in [exe, cwd, *(cmdline or [])] if p]
    joined = " ".join(_norm(p) for p in paths)

    if any(g in joined for g in _GAME_PATH_MARKERS):
        return False, ""

    detail = _extract_detail(paths, name_low)

    if name_low in _WSL_WIN_NAMES:
        return True, "WSL"

    if any(r in joined for r in _WORK_ROOTS) or any(m in joined for m in _WORK_MARKERS):
        return True, detail

    if name_low.startswith("sol-") or name_low in _DEV_NAMES:
        # Avoid matching idle Windows shells; only dev runtimes / SOL tools / APIs
        return True, detail

    # Anything running directly from a non-system D:\ folder (excluding Games/Audio/Backups/etc. above)
    exe_norm = _norm(exe)
    if exe_norm.startswith("d:\\") and not exe_norm.startswith(("d:\\audio\\", "d:\\backups\\", "d:\\live 12 lite\\", "d:\\hyper-v\\")):
        return True, detail or Path(exe).parent.name

    return False, ""


def _inspect_pid(pid: int, name: str) -> tuple[bool, str]:
    """Read exe/cmdline/cwd for one PID, falling back to name-only if the process exited or is inaccessible."""
    exe = ""
    cmdline: list[str] = []
    cwd = ""
    try:
        p = psutil.Process(pid)
        try:
            exe = p.exe() or ""
        except (psutil.Error, OSError):
            pass  # hygiene: ok (ephemeral process)
        try:
            cmdline = list(p.cmdline() or [])
        except (psutil.Error, OSError):
            pass  # hygiene: ok (ephemeral process)
        # Only pay for cwd() on generic interpreters/shells where cmdline might be relative
        name_low = (name or "").lower()
        if name_low in _DEV_NAMES or name_low in ("powershell.exe", "pwsh.exe", "cmd.exe"):
            try:
                cwd = p.cwd() or ""
            except (psutil.Error, OSError):
                pass  # hygiene: ok (ephemeral process)
    except (psutil.Error, OSError):
        pass  # hygiene: ok (ephemeral process)
    return classify_metadata(name, exe=exe, cmdline=cmdline, cwd=cwd)


def is_my_process(pid: int, name: str, now: float | None = None) -> tuple[bool, str]:
    """Cached per-PID classification. Fast-paths known Windows/browser/game names with zero psutil calls."""
    name_low = (name or "").strip().lower()
    if not name_low or name_low in _SKIP_NAMES:
        return False, ""

    ts = time.monotonic() if now is None else now
    with _meta_lock:
        hit = _meta_cache.get(pid)
        if hit and hit[1] == name_low and (ts - hit[0]) < META_TTL_S:
            return hit[2], hit[3]

    is_mine, detail = _inspect_pid(pid, name)
    with _meta_lock:
        _meta_cache[pid] = (ts, name_low, is_mine, detail)
    return is_mine, detail


def parse_wsl_ps(text: str) -> list[dict]:
    """Parse `ps -eo pid,pcpu,rss,comm,args --no-headers` output into process rows."""
    out = []
    for raw in (text or "").splitlines():
        parts = raw.strip().split(None, 4)
        if len(parts) < 4:
            continue
        try:
            pid = int(parts[0])
            cpu = round(float(parts[1]), 1)
            mem_mb = round(int(parts[2]) / 1024.0, 1)
        except ValueError:
            continue
        comm = parts[3].strip()
        args = parts[4].strip() if len(parts) > 4 else comm
        comm_low = comm.lower()
        if comm_low in _WSL_NOISE_COMM and args == comm:
            continue
        if comm_low.startswith(("kworker", "ksoftirqd", "migration", "rcu_", "systemd-")):
            continue
        if comm_low in ("ps", "wsl-pro-service", "relay"):
            continue
        out.append({
            "pid": pid,
            "name": comm,
            "cpu": cpu,
            "mem_mb": mem_mb,
            "chip": None,
            "where": "wsl",
            "detail": f"WSL · {args[:60]}" if args and args != comm else "WSL",
        })
    return out


def wsl_processes(wsl_state: str | None, distro: str = "Ubuntu-24.04",
                  run=subprocess.run, now: float | None = None) -> list[dict]:
    """List user/dev processes inside WSL ONLY when WSL is already running (never boots it)."""
    global _wsl_cache
    if wsl_state != "Running":
        return []
    ts = time.monotonic() if now is None else now
    with _wsl_lock:
        if (ts - _wsl_cache[0]) < WSL_PROCS_TTL_S:
            return list(_wsl_cache[1])
    try:
        r = run(["wsl.exe", "-d", distro, "--exec", "ps", "-eo", "pid,pcpu,rss,comm,args", "--no-headers"],
                capture_output=True, text=True, timeout=4, check=False,
                creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
        rows = parse_wsl_ps(r.stdout) if r.returncode == 0 else []
    except (OSError, subprocess.SubprocessError):
        rows = []
    with _wsl_lock:
        _wsl_cache = (ts, rows)
    return list(rows)


def reset_caches() -> None:
    """Clear caches (for tests)."""
    global _wsl_cache
    with _meta_lock:
        _meta_cache.clear()
    with _wsl_lock:
        _wsl_cache = (-1e9, [])
