"""Lightweight workstation event trigger bus for chains (`events-trigger.jsonl`)."""
from __future__ import annotations

import json
import os
import time
from pathlib import Path

DEFAULT_TRIGGER_FILE = Path(os.environ.get("SOL_LLM_DIR", r"D:\AI\Cache\llm")) / "events-trigger.jsonl"
MAX_TRIGGER_LINES = 200
DEFAULT_COOLDOWN_S = 900.0  # 15 minutes per chain


def emit_trigger(kind: str, detail: str = "", path: Path | None = None, at: float | None = None) -> bool:
    """Append a trigger signal (`wake`, `after-game`, `repo-ship`) safely and keep the file bounded."""
    target = Path(path or DEFAULT_TRIGGER_FILE)
    rec = {"at": time.time() if at is None else float(at), "kind": str(kind).strip().lower(), "detail": str(detail).strip()}
    try:
        target.parent.mkdir(parents=True, exist_ok=True)
        lines: list[str] = []
        if target.exists():
            lines = [ln for ln in target.read_text(encoding="utf-8", errors="replace").splitlines() if ln.strip()]
        lines.append(json.dumps(rec))
        if len(lines) > MAX_TRIGGER_LINES:
            lines = lines[-MAX_TRIGGER_LINES:]
        from ..paths import atomic_write_text
        atomic_write_text(target, "\n".join(lines) + "\n")
        return True
    except OSError:
        return False


def match_trigger(sched: dict, event: dict) -> bool:
    """Return True if a parsed event schedule matches a trigger event dict."""
    if not isinstance(sched, dict) or sched.get("kind") != "event":
        return False
    ev_kind = str(event.get("kind") or "").strip().lower()
    if ev_kind != str(sched.get("event") or "").strip().lower():
        return False
    target = str(sched.get("target") or "").strip().lower()
    if not target:
        return True
    detail = str(event.get("detail") or "").strip().lower()
    return detail == target or detail.endswith(f"\\{target}") or detail.endswith(f"/{target}")


def should_fire(chain_key: str, last_fired: dict[str, float], now: float, cooldown_s: float = DEFAULT_COOLDOWN_S) -> bool:
    """Return True if cooldown has elapsed for `chain_key`, and update `last_fired` when firing."""
    prev = last_fired.get(chain_key, -1e18)
    if now - prev < cooldown_s:
        return False
    last_fired[chain_key] = now
    return True
