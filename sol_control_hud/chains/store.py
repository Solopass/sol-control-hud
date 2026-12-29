"""SQLite run history. A run is never left 'running' across restarts (the old HUD's zombie-session bug).

Since 2026-09-25 (chains, OBVLT plans\\LOCAL_AI_AUTOMATION_PLAN.md phase 1):
- every finished step (and every finished for_each item) is saved as it completes (`step_outputs`), so a run can resume;
- a run has an owner (pid + process start time + heartbeat). Recovery only touches runs whose owner process is gone,
  so starting one pipelines command never breaks another command's live run;
- cancel can come from another process (`request_cancel`); the owner sees it before its next step or item.
"""
from __future__ import annotations

import json
import os
import sqlite3
import threading
import time
from pathlib import Path

import psutil

SCHEMA = """
CREATE TABLE IF NOT EXISTS runs (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  workflow TEXT NOT NULL,
  status TEXT NOT NULL,            -- queued | running | succeeded | failed | cancelled | interrupted | needs_user | waiting
  inputs TEXT NOT NULL,
  outputs TEXT,
  error TEXT,
  created_at REAL NOT NULL,
  started_at REAL,
  finished_at REAL
);
CREATE TABLE IF NOT EXISTS events (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  run_id INTEGER NOT NULL REFERENCES runs(id),
  at REAL NOT NULL,
  step TEXT,
  kind TEXT NOT NULL,              -- run_started | step_started | attempt | step_succeeded | step_failed | escalated | run_finished | note | ...
  data TEXT
);
CREATE INDEX IF NOT EXISTS events_run ON events(run_id, id);
CREATE TABLE IF NOT EXISTS step_outputs (
  run_id INTEGER NOT NULL REFERENCES runs(id),
  step TEXT NOT NULL,
  item INTEGER NOT NULL,           -- -1 = the whole step; 0.. = one for_each item
  output TEXT NOT NULL,
  at REAL NOT NULL,
  PRIMARY KEY (run_id, step, item)
);
"""
# columns added after the first release (ALTER TABLE on open, so old databases keep working)
RUN_COLUMNS = {"owner_pid": "INTEGER", "owner_started": "REAL", "heartbeat": "REAL", "source": "TEXT",
               "cancel_requested": "INTEGER DEFAULT 0"}

ACTIVE = ("queued", "running")
RESUMABLE = ("interrupted", "waiting", "needs_user", "failed", "cancelled")
WHOLE = -1
MAX_STORED_OUTPUT_CHARS = 2_000_000


def _this_process() -> tuple[int, float]:
    return os.getpid(), psutil.Process().create_time()


def owner_alive(pid: int | None, started: float | None) -> bool:
    """Same pid AND same process start time (Windows reuses pids)."""
    if not pid:
        return False
    try:
        p = psutil.Process(int(pid))
        return started is None or abs(p.create_time() - float(started)) < 1.0
    except (psutil.NoSuchProcess, psutil.AccessDenied, ValueError):
        return False


class Store:
    def __init__(self, path: str | Path, auto_prune: bool = True):
        self.path = str(path)
        self._lock = threading.Lock()
        self._db = sqlite3.connect(self.path, check_same_thread=False, timeout=30)
        self._db.row_factory = sqlite3.Row
        with self._lock, self._db:
            self._db.execute("PRAGMA journal_mode=WAL")  # the chain runner and CLI commands share the file
            self._db.execute("PRAGMA busy_timeout=30000")
            self._db.executescript(SCHEMA)
            have = {r["name"] for r in self._db.execute("PRAGMA table_info(runs)")}
            for col, kind in RUN_COLUMNS.items():
                if col not in have:
                    self._db.execute(f"ALTER TABLE runs ADD COLUMN {col} {kind}")
        if auto_prune:
            try:
                self.prune()
            except Exception:
                from .. import swallow
                swallow.note("store.prune")

    def recover_after_restart(self) -> int:
        """Mark active runs whose owner process is gone as interrupted (resumable). Live runs of other processes are left alone."""
        now = time.time()
        with self._lock:
            rows = self._db.execute("SELECT id, owner_pid, owner_started FROM runs WHERE status IN (?, ?)", ACTIVE).fetchall()
        dead = [r["id"] for r in rows if not owner_alive(r["owner_pid"], r["owner_started"])]
        with self._lock, self._db:
            for rid in dead:
                self._db.execute(
                    "UPDATE runs SET status='interrupted', finished_at=?, error=COALESCE(error, 'process ended while the run was active') "
                    "WHERE id=?", (now, rid))
        return len(dead)

    def create_run(self, workflow: str, inputs: dict, source: str | None = None) -> int:
        with self._lock, self._db:
            cur = self._db.execute("INSERT INTO runs(workflow, status, inputs, created_at, source) VALUES (?, 'queued', ?, ?, ?)",
                                   (workflow, json.dumps(inputs), time.time(), source))
            return int(cur.lastrowid)

    def claim(self, run_id: int) -> None:
        """This process now owns the run (start or resume)."""
        pid, started = _this_process()
        with self._lock, self._db:
            self._db.execute("UPDATE runs SET owner_pid=?, owner_started=?, heartbeat=?, cancel_requested=0, "
                             "error=NULL, finished_at=NULL WHERE id=?", (pid, started, time.time(), run_id))

    def heartbeat(self, run_id: int) -> None:
        with self._lock, self._db:
            self._db.execute("UPDATE runs SET heartbeat=? WHERE id=?", (time.time(), run_id))

    def set_status(self, run_id: int, status: str, *, outputs: dict | None = None, error: str | None = None) -> None:
        now = time.time()
        fields = ["status=?"]
        values: list = [status]
        if status == "running":
            fields.append("started_at=COALESCE(started_at, ?)"); values.append(now)
        if status not in ACTIVE:
            fields.append("finished_at=?"); values.append(now)
        if outputs is not None:
            fields.append("outputs=?"); values.append(json.dumps(outputs))
        if error is not None:
            fields.append("error=?"); values.append(error)
        with self._lock, self._db:
            self._db.execute(f"UPDATE runs SET {', '.join(fields)} WHERE id=?", (*values, run_id))

    def event(self, run_id: int, kind: str, step: str | None = None, **data) -> None:
        with self._lock, self._db:
            self._db.execute("INSERT INTO events(run_id, at, step, kind, data) VALUES (?, ?, ?, ?, ?)",
                             (run_id, time.time(), step, kind, json.dumps(data, default=str)))
            self._db.execute("UPDATE runs SET heartbeat=? WHERE id=?", (time.time(), run_id))

    # ---- per-step outputs (resume)
    def save_output(self, run_id: int, step: str, output, item: int = WHOLE) -> None:
        payload = json.dumps(output)
        if len(payload) > MAX_STORED_OUTPUT_CHARS:
            # Prevent multi-megabyte tool payloads from bloating runs.sqlite
            truncated_output = (
                output[:MAX_STORED_OUTPUT_CHARS] + f"\n... [truncated {len(payload) - MAX_STORED_OUTPUT_CHARS} chars for storage]"
                if isinstance(output, str) else {
                    "_truncated": True,
                    "reason": f"output exceeded {MAX_STORED_OUTPUT_CHARS} chars for SQLite persistence",
                    "preview": payload[:10000],
                }
            )
            payload = json.dumps(truncated_output)
        with self._lock, self._db:
            self._db.execute("INSERT OR REPLACE INTO step_outputs(run_id, step, item, output, at) VALUES (?, ?, ?, ?, ?)",
                             (run_id, step, item, payload, time.time()))

    def prune(self, max_age_days: int = 14, keep_latest: int = 50) -> int:
        """Prune old completed/interrupted runs to keep database small and fast."""
        cutoff = time.time() - (max_age_days * 86400)
        with self._lock, self._db:
            rows = self._db.execute(
                """
                SELECT id FROM runs 
                WHERE status NOT IN ('queued', 'running') 
                  AND created_at < ? 
                  AND id NOT IN (SELECT id FROM runs ORDER BY id DESC LIMIT ?)
                """, (cutoff, keep_latest)
            ).fetchall()
            ids = [r[0] for r in rows]
            if ids:
                qmarks = ",".join("?" for _ in ids)
                self._db.execute(f"DELETE FROM step_outputs WHERE run_id IN ({qmarks})", ids)
                self._db.execute(f"DELETE FROM events WHERE run_id IN ({qmarks})", ids)
                self._db.execute(f"DELETE FROM runs WHERE id IN ({qmarks})", ids)
            return len(ids)

    def close(self) -> None:
        with self._lock:
            self._db.close()

    def vacuum(self) -> None:
        """Reclaim unallocated SQLite space."""
        with self._lock:
            self._db.execute("VACUUM")

    def saved_outputs(self, run_id: int) -> dict[str, dict[int, object]]:
        """{step: {item: output}}; item -1 is the whole step."""
        out: dict[str, dict[int, object]] = {}
        with self._lock:
            rows = self._db.execute("SELECT step, item, output FROM step_outputs WHERE run_id=?", (run_id,)).fetchall()
        for r in rows:
            out.setdefault(r["step"], {})[r["item"]] = json.loads(r["output"])
        return out

    def forget_outputs(self, run_id: int, steps: list[str]) -> None:
        """Drop saved outputs (e.g. the steps after an edited step, so they run again)."""
        with self._lock, self._db:
            self._db.executemany("DELETE FROM step_outputs WHERE run_id=? AND step=?", [(run_id, s) for s in steps])

    def set_inputs(self, run_id: int, inputs: dict) -> None:
        with self._lock, self._db:
            self._db.execute("UPDATE runs SET inputs=? WHERE id=?", (json.dumps(inputs), run_id))

    def latest_run(self, source: str) -> dict | None:
        """The newest run started from this workflow file / chain note."""
        with self._lock:
            row = self._db.execute("SELECT * FROM runs WHERE source=? ORDER BY id DESC LIMIT 1", (source,)).fetchone()
        return dict(row) if row else None

    # ---- cancel from any process
    def request_cancel(self, run_id: int) -> None:
        with self._lock, self._db:
            self._db.execute("UPDATE runs SET cancel_requested=1 WHERE id=?", (run_id,))

    def cancel_requested(self, run_id: int) -> bool:
        with self._lock:
            row = self._db.execute("SELECT cancel_requested FROM runs WHERE id=?", (run_id,)).fetchone()
        return bool(row and row["cancel_requested"])

    def run(self, run_id: int) -> dict | None:
        with self._lock:
            row = self._db.execute("SELECT * FROM runs WHERE id=?", (run_id,)).fetchone()
        return dict(row) if row else None

    def events(self, run_id: int, after_id: int = 0) -> list[dict]:
        with self._lock:
            rows = self._db.execute("SELECT * FROM events WHERE run_id=? AND id>? ORDER BY id", (run_id, after_id)).fetchall()
        return [{**dict(r), "data": json.loads(r["data"] or "{}")} for r in rows]

    def _build_run_with_steps(self, rd: dict) -> dict:
        rid = rd["id"]
        evs = self.events(rid)
        saved = self.saved_outputs(rid)
        step_order: list[str] = []
        step_map: dict[str, dict] = {}

        def _ensure(step_name: str) -> dict:
            if step_name not in step_map:
                step_order.append(step_name)
                step_map[step_name] = {
                    "step_idx": len(step_order) - 1,
                    "name": step_name,
                    "model": None,
                    "started_at": None,
                    "duration_s": None,
                    "prompt_tokens": None,
                    "completion_tokens": None,
                    "check_ok": None,
                    "error": None,
                    "output_preview": "",
                    "status": "pending",
                }
            return step_map[step_name]

        for e in evs:
            sname = e.get("step")
            if not sname:
                continue
            d = e.get("data") or {}
            st = _ensure(sname)
            kind = e.get("kind")
            if kind == "step_started":
                st["started_at"] = e.get("at")
                st["status"] = "running"
                if d.get("model"):
                    st["model"] = d["model"]
            elif kind == "attempt":
                if d.get("model"):
                    st["model"] = d["model"]
                if d.get("prompt_tokens") is not None:
                    st["prompt_tokens"] = d["prompt_tokens"]
                if d.get("completion_tokens") is not None:
                    st["completion_tokens"] = d["completion_tokens"]
            elif kind == "step_succeeded":
                st["status"] = "succeeded"
                st["check_ok"] = True
                if st["started_at"] is not None:
                    st["duration_s"] = round(max(0.0, e["at"] - st["started_at"]), 2)
            elif kind == "step_failed":
                st["status"] = "failed"
                st["check_ok"] = False
                st["error"] = str(d.get("error") or d.get("reason") or "")[:300]
                if st["started_at"] is not None:
                    st["duration_s"] = round(max(0.0, e["at"] - st["started_at"]), 2)

        for sname, items in saved.items():
            st = _ensure(sname)
            val = items.get(WHOLE)
            if val is None and items:
                val = next(iter(items.values()))
            if val is not None:
                txt = val if isinstance(val, str) else json.dumps(val, ensure_ascii=False)
                st["output_preview"] = txt[:240]
                if st["status"] == "pending":
                    st["status"] = "succeeded"

        dur = None
        if rd.get("started_at") and rd.get("finished_at"):
            dur = round(max(0.0, rd["finished_at"] - rd["started_at"]), 2)
        return {
            "id": rid,
            "workflow": rd.get("workflow"),
            "source": rd.get("source"),
            "status": rd.get("status"),
            "error": rd.get("error"),
            "created_at": rd.get("created_at"),
            "started_at": rd.get("started_at"),
            "finished_at": rd.get("finished_at"),
            "duration_s": dur,
            "steps": [step_map[n] for n in step_order],
        }

    def recent_runs_with_steps(self, workflow: str | None = None, limit: int = 15) -> list[dict]:
        """Return recent runs enriched with per-step timeline telemetry derived from events + step_outputs."""
        lim = max(1, min(100, int(limit)))
        with self._lock:
            if workflow:
                runs = self._db.execute(
                    "SELECT * FROM runs WHERE workflow=? OR source LIKE ? ORDER BY id DESC LIMIT ?",
                    (workflow, f"%{workflow}%", lim),
                ).fetchall()
            else:
                runs = self._db.execute("SELECT * FROM runs ORDER BY id DESC LIMIT ?", (lim,)).fetchall()
        return [self._build_run_with_steps(dict(r)) for r in runs]

    def prepare_rerun_from_step(self, run_id: int, step_idx: int) -> dict:
        """Keep outputs for steps < step_idx, drop outputs for steps >= step_idx, and re-queue the run."""
        rid = int(run_id)
        with self._lock:
            row = self._db.execute("SELECT * FROM runs WHERE id=?", (rid,)).fetchone()
        if row is None:
            return {"ok": False, "why": f"run {rid} not found"}
        rd = dict(row)
        if rd.get("status") == "running":
            return {"ok": False, "why": f"run {rid} is currently running"}
        target = self._build_run_with_steps(rd)
        ordered = [s["name"] for s in target["steps"]]
        if not ordered:
            return {"ok": False, "why": f"run {rid} has no recorded steps"}
        idx = max(0, min(int(step_idx), len(ordered) - 1))
        kept = ordered[:idx]
        dropped = ordered[idx:]
        self.forget_outputs(rid, dropped)
        self.set_status(rid, "queued")
        self.event(rid, "note", dropped[0], note=f"rerun requested from step {idx} ({dropped[0]})")
        return {"ok": True, "run_id": rid, "kept_steps": kept, "dropped_steps": dropped}
