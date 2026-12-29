"""1-click AI-ready diagnostic snapshot bundle (strictly secret-scrubbed, capped < 12 KB)."""
from __future__ import annotations

import re
import sqlite3
import time
from pathlib import Path

from . import doctor
from .paths import DATA_DIR

MAX_BUNDLE_BYTES = 11_500

_SECRET_PATTERNS = [
    re.compile(r"(?i)\b(AIza[0-9A-Za-z\-_]{20,})\b"),
    re.compile(r"(?i)\b(sk-[0-9A-Za-z\-_]{16,})\b"),
    re.compile(r"(?i)\b(gh[pousr]_[0-9A-Za-z]{20,})\b"),
    re.compile(r"(?i)\b(Bearer\s+)[0-9A-Za-z\-._~+/]+=*"),
    re.compile(r"(?i)(\b(?:api[_-]?key|token|secret|password|passwd|pass|luks)[=:\s]+['\"]?)([^\s'\",;]{6,})"),
]


def _luks_values() -> list[str]:
    out: list[str] = []
    for p in (Path(r"D:\OBVLT\1Notebook\popos_luks.txt"), DATA_DIR / "popos_luks.txt"):
        if p.exists():
            try:
                for line in p.read_text(encoding="utf-8", errors="ignore").splitlines():
                    val = line.strip()
                    if len(val) >= 6:
                        out.append(val)
            except OSError:
                from .swallow import note
                note("diagnostics.luks_values")
    return out


def scrub_secrets(text: str, extra_secrets: list[str] | None = None) -> str:
    """Scrub API keys, bearer tokens, passwords, and optional secret strings."""
    if not text:
        return ""
    s = str(text)
    s = _SECRET_PATTERNS[0].sub("[REDACTED_KEY]", s)
    s = _SECRET_PATTERNS[1].sub("[REDACTED_KEY]", s)
    s = _SECRET_PATTERNS[2].sub("[REDACTED_TOKEN]", s)
    s = _SECRET_PATTERNS[3].sub(r"\1[REDACTED_TOKEN]", s)
    s = _SECRET_PATTERNS[4].sub(r"\1[REDACTED]", s)
    for sec in (extra_secrets if extra_secrets is not None else _luks_values()):
        if sec and len(sec) >= 6:
            s = s.replace(sec, "[REDACTED_SECRET]")
    try:
        from .gemini_solver import _scrub  # type: ignore[attr-defined]
        s = _scrub(s)
    except Exception:
        from .swallow import note
        note("diagnostics.scrub_secrets")
    return s


def _tail_lines(path: Path, limit: int = 5) -> list[str]:
    if not path.exists():
        return []
    try:
        lines = [ln.strip() for ln in path.read_text(encoding="utf-8", errors="replace").splitlines() if ln.strip()]
        return lines[-limit:]
    except OSError:
        return []


def _recent_events(metrics_path: Path, limit: int = 10) -> list[str]:
    if not metrics_path.exists():
        return []
    try:
        con = sqlite3.connect(f"{metrics_path.resolve().as_uri()}?mode=ro", uri=True, timeout=3)
        try:
            rows = con.execute(
                "SELECT t, kind, name, detail FROM events ORDER BY t DESC LIMIT ?", (limit,)
            ).fetchall()
        finally:
            con.close()
    except (sqlite3.Error, OSError):
        return []
    out = []
    for t, kind, name, detail in rows:
        ts = time.strftime("%Y-%m-%d %H:%M", time.localtime(t)) if t else "?"
        out.append(f"- `{ts}` **{kind}** {name} — {detail}".rstrip(" —"))
    return out


def build_diagnostic_bundle(hub, *, max_bytes: int = MAX_BUNDLE_BYTES, extra_secrets: list[str] | None = None) -> str:
    """Build a compact Markdown troubleshooting bundle from the live hub."""
    now = time.strftime("%Y-%m-%d %H:%M:%S %Z")
    lines: list[str] = [f"# SOL Control HUD Diagnostic Snapshot", f"Generated: `{now}`", ""]

    # 1. Doctor checks (FAIL and WARN first)
    try:
        c = hub.collectors
        ls = c["llama_swap"].get() or {} if "llama_swap" in c else {}
        ol = c["ollama"].get() or {} if "ollama" in c else {}
        status = {
            "llama_swap": ls,
            "ollama": ol,
            "backend": {} if ls.get("up") else {"known": False},
            "gpu": c["gpu"].get() or {} if "gpu" in c else {},
            "vram": c["vram"].get() or {} if "vram" in c else {},
            "displays": c["displays"].get() or {} if "displays" in c else {},
            "speed": c["speed"].get() or {} if "speed" in c else {},
            "memory": c["memory"].get() or {} if "memory" in c else {},
            "disks": c["disks"].get() or [] if "disks" in c else [],
            "backups": c["backups"].get() or {} if "backups" in c else {},
            "wsl": c["wsl"].get() or {} if "wsl" in c else {},
            "stability": c["stability"].get() or {} if "stability" in c else {},
            **doctor.extra_health(),
        }
        res = doctor.checks(status)
        rank = {doctor.FAIL: 0, doctor.WARN: 1, doctor.OK: 2}
        res.sort(key=lambda r: rank.get(r[1], 3))
        lines.append("## Doctor Checks")
        for name, level, detail in res:
            lines.append(f"- **[{level}]** {name.strip()}: {detail}")
        lines.append("")
    except Exception as exc:
        lines.append(f"## Doctor Checks\n- unavailable: {exc}\n")

    # 2. HUD health
    try:
        h = hub.health_report()
        r = h.get("restarts") or {}
        lines.append("## HUD Health")
        lines.append(f"- Level: **{h.get('level', '?')}**, pid `{h.get('pid')}`, restarts: {r.get('day', 0)} today / {r.get('week', 0)} week")
        stale = h.get("stale") or []
        if stale:
            lines.append("- Stale: " + ", ".join(f"{s.get('name')} ({s.get('why') or str(s.get('age_s')) + 's'})" for s in stale))
        timing = (h.get("timing") or [])[:5]
        if timing:
            lines.append("- Slowest collectors: " + ", ".join(f"{t['name']} {t['avg_ms']}ms avg" for t in timing))
        errs = (h.get("errors") or [])[:5]
        if errs:
            lines.append("- Recent hub errors:")
            for e in errs:
                lines.append(f"  - `{e.get('source', '')}` {str(e.get('text', ''))[:160]}")
        handled = (h.get("handled") or {}).get("recent") or []
        if handled:
            lines.append("- Recent swallowed.log:")
            for e in handled[:5]:
                lines.append(f"  - `{e.get('where', '')}` {str(e.get('text', ''))[:160]}")
        lines.append("")
    except Exception as exc:
        lines.append(f"## HUD Health\n- unavailable: {exc}\n")

    # 3. Live snapshot highlights
    try:
        snap = hub.snapshot if hasattr(hub, "snapshot") else None
        if snap is not None:
            lines.append("## Snapshot")
            lines.append(
                f"- GPU: {snap.gpu_load}% load, {snap.gpu_temp}°C (hotspot {snap.gpu_hotspot}°C), "
                f"VRAM {snap.vram_used_gb}/{snap.vram_total_gb} GB (spilled {getattr(snap, 'vram_spilled_gb', None)} GB)"
            )
            lines.append(f"- AI: mode=`{snap.ai_mode}`, model=`{getattr(snap, 'ai_model', '')}`, tok/s=`{getattr(snap, 'ai_tps', None)}`")
            lines.append(f"- RAM: {snap.ram_used_gb}/{snap.ram_total_gb} GB ({snap.ram_percent}%)")
            disks = getattr(snap, "disks", None) or []
            if disks:
                lines.append("- Disks: " + ", ".join(f"{d.get('drive')}: {d.get('free_gb')} GB free" for d in disks if "free_gb" in d))
            lines.append("")
    except Exception as exc:
        lines.append(f"## Snapshot\n- unavailable: {exc}\n")

    # 4. Top processes (if available)
    try:
        tp = (hub.collectors["top_procs"].get() or {}) if "top_procs" in hub.collectors else {}
        procs = tp.get("processes") or tp.get("top") or []
        if procs:
            by_cpu = sorted(procs, key=lambda p: p.get("cpu") or 0, reverse=True)[:5]
            lines.append("## Top CPU Processes")
            for p in by_cpu:
                lines.append(f"- `{p.get('name', '?')}` (pid {p.get('pid')}): CPU {p.get('cpu')}%, RAM {p.get('ram_mb') or p.get('mem_mb')} MB")
            lines.append("")
    except Exception:
        from .swallow import note
        note("diagnostics.top_procs")

    # 5. Recent metrics events
    metrics_path = getattr(getattr(hub, "metrics", None), "path", DATA_DIR / "metrics.sqlite")
    ev_lines = _recent_events(Path(metrics_path), limit=10)
    if ev_lines:
        lines.append("## Recent Events")
        lines.extend(ev_lines)
        lines.append("")

    # Fallback log tail if health had no errors
    sw = _tail_lines(DATA_DIR / "swallowed.log", 5)
    if sw and "- Recent swallowed.log:" not in "\n".join(lines):
        lines.append("## Tail: swallowed.log")
        lines.extend(f"- {x[:180]}" for x in sw)
        lines.append("")

    text = scrub_secrets("\n".join(lines), extra_secrets=extra_secrets)
    encoded = text.encode("utf-8")
    if len(encoded) > max_bytes:
        text = encoded[: max_bytes - 32].decode("utf-8", errors="ignore") + "\n\n... (truncated at 12 KB)\n"
    return text
