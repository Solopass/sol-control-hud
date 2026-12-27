"""Quick close/relaunch helper for VRAM-heavy desktop apps (VRAM card).

Starter set: Handy, Steam, Grok Bot. Tracks closed apps and an optional
`relaunch_on_done` toggle so closed apps reopen when the AI finishes/unloads.
"""
from __future__ import annotations

import json
import os
import subprocess
import time
from pathlib import Path

import psutil

from .paths import DATA_DIR, atomic_write_json
from . import swallow

STATE_FILE = DATA_DIR / "vram-closed-apps.json"
_LOCAL_APPDATA = Path(os.environ.get("LOCALAPPDATA") or (Path.home() / "AppData" / "Local"))

APPS: dict[str, dict] = {
    "handy": {
        "label": "Handy",
        "names": ("handy.exe",),
        "default_path": str(_LOCAL_APPDATA / "Handy" / "handy.exe"),
        "relaunch_args": [],
        "shutdown": "terminate",
    },
    "steam": {
        "label": "Steam",
        "names": ("steam.exe", "steamwebhelper.exe"),
        "default_path": r"C:\Program Files (x86)\Steam\steam.exe",
        "relaunch_args": ["-silent"],
        "shutdown": "steam",
    },
    "grok-bot": {
        "label": "Grok Bot",
        "names": ("grok bot.exe",),
        "default_path": str(_LOCAL_APPDATA / "Programs" / "Grok Bot" / "Grok Bot.exe"),
        "relaunch_args": [],
        "shutdown": "terminate",
    },
}


def load_state(path: Path | None = None) -> dict:
    p = path or STATE_FILE
    try:
        data = json.loads(p.read_text(encoding="utf-8-sig"))
        if isinstance(data, dict):
            return {
                "relaunch_on_done": bool(data.get("relaunch_on_done", False)),
                "closed": list(data.get("closed") or []),
            }
    except (OSError, ValueError):
        pass  # hygiene: ok (optional state file)
    return {"relaunch_on_done": False, "closed": []}


def save_state(state: dict, path: Path | None = None) -> None:
    p = path or STATE_FILE
    try:
        atomic_write_json(p, state, indent=2)
    except OSError:
        swallow.note("vram_apps.save_state")


def _find_procs(app_id: str) -> list[psutil.Process]:
    spec = APPS.get(app_id)
    if not spec:
        return []
    wanted = {n.lower() for n in spec["names"]}
    found = []
    for p in psutil.process_iter(["pid", "name", "exe"]):
        try:
            name = (p.info.get("name") or "").lower()
            if name in wanted:
                found.append(p)
        except (psutil.NoSuchProcess, psutil.AccessDenied):
            continue
    return found


def _primary_exe(app_id: str, procs: list[psutil.Process]) -> str:
    spec = APPS[app_id]
    primary_name = spec["names"][0].lower()
    for p in procs:
        try:
            if (p.info.get("name") or "").lower() == primary_name and p.info.get("exe"):
                return str(p.info["exe"])
        except (psutil.NoSuchProcess, psutil.AccessDenied):
            continue
    return spec["default_path"]


def status(vram_processes: list[dict] | None = None, path: Path | None = None) -> dict:
    """Return running state and approximate VRAM MB for each starter app."""
    st = load_state(path)
    gb_by_name: dict[str, float] = {}
    for vp in vram_processes or []:
        key = str(vp.get("name") or "").lower().removesuffix(".exe")
        gb = float(vp.get("dedicated_gb") or 0.0)
        if key and gb > 0:
            gb_by_name[key] = gb_by_name.get(key, 0.0) + gb
    items = []
    for app_id, spec in APPS.items():
        procs = _find_procs(app_id)
        total_gb = sum(gb_by_name.get(n.lower().removesuffix(".exe"), 0.0) for n in spec["names"])
        mb = int(round(total_gb * 1024))
        items.append({
            "id": app_id,
            "label": spec["label"],
            "running": bool(procs),
            "mb": mb,
            "closed_by_hud": any(c.get("id") == app_id for c in st["closed"]),
        })
    return {
        "apps": items,
        "relaunch_on_done": st["relaunch_on_done"],
        "closed": [c.get("id") for c in st["closed"] if c.get("id")],
    }


def set_relaunch_toggle(enabled: bool, path: Path | None = None) -> dict:
    st = load_state(path)
    st["relaunch_on_done"] = bool(enabled)
    save_state(st, path)
    return {"ok": True, "relaunch_on_done": st["relaunch_on_done"],
            "why": f"Auto-relaunch {'on' if enabled else 'off'}"}


def close_apps(app_ids: list[str] | None = None, path: Path | None = None) -> dict:
    ids = [a for a in (app_ids or list(APPS.keys())) if a in APPS]
    if not ids:
        return {"ok": False, "why": "No matching apps"}
    st = load_state(path)
    existing = {c.get("id"): c for c in st["closed"] if isinstance(c, dict) and c.get("id")}
    closed_now: list[str] = []
    for app_id in ids:
        spec = APPS[app_id]
        procs = _find_procs(app_id)
        if not procs:
            continue
        exe = _primary_exe(app_id, procs)
        if spec["shutdown"] == "steam" and Path(exe).exists():
            try:
                subprocess.Popen([exe, "-shutdown"], creationflags=0x08000000,
                                 stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
            except OSError:
                swallow.note("vram_apps.close_steam")
            psutil.wait_procs(procs, timeout=8)
            left = _find_procs(app_id)
        else:
            left = procs
        for p in left:
            try:
                p.terminate()
            except psutil.Error:
                pass
        _gone, alive = psutil.wait_procs(left, timeout=5) if left else ([], [])
        for p in alive:
            try:
                p.kill()
            except psutil.Error:
                pass
        existing[app_id] = {
            "id": app_id,
            "label": spec["label"],
            "path": exe,
            "args": list(spec["relaunch_args"]),
            "closed_at": time.strftime("%Y-%m-%dT%H:%M:%S"),
        }
        closed_now.append(spec["label"])
    st["closed"] = list(existing.values())
    save_state(st, path)
    if not closed_now:
        return {"ok": True, "closed": [], "why": "None of those apps were running"}
    return {"ok": True, "closed": closed_now, "why": f"Closed {', '.join(closed_now)}"}


def relaunch_apps(app_ids: list[str] | None = None, path: Path | None = None) -> dict:
    st = load_state(path)
    items = st["closed"]
    if not items:
        return {"ok": True, "relaunched": [], "why": "No closed apps waiting to relaunch"}
    wanted = set(app_ids) if app_ids else None
    keep, launched, missing = [], [], []
    for c in items:
        cid = c.get("id")
        if wanted is not None and cid not in wanted:
            keep.append(c)
            continue
        saved = c.get("path") or ""
        default = APPS.get(cid, {}).get("default_path", "")
        exe = saved if saved and Path(saved).exists() else (default if default and Path(default).exists() else "")
        if not exe:
            missing.append(c.get("label") or cid)
            continue
        args = [exe, *(c.get("args") or [])]
        try:
            subprocess.Popen(args, creationflags=0x00000008 | 0x00000200,  # DETACHED_PROCESS | NEW_PROCESS_GROUP
                             stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, close_fds=True)
            launched.append(c.get("label") or cid)
        except OSError:
            swallow.note("vram_apps.relaunch")
            keep.append(c)
    st["closed"] = keep
    save_state(st, path)
    parts = []
    if launched:
        parts.append(f"Relaunched {', '.join(launched)}")
    if missing:
        parts.append(f"executable not found for {', '.join(missing)}")
    return {"ok": bool(launched) or not missing, "relaunched": launched,
            "why": " · ".join(parts) if parts else "Could not relaunch"}
