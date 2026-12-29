"""Notifications: what's worth a Windows notification, and when (phase B of plans/SOL_CONTROL_HUD_NEXT_PLAN.md).

Pure logic; the hub shows the result through the tray icon (tray.Tray.notify).
- Sources: two snapshots (crash counts, disk trends, VRAM spill) and the new lines of away.jsonl / chains.log since the
  last check (read from where the previous check stopped: old events never pop up).
- During a game (or anything fullscreen) notices wait; afterwards they come out as one summary.
- Quiet hours (default 23:00-08:00): only crashes; the rest is dropped (the morning briefing and the dashboard's last
  Away summary cover the night).
- No repeats: one notice per kind (and chain) per 10 minutes.
"""
from __future__ import annotations

import json
import os
import time
from dataclasses import dataclass
from datetime import datetime, time as dtime
from pathlib import Path

from .data.snapshot import RUN_RESULT, RUN_WORDS, clean_log_line

KINDS = {  # kind -> label for the settings
    "away": "Away finished",
    "chain_failed": "A chain failed",
    "chain_done": "A chain finished",
    "crash": "New crash event",
    "disk": "A disk filling up fast",
    "vram": "A model spilled out of VRAM",
    "hotspot": "GPU hotspot temperature high",
    "ram": "System RAM usage high",
    "claude_usage": "Claude weekly usage high",
    "container_down": "A watched container stopped",
    "answer": "An overnight answer is ready",
    "media_stuck": "A media job got stuck",
    "digest": "The weekly machine digest is ready",
    "ai_digest": "Your AI wrote the weekly digest",
}
KIND_CARD = {
    "away": "c-awayq",
    "chain_failed": "c-chains",
    "chain_done": "c-chains",
    "crash": "c-health",
    "disk": "c-disks",
    "vram": "c-vram",
    "hotspot": "c-gpu",
    "ram": "c-system",
    "claude_usage": "c-ai-usage",
    "container_down": "c-servers",
    "answer": "c-ask",
    "media_stuck": "c-media",
    "digest": "c-notes",
    "ai_digest": "c-notes",
}
DEFAULT_ALERT_RULES = {
    "gpu_hotspot_c": 95,
    "ram_percent": 90,
    "disk_min_free_gb": 20,
    "disk_fast_gb_hr": 10.0,
    "claude_weekly_warn_pct": 85,
    "watched_containers": [],
}
DEFAULTS = {"enabled": True, "kinds": {k: True for k in KINDS}, "quiet": "23:00-08:00"}
REPEAT_S = 600.0
HISTORY_MAX = 200
DISK_FAST_GB = 10.0
DISK_RUNAWAY_GB = 20.0
_DISK_SKIP_DIRS = frozenset({
    "$recycle.bin", "system volume information", "windows", "recovery",
    "config.msi", "msocache", "perflogs",
})


def top_recent_dirs(drive: str, max_age_s: float = 3600.0, limit: int = 3, budget_s: float = 0.5) -> list[str]:
    """Shallow scan for folders/files modified recently on `drive` (e.g. 'D:' or 'E:').
    Time-bounded so it never stalls the ticker collector."""
    root = Path(drive.rstrip("\\/") + "\\")
    if not root.exists():
        return []
    now = time.time()
    cutoff = now - max_age_s
    deadline = time.monotonic() + budget_s
    hits: list[tuple[float, str]] = []
    try:
        for entry in os.scandir(root):
            if time.monotonic() > deadline:
                break
            name = entry.name
            if name.lower() in _DISK_SKIP_DIRS:
                continue
            try:
                st = entry.stat(follow_symlinks=False)
                if st.st_mtime >= cutoff:
                    hits.append((st.st_mtime, name))
                if entry.is_dir(follow_symlinks=False):
                    try:
                        with os.scandir(entry.path) as sub:
                            for i, child in enumerate(sub):
                                if i >= 40 or time.monotonic() > deadline:
                                    break
                                if child.name.lower() in _DISK_SKIP_DIRS:
                                    continue
                                try:
                                    cst = child.stat(follow_symlinks=False)
                                    if cst.st_mtime >= cutoff:
                                        hits.append((cst.st_mtime, f"{name}\\{child.name}"))
                                except OSError:
                                    continue
                    except OSError:
                        continue
            except OSError:
                continue
    except OSError:
        return []
    hits.sort(key=lambda x: x[0], reverse=True)
    out: list[str] = []
    seen: set[str] = set()
    for _, label in hits:
        if label not in seen:
            seen.add(label)
            out.append(label)
            if len(out) >= limit:
                break
    return out


@dataclass
class Notice:
    kind: str
    title: str
    text: str
    level: str = "info"        # info | warning | error (the icon Windows shows)
    key: str = ""              # for the no-repeat rule (kind + what it's about)


class LogTail:
    """New lines of a log since the last read. Starts at the end of the file: old events never pop up."""

    def __init__(self, path: Path):
        self.path = path
        try:
            self.pos = path.stat().st_size
        except OSError:
            self.pos = 0

    def new_lines(self) -> list[str]:
        try:
            size = self.path.stat().st_size
            if size < self.pos:          # the log was rotated / rewritten: start over from its beginning
                self.pos = 0
            if size == self.pos:
                return []
            with open(self.path, "rb") as f:
                f.seek(self.pos)
                data = f.read(size - self.pos)
            cut = data.rfind(b"\n") + 1  # only whole lines; a half-written one waits for the next check
            self.pos += cut
            return data[:cut].decode("utf-8", "replace").splitlines()
        except OSError:
            return []


def in_quiet_hours(quiet: str, now: datetime) -> bool:
    try:
        a, b = (dtime.fromisoformat(x.strip()) for x in quiet.split("-"))
    except ValueError:
        return False
    t = now.time()
    return (a <= t < b) if a <= b else (t >= a or t < b)


def from_snapshots(prev, curr, rules: dict | None = None) -> list[Notice]:
    if prev is None or not prev.sampled_at:
        return []
    r = {**DEFAULT_ALERT_RULES, **(rules or {})}
    fast_thresh = float(r.get("disk_fast_gb_hr", DISK_FAST_GB))
    out = []
    crashes, before = curr.unexpected_reboots + curr.gpu_resets, prev.unexpected_reboots + prev.gpu_resets
    if crashes > before:
        out.append(Notice("crash", "New crash event", f"{crashes} since the last review: Away is blocked until it's reviewed "
                                                      "(right-click the ticker > Quick Actions after checking reports).",
                          "error", "crash"))
    # Only a spill that slowed a real answer: the shared-memory counter alone also trips while nothing is answering
    # (10-06: every ~35 min all day) and when the model still runs at its usual speed.
    if curr.vram_spill_impact == "slow" and prev.vram_spill_impact != "slow":
        speed = f" ({curr.ai_tps:.0f} tok/s)" if curr.ai_tps else ""
        out.append(Notice("vram", "Model spilled out of VRAM", f"{curr.ai_model or 'The model'} answers slow{speed}: "
                                                               f"{curr.vram_spilled_gb:.1f} GB of it is in system RAM until "
                                                               "VRAM frees up (close a game/browser tab).",
                          "warning", "vram"))
    if rules is not None:
        hs_limit = float(r.get("gpu_hotspot_c", 95))
        curr_hs = getattr(curr, "gpu_hotspot", None)
        prev_hs = getattr(prev, "gpu_hotspot", None)
        if curr_hs is not None and curr_hs >= hs_limit and (prev_hs is None or prev_hs < hs_limit - 3):
            out.append(Notice("hotspot", f"GPU hotspot {curr_hs:.0f}°C", f"Above threshold ({hs_limit:.0f}°C).", "warning", "hotspot"))
        ram_limit = float(r.get("ram_percent", 90))
        curr_ram = getattr(curr, "ram_percent", None)
        prev_ram = getattr(prev, "ram_percent", None)
        if curr_ram is not None and curr_ram >= ram_limit and (prev_ram is None or prev_ram < ram_limit - 2):
            out.append(Notice("ram", f"RAM at {curr_ram:.0f}%", f"Above threshold ({ram_limit:.0f}%).", "warning", "ram"))
    disk_info = {d.get("drive"): d for d in (getattr(curr, "disks", None) or []) if isinstance(d, dict)}
    prev_disk_info = {d.get("drive"): d for d in (getattr(prev, "disks", None) or []) if isinstance(d, dict)}
    if rules is not None:
        min_free = float(r.get("disk_min_free_gb", 20))
        for drive, d_stat in disk_info.items():
            fg = d_stat.get("free_gb")
            pfg = (prev_disk_info.get(drive) or {}).get("free_gb")
            if fg is not None and fg < min_free and (pfg is None or pfg >= min_free):
                out.append(Notice("disk", f"{drive}: low disk space", f"Only {fg:.1f} GB free (below {min_free:.0f} GB).", "warning", f"disk_low:{drive}"))
    for drive, delta in (curr.disk_trends or {}).items():
        d_stat = disk_info.get(drive) or {}
        free_gb = d_stat.get("free_gb")
        pct_used = d_stat.get("percent")
        has_plenty = (free_gb is not None and free_gb > 100) and (pct_used is None or pct_used < 75)
        thresh = max(DISK_RUNAWAY_GB, fast_thresh) if has_plenty else fast_thresh
        if delta <= -thresh and (prev.disk_trends or {}).get(drive, 0) > -thresh:
            recent = top_recent_dirs(drive)
            tail = f" Recent: {', '.join(recent)}." if recent else ""
            out.append(Notice("disk", f"{drive}: filling up fast", f"{-delta:.0f} GB used up in the last hour.{tail}", "warning",
                              f"disk:{drive}"))
    return out


def from_media(tiles: list[dict], seen: set[str]) -> list[Notice]:
    """One notice per media job that got stuck (media_apis.stuck_jobs: the file says queued/processing, the service
    isn't running). `seen` remembers which were already told, so a stuck job is told once, not every check."""
    out = []
    for t in tiles or []:
        for s in t.get("stuck") or []:
            key = f"media:{t.get('name')}:{s.get('id')}"
            if s.get("why") != "stuck" or key in seen:
                continue
            seen.add(key)
            out.append(Notice("media_stuck", f"{t.get('title') or t.get('name')}: a job got stuck",
                              f"{s.get('title') or 'A job'} still says {s.get('status')}, but the service isn't running. "
                              "Start it again or clear the job.", "warning", key))
    return out


def from_ai_usage(usage: dict | None, rules: dict | None = None, seen: set[str] | None = None) -> list[Notice]:
    """Emit a `claude_usage` warning once per week when Claude's weekly output crosses `claude_weekly_warn_pct`."""
    if not isinstance(usage, dict) or not usage.get("available"):
        return []
    from .data.collectors.ai_usage import _weekly_remaining, fmt_tokens
    r = {**DEFAULT_ALERT_RULES, **(rules or {})}
    warn_pct = float(r.get("claude_weekly_warn_pct", 85))
    pct_left, used_out, budget_out = _weekly_remaining(usage, "claude")
    used_pct = 100 - pct_left
    key = f"claude_usage:{usage.get('week_id') or 'cur'}:{int(warn_pct)}"
    if budget_out <= 0 or used_pct < warn_pct:
        if seen is not None:
            seen.discard(key)
        return []
    if seen is not None:
        if key in seen:
            return []
        seen.add(key)
    return [Notice(
        "claude_usage",
        f"Claude weekly usage at {used_pct}%",
        f"{fmt_tokens(used_out)} of ~{fmt_tokens(budget_out)} output tokens used (threshold: {int(warn_pct)}%).",
        "warning",
        key,
    )]


def from_containers(servers_data: dict | None, rules: dict | None = None, seen: set[str] | None = None) -> list[Notice]:
    """Emit a `container_down` warning once per outage when a watched Docker container isn't running on an online server."""
    watched = {str(x).strip().lower() for x in ((rules or {}).get("watched_containers") or []) if str(x).strip()}
    if not watched or not isinstance(servers_data, dict):
        return []
    out: list[Notice] = []
    for srv in servers_data.get("servers") or []:
        if not isinstance(srv, dict) or not srv.get("online"):
            continue
        containers = srv.get("containers")
        if not isinstance(containers, list) or not containers:
            continue
        srv_label = str(srv.get("name") or srv.get("id") or "server")
        srv_id = str(srv.get("id") or srv_label).lower()
        for c in containers:
            if not isinstance(c, dict):
                continue
            name = str(c.get("name") or "").strip()
            if not name or name.lower() not in watched:
                continue
            state = str(c.get("state") or "").strip().lower()
            key = f"container_down:{srv_id}:{name.lower()}"
            if state == "running":
                if seen is not None:
                    seen.discard(key)
                continue
            if seen is not None:
                if key in seen:
                    continue
                seen.add(key)
            status = str(c.get("status") or state or "stopped").strip()
            out.append(Notice(
                "container_down",
                f"Container {name} is {state or 'stopped'}",
                f"On {srv_label} ({status}).",
                "warning",
                key,
            ))
    return out


def from_away_lines(lines: list[str], session: dict | None) -> list[Notice]:
    """away.jsonl: Away ended -> a summary (the session numbers come from snapshot.night_summary); answers ready."""
    out = []
    for line in lines:
        try:
            e = json.loads(line)
        except ValueError:
            continue
        if e.get("event") == "away-end":
            s = session or {}
            parts = [f"{s['done']} job{'s' if s.get('done') != 1 else ''} done"] if s.get("done") is not None else []
            if s.get("failed"):
                parts.append(f"{len(s['failed'])} failed")
            parts += s.get("chains") or []
            reason = e.get("reason") or ""
            out.append(Notice("away", "Away finished" + (f" ({reason})" if reason else ""),
                              ", ".join(parts) or f"after {e.get('minutes', '?')} min", "info", "away"))
        elif e.get("event") == "job-done" and str(e.get("job", "")).startswith("ask-"):
            out.append(Notice("answer", "Answer ready", f"{e['job'][4:]}: in 1Notebook\\Answers", "info", f"answer:{e['job']}"))
    return out


def from_chain_lines(lines: list[str]) -> list[Notice]:
    out = []
    for line in lines:
        m = RUN_RESULT.match(clean_log_line(line))
        if not m:
            continue
        name, word = m["name"].removesuffix(" request"), RUN_WORDS[m["status"]]
        if word == "failed":
            rest = clean_log_line(line)      # "Weekly digest.md: run 3 failed: model gone" -> "model gone"
            why = rest.split(" failed: ", 1)[1] if " failed: " in rest else ""
            out.append(Notice("chain_failed", f"Chain failed: {name}", why or "see the Chains card", "error", f"chain:{name}"))
        elif word == "finished":
            out.append(Notice("chain_done", f"Chain finished: {name}", "result in 1Notebook\\Chains\\Results", "info",
                              f"chain:{name}"))
    return out


class Notifier:
    def __init__(self, settings: dict, away_log: Path, chains_log: Path, clock=time.time, session_fn=None,
                 history_path: Path | None = None, rules: dict | None = None):
        self.settings = settings
        self.rules = rules
        self.clock = clock
        self.session_fn = session_fn     # the last Away session's numbers; asked only when an Away run ended
        self.away, self.chains = LogTail(away_log), LogTail(chains_log)
        self.last_sent: dict[str, float] = {}
        self.held: list[Notice] = []
        self.history_path = history_path
        self.history: list[dict] = []
        self.snoozed_until: dict[str, float] = {}
        self._next_id = 1
        if history_path is not None:
            self._load_history()

    def _load_history(self) -> None:
        if not self.history_path or not self.history_path.exists():
            return
        try:
            raw = json.loads(self.history_path.read_text(encoding="utf-8"))
            if isinstance(raw, dict):
                self.history = list(raw.get("items") or [])[-HISTORY_MAX:]
                self.snoozed_until = {str(k): float(v) for k, v in (raw.get("snoozed_until") or {}).items()}
                self._next_id = max((int(it.get("id", 0)) for it in self.history), default=0) + 1
        except (OSError, ValueError, TypeError):
            self.history = []
            self.snoozed_until = {}

    def _save_history(self) -> None:
        if not self.history_path:
            return
        try:
            from .paths import atomic_write_json
            atomic_write_json(self.history_path, {
                "version": 1,
                "items": self.history[-HISTORY_MAX:],
                "snoozed_until": self.snoozed_until,
            })
        except (OSError, TypeError, ValueError):
            from .swallow import note
            note("notify.save_history")

    def _record(self, n: Notice, now: float) -> None:
        entry = {
            "id": self._next_id,
            "at": now,
            "kind": n.kind,
            "level": n.level,
            "title": n.title,
            "text": n.text,
            "card_id": KIND_CARD.get(n.kind, "c-health"),
            "read": False,
        }
        self._next_id += 1
        self.history.append(entry)
        if len(self.history) > HISTORY_MAX:
            self.history = self.history[-HISTORY_MAX:]

    def alerts_payload(self) -> dict:
        now = self.clock()
        active_snoozes = {k: v for k, v in self.snoozed_until.items() if v > now}
        unread = sum(1 for it in self.history if not it.get("read"))
        return {
            "items": list(reversed(self.history)),
            "unread": unread,
            "snoozed_until": active_snoozes,
        }

    def mark_read(self, alert_id: int | None = None) -> int:
        changed = 0
        for it in self.history:
            if alert_id is None or it.get("id") == alert_id:
                if not it.get("read"):
                    it["read"] = True
                    changed += 1
        if changed:
            self._save_history()
        return changed

    def clear_history(self) -> None:
        self.history = []
        self._save_history()

    def snooze(self, kind: str, minutes: int) -> dict:
        kind = str(kind or "").strip()
        if not kind:
            return {"ok": False, "why": "Alert kind is required."}
        if kind == "crash":
            return {"ok": False, "why": "Crash alerts cannot be snoozed."}
        mins = max(1, min(1440, int(minutes)))
        until = self.clock() + mins * 60.0
        self.snoozed_until[kind] = until
        self._save_history()
        return {"ok": True, "why": f"Snoozed {kind} for {mins} min", "until": until}

    def _allowed(self, n: Notice, now: float) -> bool:
        s = {**DEFAULTS, **self.settings}
        if not s.get("enabled", True) or not s.get("kinds", {}).get(n.kind, True):
            return False
        if n.kind != "crash" and self.snoozed_until.get(n.kind, 0.0) > now:
            return False
        if in_quiet_hours(s.get("quiet", ""), datetime.fromtimestamp(now)) and n.kind != "crash":
            return False
        key = n.key or n.kind
        if now - self.last_sent.get(key, -1e9) < REPEAT_S:
            return False
        return True

    def check(self, prev, curr, busy: bool, extra: list[Notice] | None = None) -> list[Notice]:
        """Everything new since the last check that should be shown now. busy = a game / fullscreen app is in front:
        keep them for later and show one summary when it's over."""
        now = self.clock()
        away_lines = self.away.new_lines()
        session = self.session_fn() if self.session_fn and any('"away-end"' in ln for ln in away_lines) else None
        found = (from_snapshots(prev, curr, rules=self.rules) + from_away_lines(away_lines, session) + from_chain_lines(self.chains.new_lines())
                 + list(extra or []))
        fresh = [n for n in found if self._allowed(n, now)]
        for n in fresh:
            self.last_sent[n.key or n.kind] = now
            self._record(n, now)
        if fresh:
            self._save_history()
        if busy:
            self.held = (self.held + fresh)[-100:]
            return []
        if self.held:
            held, self.held = (self.held + fresh)[-100:], []
            if len(held) == 1:
                return held
            level = "error" if any(h.level == "error" for h in held) else "warning" if any(h.level == "warning" for h in held) else "info"
            seen_titles: dict[str, int] = {}
            for h in held:
                seen_titles[h.title] = seen_titles.get(h.title, 0) + 1
            summary_parts = [f"{t} ({cnt}×)" if cnt > 1 else t for t, cnt in seen_titles.items()]
            desc = " · ".join(summary_parts)[:250]
            if len(seen_titles) == len(held):
                title = f"While you were busy: {len(held)} things"
            else:
                title = f"While you were busy: {len(seen_titles)} thing{'s' if len(seen_titles) != 1 else ''} ({len(held)} events)"
            return [Notice("summary", title, desc, level, "summary")]
        return fresh
