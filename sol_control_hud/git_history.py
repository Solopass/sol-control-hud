"""What the Git tool did: one line per action in data/git-history.jsonl (git-ignored, this PC only). Shown by the
dashboard's "Git history" card. Read-only checks aren't logged, and a log that can't be written never stops an action."""
from __future__ import annotations

import functools
import json
import os
import re
import subprocess
import time
from contextlib import contextmanager
from datetime import datetime
from pathlib import Path
from typing import Callable, Iterator

from . import paths, swallow

try:
    import msvcrt
except ImportError:
    msvcrt = None

FILENAME = "git-history.jsonl"
KEEP = 5000
TRIM_AT = KEEP + 500       # rewriting the file for every line over KEEP would be wasteful
MAX_TEXT = 300
OK, BLOCKED, FAILED, WAITING = "ok", "blocked", "failed", "waiting"
in_window = False          # set by the Git Actions window: its clicks are nobody's agent, whoever started it
_NOTHING_DONE = ("nothing to push", "already up to date")
_REFUSED = ("stopped", "push blocked", "cannot ")


def log_path() -> Path:
    return paths.DATA_DIR / FILENAME


def _who() -> str:
    """Only what is certain: these programs set the variable for the commands they run."""
    if in_window:
        return "window"
    if os.environ.get("CLAUDECODE"):
        return "Claude"
    return "Gemini" if os.environ.get("GEMINI_CLI") else ""


def _clean(text: str) -> str:
    """One short line without passwords in URLs; hidden as a whole if it looks like it holds a key."""
    from . import workspace_hygiene as wh
    line = re.sub(r"://[^/@\s]+@", "://", " ".join(text.split()))
    if wh._secret_in(line, set()):
        return "(hidden: the text looked like it holds a key or token)"
    return line if len(line) <= MAX_TEXT else line[:MAX_TEXT - 1] + "…"


def _where(repo: Path) -> tuple[str, str]:
    from . import workspace_hygiene as wh
    out = []
    for args in (("rev-parse", "--abbrev-ref", "HEAD"), ("rev-parse", "--short", "HEAD")):
        try:
            res = wh._git(repo, *args, timeout=5.0)
            out.append(res.stdout.strip() if res.returncode == 0 else "")
        except (subprocess.TimeoutExpired, OSError):
            out.append("")
    return out[0], out[1]


def _why_failed(action: str, text: str) -> str:
    """The line that says why. Never a line a repo's own hook printed: a failing check quotes the code it checked."""
    lines = [ln.strip() for ln in text.splitlines() if ln.strip()]
    if action == "commit":
        known = ("error: pathspec", "fatal: ", "nothing to commit", "nothing added to commit", "no changes added",
                 "git ", "No files selected", "Commit message cannot")
        return next((ln for ln in lines if ln.startswith(known)), "not committed: refused by the repo's own checks or by Git")
    for wanted in ("[rejected]", "[remote rejected]", "fatal: ", "error: "):
        hit = next((ln for ln in lines if wanted in ln[:24]), "")
        if hit:
            return hit
    return lines[0] if len(lines) == 1 else f"{action} failed"


@contextmanager
def _lock(path: Path) -> Iterator[bool]:
    """True while no other process writes the log. After 2 s it gives up: False."""
    if msvcrt is None:
        yield True
        return
    with open(path.with_suffix(".lock"), "a+b") as fh:
        held = False
        for _ in range(40):
            try:
                fh.seek(0)
                msvcrt.locking(fh.fileno(), msvcrt.LK_NBLCK, 1)
                held = True
                break
            except OSError:
                time.sleep(0.05)
        try:
            yield held
        finally:
            if held:
                fh.seek(0)
                msvcrt.locking(fh.fileno(), msvcrt.LK_UNLCK, 1)


def record(action: str, repo: Path | None, result: str, text: str) -> None:
    try:
        branch, commit = _where(repo) if repo is not None and repo.is_dir() else ("", "")
        entry = {
            "at": datetime.now().astimezone().isoformat(timespec="seconds"),
            "repo": Path(os.path.abspath(repo)).name if repo is not None else "",
            "action": action, "result": result, "text": _clean(text),
            "branch": branch, "commit": commit, "who": _who(),
        }
        path = log_path()
        path.parent.mkdir(parents=True, exist_ok=True)
        with _lock(path) as held:
            with open(path, "a", encoding="utf-8", newline="\n") as fh:
                fh.write(json.dumps(entry, ensure_ascii=False) + "\n")
            if held:
                lines = path.read_text(encoding="utf-8", errors="replace").splitlines(keepends=True)
                if len(lines) > TRIM_AT:
                    paths.atomic_write_text(path, "".join(lines[-KEEP:]))
    except Exception:  # noqa: BLE001 - the action itself is done; its log line must not undo that
        swallow.note("git_history.record")


def logged(action: str) -> Callable:
    """For the tool's functions that take a repo first and return (ok, message)."""
    def wrap(fn: Callable) -> Callable:
        @functools.wraps(fn)
        def run(repo: Path, *args, **kwargs):
            try:
                ok, text = fn(repo, *args, **kwargs)
            except Exception as exc:
                record(action, repo, FAILED, f"{action} stopped by {type(exc).__name__}")
                raise
            low = text.lower()
            if not (ok and low.startswith(_NOTHING_DONE)):
                if ok or low.startswith(_REFUSED):
                    record(action, repo, OK if ok else BLOCKED, text.strip().split("\n")[0])
                else:
                    record(action, repo, FAILED, _why_failed(action, text))
            return ok, text
        return run
    return wrap


def read(limit: int = 300, repo: str = "", problems: bool = False) -> dict:
    """Newest first. `repos` lists every project in the log, for the filter."""
    try:
        lines = log_path().read_text(encoding="utf-8", errors="replace").splitlines()[-KEEP:]
    except FileNotFoundError:
        lines = []
    except OSError:
        swallow.note("git_history.read")
        lines = []
    entries = []
    for ln in reversed(lines):
        try:
            e = json.loads(ln)
        except ValueError:
            continue
        if isinstance(e, dict):
            entries.append(e)
    repos = sorted({str(e.get("repo") or "") for e in entries} - {""}, key=str.lower)
    hits = [e for e in entries if (not repo or e.get("repo") == repo) and (not problems or e.get("result") != OK)]
    return {"entries": hits[:max(1, min(limit, KEEP))], "total": len(hits), "repos": repos}
