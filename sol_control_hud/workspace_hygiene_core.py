"""Core types, formatters, repo discovery, and .gitignore helpers for SOL Workspace Hygiene."""
from __future__ import annotations

import os
import re
import subprocess
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path

from . import swallow

RunFn = Callable[..., int]


@dataclass(frozen=True)
class HygieneScript:
    id: str
    name: str
    category: str
    safety: str  # "READ-ONLY" or "CONFIRM"
    summary: str
    details: str
    fn: RunFn


def _fmt_bytes(size: int) -> str:
    value = float(size)
    for unit in ("B", "KB", "MB", "GB", "TB"):
        if value < 1024 or unit == "TB":
            return f"{value:.1f} {unit}" if unit != "B" else f"{int(value)} B"
        value /= 1024
    return f"{size} B"


def _letter_grade(score: int) -> str:
    if score >= 97:
        return "A+"
    if score >= 93:
        return "A"
    if score >= 90:
        return "A-"
    if score >= 87:
        return "B+"
    if score >= 83:
        return "B"
    if score >= 80:
        return "B-"
    if score >= 75:
        return "C+"
    if score >= 70:
        return "C"
    if score >= 60:
        return "D"
    return "F"


def _iter_project_dirs(workspace: Path) -> list[Path]:
    from . import workspace_hygiene as _wh
    if not workspace.is_dir():
        return []
    dirs: list[Path] = []
    for entry in sorted(workspace.iterdir(), key=lambda p: p.name.lower()):
        try:
            if not entry.is_dir():
                continue
        except OSError:
            continue
        if entry.name in _wh.SKIP_TOP_DIRS:
            continue
        dirs.append(entry)
    return dirs


def _has_git(folder: Path) -> tuple[bool, str]:
    git_path = folder / ".git"
    try:
        return git_path.exists(), ""
    except PermissionError:
        return False, "access_denied"
    except OSError as exc:
        return False, f"os_error: {exc}"


def _parse_branch_line(line: str) -> tuple[str, int, int]:
    """Parse `## main...origin/main [ahead 2, behind 1]` -> (branch, ahead, behind)."""
    ahead = 0
    behind = 0
    m_ahead = re.search(r"ahead (\d+)", line)
    m_behind = re.search(r"behind (\d+)", line)
    if m_ahead:
        ahead = int(m_ahead.group(1))
    if m_behind:
        behind = int(m_behind.group(1))
    return line.removeprefix("## ").strip(), ahead, behind


def _checkout_problem(repo: Path) -> str:
    from . import workspace_hygiene as _wh
    """"<label>: <what to do>" for a repo with commits but no index, where `git status` lists every file as deleted;
    "" for any other. Usually a clone whose files were never written to disk."""
    try:
        index = _wh._git(repo, "rev-parse", "--git-path", "index")
        if index.returncode != 0 or (repo / index.stdout.rstrip("\n")).exists():
            return ""
        head = _wh._git(repo, "ls-tree", "-r", "-z", "--name-only", "HEAD", timeout=60.0)
    except (subprocess.TimeoutExpired, OSError):
        return ""
    names = [n for n in head.stdout.split("\0") if n] if head.returncode == 0 else []
    if not names:
        return ""
    if any((repo / top).exists() for top in {n.split("/")[0] for n in names if not _wh.BAD_WINDOWS_NAME.search(n)}):
        # Not `git checkout`: it can overwrite edits.
        return "index missing: `git reset` in the repo rebuilds it and keeps your files."
    bad = next((n for n in names if _wh.BAD_WINDOWS_NAME.search(n)), "") if os.name == "nt" else ""
    if bad:
        return (f"not unpacked: Windows can't use the file name '{bad}', so Git stopped before writing any file. "
                "Nothing is lost, but don't force it: later commits would drop that file. Use WSL or GitHub for this repo.")
    return "not unpacked: nothing is lost, the files are in .git. `git checkout HEAD` in the repo unpacks them."


def _repo_status_snapshot(repo: Path) -> dict:
    from . import workspace_hygiene as _wh
    info: dict = {
        "name": repo.name,
        "path": repo,
        "has_remote": False,
        "remotes": [],
        "branch": "",
        "ahead": 0,
        "behind": 0,
        "dirty": 0,
        "not_unpacked": "",
        "error": "",
        "dubious": False,
        "access_denied": False,
    }
    try:
        st = _wh._git(repo, "status", "--short", "--branch")
    except subprocess.TimeoutExpired:
        info["error"] = "git status timed out"
        return info
    except OSError as exc:
        info["error"] = str(exc)
        return info

    if st.returncode != 0:
        err = (st.stderr or st.stdout or "git error").strip()
        info["error"] = err.splitlines()[0] if err else "git error"
        low = err.lower()
        info["dubious"] = "dubious ownership" in low
        info["access_denied"] = "permission denied" in low or "access is denied" in low
        return info

    lines = st.stdout.splitlines()
    if lines and lines[0].startswith("## "):
        info["branch"], info["ahead"], info["behind"] = _parse_branch_line(lines[0])
        lines = lines[1:]
    if any(ln.startswith("D ") for ln in lines):
        info["not_unpacked"] = _checkout_problem(repo)
    if info["not_unpacked"]:
        lines = [ln for ln in lines if not ln.startswith("D ")]
    info["dirty"] = sum(1 for ln in lines if ln.strip())

    try:
        rem = _wh._git(repo, "remote")
        if rem.returncode == 0:
            info["remotes"] = [r.strip() for r in rem.stdout.splitlines() if r.strip()]
            info["has_remote"] = bool(info["remotes"])
    except (subprocess.TimeoutExpired, OSError):
        swallow.note("workspace_hygiene._repo_status_snapshot")
    return info


def _detect_stacks(repo: Path) -> list[str]:
    stacks: list[str] = ["common"]
    if any((repo / f).exists() for f in ("pyproject.toml", "requirements.txt", "setup.py", "Pipfile")):
        stacks.append("python")
    elif any(repo.glob("*.py")):
        stacks.append("python")
    if (repo / "package.json").exists():
        stacks.append("node")
    if (repo / "Cargo.toml").exists():
        stacks.append("rust")
    if (repo / "go.mod").exists():
        stacks.append("go")
    if any(repo.glob("*.csproj")) or any(repo.glob("*.sln")):
        stacks.append("dotnet")
    return stacks


def _missing_gitignore_rules(repo: Path) -> tuple[list[str], list[str]]:
    from . import workspace_hygiene as _wh
    """Return (detected_stacks, missing_rules) without modifying the file."""
    stacks = _detect_stacks(repo)
    gi = repo / ".gitignore"
    existing: set[str] = set()
    if gi.is_file():
        try:
            for ln in gi.read_text(encoding="utf-8", errors="ignore").splitlines():
                s = ln.strip()
                if s and not s.startswith("#"):
                    existing.add(s)
        except OSError:
            pass  # hygiene: ok (optional .gitignore)
    needed: list[str] = []
    seen: set[str] = set()
    for st in stacks:
        for rule in _wh.STACK_GITIGNORE_RULES.get(st, ()):
            if rule in seen:
                continue
            seen.add(rule)
            alt = rule.rstrip("/")
            if rule not in existing and alt not in existing and (rule + "/") not in existing:
                needed.append(rule)
    return stacks, needed
