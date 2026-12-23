"""Workspace Backup & Git Hygiene CLI + Tkinter GUI menu.

Launch GUI:
    python -m sol_control_hud.workspace_hygiene

Launch interactive CLI:
    python -m sol_control_hud.workspace_hygiene --cli

Run one check directly:
    python -m sol_control_hud.workspace_hygiene --run git_health --workspace D:\\Workspace
    python -m sol_control_hud.workspace_hygiene --run hygiene_score --format json

Fetch every remote first, so ahead/behind counts are current, and save the report:
    python -m sol_control_hud.workspace_hygiene --save-report --fetch

Safety model:
- Read-only checks never modify files, git index, or remotes.
- Confirm-gated fixes (`CONFIRM`) always preview changes first and require
  explicit user confirmation (GUI dialog or `--apply` in CLI).
- Never runs `git add -A`, never deletes files, and never pushes blindly.
"""
from __future__ import annotations

import argparse
import hashlib
from concurrent.futures import ThreadPoolExecutor
import json
import os
import queue
import re
import subprocess
import sys
import threading
import time
from collections import Counter
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Callable

import psutil

from . import git_history, git_policy, paths, swallow

DEFAULT_WORKSPACE = Path(os.environ.get("SOL_WORKSPACE_DIR") or r"D:\Workspace")
ALLOWLIST_FILENAME = "hygiene-ignore.json"
ALL_AUDIT_IDS = (
    "hygiene_score",
    "git_health",
    "pre_push_scan",
    "history_forensics",
    "ai_docs_audit",
    "gitignore_audit",
    "backup_status",
)

SKIP_TOP_DIRS = frozenset({
    ".git",
    ".claude",
    ".pytest_cache",
    "__pycache__",
    "$RECYCLE.BIN",
    "System Volume Information",
})

SKIP_WALK_DIRS = frozenset({
    ".git",
    "node_modules",
    ".venv",
    "venv",
    "__pycache__",
    ".pytest_cache",
    ".mypy_cache",
    ".ruff_cache",
    "dist",
    "build",
    "target",
})

AI_DOC_NAMES = (
    "AGENTS.md",
    "CLAUDE.md",
    "CLAUDE.local.md",
    "GEMINI.md",
    ".cursorrules",
    ".windsurfrules",
    ".github/copilot-instructions.md",
)

SUSPICIOUS_NAME_PATTERNS = (
    re.compile(r"(^|/)(\.env($|\.(?!example$|sample$|template$))|[^/]+\.env$)", re.IGNORECASE),
    re.compile(r"\.(pem|key|pfx|p12|kdbx|jks|keystore)$", re.IGNORECASE),
    re.compile(r"(^|/)(id_rsa|id_ed25519|id_ecdsa|id_dsa)$", re.IGNORECASE),
    re.compile(r"(^|/)(credentials|secrets?)\.(json|ya?ml|toml|ini|txt)$", re.IGNORECASE),
    re.compile(r"\.bak$", re.IGNORECASE),
)

SECRET_CONTENT_PATTERNS = (
    ("OpenAI/API key", re.compile(r"\bsk-[A-Za-z0-9_\-]{20,}\b")),
    ("GitHub token", re.compile(r"\b(ghp|gho|ghu|ghs|ghr)_[A-Za-z0-9]{30,}\b")),
    ("GitHub fine-grained token", re.compile(r"\bgithub_pat_[A-Za-z0-9_]{22,}\b")),
    ("AWS access key", re.compile(r"\bAKIA[0-9A-Z]{16}\b")),
    ("Google API key", re.compile(r"\bAIza[0-9A-Za-z_\-]{35}\b")),
    ("Slack token", re.compile(r"\bxox[baprs]-[A-Za-z0-9\-]{10,}\b")),
    ("Private key block", re.compile(r"-----BEGIN (?:RSA |EC |OPENSSH |DSA )?PRIVATE KEY-----")),
)
_COMBINED_SECRET_RX = re.compile("|".join(f"(?:{rx.pattern})" for _lbl, rx in SECRET_CONTENT_PATTERNS))

# Stack-aware .gitignore recommendations (inspired by repo-hygiene-cli)
STACK_GITIGNORE_RULES: dict[str, list[str]] = {
    "common": [".env", ".env.*", "!.env.example", "*.pem", "*.key", "*.bak", "*.log", ".DS_Store", "Thumbs.db"],
    "python": ["__pycache__/", "*.py[cod]", ".venv/", "venv/", ".pytest_cache/", ".mypy_cache/", ".ruff_cache/"],
    "node": ["node_modules/", "dist/", "build/", ".next/", "coverage/", "npm-debug.log*"],
    "rust": ["target/"],
    "go": ["bin/", "*.test", "*.out"],
    "dotnet": ["bin/", "obj/", "*.user", "*.suo"],
}

BINARY_SUFFIXES = frozenset({
    ".png", ".jpg", ".jpeg", ".gif", ".webp", ".ico", ".pdf",
    ".zip", ".tar", ".gz", ".7z", ".exe", ".dll", ".lib", ".so",
    ".bin", ".wav", ".mp3", ".mp4", ".mkv", ".woff", ".woff2", ".ttf",
})

EmitFn = Callable[[str, str], None]
ConfirmFn = Callable[[str], bool]  # asked with the reason for a refusal; True goes on anyway
RunFn = Callable[[Path, EmitFn, threading.Event, bool], int]

_NO_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0)

GIT_FOR_WINDOWS = Path(os.environ.get("ProgramFiles") or r"C:\Program Files") / "Git" / "cmd"
COMMIT_TIMEOUT_S = 900.0  # pre-commit hooks may run a whole test suite (this repo's takes about 2.5 min)
FETCH_TIMEOUT_S = 45.0
HISTORY_SCAN_TIMEOUT_S = 180.0


@dataclass(frozen=True)
class HygieneScript:
    id: str
    name: str
    category: str
    safety: str  # "READ-ONLY" or "CONFIRM"
    summary: str
    details: str
    fn: RunFn


# A commit or push is stopped when it deletes at least this many files and at least half of the project.
MASS_DELETE_MIN = 20
BAD_WINDOWS_NAME = re.compile(r'[:*?"<>|\\]|[. ](/|$)|(^|/)(con|prn|aux|nul|com[1-9]|lpt[1-9])(\.[^/]*)?(/|$)', re.IGNORECASE)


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


def _git(repo: Path, *args: str, timeout: float = 12.0) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        ["git", "--no-optional-locks", "-C", str(repo), *args],
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=timeout,
        creationflags=_NO_WINDOW,
    )


def _kill_tree(proc: subprocess.Popen) -> None:
    """End a process and its children (on Windows `git` may be a wrapper around the real git.exe)."""
    if os.name == "nt":
        subprocess.run(["taskkill", "/PID", str(proc.pid), "/T", "/F"], capture_output=True, creationflags=_NO_WINDOW)
    proc.kill()


def _git_slow(repo: Path, *args: str, timeout: float) -> subprocess.CompletedProcess[str]:
    """Like `_git`, for commands that run hooks or use the network. On timeout it ends the whole process tree:
    killing only git leaves its hook (a test run, say) working on and holding the output pipes open."""
    env = {**os.environ, "GIT_TERMINAL_PROMPT": "0", "GCM_INTERACTIVE": "never"}
    cmd = ["git", "-C", str(repo), *args]
    proc = subprocess.Popen(
        cmd, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
        text=True, encoding="utf-8", errors="replace", env=env, creationflags=_NO_WINDOW,
    )
    try:
        out, err = proc.communicate(timeout=timeout)
    except subprocess.TimeoutExpired:
        _kill_tree(proc)
        try:
            proc.communicate(timeout=5.0)
        except subprocess.TimeoutExpired:
            swallow.note("workspace_hygiene._git_slow")
        raise
    return subprocess.CompletedProcess(cmd, proc.returncode, out, err)


def _iter_project_dirs(workspace: Path) -> list[Path]:
    if not workspace.is_dir():
        return []
    dirs: list[Path] = []
    for entry in sorted(workspace.iterdir(), key=lambda p: p.name.lower()):
        try:
            if not entry.is_dir():
                continue
        except OSError:
            continue
        if entry.name in SKIP_TOP_DIRS:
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
    """"<label>: <what to do>" for a repo with commits but no index, where `git status` lists every file as deleted;
    "" for any other. Usually a clone whose files were never written to disk."""
    try:
        index = _git(repo, "rev-parse", "--git-path", "index")
        if index.returncode != 0 or (repo / index.stdout.rstrip("\n")).exists():
            return ""
        head = _git(repo, "ls-tree", "-r", "-z", "--name-only", "HEAD", timeout=60.0)
    except (subprocess.TimeoutExpired, OSError):
        return ""
    names = [n for n in head.stdout.split("\0") if n] if head.returncode == 0 else []
    if not names:
        return ""
    if any((repo / top).exists() for top in {n.split("/")[0] for n in names if not BAD_WINDOWS_NAME.search(n)}):
        # Not `git checkout`: it can overwrite edits.
        return "index missing: `git reset` in the repo rebuilds it and keeps your files."
    bad = next((n for n in names if BAD_WINDOWS_NAME.search(n)), "") if os.name == "nt" else ""
    if bad:
        return (f"not unpacked: Windows can't use the file name '{bad}', so Git stopped before writing any file. "
                "Nothing is lost, but don't force it: later commits would drop that file. Use WSL or GitHub for this repo.")
    return "not unpacked: nothing is lost, the files are in .git. `git checkout HEAD` in the repo unpacks them."


def _repo_status_snapshot(repo: Path) -> dict:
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
        st = _git(repo, "status", "--short", "--branch")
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
        rem = _git(repo, "remote")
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
            pass
    needed: list[str] = []
    seen: set[str] = set()
    for st in stacks:
        for rule in STACK_GITIGNORE_RULES.get(st, ()):
            if rule in seen:
                continue
            seen.add(rule)
            alt = rule.rstrip("/")
            if rule not in existing and alt not in existing and (rule + "/") not in existing:
                needed.append(rule)
    return stacks, needed


def allowlist_path() -> Path:
    return paths.DATA_DIR / ALLOWLIST_FILENAME


def load_allowlist(config_path: Path | None = None) -> dict[str, set[str]]:
    """Load optional git-ignored hygiene allowlist from data/hygiene-ignore.json."""
    target = config_path or allowlist_path()
    empty: dict[str, set[str]] = {
        "ignore_repos": set(),
        "ignore_local_only": set(),
        "ignore_risky_files": set(),
        "ignore_ai_docs": set(),
        "ignore_secrets_sha256": set(),
    }
    if not target.is_file():
        return empty
    try:
        raw = json.loads(target.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        swallow.note("workspace_hygiene.load_allowlist")
        return empty
    if not isinstance(raw, dict):
        return empty
    for key in empty:
        vals = raw.get(key)
        if isinstance(vals, list):
            if key == "ignore_secrets_sha256":
                empty[key] = {str(v).strip().lower() for v in vals if str(v).strip()}
            else:
                empty[key] = {str(v).strip().replace("\\", "/") for v in vals if str(v).strip()}
    return empty


def _secret_in(text: str, allowed: set[str]) -> str:
    """The label of the first secret in `text`, or "". `allowed` holds SHA-256 hashes of exact values that are known
    fakes (`ignore_secrets_sha256`), so the list itself never contains one; any other value still counts."""
    for label, rx in SECRET_CONTENT_PATTERNS:
        for m in rx.finditer(text):
            if not allowed or hashlib.sha256(m[0].encode()).hexdigest() not in allowed:
                return label
    return ""


def init_allowlist_file(config_path: Path | None = None) -> tuple[Path, bool]:
    """Create a starter git-ignored hygiene-ignore.json if missing. Returns (path, created)."""
    target = config_path or allowlist_path()
    if target.exists():
        return target, False
    target.parent.mkdir(parents=True, exist_ok=True)
    template = {
        "ignore_repos": [],
        "ignore_local_only": [],
        "ignore_risky_files": [],
        "ignore_ai_docs": [],
        "ignore_secrets_sha256": [],
    }
    target.write_text(json.dumps(template, indent=2) + "\n", encoding="utf-8")
    return target, True


def _compute_hygiene_data(
    workspace: Path,
    stop: threading.Event | None = None,
    allowlist: dict[str, set[str]] | None = None,
) -> dict:
    """Gather structured workspace hygiene metrics for scoring & report export."""
    al = allowlist if allowlist is not None else load_allowlist()
    dirs = _iter_project_dirs(workspace)
    summary: dict = {
        "workspace": str(workspace),
        "generated_at": datetime.now().isoformat(timespec="seconds"),
        "fetched_at": None,  # set by --fetch; without it ahead/behind only know what the last fetch saw
        "fetch_failed": [],
        "total_folders": len(dirs),
        "repos_with_remote": 0,
        "local_only": [],
        "no_git": [],
        "dirty": [],
        "not_unpacked": [],  # clones whose files were never written to disk; not counted as dirty
        "ahead": [],
        "not_on_main": [],  # ahead of main on purpose (git_policy): saved on the work branch, or set to never push
        "behind": [],
        "dubious": [],
        "access_denied": [],
        "missing_gitignore": [],
        "bloated_ai_docs": [],
        "risky_tracked_files": [],
        "ignored_count": 0,
        "score": 100,
        "grade": "A+",
        "deductions": [],
    }
    if not dirs:
        summary["score"] = 0
        summary["grade"] = "F"
        summary["deductions"].append("Workspace folder not found or empty (-100)")
        return summary

    policy = git_policy.load()

    def _parked_where(folder: Path) -> str:
        mode = git_policy.mode_for(folder, workspace, policy)
        if mode == "never":
            return "set to never push"
        ref = f"refs/remotes/origin/{policy['work_branch']}"
        if mode == "branch" and _git(folder, "merge-base", "--is-ancestor", "HEAD", ref).returncode == 0:
            return f"saved on origin/{policy['work_branch']}"
        return ""

    def _inspect_scorecard_folder(folder: Path) -> dict:
        if stop and stop.is_set():
            return {"kind": "stopped"}
        if folder.name in al["ignore_repos"]:
            return {"kind": "ignored_repo"}
        has_git, git_err = _has_git(folder)
        if git_err == "access_denied":
            return {"kind": "access_denied", "name": folder.name}
        if not has_git:
            return {"kind": "no_git", "name": folder.name}

        info = _repo_status_snapshot(folder)
        if info["dubious"]:
            return {"kind": "dubious", "name": folder.name}
        if info["access_denied"]:
            return {"kind": "access_denied", "name": folder.name}
        if info["error"]:
            return {"kind": "error", "name": folder.name}

        res: dict = {
            "kind": "ok",
            "name": folder.name,
            "has_remote": info["has_remote"],
            "ignored_local_only": not info["has_remote"] and folder.name in al["ignore_local_only"],
            "dirty": info["dirty"],
            "not_unpacked": info["not_unpacked"],
            "ahead": info["ahead"],
            "parked": _parked_where(folder) if info["ahead"] else "",
            "behind": info["behind"],
            "branch": info["branch"],
            "missing_gitignore": not info["not_unpacked"] and not (folder / ".gitignore").is_file(),
            "risky": [],
            "ignored_risky": 0,
        }
        ls = _git(folder, "ls-files")
        if ls.returncode == 0:
            for rel in ls.stdout.splitlines():
                rp = rel.replace("\\", "/")
                key = f"{folder.name}/{rp}"
                if any(p.search(rp) for p in SUSPICIOUS_NAME_PATTERNS):
                    if key in al["ignore_risky_files"]:
                        res["ignored_risky"] += 1
                        continue
                    res["risky"].append(key)
                    if len(res["risky"]) >= 30:
                        break
        return res

    if len(dirs) <= 1:
        inspected = [_inspect_scorecard_folder(f) for f in dirs]
    else:
        with ThreadPoolExecutor(max_workers=min(8, len(dirs))) as pool:
            inspected = list(pool.map(_inspect_scorecard_folder, dirs))

    for item in inspected:
        kind = item["kind"]
        if kind == "stopped":
            break
        if kind == "ignored_repo":
            summary["ignored_count"] += 1
        elif kind == "access_denied":
            summary["access_denied"].append(item["name"])
        elif kind == "no_git":
            summary["no_git"].append(item["name"])
        elif kind == "dubious":
            summary["dubious"].append(item["name"])
        elif kind == "ok":
            name = item["name"]
            if item["has_remote"]:
                summary["repos_with_remote"] += 1
            elif item["ignored_local_only"]:
                summary["ignored_count"] += 1
            else:
                summary["local_only"].append(name)
            if item["dirty"]:
                summary["dirty"].append({"repo": name, "count": item["dirty"]})
            if item["not_unpacked"]:
                summary["not_unpacked"].append({"repo": name, "why": item["not_unpacked"]})
            if item["parked"]:
                summary["not_on_main"].append({"repo": name, "count": item["ahead"], "where": item["parked"]})
            elif item["ahead"]:
                summary["ahead"].append({"repo": name, "count": item["ahead"], "branch": item["branch"]})
            if item["behind"]:
                summary["behind"].append({"repo": name, "count": item["behind"], "branch": item["branch"]})
            if item["missing_gitignore"]:
                summary["missing_gitignore"].append(name)
            summary["ignored_count"] += item["ignored_risky"]
            for key in item["risky"]:
                if len(summary["risky_tracked_files"]) < 30:
                    summary["risky_tracked_files"].append(key)

    # AI instruction docs (root + projects)
    doc_paths: list[Path] = [workspace / n for n in AI_DOC_NAMES if (workspace / n).is_file()]
    for folder in dirs:
        if folder.name in al["ignore_repos"]:
            continue
        for n in AI_DOC_NAMES:
            p = folder / n
            try:
                if p.is_file():
                    doc_paths.append(p)
            except OSError:
                continue
    for p in doc_paths:
        try:
            rel_doc = str(p.relative_to(workspace)).replace("\\", "/")
            if rel_doc in al["ignore_ai_docs"]:
                summary["ignored_count"] += 1
                continue
            data = p.read_bytes()
            lines = data.count(b"\n") + (1 if data and not data.endswith(b"\n") else 0)
            if len(data) >= 12 * 1024 or lines >= 200:
                summary["bloated_ai_docs"].append({
                    "file": rel_doc,
                    "bytes": len(data),
                    "lines": lines,
                })
        except OSError:
            continue

    # Score (0-100, transparent deductions)
    score = 100
    deductions: list[str] = []

    def penalize(pts: int, reason: str) -> None:
        nonlocal score
        if pts <= 0:
            return
        score -= pts
        deductions.append(f"{reason} (-{pts})")

    if summary["risky_tracked_files"]:
        penalize(min(25, len(summary["risky_tracked_files"]) * 3), f"{len(summary['risky_tracked_files'])} risky tracked file(s)")
    if summary["dubious"]:
        penalize(min(15, len(summary["dubious"]) * 5), f"{len(summary['dubious'])} SID/dubious-ownership repo(s)")
    if summary["access_denied"]:
        penalize(min(10, len(summary["access_denied"]) * 5), f"{len(summary['access_denied'])} access-denied .git folder(s)")
    if summary["local_only"]:
        penalize(min(15, len(summary["local_only"]) * 2), f"{len(summary['local_only'])} local-only Git repo(s)")
    if summary["ahead"]:
        penalize(min(12, len(summary["ahead"]) * 2), f"{len(summary['ahead'])} repo(s) ahead of remote")
    if summary["missing_gitignore"]:
        penalize(min(10, len(summary["missing_gitignore"]) * 2), f"{len(summary['missing_gitignore'])} repo(s) missing .gitignore")
    if summary["bloated_ai_docs"]:
        penalize(min(8, len(summary["bloated_ai_docs"]) * 2), f"{len(summary['bloated_ai_docs'])} oversized AI instruction doc(s)")

    summary["score"] = max(0, score)
    summary["grade"] = _letter_grade(summary["score"])
    summary["deductions"] = deductions
    return summary


def fetch_all_remotes(workspace: Path) -> dict:
    """`git fetch` in every repo with a remote (updates remote-tracking refs only, never files or branches)."""
    ignored = load_allowlist()["ignore_repos"]

    def _fetch_one(folder: Path) -> str | None:
        if folder.name in ignored or not _has_git(folder)[0]:
            return None
        try:
            rem = _git(folder, "remote")
            if rem.returncode == 0 and not rem.stdout.strip():
                return None
            res = _git_slow(folder, "fetch", "--quiet", "--no-recurse-submodules", timeout=FETCH_TIMEOUT_S)
        except (subprocess.TimeoutExpired, OSError):
            return folder.name
        return folder.name if res.returncode != 0 else None

    with ThreadPoolExecutor(max_workers=8) as pool:
        failed = [name for name in pool.map(_fetch_one, _iter_project_dirs(workspace)) if name]
    return {"fetched_at": datetime.now().isoformat(timespec="seconds"), "fetch_failed": failed}


def format_markdown_report(data: dict) -> str:
    lines = [
        f"# Workspace Hygiene Report — `{data['workspace']}`",
        "",
        f"- **Generated:** {data['generated_at']}",
        f"- **Remotes fetched:** {data.get('fetched_at') or 'no (ahead/behind as of the last fetch)'}",
        f"- **Hygiene Score:** **{data['score']}/100 ({data['grade']})**",
        f"- **Folders:** {data['total_folders']} total | {data['repos_with_remote']} w/ remote | {len(data['local_only'])} local-only | {len(data['no_git'])} no-`.git`",
        "",
    ]
    if data["deductions"]:
        lines.append("## Score Deductions")
        for d in data["deductions"]:
            lines.append(f"- {d}")
        lines.append("")
    if data.get("fetch_failed"):
        lines.append("## Fetch Failed (ahead/behind may be old)")
        lines.append(", ".join(f"`{r}`" for r in data["fetch_failed"]))
        lines.append("")
    if data["ahead"]:
        lines.append("## Ahead of Remote")
        for item in data["ahead"]:
            lines.append(f"- `{item['repo']}` (+{item['count']} — `{item['branch']}`)")
        lines.append("")
    if data.get("not_on_main"):
        lines.append("## Not on main yet (by setting)")
        for item in data["not_on_main"]:
            lines.append(f"- `{item['repo']}` (+{item['count']}, {item['where']})")
        lines.append("")
    if data.get("not_unpacked"):
        lines.append("## Files Not Unpacked")
        for item in data["not_unpacked"]:
            lines.append(f"- `{item['repo']}`: {item['why']}")
        lines.append("")
    if data["local_only"]:
        lines.append("## Local-Only Git Repos")
        lines.append(", ".join(f"`{r}`" for r in data["local_only"]))
        lines.append("")
    if data["dubious"]:
        lines.append("## Dubious Ownership (SID Mismatch)")
        lines.append(", ".join(f"`{r}`" for r in data["dubious"]))
        lines.append("")
    if data["missing_gitignore"]:
        lines.append("## Missing `.gitignore`")
        lines.append(", ".join(f"`{r}`" for r in data["missing_gitignore"]))
        lines.append("")
    if data["bloated_ai_docs"]:
        lines.append("## Oversized AI Instruction Docs (>12 KB / >200 lines)")
        for doc in data["bloated_ai_docs"]:
            lines.append(f"- `{doc['file']}` — {_fmt_bytes(doc['bytes'])}, {doc['lines']} lines")
        lines.append("")
    if data["risky_tracked_files"]:
        lines.append("## Risky Tracked Filenames")
        for f in data["risky_tracked_files"]:
            lines.append(f"- `{f}`")
        lines.append("")
    return "\n".join(lines).rstrip() + "\n"


def run_hygiene_score(workspace: Path, emit: EmitFn, stop: threading.Event, apply: bool = False) -> int:
    _ = apply
    emit(f"=== Workspace Hygiene Scorecard: {workspace} ===", "header")
    data = _compute_hygiene_data(workspace, stop)
    if stop.is_set():
        emit("[WARN] Scan cancelled by user.", "warn")
        return 130
    tag = "ok" if data["score"] >= 85 else ("warn" if data["score"] >= 70 else "fail")
    emit(f"Hygiene Score : {data['score']}/100  (Grade: {data['grade']})", tag)
    emit(f"Folders       : {data['total_folders']} total | {data['repos_with_remote']} w/ remote | {len(data['local_only'])} local-only | {len(data['no_git'])} no-.git", "info")
    emit(f"Dirty repos   : {len(data['dirty'])}", "warn" if data["dirty"] else "ok")
    if data["not_unpacked"]:
        emit(f"Not unpacked  : {', '.join(i['repo'] for i in data['not_unpacked'])}", "warn")
    emit(f"Ahead repos   : {len(data['ahead'])}", "warn" if data["ahead"] else "ok")
    emit(f"Risky files   : {len(data['risky_tracked_files'])}", "fail" if data["risky_tracked_files"] else "ok")
    emit(f"Bloated docs  : {len(data['bloated_ai_docs'])}", "warn" if data["bloated_ai_docs"] else "ok")
    emit("", "info")
    if data["deductions"]:
        emit("--- Score Deductions ---", "header")
        for d in data["deductions"]:
            emit(f"  - {d}", "warn")
    else:
        emit("[OK] Zero deductions — spotless workspace!", "ok")
    return 0


def run_git_health(workspace: Path, emit: EmitFn, stop: threading.Event, apply: bool = False) -> int:
    _ = apply
    emit(f"=== Workspace Git Health Scan: {workspace} ===", "header")
    dirs = _iter_project_dirs(workspace)
    if not dirs:
        emit(f"[FAIL] Workspace folder not found or empty: {workspace}", "fail")
        return 1

    def _check_one(folder: Path) -> dict:
        if stop.is_set():
            return {"kind": "stopped"}
        has_git, git_err = _has_git(folder)
        if git_err == "access_denied":
            return {"kind": "denied", "name": folder.name}
        if git_err:
            return {"kind": "other", "name": folder.name, "err": git_err}
        if not has_git:
            return {"kind": "no_git", "name": folder.name}
        info = _repo_status_snapshot(folder)
        if info["dubious"]:
            return {"kind": "dubious", "name": folder.name}
        if info["access_denied"]:
            return {"kind": "denied", "name": folder.name}
        if info["error"]:
            return {"kind": "other", "name": folder.name, "err": info["error"]}
        return {"kind": "ok", "name": folder.name, "info": info}

    if len(dirs) <= 1:
        checked = [_check_one(f) for f in dirs]
    else:
        with ThreadPoolExecutor(max_workers=min(8, len(dirs))) as pool:
            checked = list(pool.map(_check_one, dirs))

    with_remote = 0
    local_only: list[str] = []
    no_git: list[str] = []
    dirty_repos: list[tuple[str, int]] = []
    not_unpacked: list[tuple[str, str]] = []
    ahead_repos: list[tuple[str, int, int, str]] = []
    dubious_repos: list[str] = []
    denied_repos: list[str] = []
    other_errors: list[tuple[str, str]] = []

    for item in checked:
        kind = item["kind"]
        if kind == "stopped":
            emit("[WARN] Scan cancelled by user.", "warn")
            return 130
        if kind == "no_git":
            no_git.append(item["name"])
            continue
        if kind == "denied":
            denied_repos.append(item["name"])
            emit(f"[FAIL] {item['name']}: access denied", "fail")
            continue
        if kind == "dubious":
            dubious_repos.append(item["name"])
            emit(f"[WARN] {item['name']}: dubious ownership (Windows SID mismatch)", "warn")
            continue
        if kind == "other":
            other_errors.append((item["name"], item["err"]))
            emit(f"[WARN] {item['name']}: {item['err']}", "warn")
            continue

        info = item["info"]
        name = item["name"]
        if info["has_remote"]:
            with_remote += 1
        else:
            local_only.append(name)
        if info["dirty"]:
            dirty_repos.append((name, info["dirty"]))
        if info["not_unpacked"]:
            not_unpacked.append((name, info["not_unpacked"]))
        if info["ahead"] or info["behind"]:
            ahead_repos.append((name, info["ahead"], info["behind"], info["branch"]))

        badges: list[str] = []
        if not info["has_remote"]:
            badges.append("no-remote")
        if info["ahead"]:
            badges.append(f"↑{info['ahead']}")
        if info["behind"]:
            badges.append(f"↓{info['behind']}")
        if info["dirty"]:
            badges.append(f"*{info['dirty']}")
        if info["not_unpacked"]:
            badges.append(info["not_unpacked"].split(":")[0])
        tag = "ok" if not badges else ("warn" if info["dirty"] or info["not_unpacked"] or info["ahead"] or not info["has_remote"] else "info")
        label = " ".join(badges) if badges else "ok"
        emit(f"  {name:<30} [{label:<14}]  {info['branch']}", tag)

    emit("", "info")
    emit("--- Summary ---", "header")
    emit(f"Total project folders : {len(dirs)}", "info")
    emit(f"Git repos w/ remote   : {with_remote}", "ok")
    emit(f"Local-only Git repos  : {len(local_only)}", "warn" if local_only else "ok")
    emit(f"No-.git folders       : {len(no_git)}", "info")
    emit(f"Dirty repos           : {len(dirty_repos)}", "warn" if dirty_repos else "ok")
    emit(f"Ahead/behind repos    : {len(ahead_repos)}", "warn" if ahead_repos else "ok")
    emit(f"SID/dubious ownership : {len(dubious_repos)}", "warn" if dubious_repos else "ok")
    emit(f"Access denied         : {len(denied_repos)}", "fail" if denied_repos else "ok")
    for name, why in not_unpacked:
        emit(f"{name}: {why}", "warn")
    if local_only:
        emit("Local-only: " + ", ".join(local_only), "warn")
    if ahead_repos:
        emit("Ahead/behind:", "warn")
        for name, ah, bh, br in ahead_repos:
            emit(f"  - {name}: ↑{ah} ↓{bh} ({br})", "warn")
    if dubious_repos:
        emit("Dubious ownership: " + ", ".join(dubious_repos), "warn")
    if denied_repos:
        emit("Access denied: " + ", ".join(denied_repos), "fail")
    if other_errors:
        for name, err in other_errors:
            emit(f"  - {name}: {err}", "warn")
    emit("[OK] Git health scan complete.", "ok")
    return 0


def run_pre_push_scan(workspace: Path, emit: EmitFn, stop: threading.Event, apply: bool = False) -> int:
    _ = apply
    emit(f"=== Pre-Push Safety Gate: {workspace} ===", "header")
    emit("Checks tracked files for risky names, secret patterns, and files >= 10 MB.", "info")
    dirs = _iter_project_dirs(workspace)
    if not dirs:
        emit(f"[FAIL] Workspace folder not found or empty: {workspace}", "fail")
        return 1

    al = load_allowlist()

    def _scan_one(folder: Path) -> dict:
        if stop.is_set():
            return {"kind": "stopped"}
        if folder.name in al["ignore_repos"]:
            return {"kind": "ignored_repo", "name": folder.name}
        has_git, _ = _has_git(folder)
        if not has_git:
            return {"kind": "skip"}
        ls = _git(folder, "ls-files")
        if ls.returncode != 0:
            msg = (ls.stderr or "git error").strip().splitlines()[0]
            return {"kind": "git_error", "name": folder.name, "msg": msg}

        msgs: list[tuple[str, str]] = []
        flagged = 0
        secrets = 0
        large = 0
        ignored_files = 0
        for rel in ls.stdout.splitlines():
            if stop.is_set():
                return {"kind": "stopped"}
            if not rel:
                continue
            rel_posix = rel.replace("\\", "/")
            key = f"{folder.name}/{rel_posix}"
            if key in al["ignore_risky_files"]:
                ignored_files += 1
                continue
            for pat in SUSPICIOUS_NAME_PATTERNS:
                if pat.search(rel_posix):
                    msgs.append(("warn", f"[WARN] {folder.name}: risky filename -> {rel_posix}"))
                    flagged += 1
                    break

            full = folder / rel
            try:
                size = full.stat().st_size
            except OSError:
                continue

            if size >= 10 * 1024 * 1024:
                sev = "fail" if size >= 25 * 1024 * 1024 else "warn"
                tag = "[FAIL]" if sev == "fail" else "[WARN]"
                msgs.append((sev, f"{tag} {folder.name}: large file ({_fmt_bytes(size)}) -> {rel_posix}"))
                large += 1
                continue

            if size <= 1024 * 1024 and full.suffix.lower() not in BINARY_SUFFIXES:
                try:
                    text = full.read_text(encoding="utf-8", errors="ignore")
                except OSError:
                    continue
                if _COMBINED_SECRET_RX.search(text):
                    label = _secret_in(text, al.get("ignore_secrets_sha256", set()))
                    if label:
                        msgs.append(("fail", f"[FAIL] {folder.name}: possible {label} -> {rel_posix}"))
                        secrets += 1

        return {
            "kind": "ok",
            "name": folder.name,
            "msgs": msgs,
            "flagged": flagged,
            "secrets": secrets,
            "large": large,
            "ignored_files": ignored_files,
        }

    if len(dirs) <= 1:
        results = [_scan_one(f) for f in dirs]
    else:
        with ThreadPoolExecutor(max_workers=min(8, len(dirs))) as pool:
            results = list(pool.map(_scan_one, dirs))

    flagged_files = 0
    secret_hits = 0
    large_files = 0
    repos_scanned = 0
    ignored_total = 0

    for item in results:
        kind = item["kind"]
        if kind == "stopped":
            emit("[WARN] Scan cancelled by user.", "warn")
            return 130
        if kind == "ignored_repo":
            ignored_total += 1
            emit(f"[SKIP] {item['name']}: allowlisted", "info")
        elif kind == "git_error":
            emit(f"[WARN] Skipped {item['name']}: {item['msg']}", "warn")
        elif kind == "ok":
            repos_scanned += 1
            flagged_files += item["flagged"]
            secret_hits += item["secrets"]
            large_files += item["large"]
            ignored_total += item["ignored_files"]
            if item["msgs"]:
                for sev, msg in item["msgs"]:
                    emit(msg, sev)
            else:
                emit(f"[OK] {item['name']}: clean", "ok")

    emit("", "info")
    emit("--- Summary ---", "header")
    emit(f"Repos scanned         : {repos_scanned}", "info")
    emit(f"Risky filenames       : {flagged_files}", "warn" if flagged_files else "ok")
    emit(f"Large files (>=10 MB) : {large_files}", "warn" if large_files else "ok")
    emit(f"Possible secrets      : {secret_hits}", "fail" if secret_hits else "ok")
    if ignored_total:
        emit(f"Allowlisted (skipped) : {ignored_total}", "info")
    return 0 if secret_hits == 0 else 2


def run_history_forensics(workspace: Path, emit: EmitFn, stop: threading.Event, apply: bool = False) -> int:
    _ = apply
    emit(f"=== Git History Forensic Audit: {workspace} ===", "header")
    emit("Checks full commit history for ever-committed .env, keys, credentials, or .bak files.", "info")
    dirs = _iter_project_dirs(workspace)
    if not dirs:
        emit(f"[FAIL] Workspace folder not found or empty: {workspace}", "fail")
        return 1

    al = load_allowlist()

    def _scan_one(folder: Path) -> dict:
        if stop.is_set():
            return {"kind": "stopped"}
        if folder.name in al["ignore_repos"]:
            return {"kind": "ignored_repo", "name": folder.name}
        has_git, _ = _has_git(folder)
        if not has_git:
            return {"kind": "skip"}
        try:
            proc = _git(folder, "log", "--all", "--diff-filter=A", "--name-only", "--pretty=format:", timeout=20.0)
        except subprocess.TimeoutExpired:
            return {"kind": "timeout", "name": folder.name}
        if proc.returncode != 0:
            return {"kind": "skip"}
        found: set[str] = set()
        ignored_hits = 0
        for raw in proc.stdout.splitlines():
            p = raw.strip().replace("\\", "/")
            if not p:
                continue
            if any(rx.search(p) for rx in SUSPICIOUS_NAME_PATTERNS):
                if f"{folder.name}/{p}" in al["ignore_risky_files"]:
                    ignored_hits += 1
                    continue
                found.add(p)
        return {"kind": "ok", "name": folder.name, "found": sorted(found), "ignored_hits": ignored_hits}

    if len(dirs) <= 1:
        results = [_scan_one(f) for f in dirs]
    else:
        with ThreadPoolExecutor(max_workers=min(8, len(dirs))) as pool:
            results = list(pool.map(_scan_one, dirs))

    repos_scanned = 0
    hits_total = 0
    ignored_total = 0
    for item in results:
        kind = item["kind"]
        if kind == "stopped":
            emit("[WARN] Scan cancelled by user.", "warn")
            return 130
        if kind == "ignored_repo":
            ignored_total += 1
            emit(f"[SKIP] {item['name']}: allowlisted", "info")
        elif kind == "timeout":
            emit(f"[WARN] {item['name']}: history scan timed out (>20s)", "warn")
        elif kind == "ok":
            repos_scanned += 1
            ignored_total += item["ignored_hits"]
            found = item["found"]
            if found:
                hits_total += len(found)
                emit(f"[WARN] {item['name']}: {len(found)} risky file(s) in Git history:", "warn")
                for f in found[:10]:
                    emit(f"    - {f}", "warn")
                if len(found) > 10:
                    emit(f"    … and {len(found) - 10} more", "warn")
            else:
                emit(f"[OK] {item['name']}: history clean", "ok")

    emit("", "info")
    emit("--- Summary ---", "header")
    emit(f"Repos scanned          : {repos_scanned}", "info")
    emit(f"Historical risky files : {hits_total}", "warn" if hits_total else "ok")
    if ignored_total:
        emit(f"Allowlisted (skipped)  : {ignored_total}", "info")
    return 0


def run_ai_docs_audit(workspace: Path, emit: EmitFn, stop: threading.Event, apply: bool = False) -> int:
    _ = apply
    emit(f"=== AI Instruction File Scorecard: {workspace} ===", "header")
    emit("Flags files over 12 KB or 200 lines that bloat AI session context.", "info")
    dirs = _iter_project_dirs(workspace)
    if not dirs:
        emit(f"[FAIL] Workspace folder not found or empty: {workspace}", "fail")
        return 1

    candidates: list[Path] = [workspace / n for n in AI_DOC_NAMES if (workspace / n).is_file()]
    for folder in dirs:
        if stop.is_set():
            emit("[WARN] Scan cancelled by user.", "warn")
            return 130
        for name in AI_DOC_NAMES:
            p = folder / name
            try:
                if p.is_file():
                    candidates.append(p)
            except OSError:
                continue

    rows: list[tuple[int, int, str]] = []
    for p in candidates:
        try:
            data = p.read_bytes()
            lines = data.count(b"\n") + (1 if data and not data.endswith(b"\n") else 0)
            rows.append((len(data), lines, str(p.relative_to(workspace))))
        except OSError as exc:
            emit(f"[WARN] Could not read {p}: {exc}", "warn")

    rows.sort(key=lambda r: r[0], reverse=True)
    bloated = 0
    total_bytes = 0
    for size, lines, rel in rows:
        total_bytes += size
        is_bloat = size >= 12 * 1024 or lines >= 200
        if is_bloat:
            bloated += 1
        emit(f"  [{'TRIM' if is_bloat else 'OK  '}] {_fmt_bytes(size):>9}  {lines:>5} lines  {rel}", "warn" if is_bloat else "ok")

    emit("", "info")
    emit("--- Summary ---", "header")
    emit(f"Total instruction files : {len(rows)}", "info")
    emit(f"Combined size           : {_fmt_bytes(total_bytes)}", "info")
    emit(f"Flagged (>12 KB/200 ln) : {bloated}", "warn" if bloated else "ok")
    return 0


def run_nogit_profiler(workspace: Path, emit: EmitFn, stop: threading.Event, apply: bool = False) -> int:
    _ = apply
    emit(f"=== No-.git Folder Profiler: {workspace} ===", "header")
    emit("Profiles size, file count, top extensions, and README presence.", "info")
    dirs = _iter_project_dirs(workspace)
    if not dirs:
        emit(f"[FAIL] Workspace folder not found or empty: {workspace}", "fail")
        return 1

    rows: list[tuple[int, int, str, str, bool]] = []
    for folder in dirs:
        if stop.is_set():
            emit("[WARN] Scan cancelled by user.", "warn")
            return 130
        has_git, git_err = _has_git(folder)
        if has_git or git_err == "access_denied":
            continue

        total_size = 0
        file_count = 0
        exts: Counter[str] = Counter()
        has_readme = False
        capped = False

        for root, subdirs, files in os.walk(folder):
            if stop.is_set():
                emit("[WARN] Scan cancelled by user.", "warn")
                return 130
            subdirs[:] = [d for d in subdirs if d not in SKIP_WALK_DIRS]
            for fn in files:
                file_count += 1
                if file_count > 50_000:
                    capped = True
                    break
                if fn.lower().startswith("readme"):
                    has_readme = True
                fp = Path(root) / fn
                exts[fp.suffix.lower() or "(no ext)"] += 1
                try:
                    total_size += fp.stat().st_size
                except OSError:
                    continue
            if capped:
                break

        top_ext = ", ".join(f"{e}({n})" for e, n in exts.most_common(3))
        if capped:
            top_ext += " [capped >50k files]"
        rows.append((total_size, file_count, folder.name, top_ext, has_readme))

    rows.sort(key=lambda r: r[0], reverse=True)
    combined = 0
    for size, count, name, top_ext, has_readme in rows:
        combined += size
        doc_flag = "README" if has_readme else "no-README"
        emit(f"  {_fmt_bytes(size):>9}  {count:>6} files  {name:<30} [{doc_flag}]  {top_ext}", "warn" if size >= 50 * 1024 * 1024 else "info")

    emit("", "info")
    emit("--- Summary ---", "header")
    emit(f"No-.git folders : {len(rows)}", "info")
    emit(f"Combined size   : {_fmt_bytes(combined)}", "info")
    return 0


def run_ahead_summary(workspace: Path, emit: EmitFn, stop: threading.Event, apply: bool = False) -> int:
    _ = apply
    emit(f"=== Ahead / Behind & Branch Audit: {workspace} ===", "header")
    flagged = 0
    for folder in _iter_project_dirs(workspace):
        if stop.is_set():
            emit("[WARN] Scan cancelled by user.", "warn")
            return 130
        has_git, _ = _has_git(folder)
        if not has_git:
            continue
        info = _repo_status_snapshot(folder)
        if info["error"]:
            continue
        no_upstream = info["has_remote"] and "..." not in info["branch"]
        if not (info["ahead"] or info["behind"] or not info["has_remote"] or no_upstream):
            continue
        flagged += 1
        emit(f"[WARN] {folder.name}  ({info['branch']})", "warn")
        if not info["has_remote"]:
            emit("    No GitHub remote configured (local-only repo).", "info")
        elif info["ahead"]:
            log = _git(folder, "log", "-n", "3", "--oneline", "@{u}..HEAD")
            if log.returncode == 0 and log.stdout.strip():
                for ln in log.stdout.splitlines():
                    emit(f"    unpushed: {ln}", "info")
        if info["behind"]:
            emit(f"    Behind upstream by {info['behind']} commit(s).", "warn")
        if no_upstream:
            emit("    Has remote(s) but current branch has no upstream tracking.", "info")

    if flagged == 0:
        emit("[OK] Every repo is synced with upstream (or clean).", "ok")
    else:
        emit(f"--- Found {flagged} repo(s) needing attention ---", "header")
    return 0


def run_sid_check(workspace: Path, emit: EmitFn, stop: threading.Event, apply: bool = False) -> int:
    mode_lbl = "APPLY" if apply else "DRY-RUN"
    emit(f"=== Git safe.directory & SID Check ({mode_lbl}): {workspace} ===", "header")
    proc = subprocess.run(
        ["git", "config", "--global", "--get-all", "safe.directory"],
        capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=10.0, creationflags=_NO_WINDOW,
    )
    entries = [ln.strip() for ln in proc.stdout.splitlines() if ln.strip()]
    emit(f"Configured global safe.directory entries ({len(entries)}):", "info")
    for e in entries:
        emit(f"  - {e}", "ok")
    if not entries:
        emit("  (none configured)", "info")

    emit("", "info")
    dubious: list[Path] = []
    for folder in _iter_project_dirs(workspace):
        if stop.is_set():
            emit("[WARN] Scan cancelled by user.", "warn")
            return 130
        has_git, _ = _has_git(folder)
        if not has_git:
            continue
        if _repo_status_snapshot(folder)["dubious"]:
            dubious.append(folder)
            emit(f"[WARN] Dubious ownership: {folder}", "warn")

    if not dubious:
        emit("[OK] No dubious-ownership / SID-mismatch repos detected.", "ok")
        return 0

    if not apply:
        emit("", "info")
        emit("Preview (run with --apply or Confirm in GUI to add these):", "header")
        for folder in dubious:
            emit(f'  git config --global --add safe.directory "{str(folder).replace(chr(92), "/")}"', "warn")
        return 0

    applied = 0
    for folder in dubious:
        posix = str(folder).replace("\\", "/")
        res = subprocess.run(
            ["git", "config", "--global", "--add", "safe.directory", posix],
            capture_output=True, text=True, timeout=10.0, creationflags=_NO_WINDOW,
        )
        if res.returncode == 0:
            applied += 1
            emit(f"[OK] Added safe.directory: {posix}", "ok")
        else:
            emit(f"[FAIL] Could not add {posix}: {(res.stderr or '').strip()}", "fail")
    emit(f"--- Applied {applied}/{len(dubious)} safe.directory entries ---", "header")
    return 0 if applied == len(dubious) else 1


def run_gitignore_repair(workspace: Path, emit: EmitFn, stop: threading.Event, apply: bool = False) -> int:
    mode_lbl = "APPLY" if apply else "DRY-RUN"
    emit(f"=== Stack-Aware .gitignore Repair ({mode_lbl}): {workspace} ===", "header")
    emit("Detects Python/Node/Rust/Go/.NET stacks and finds missing ignore rules.", "info")
    if not apply:
        emit("Dry-run only: pass --apply (or click Apply in GUI) to append missing rules.", "info")

    repos_needing = 0
    repos_updated = 0
    for folder in _iter_project_dirs(workspace):
        if stop.is_set():
            emit("[WARN] Scan cancelled by user.", "warn")
            return 130
        has_git, _ = _has_git(folder)
        if not has_git:
            continue
        stacks, missing = _missing_gitignore_rules(folder)
        gi = folder / ".gitignore"
        if (gi.is_file() and not missing) or _checkout_problem(folder):
            continue
        repos_needing += 1
        label = "MISSING FILE" if not gi.is_file() else f"{len(missing)} rule(s)"
        emit(f"[WARN] {folder.name} ({', '.join(stacks)}): {label} -> {', '.join(missing[:6])}{' …' if len(missing) > 6 else ''}", "warn")
        if apply and missing:
            try:
                existing = gi.read_text(encoding="utf-8", errors="ignore") if gi.is_file() else ""
                sep = "" if (not existing or existing.endswith("\n")) else "\n"
                block = f"{sep}\n# Added by SOL Workspace Hygiene ({', '.join(stacks)})\n" + "\n".join(missing) + "\n"
                gi.write_text(existing + block, encoding="utf-8")
                repos_updated += 1
                emit(f"[OK] Updated {folder.name}\\.gitignore", "ok")
            except OSError as exc:
                emit(f"[FAIL] Could not update {folder.name}\\.gitignore: {exc}", "fail")

    emit("", "info")
    emit("--- Summary ---", "header")
    emit(f"Repos with missing rules : {repos_needing}", "warn" if repos_needing else "ok")
    if apply:
        emit(f"Repos updated            : {repos_updated}", "ok")
    return 0


def run_gitignore_audit(workspace: Path, emit: EmitFn, stop: threading.Event, apply: bool = False) -> int:
    _ = apply
    emit(f"=== Uncommitted .gitignore & Backup Leftovers: {workspace} ===", "header")
    modified_gi = 0
    missing_gi = 0
    leftovers: list[str] = []

    for entry in sorted(workspace.iterdir(), key=lambda p: p.name.lower()) if workspace.is_dir() else []:
        if entry.is_file() and re.match(r"^(push_.*\.ps1|.*\.bak|.*\.tmp)$", entry.name, re.IGNORECASE):
            leftovers.append(entry.name)
            emit(f"[WARN] Top-level leftover file: {entry.name}", "warn")

    for folder in _iter_project_dirs(workspace):
        if stop.is_set():
            emit("[WARN] Scan cancelled by user.", "warn")
            return 130
        has_git, _ = _has_git(folder)
        if not has_git:
            continue
        gi = folder / ".gitignore"
        if not gi.is_file():
            missing_gi += 1
            emit(f"[WARN] {folder.name}: missing .gitignore", "warn")
            continue
        st = _git(folder, "status", "--short", "--", ".gitignore")
        if st.returncode == 0 and st.stdout.strip():
            modified_gi += 1
            emit(f"[WARN] {folder.name}: uncommitted .gitignore ({st.stdout.strip()})", "warn")

    emit("", "info")
    emit("--- Summary ---", "header")
    emit(f"Top-level leftover files : {len(leftovers)}", "warn" if leftovers else "ok")
    emit(f"Uncommitted .gitignore   : {modified_gi}", "warn" if modified_gi else "ok")
    emit(f"Repos missing .gitignore : {missing_gi}", "warn" if missing_gi else "ok")
    return 0


def run_backup_status(workspace: Path, emit: EmitFn, stop: threading.Event, apply: bool = False) -> int:
    _ = apply
    emit("=== Windows Backup Signals Check (non-elevated) ===", "header")
    emit("Note: VSS shadows & restricted backup folders require Admin PowerShell.", "info")
    if os.name != "nt":
        emit("[WARN] Not running on Windows; skipping Windows-specific checks.", "warn")
        return 0
    if stop.is_set():
        return 130

    ps_od = subprocess.run(
        ["powershell", "-NoProfile", "-Command", "Get-Process OneDrive* -ErrorAction SilentlyContinue | Select-Object -ExpandProperty Name"],
        capture_output=True, text=True, timeout=10.0, creationflags=_NO_WINDOW,
    )
    od_procs = [ln.strip() for ln in ps_od.stdout.splitlines() if ln.strip()]
    if od_procs:
        emit(f"[WARN] OneDrive process running: {', '.join(od_procs)}", "warn")
    else:
        emit("[OK] OneDrive is not running (expected if intentionally off).", "ok")

    fh = Path(os.environ.get("LOCALAPPDATA", "")) / "Microsoft" / "Windows" / "FileHistory"
    if fh.is_dir():
        emit(f"[OK] File History folder exists: {fh}", "ok")
    else:
        emit("[INFO] No Windows File History data in %LOCALAPPDATA%.", "info")

    ps_ts = subprocess.run(
        [
            "powershell", "-NoProfile", "-Command",
            "Get-ScheduledTask -ErrorAction SilentlyContinue | "
            "Where-Object { $_.TaskPath -notlike '\\Microsoft\\Windows\\*' -and $_.TaskName -match 'backup|sync|git|workspace|onedrive|robocopy|restic|borg' } | "
            "ForEach-Object { \"$($_.TaskName) [$($_.State)]\" }",
        ],
        capture_output=True, text=True, timeout=12.0, creationflags=_NO_WINDOW,
    )
    tasks = [ln.strip() for ln in ps_ts.stdout.splitlines() if ln.strip()]
    if tasks:
        emit(f"Visible scheduled backup/sync tasks ({len(tasks)}):", "ok")
        for t in tasks:
            emit(f"  - {t}", "info")
    else:
        emit("[INFO] No visible backup/sync/git scheduled tasks (non-elevated view).", "info")

    emit("", "info")
    emit(f"Checked workspace target: {workspace}", "info")
    emit("[OK] Non-elevated backup check complete.", "ok")
    return 0


def run_export_report(workspace: Path, emit: EmitFn, stop: threading.Event, apply: bool = False) -> int:
    _ = apply
    emit(f"=== Full Hygiene Report Export: {workspace} ===", "header")
    data = _compute_hygiene_data(workspace, stop)
    if stop.is_set():
        emit("[WARN] Export cancelled by user.", "warn")
        return 130
    md = format_markdown_report(data)
    for ln in md.splitlines():
        tag = "header" if ln.startswith("#") else ("warn" if ln.startswith("- `") else "info")
        emit(ln, tag)
    emit("", "info")
    emit("[OK] Use 'Save Log…' in the GUI or '--format markdown / json' in CLI to write this to disk.", "ok")
    return 0


SECRET_PRE_COMMIT_HOOK = r"""#!/bin/sh
# Installed by SOL Workspace Hygiene — blocks staged risky filenames and common secrets.
set -e

staged=$(git diff --cached --name-only --diff-filter=ACM)
[ -z "$staged" ] && exit 0

blocked=0
for f in $staged; do
  case "$f" in
    .env|*/.env|.env.*|*/.env.*|*.env|*.pem|*.key|*.pfx|*.p12|*.kdbx|*.bak|id_rsa|*/id_rsa|id_ed25519|*/id_ed25519)
      case "$f" in
        *.example|*.sample|*.template) ;;
        *)
          echo "[secret-guard] BLOCKED risky filename: $f"
          blocked=1
          ;;
      esac
      ;;
  esac
done

if git diff --cached -U0 --diff-filter=ACM | grep -Eq '^\+.*(sk-[A-Za-z0-9_-]{20,}|gh[pousr]_[A-Za-z0-9]{30,}|github_pat_[A-Za-z0-9_]{22,}|AKIA[0-9A-Z]{16}|AIza[0-9A-Za-z_-]{35}|xox[baprs]-[A-Za-z0-9-]{10,}|BEGIN (RSA |EC |OPENSSH |DSA )?PRIVATE KEY)'; then
  echo "[secret-guard] BLOCKED: possible secret or private key detected in staged diff."
  blocked=1
fi

if [ "$blocked" -ne 0 ]; then
  echo "[secret-guard] Remove the secret before committing (or bypass once with --no-verify)."
  exit 1
fi
exit 0
"""


def run_install_secret_hook(workspace: Path, emit: EmitFn, stop: threading.Event, apply: bool = False) -> int:
    mode_lbl = "APPLY" if apply else "DRY-RUN"
    emit(f"=== Secret-Scan Pre-Commit Hook Installer ({mode_lbl}): {workspace} ===", "header")
    emit("Skips any repo that already has a pre-commit hook or custom core.hooksPath.", "info")
    if not apply:
        emit("Dry-run only: pass --apply (or click Apply Fix… in GUI) to install hooks.", "info")

    eligible = 0
    skipped = 0
    installed = 0
    for folder in _iter_project_dirs(workspace):
        if stop.is_set():
            emit("[WARN] Cancelled by user.", "warn")
            return 130
        has_git, git_err = _has_git(folder)
        if not has_git or git_err:
            continue
        hp = _git(folder, "config", "--local", "--get", "core.hooksPath")
        if hp.returncode == 0 and hp.stdout.strip():
            skipped += 1
            emit(f"  [SKIP] {folder.name}: uses custom core.hooksPath ({hp.stdout.strip()})", "info")
            continue
        hook_path = folder / ".git" / "hooks" / "pre-commit"
        if hook_path.exists():
            skipped += 1
            emit(f"  [SKIP] {folder.name}: pre-commit hook already exists", "info")
            continue
        eligible += 1
        if not apply:
            emit(f"  [WOULD INSTALL] {folder.name} -> .git/hooks/pre-commit", "warn")
            continue
        try:
            hook_path.parent.mkdir(parents=True, exist_ok=True)
            hook_path.write_text(SECRET_PRE_COMMIT_HOOK, encoding="utf-8", newline="\n")
            try:
                hook_path.chmod(hook_path.stat().st_mode | 0o111)
            except OSError:
                swallow.note("workspace_hygiene.run_install_secret_hook")
            installed += 1
            emit(f"  [OK] Installed {folder.name}/.git/hooks/pre-commit", "ok")
        except OSError as exc:
            emit(f"  [FAIL] {folder.name}: {exc}", "fail")

    emit("", "info")
    emit("--- Summary ---", "header")
    emit(f"Eligible repos : {eligible}", "warn" if (eligible and not apply) else "ok")
    emit(f"Skipped repos  : {skipped}", "info")
    if apply:
        emit(f"Installed      : {installed}", "ok")
    return 0


SCRIPTS: tuple[HygieneScript, ...] = (
    HygieneScript(
        id="hygiene_score",
        name="Workspace Hygiene Scorecard",
        category="Overview",
        safety="READ-ONLY",
        summary="0–100 score (A+ to F) with exact deductions across security, Git, and docs.",
        details=(
            "Inspired by repo-hygiene-cli: computes one quick 0–100 workspace score across tracked "
            "risky files, SID mismatches, access-denied .git folders, local-only repos, ahead repos, "
            "missing .gitignore files, and bloated AI docs."
        ),
        fn=run_hygiene_score,
    ),
    HygieneScript(
        id="git_health",
        name="Workspace Git Health Scan",
        category="Git",
        safety="READ-ONLY",
        summary="multi-git-status style scan: ok, ↑ahead, ↓behind, *dirty, no-remote, SID errors.",
        details=(
            "Walks every top-level project folder using `git --no-optional-locks`. Shows compact "
            "badges (`ok`, `↑N`, `↓N`, `*N`, `no-remote`), branch names, SID/dubious-ownership warnings, "
            "and access-denied `.git` directories."
        ),
        fn=run_git_health,
    ),
    HygieneScript(
        id="pre_push_scan",
        name="Pre-Push Safety Gate",
        category="Safety",
        safety="READ-ONLY",
        summary="Scans tracked files for .env/keys, secret tokens, and large files (≥10 MB / ≥25 MB).",
        details=(
            "Prevents credential leaks before pushing to GitHub. Flags risky filenames (`.env`, "
            "`.pem`, `.key`, `id_rsa`, `*.bak`), scans small text files for API key / private-key "
            "patterns, and highlights large tracked files ≥10 MB."
        ),
        fn=run_pre_push_scan,
    ),
    HygieneScript(
        id="history_forensics",
        name="Git History Forensic Audit",
        category="Safety",
        safety="READ-ONLY",
        summary="Scans full commit history for ever-committed .env, keys, or credential files.",
        details=(
            "Inspired by Git-Secrets / repo-hygiene-cli: checks every commit's added filenames across "
            "all branches (`--diff-filter=A`) to catch sensitive files that were committed in the "
            "past and later deleted."
        ),
        fn=run_history_forensics,
    ),
    HygieneScript(
        id="ai_docs_audit",
        name="AI Instruction File Scorecard",
        category="Docs",
        safety="READ-ONLY",
        summary="Ranks AGENTS.md / CLAUDE.md / GEMINI.md / .cursorrules by size and flags bloat.",
        details=(
            "Finds AI instruction files at the workspace root and inside each project folder, sorts "
            "them largest-first, and flags files over 12 KB or 200 lines."
        ),
        fn=run_ai_docs_audit,
    ),
    HygieneScript(
        id="nogit_profiler",
        name="No-.git Folder Profiler",
        category="Backup",
        safety="READ-ONLY",
        summary="Measures size, file count, top extensions, and README presence for non-Git folders.",
        details=(
            "Helps decide what goes to cold archive / Google Drive versus private GitHub. Skips "
            "heavy generated folders (`node_modules`, `.venv`, `dist`, `build`) and caps walks at "
            "50k files per folder."
        ),
        fn=run_nogit_profiler,
    ),
    HygieneScript(
        id="ahead_summary",
        name="Ahead / Behind & Branch Audit",
        category="Git",
        safety="READ-ONLY",
        summary="Lists repos with unpushed commits, missing remotes, or untracked branches.",
        details=(
            "Shows the last 3 unpushed commit subjects for any `[ahead]` repo, flags `[behind]` "
            "repos, and highlights local-only or upstream-less branches."
        ),
        fn=run_ahead_summary,
    ),
    HygieneScript(
        id="gitignore_audit",
        name=".gitignore & Leftover Cleanup",
        category="Safety",
        safety="READ-ONLY",
        summary="Finds uncommitted .gitignore edits, missing .gitignore files, and leftover scripts.",
        details=(
            "Catches top-level temporary files (`push_*.ps1`, `*.bak`, `*.tmp`), repos with "
            "uncommitted `.gitignore` edits, and Git repos missing a `.gitignore`."
        ),
        fn=run_gitignore_audit,
    ),
    HygieneScript(
        id="sid_check",
        name="safe.directory & SID Fix",
        category="Fix",
        safety="CONFIRM",
        summary="Previews or applies reversible global safe.directory entries for SID mismatches.",
        details=(
            "Lists global `safe.directory` entries and detects dubious-ownership repos. Dry-run "
            "previews the exact commands; clicking Confirm/Apply adds only those specific folders "
            "to global Git `safe.directory`."
        ),
        fn=run_sid_check,
    ),
    HygieneScript(
        id="gitignore_repair",
        name="Stack-Aware .gitignore Repair",
        category="Fix",
        safety="CONFIRM",
        summary="Detects Python/Node/Rust/Go/.NET and appends missing recommended ignore rules.",
        details=(
            "Inspired by repo-hygiene-cli: dry-run previews missing recommended ignore rules per "
            "repo without touching anything. Clicking Confirm/Apply appends only missing rules "
            "(never deletes or overwrites your existing `.gitignore`)."
        ),
        fn=run_gitignore_repair,
    ),
    HygieneScript(
        id="install_secret_hook",
        name="Install Secret-Scan Hook",
        category="Fix",
        safety="CONFIRM",
        summary="Adds a lightweight pre-commit secret guard to repos without an existing hook.",
        details=(
            "Inspired by env-guard: writes a portable POSIX `.git/hooks/pre-commit` script that blocks "
            "staged `.env`/key files and common secret tokens before they ever enter Git history. "
            "Strictly skips repos with an existing `pre-commit` hook or custom `core.hooksPath`."
        ),
        fn=run_install_secret_hook,
    ),
    HygieneScript(
        id="backup_status",
        name="Windows Backup Signals Check",
        category="Backup",
        safety="READ-ONLY",
        summary="Non-elevated check of OneDrive, File History, and scheduled backup tasks.",
        details=(
            "Checks whether OneDrive is running, whether File History exists in `%LOCALAPPDATA%`, "
            "and whether Task Scheduler shows backup/sync/git jobs. Admin-only checks (VSS shadows) "
            "are noted separately."
        ),
        fn=run_backup_status,
    ),
    HygieneScript(
        id="export_report",
        name="Full Markdown Report",
        category="Overview",
        safety="READ-ONLY",
        summary="Generates a complete Markdown hygiene report ready to save or share.",
        details=(
            "Runs the full scorecard audit and prints a clean Markdown summary directly to the live "
            "feed (save it with Save Log… or export via CLI `--format json` / `--format markdown`)."
        ),
        fn=run_export_report,
    ),
    HygieneScript(
        id="run_all_audits",
        name="Run All Audits (Suite)",
        category="Overview",
        safety="READ-ONLY",
        summary="Chains all core read-only audits into one combined live-feed report.",
        details=(
            "Runs Hygiene Scorecard, Git Health, Pre-Push Safety Gate, Git History Forensics, "
            "AI Docs Audit, .gitignore Audit, and Windows Backup Check sequentially, skipping "
            "any CONFIRM fix scripts. Respects Stop immediately between steps."
        ),
        fn=lambda ws, emit, stop, apply=False: run_all_audits(ws, emit, stop, apply),
    ),
    HygieneScript(
        id="safe_push_cmds",
        name="Safe Push Command Generator",
        category="Git",
        safety="READ-ONLY",
        summary="Checks [ahead] repos for clean state & risky files, prints copy-paste push commands.",
        details=(
            "Never pushes blindly. Finds repos ahead of their remote, verifies each one has no "
            "dirty files and no risky tracked filenames, then outputs exact PowerShell "
            "`--ship` commands (they follow each repo's push setting) ready to review and copy."
        ),
        fn=lambda ws, emit, stop, apply=False: run_safe_push_cmds(ws, emit, stop, apply),
    ),
    HygieneScript(
        id="cleanup_leftovers",
        name="Clean Up Leftover Temp Scripts",
        category="Fix",
        safety="CONFIRM",
        summary="Previews or removes top-level push_*.ps1, *.bak, and *.tmp files in workspace root.",
        details=(
            "Finds temporary helper scripts and backup remnants directly inside the workspace root "
            "folder (never touches subdirectories or anything inside Git repos). Dry-run lists every "
            "file and size; Apply deletes only those listed top-level files."
        ),
        fn=lambda ws, emit, stop, apply=False: run_cleanup_leftovers(ws, emit, stop, apply),
    ),
    HygieneScript(
        id="install_schedule",
        name="Schedule Daily Read-Only Scan",
        category="Backup",
        safety="CONFIRM",
        summary="Previews or registers a daily 9:00 AM Windows Task saving data/hygiene-latest.{json,md}.",
        details=(
            "Runs a silent, read-only scan every morning at 9:00 AM via Windows Task Scheduler "
            "(never pushes, never modifies repos). Next time you open Hygiene, the latest score and "
            "action list appear automatically so you can review and click Git Actions… → Safe Push."
        ),
        fn=lambda ws, emit, stop, apply=False: run_install_schedule(ws, emit, stop, apply),
    ),
)

LATEST_REPORT_JSON = "hygiene-latest.json"
LATEST_REPORT_MD = "hygiene-latest.md"
SCHEDULE_TASK_NAME = "SOL-Workspace-Hygiene"


def _write_hygiene_snapshot(data: dict, data_dir: Path | None = None) -> tuple[Path, Path]:
    target_dir = data_dir or paths.DATA_DIR
    target_dir.mkdir(parents=True, exist_ok=True)
    json_path = target_dir / LATEST_REPORT_JSON
    md_path = target_dir / LATEST_REPORT_MD
    paths.atomic_write_text(json_path, json.dumps(data, indent=2) + "\n", encoding="utf-8")
    paths.atomic_write_text(md_path, format_markdown_report(data), encoding="utf-8")
    return json_path, md_path


def save_hygiene_snapshot(workspace: Path, data_dir: Path | None = None, fetch_info: dict | None = None) -> tuple[Path, Path, dict]:
    data = {**_compute_hygiene_data(workspace), **(fetch_info or {})}
    json_path, md_path = _write_hygiene_snapshot(data, data_dir=data_dir)
    return json_path, md_path, data


def load_latest_snapshot(data_dir: Path | None = None) -> dict | None:
    target = (data_dir or paths.DATA_DIR) / LATEST_REPORT_JSON
    if not target.is_file():
        return None
    try:
        raw = json.loads(target.read_text(encoding="utf-8"))
        return raw if isinstance(raw, dict) else None
    except (OSError, json.JSONDecodeError):
        swallow.note("workspace_hygiene.load_latest_snapshot")
        return None


def run_install_schedule(workspace: Path, emit: EmitFn, stop: threading.Event, apply: bool = False) -> int:
    _ = stop
    mode_lbl = "APPLY" if apply else "DRY-RUN"
    emit(f"=== Schedule Daily Read-Only Scan ({mode_lbl}) ===", "header")
    if os.name != "nt":
        emit("[WARN] Windows Task Scheduler is only available on Windows.", "warn")
        return 0
    repo_root = Path(__file__).resolve().parents[1]
    pyw = repo_root / ".venv" / "Scripts" / "pythonw.exe"
    exe = str(pyw) if pyw.is_file() else sys.executable
    arg_str = f'-m sol_control_hud.workspace_hygiene --save-report --workspace "{workspace}"'
    ps_exe = exe.replace("'", "''")
    ps_arg = arg_str.replace("'", "''")
    ps_cwd = str(repo_root).replace("'", "''")
    ps_script = (
        f"$a = New-ScheduledTaskAction -Execute '{ps_exe}' -Argument '{ps_arg}' -WorkingDirectory '{ps_cwd}'; "
        f"$t = New-ScheduledTaskTrigger -Daily -At 09:00; "
        f"Register-ScheduledTask -TaskName '{SCHEDULE_TASK_NAME}' -Action $a -Trigger $t -Force | Out-Null"
    )
    emit(f"Task name  : {SCHEDULE_TASK_NAME}", "info")
    emit(f"Schedule   : Daily at 09:00 (read-only, silent pythonw)", "info")
    emit(f"WorkingDir : {repo_root}", "info")
    emit(f"Command    : \"{exe}\" {arg_str}", "info")
    emit(f"Remove     : schtasks /Delete /TN {SCHEDULE_TASK_NAME} /F", "info")
    if not apply:
        emit("", "info")
        emit("Dry-run only: pass --apply (or click Apply Fix… in GUI) to register the daily task.", "warn")
        return 0
    res = subprocess.run(
        ["powershell", "-NoProfile", "-Command", ps_script],
        capture_output=True, text=True, timeout=20.0, creationflags=_NO_WINDOW,
    )
    if res.returncode == 0:
        emit(f"[OK] Registered Windows scheduled task '{SCHEDULE_TASK_NAME}'.", "ok")
        return 0
    emit(f"[FAIL] Register-ScheduledTask failed: {(res.stderr or res.stdout).strip()}", "fail")
    return 1


def run_safe_push_cmds(workspace: Path, emit: EmitFn, stop: threading.Event, apply: bool = False) -> int:
    _ = apply
    emit(f"=== Safe Push Command Generator: {workspace} ===", "header")
    emit("Read-only: prints exact PowerShell commands only for clean, verified [ahead] repos.", "info")
    dirs = _iter_project_dirs(workspace)
    if not dirs:
        emit(f"[FAIL] Workspace folder not found or empty: {workspace}", "fail")
        return 1

    policy = git_policy.load()
    ready_cmds: list[str] = []
    held: list[tuple[str, str]] = []
    for folder in dirs:
        if stop.is_set():
            emit("[WARN] Cancelled by user.", "warn")
            return 130
        has_git, _ = _has_git(folder)
        if not has_git:
            continue
        info = _repo_status_snapshot(folder)
        if info["error"] or not info["has_remote"] or info["ahead"] <= 0:
            continue
        if git_policy.mode_for(folder, workspace, policy) == "never":
            continue
        reasons: list[str] = []
        if info["dirty"]:
            details = get_repo_git_details(folder)
            blocking_dirty = [
                (code, rel) for code, rel in details["files"]
                if not _is_ignored_untracked_gitignore(code, rel)
            ]
            if blocking_dirty:
                reasons.append(f"{len(blocking_dirty)} dirty file(s)")
        if info["not_unpacked"]:
            reasons.append(info["not_unpacked"].split(":")[0])
        if info["behind"]:
            reasons.append(f"behind {info['behind']}")
        ls = _git(folder, "ls-files")
        if ls.returncode == 0:
            risky = [rel for rel in ls.stdout.splitlines() if any(p.search(rel.replace("\\", "/")) for p in SUSPICIOUS_NAME_PATTERNS)]
            if risky:
                reasons.append(f"{len(risky)} risky tracked file(s)")
        if reasons:
            held.append((folder.name, ", ".join(reasons)))
            emit(f"[WARN] HOLD {folder.name} (↑{info['ahead']}): {', '.join(reasons)}", "warn")
        else:
            cmd = f".venv\\Scripts\\python.exe -m sol_control_hud.workspace_hygiene --ship '{folder}'"
            ready_cmds.append(cmd)
            emit(f"[OK] READY {folder.name} (↑{info['ahead']}): {cmd}", "ok")

    emit("", "info")
    if ready_cmds:
        emit(f"--- Ready to Copy into PowerShell (run from {Path(__file__).resolve().parents[1]}) ---", "header")
        for c in ready_cmds:
            emit(c, "ok")
    else:
        emit("[INFO] No clean [ahead] repos waiting to push.", "info")
    if held:
        emit(f"--- Held back for manual review ({len(held)}) ---", "header")
        for name, why in held:
            emit(f"  - {name}: {why}", "warn")
    return 0


def run_cleanup_leftovers(workspace: Path, emit: EmitFn, stop: threading.Event, apply: bool = False) -> int:
    mode_lbl = "APPLY" if apply else "DRY-RUN"
    emit(f"=== Clean Up Leftover Temp Scripts ({mode_lbl}): {workspace} ===", "header")
    emit("Scope: top-level files matching push_*.ps1, *.bak, or *.tmp only (never touches repos).", "info")
    if not workspace.is_dir():
        emit(f"[FAIL] Workspace folder not found: {workspace}", "fail")
        return 1

    leftover_rx = re.compile(r"^(push_.*\.ps1|.*\.bak|.*\.tmp)$", re.IGNORECASE)
    found: list[Path] = [
        entry for entry in sorted(workspace.iterdir(), key=lambda p: p.name.lower())
        if entry.is_file() and leftover_rx.match(entry.name)
    ]
    if not found:
        emit("[OK] No leftover temp scripts or .bak/.tmp files at workspace root.", "ok")
        return 0

    removed = 0
    for f in found:
        if stop.is_set():
            emit("[WARN] Cancelled by user.", "warn")
            return 130
        try:
            size = _fmt_bytes(f.stat().st_size)
        except OSError:
            size = "?"
        if not apply:
            emit(f"  [WOULD DELETE] {f.name} ({size})", "warn")
            continue
        try:
            f.unlink()
            removed += 1
            emit(f"  [OK] Deleted {f.name} ({size})", "ok")
        except OSError as exc:
            emit(f"  [FAIL] Could not delete {f.name}: {exc}", "fail")

    emit("", "info")
    emit("--- Summary ---", "header")
    emit(f"Leftover files found : {len(found)}", "warn" if not apply else "info")
    if apply:
        emit(f"Deleted              : {removed}", "ok")
    else:
        emit("Dry-run only: pass --apply (or click Apply Fix… in GUI) to remove.", "info")
    return 0


def _emit_next_actions(workspace: Path, data: dict, results: list[tuple[str, int]], emit: EmitFn) -> None:
    actions: list[tuple[str, str]] = []
    pre_push_rc = next((rc for name, rc in results if "Pre-Push Safety Gate" in name), 0)
    if pre_push_rc != 0:
        actions.append(("fail", "Verify flagged secret/key hit(s) above — add verified false positives to Allowlist… (data/hygiene-ignore.json)."))
    elif data.get("risky_tracked_files"):
        actions.append(("warn", f"Review {len(data['risky_tracked_files'])} risky tracked filename(s) or add verified false positives to Allowlist…."))
    if data.get("dubious"):
        actions.append(("warn", f"Run 'safe.directory & SID Fix' for {len(data['dubious'])} dubious-ownership repo(s)."))
    if data.get("ahead"):
        names = ", ".join(item["repo"] for item in data["ahead"][:5])
        extra = f" (+{len(data['ahead']) - 5} more)" if len(data["ahead"]) > 5 else ""
        actions.append(("warn", f"Open Git Actions… to review/push {len(data['ahead'])} ahead repo(s): {names}{extra}."))
    if data.get("missing_gitignore"):
        actions.append(("warn", f"Run 'Stack-Aware .gitignore Repair' (preview → Apply Fix…) for {len(data['missing_gitignore'])} repo(s)."))
    if workspace.is_dir():
        leftovers = [
            e.name for e in workspace.iterdir()
            if e.is_file() and re.match(r"^(push_.*\.ps1|.*\.bak|.*\.tmp)$", e.name, re.IGNORECASE)
        ]
        if leftovers:
            actions.append(("warn", f"Run 'Clean Up Leftover Temp Scripts' (preview → Apply Fix…) to remove {len(leftovers)} root leftover file(s)."))
    if data.get("bloated_ai_docs"):
        top_doc = max(data["bloated_ai_docs"], key=lambda d: d.get("bytes", 0))
        actions.append(("info", f"Trim {len(data['bloated_ai_docs'])} oversized AI doc(s) (largest: {top_doc['file']}, {_fmt_bytes(top_doc['bytes'])})."))

    emit("", "info")
    emit("=== Next Actions ===", "header")
    if not actions:
        emit("  [OK] Nothing urgent — workspace looks healthy!", "ok")
    else:
        for sev, msg in actions:
            emit(f"  - {msg}", sev)


def run_all_audits(workspace: Path, emit: EmitFn, stop: threading.Event, apply: bool = False) -> int:
    _ = apply
    emit(f"=== Full Read-Only Audit Suite ({len(ALL_AUDIT_IDS)} checks): {workspace} ===", "header")
    results: list[tuple[str, int]] = []
    score_data: dict | None = None
    for sid in ALL_AUDIT_IDS:
        if stop.is_set():
            emit("[WARN] Audit suite cancelled by user.", "warn")
            return 130
        s = SCRIPT_MAP[sid]
        emit("", "info")
        if sid == "hygiene_score":
            emit(f"=== Workspace Hygiene Scorecard: {workspace} ===", "header")
            score_data = _compute_hygiene_data(workspace, stop)
            if stop.is_set():
                emit("[WARN] Scan cancelled by user.", "warn")
                return 130
            tag = "ok" if score_data["score"] >= 85 else ("warn" if score_data["score"] >= 70 else "fail")
            emit(f"Hygiene Score : {score_data['score']}/100  (Grade: {score_data['grade']})", tag)
            emit(f"Folders       : {score_data['total_folders']} total | {score_data['repos_with_remote']} w/ remote | {len(score_data['local_only'])} local-only | {len(score_data['no_git'])} no-.git", "info")
            emit(f"Dirty repos   : {len(score_data['dirty'])}", "warn" if score_data["dirty"] else "ok")
            if score_data["not_unpacked"]:
                emit(f"Not unpacked  : {', '.join(i['repo'] for i in score_data['not_unpacked'])}", "warn")
            emit(f"Ahead repos   : {len(score_data['ahead'])}", "warn" if score_data["ahead"] else "ok")
            emit(f"Risky files   : {len(score_data['risky_tracked_files'])}", "fail" if score_data["risky_tracked_files"] else "ok")
            emit(f"Bloated docs  : {len(score_data['bloated_ai_docs'])}", "warn" if score_data["bloated_ai_docs"] else "ok")
            emit("", "info")
            if score_data["deductions"]:
                emit("--- Score Deductions ---", "header")
                for d in score_data["deductions"]:
                    emit(f"  - {d}", "warn")
            else:
                emit("[OK] Zero deductions — spotless workspace!", "ok")
            rc = 0
        else:
            rc = s.fn(workspace, emit, stop, False)
        results.append((s.name, rc))
        if rc == 130:
            return 130
    if score_data is not None:
        try:
            _write_hygiene_snapshot(score_data)
            emit("", "info")
            emit(f"[OK] Updated latest snapshot ({score_data['score']}/100, {score_data['grade']}).", "ok")
        except OSError:
            swallow.note("workspace_hygiene.run_all_audits.snapshot")
        _emit_next_actions(workspace, score_data, results, emit)
    emit("", "info")
    emit("=== Audit Suite Summary ===", "header")
    worst = 0
    for name, rc in results:
        worst = max(worst, rc)
        emit(f"  [{'OK  ' if rc == 0 else 'WARN'}] {name} (exit {rc})", "ok" if rc == 0 else "warn")
    return worst

SCRIPT_MAP: dict[str, HygieneScript] = {s.id: s for s in SCRIPTS}


def _parse_porcelain_branch(header: str) -> tuple[str, int, int]:
    """Parse a `## ...` header from `git status --porcelain=v1 --branch`."""
    raw = header.removeprefix("## ").strip()
    ahead = 0
    behind = 0
    m_ahead = re.search(r"ahead (\d+)", raw)
    m_behind = re.search(r"behind (\d+)", raw)
    if m_ahead:
        ahead = int(m_ahead.group(1))
    if m_behind:
        behind = int(m_behind.group(1))
    if raw.startswith("No commits yet on "):
        branch = raw.removeprefix("No commits yet on ").split("...", 1)[0].strip()
    elif raw.startswith("Initial commit on "):
        branch = raw.removeprefix("Initial commit on ").split("...", 1)[0].strip()
    elif raw.startswith("HEAD (no branch)"):
        branch = "HEAD (detached)"
    else:
        branch = raw.split("...", 1)[0].split(" ", 1)[0].strip()
    return branch, ahead, behind


def _parse_porcelain_upstream(header: str) -> tuple[str, str] | None:
    """Extract (remote, remote_branch) from a `## branch...remote/branch` header, or None."""
    raw = header.removeprefix("## ").strip()
    if "..." not in raw:
        return None
    up = raw.split("...", 1)[1].split(" ", 1)[0].strip()
    if "/" not in up:
        return None
    remote, remote_branch = up.split("/", 1)
    remote = remote.strip()
    remote_branch = remote_branch.strip()
    if not remote or not remote_branch:
        return None
    return remote, remote_branch


def _parse_porcelain_z_files(stdout: str) -> list[tuple[str, str]]:
    """Parse file entries from `git status --porcelain=v1 -z --branch` (skipping the header)."""
    tokens = stdout.split("\0")
    if tokens and tokens[0].startswith("## "):
        tokens = tokens[1:]
    files: list[tuple[str, str]] = []
    i = 0
    while i < len(tokens):
        entry = tokens[i]
        i += 1
        if len(entry) < 4:
            continue
        code = entry[:2].strip() or "?"
        path = entry[3:]
        # With -z, renames/copies include the original path as the next NUL-delimited token
        if ("R" in entry[:2] or "C" in entry[:2]) and i < len(tokens):
            i += 1
        if path:
            files.append((code, path))
    return files


def _repo_last_edited_ts(repo: Path, files: list[tuple[str, str]] | None = None) -> float:
    """Return latest Unix timestamp between HEAD commit and any uncommitted file mtime."""
    latest = 0.0
    if files:
        for _code, rel in files:
            try:
                fp = repo / rel
                if fp.exists():
                    latest = max(latest, fp.stat().st_mtime)
            except OSError:
                continue
    try:
        log = _git(repo, "log", "-1", "--format=%ct", timeout=5.0)
        if log.returncode == 0 and log.stdout.strip().isdigit():
            latest = max(latest, float(log.stdout.strip()))
    except (subprocess.TimeoutExpired, OSError):
        pass
    if latest == 0.0:
        try:
            latest = repo.stat().st_mtime
        except OSError:
            pass
    return latest


def _fmt_short_ts(ts: float) -> str:
    if ts <= 0:
        return "?"
    return datetime.fromtimestamp(ts).strftime("%m/%d %H:%M")


def _get_upstream_ref(repo: Path) -> tuple[str, str] | None:
    """Return (remote, remote_branch) for HEAD's upstream tracking branch, or None."""
    try:
        up = _git(repo, "rev-parse", "--abbrev-ref", "--symbolic-full-name", "@{u}", timeout=5.0)
    except (subprocess.TimeoutExpired, OSError):
        return None
    if up.returncode != 0:
        return None
    ref = up.stdout.strip()
    if "/" not in ref:
        return None
    remote, remote_branch = ref.split("/", 1)
    return remote.strip(), remote_branch.strip()


_UNSET = object()


def _safe_push_target_check(repo: Path, upstream: object = _UNSET) -> tuple[bool, str]:
    """Return (ok, reason) checking that HEAD has a safe remote (never `upstream`)."""
    resolved = _get_upstream_ref(repo) if upstream is _UNSET else upstream
    if resolved is not None:
        remote, _ = resolved  # type: ignore[misc]
        if remote.lower() == "upstream":
            return False, "Refusing to push to 'upstream' remote."
        return True, ""
    try:
        rem = _git(repo, "remote", timeout=5.0)
    except (subprocess.TimeoutExpired, OSError) as exc:
        return False, f"git remote failed: {exc}"
    if rem.returncode != 0:
        return False, (rem.stderr or "git remote failed").strip()
    remotes = [r.strip() for r in rem.stdout.splitlines() if r.strip()]
    if "origin" in remotes:
        return True, ""
    if not remotes:
        return False, "No Git remote configured for this repository."
    if all(r.lower() == "upstream" for r in remotes):
        return False, "Only 'upstream' remote is configured (refusing to push there)."
    return False, f"No upstream tracking branch or 'origin' remote (found: {', '.join(remotes)})."


def get_repo_git_details(repo: Path, *, include_branches: bool = True) -> dict:
    """Inspect a single repo's branch, sync state, local branches, and changed files."""
    out: dict = {
        "branch": "",
        "upstream": None,
        "ahead": 0,
        "behind": 0,
        "branches": [],
        "files": [],
        "not_unpacked": "",
        "last_ts": 0.0,
        "error": "",
    }
    if not repo.is_dir():
        out["error"] = f"Not a directory: {repo}"
        return out
    try:
        st = _git(repo, "status", "--porcelain=v1", "-z", "--branch")
    except (subprocess.TimeoutExpired, OSError) as exc:
        out["error"] = f"git status failed: {exc}"
        return out
    if st.returncode != 0:
        out["error"] = (st.stderr or st.stdout or "git status failed").strip().splitlines()[0]
        return out
    tokens = st.stdout.split("\0")
    if tokens and tokens[0].startswith("## "):
        branch, ahead, behind = _parse_porcelain_branch(tokens[0])
        out["branch"] = branch
        out["upstream"] = _parse_porcelain_upstream(tokens[0])
        out["ahead"] = ahead
        out["behind"] = behind
    out["files"] = _parse_porcelain_z_files(st.stdout)
    if any(code == "D" for code, _rel in out["files"]):
        out["not_unpacked"] = _checkout_problem(repo)
    if out["not_unpacked"]:
        out["files"] = [(code, rel) for code, rel in out["files"] if code != "D"]
    out["last_ts"] = _repo_last_edited_ts(repo, out["files"])
    if include_branches:
        try:
            br = _git(repo, "for-each-ref", "--format=%(refname:short)", "refs/heads")
            if br.returncode == 0:
                out["branches"] = [b.strip() for b in br.stdout.splitlines() if b.strip()]
        except (subprocess.TimeoutExpired, OSError):
            pass
    return out


def _is_ignored_untracked_gitignore(code: str, rel: str) -> bool:
    """Untracked `.gitignore` files should not hold back a repo from being pushed."""
    return code == "??" and Path(rel).name.lower() == ".gitignore"


def _scan_repo_entry(folder: Path) -> dict:
    details = get_repo_git_details(folder, include_branches=False)
    blocking_files = [
        (code, rel) for code, rel in details["files"]
        if not _is_ignored_untracked_gitignore(code, rel)
    ]
    dirty = len(blocking_files)
    upstream = details.get("upstream", _UNSET)
    safe_remote, remote_reason = (
        (False, details["error"]) if details["error"] else _safe_push_target_check(folder, upstream=upstream)
    )
    hold_reason = ""
    if details["error"]:
        hold_reason = details["error"]
    elif not safe_remote:
        hold_reason = remote_reason
    elif details["not_unpacked"]:
        hold_reason = details["not_unpacked"].split(":")[0]
    elif details["behind"] > 0:
        hold_reason = f"behind {details['behind']}"
    elif dirty > 0:
        hold_reason = f"{dirty} dirty"
    elif details["ahead"] <= 0:
        hold_reason = "up to date"
    else:  # "Push All" pushes the current branch itself, which these settings don't allow for main
        mode = git_policy.mode_for(folder, folder.parent, git_policy.load())
        hold_reason = {"branch": "goes to the work branch: use --ship", "never": "set to never push"}.get(mode, "")
    return {
        "name": folder.name,
        "path": folder,
        "branch": details["branch"],
        "ahead": details["ahead"],
        "behind": details["behind"],
        "dirty": dirty,
        "not_unpacked": details["not_unpacked"],
        "last_ts": details["last_ts"],
        "last_label": _fmt_short_ts(details["last_ts"]),
        "safe_to_push": not hold_reason,
        "hold_reason": hold_reason,
        "error": details["error"],
    }


def list_git_repos_chronological(workspace: Path) -> list[dict]:
    """Return top-level Git repos sorted most-recently-edited first with sync metadata."""
    git_folders: list[Path] = []
    for folder in _iter_project_dirs(workspace):
        has_git, err = _has_git(folder)
        if not has_git or err:
            continue
        git_folders.append(folder)
    if not git_folders:
        return []
    workers = min(8, len(git_folders))
    if workers <= 1:
        items = [_scan_repo_entry(f) for f in git_folders]
    else:
        with ThreadPoolExecutor(max_workers=workers) as pool:
            items = list(pool.map(_scan_repo_entry, git_folders))
    items.sort(key=lambda r: (r["last_ts"], r["name"].lower()), reverse=True)
    return items


def list_git_repos(workspace: Path) -> list[str]:
    """Return names of top-level folders containing a .git directory, newest-edited first."""
    return [r["name"] for r in list_git_repos_chronological(workspace)]


@git_history.logged("branch")
def git_create_or_switch_branch(repo: Path, branch: str, create: bool = True) -> tuple[bool, str]:
    name = branch.strip()
    if not name:
        return False, "Branch name cannot be empty."
    chk = _git(repo, "check-ref-format", "--branch", name)
    if chk.returncode != 0:
        return False, f"Invalid branch name: {name}"
    cmd = ("checkout", "-b", name) if create else ("checkout", name)
    res = _git(repo, *cmd)
    if res.returncode != 0:
        return False, (res.stderr or res.stdout or "git checkout failed").strip()
    return True, f"{'Created and switched' if create else 'Switched'} to branch '{name}'."


def _compact_git_output(text: str, max_lines: int = 14) -> str:
    """Strip harmless CRLF warning spam and cap length so error dialogs stay readable."""
    cleaned: list[str] = []
    skipped_crlf = 0
    for ln in text.splitlines():
        if "CRLF will be replaced by LF" in ln or "LF will be replaced by CRLF" in ln:
            skipped_crlf += 1
            continue
        if ln.strip():
            cleaned.append(ln)
    if len(cleaned) > max_lines:
        extra = len(cleaned) - max_lines
        cleaned = cleaned[-max_lines:]
        cleaned.insert(0, f"… ({extra} earlier lines omitted; see Live Output Feed)")
    if skipped_crlf:
        cleaned.append(f"(hid {skipped_crlf} harmless CRLF/LF warning line(s))")
    return "\n".join(cleaned).strip()


def _is_whole_repo(repo: Path, path: str) -> bool:
    """`.`, `*`, `:/` and the repo folder itself name everything, including deletions nobody looked at."""
    if path.startswith(":") or not path.strip("*/\\."):
        return True
    return os.path.normcase(os.path.realpath(repo / path)) == os.path.normcase(os.path.realpath(repo))


def _allowed(confirm: ConfirmFn | None, refused: str, again: Callable[[], str]) -> bool:
    """Ask about a deletion that was counted, never about one that couldn't be checked. `again` counts once more after
    the yes: files may have gone while the question was waiting."""
    return bool(confirm and "this would delete" in refused and confirm(refused) and again() in ("", refused))


def _mass_delete(repo: Path, base: str, *diff_args: str) -> str:
    """Why this diff against `base` deletes too much of the project, or "". Renamed files don't count as deleted."""
    try:
        tree = _git(repo, "ls-tree", "-r", "-z", "--name-only", base, timeout=60.0)
        diff = _git(repo, "diff", "--no-ext-diff", "-M", "--diff-filter=D", "--name-only", "-z", *diff_args, timeout=60.0)
    except (subprocess.TimeoutExpired, OSError) as exc:
        return f"Stopped: could not check for deleted files: {exc}"
    if tree.returncode != 0 or diff.returncode != 0:
        return f"Stopped: could not check for deleted files: {_compact_git_output(tree.stderr or diff.stderr)}"
    total, gone = tree.stdout.count("\0"), diff.stdout.count("\0")
    if gone < MASS_DELETE_MIN or gone * 2 < total:
        return ""
    return (f"Stopped: this would delete {gone} of the project's {total} files. "
            "Only the owner can allow it: run the same command in a PowerShell window and type the project's name.")


@git_history.logged("commit")
def git_commit_selected(
    repo: Path, paths_to_commit: list[str], message: str, *, confirm: ConfirmFn | None = None,
) -> tuple[bool, str]:
    clean_paths = [p.strip() for p in paths_to_commit if p.strip()]
    msg = message.strip()
    if not clean_paths:
        return False, "No files selected to commit."
    if not msg:
        return False, "Commit message cannot be empty."
    problem = _checkout_problem(repo)
    if problem:
        return False, f"Stopped, {problem}"
    if any(_is_whole_repo(repo, p) for p in clean_paths):
        return False, "Stopped: name the files or folders to commit, not the whole repo."
    try:
        # -N registers new files without staging their content: the index is shared, and during a slow pre-commit hook
        # another agent's plain `git commit` would otherwise take these files under its own message.
        # Only untracked paths: `add` fails on a path already removed with `git rm` or `git mv`; commit handles those.
        new = _git(repo, "ls-files", "--others", "--exclude-standard", "-z", "--", *clean_paths, timeout=60.0)
        if new.returncode != 0:
            return False, _compact_git_output(new.stderr or "git ls-files failed")
        # A file taken out of Git with `git rm --cached` is untracked but still in HEAD: commit handles it, and
        # touching it here would undo that. Literal: a name like `[id].tsx` would otherwise match `i.tsx` too.
        in_head = set(_git(repo, "ls-tree", "-r", "-z", "--name-only", "HEAD", timeout=60.0).stdout.split("\0"))
        new_paths = [n for n in new.stdout.split("\0") if n and n not in in_head]
        for i in range(0, len(new_paths), 100):
            add_res = _git(repo, "--literal-pathspecs", "add", "-N", "--", *new_paths[i:i + 100], timeout=60.0)
            if add_res.returncode != 0:
                return False, _compact_git_output(add_res.stderr or add_res.stdout or "git add failed")
        # After `add -N`, so that a moved file's new path is seen and the move isn't taken for a deletion.
        if _git(repo, "rev-parse", "--verify", "-q", "HEAD").returncode == 0:
            refused = _mass_delete(repo, "HEAD", "HEAD", "--", *clean_paths)
            if refused and not _allowed(confirm, refused, lambda: _mass_delete(repo, "HEAD", "HEAD", "--", *clean_paths)):
                for i in range(0, len(new_paths), 100):
                    _git(repo, "--literal-pathspecs", "reset", "-q", "--", *new_paths[i:i + 100], timeout=60.0)
                return False, refused
        cm_res = _git_slow(repo, "commit", "-m", msg, "--", *clean_paths, timeout=COMMIT_TIMEOUT_S)
    except subprocess.TimeoutExpired as exc:
        return False, (
            f"git {'commit' if 'commit' in exc.cmd else 'file check'} timed out after {exc.timeout:.0f} s and was stopped; "
            "nothing was committed. If Git now reports an index.lock, check no other Git command is running in this "
            "repo before removing it."
        )
    except OSError as exc:
        return False, f"git commit failed to launch: {exc}"
    if cm_res.returncode != 0:
        # Unstage only the paths we just staged so a failed pre-commit hook doesn't pollute the index
        try:
            _git(repo, "--literal-pathspecs", "reset", "-q", "--", *clean_paths)
        except (subprocess.TimeoutExpired, OSError):
            swallow.note("workspace_hygiene.git_commit_selected")
        raw = "\n".join(part for part in (cm_res.stdout, cm_res.stderr) if part and part.strip())
        return False, _compact_git_output(raw or "git commit failed")
    summary = (cm_res.stdout or "Committed successfully.").strip().splitlines()[0]
    return True, summary


def get_file_diff_preview(repo: Path, rel_path: str, code: str = "", max_lines: int = 120) -> str:
    """Return a compact diff (or untracked file preview) for display in Git Actions."""
    fp = repo / rel_path
    if code == "??":
        try:
            if not fp.is_file():
                return f"(not a regular file: {rel_path})"
            if fp.suffix.lower() in BINARY_SUFFIXES:
                return f"(binary file: {rel_path}, {_fmt_bytes(fp.stat().st_size)})"
            raw = fp.read_bytes()[:64 * 1024]
            if b"\0" in raw:
                return f"(binary file: {rel_path})"
            text = raw.decode("utf-8", errors="replace")
            lines = text.splitlines()
            hdr = f"=== New untracked file: {rel_path} ==="
            body = lines[:max_lines]
            if len(lines) > max_lines:
                body.append(f"… ({len(lines) - max_lines} more lines truncated)")
            return "\n".join([hdr, *(f"+{ln}" for ln in body)])
        except OSError as exc:
            return f"(could not read {rel_path}: {exc})"

    try:
        res = _git(repo, "diff", "HEAD", "--", rel_path, timeout=8.0)
        text = res.stdout if res.returncode == 0 else ""
        if not text.strip():
            res2 = _git(repo, "diff", "--cached", "--", rel_path, timeout=8.0)
            text = res2.stdout if res2.returncode == 0 else ""
        if not text.strip():
            res3 = _git(repo, "diff", "--", rel_path, timeout=8.0)
            text = res3.stdout if res3.returncode == 0 else ""
    except (subprocess.TimeoutExpired, OSError) as exc:
        return f"(git diff failed: {exc})"
    if not text.strip():
        return f"(no text diff available for {rel_path})"
    lines = text.splitlines()
    if len(lines) > max_lines:
        extra = len(lines) - max_lines
        lines = lines[:max_lines] + [f"… ({extra} more lines truncated)"]
    return "\n".join(lines)


def find_gitignore_only_repos(workspace: Path) -> list[dict]:
    """Find top-level Git repos where the ONLY changed/untracked file is root `.gitignore`."""
    git_folders: list[Path] = []
    for folder in _iter_project_dirs(workspace):
        has_git, err = _has_git(folder)
        if has_git and not err:
            git_folders.append(folder)
    if not git_folders:
        return []

    def _check(folder: Path) -> dict | None:
        details = get_repo_git_details(folder, include_branches=False)
        if details["error"] or len(details["files"]) != 1:
            return None
        code, rel = details["files"][0]
        if rel.replace("\\", "/") != ".gitignore":
            return None
        return {
            "name": folder.name,
            "path": folder,
            "code": code,
            "rel": rel,
            "branch": details["branch"],
            "last_ts": details["last_ts"],
            "last_label": _fmt_short_ts(details["last_ts"]),
        }

    if len(git_folders) <= 1:
        rows = [_check(f) for f in git_folders]
    else:
        with ThreadPoolExecutor(max_workers=min(8, len(git_folders))) as pool:
            rows = list(pool.map(_check, git_folders))
    out = [r for r in rows if r is not None]
    out.sort(key=lambda r: (r["last_ts"], r["name"].lower()), reverse=True)
    return out


def batch_commit_gitignore(
    repos: list[dict],
    message: str = "chore: update .gitignore",
    emit: EmitFn | None = None,
    stop: threading.Event | None = None,
) -> list[tuple[str, bool, str]]:
    """Commit only `.gitignore` in each repo returned by `find_gitignore_only_repos`."""
    results: list[tuple[str, bool, str]] = []
    for item in repos:
        if stop and stop.is_set():
            if emit:
                emit("[WARN] Batch .gitignore commit cancelled by user.", "warn")
            break
        name = item["name"]
        ok, msg = git_commit_selected(item["path"], [item["rel"]], message)
        results.append((name, ok, msg))
        if emit:
            emit(f"[{'OK' if ok else 'FAIL'}] {name}: {msg}", "ok" if ok else "fail")
    return results


def _remote_heads(repo: Path, remote: str) -> list[str] | None:
    """Commit ids of the branches that are on the push target right now, or None if it can't be asked. Local
    `origin/*` refs aren't used: after `git remote set-url` they describe the old repository."""
    try:
        urls = _git(repo, "remote", "get-url", "--push", "--all", remote, timeout=5.0)
        targets = urls.stdout.splitlines() if urls.returncode == 0 else []
        known: set[str] | None = None
        for url in targets:
            res = _git(repo, "ls-remote", "--heads", url, timeout=60.0)
            if res.returncode != 0:
                return None
            heads = {ln.split()[0] for ln in res.stdout.splitlines() if ln.strip()}
            known = heads if known is None else known & heads
    except (subprocess.TimeoutExpired, OSError):
        return None
    return None if known is None else sorted(known)


def _scan_outgoing_commits(repo: Path, sha: str, known: list[str]) -> str:
    """Check every commit reachable from `sha` but not from `known` for risky filenames and secrets (messages too).
    Returns "" when clean, else why the push must stop. A secret removed in a later commit is still in the history."""
    base = ["git", "--no-optional-locks", "-c", "core.quotePath=false", "-C", str(repo), "log", "-m", "--no-color",
            "--ignore-missing", "--stdin"]
    revs = "\n".join([sha, *(f"^{k}" for k in known)]) + "\n"
    timed_out = threading.Event()

    def _run(extra: list[str], check: Callable[[str], str]) -> str:
        # Bytes, split on \n only: text mode also splits on a lone \r, and the rest of that line would lose its "+".
        with subprocess.Popen(
            [*base, *extra], stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
            creationflags=_NO_WINDOW,
        ) as proc:
            def _expire() -> None:
                timed_out.set()
                _kill_tree(proc)

            timer = threading.Timer(HISTORY_SCAN_TIMEOUT_S, _expire)
            timer.start()
            try:
                assert proc.stdin is not None and proc.stdout is not None
                try:
                    proc.stdin.write(revs.encode())
                    proc.stdin.close()
                except OSError:
                    swallow.note("workspace_hygiene._scan_outgoing_commits")  # git ended early: its exit code decides
                for raw in proc.stdout:
                    # NULs dropped so UTF-16 text (PowerShell 5.1 `>`) matches too
                    found = check(raw.replace(b"\0", b"").decode("utf-8", "replace").rstrip("\r\n"))
                    if found:
                        _kill_tree(proc)
                        return found
                rc = proc.wait()
            finally:
                timer.cancel()
        if timed_out.is_set():
            return f"Push blocked: checking unpushed commits took over {HISTORY_SCAN_TIMEOUT_S:.0f} s."
        return "" if rc == 0 else "Push blocked: could not read the unpushed commits to check them."

    allowed = load_allowlist().get("ignore_secrets_sha256", set())
    commit = path = ""
    in_message = in_header = False

    def _check_messages_and_names(line: str) -> str:
        nonlocal commit, in_message
        if line.startswith("\x01"):
            commit, in_message = line[1:], True
        elif in_message:
            label = _secret_in(line, allowed)
            if label:
                return f"Push blocked: possible {label} in the message of unpushed commit {commit}"
            if line.endswith("\x02"):
                in_message = False
        else:
            name = line.strip('"')
            if any(p.search(name) for p in SUSPICIOUS_NAME_PATTERNS):
                return f"Push blocked: risky filename '{name}' in unpushed commit {commit}"
        return ""

    def _check_patch(line: str) -> str:
        nonlocal commit, path, in_header
        if line.startswith("\x01"):
            commit = line[1:]
        elif line.startswith("diff --git "):
            in_header, path = True, ""
        elif in_header and line.startswith("@@"):
            in_header = False
        elif in_header and line.startswith("+++ "):
            path = line[4:].removeprefix("b/").rstrip("\t")
        elif not in_header and line.startswith("+"):
            label = _secret_in(line[1:], allowed)
            if label:
                return (f"Push blocked: possible {label} in '{path}' in unpushed commit {commit} "
                        "(removing it in a later commit does not take it out of the history)")
        return ""

    # --text also covers files Git treats as binary (UTF-16, `-diff` in .gitattributes); real binaries are left out by
    # suffix as elsewhere in this file. --full-history: a path filter must not make git skip reverted side branches.
    patch_args = ["-p", "--text", "--full-history", "--unified=0", "--no-ext-diff", "--no-textconv",
                  "--src-prefix=a/", "--dst-prefix=b/", "--format=%x01%h", "--", ":(top)",
                  *(f":(top,exclude,icase)*{sfx}" for sfx in sorted(BINARY_SUFFIXES))]
    try:
        return (_run(["--name-only", "--diff-filter=ACMR", "--format=%x01%h%n%B%x02"], _check_messages_and_names)
                or _run(patch_args, _check_patch))
    except OSError as exc:
        return f"Push blocked: could not check unpushed commits: {exc}"


def _push_mass_delete(repo: Path, remote: str, branch: str, sha: str) -> str:
    """Why pushing `sha` to `branch` would delete too much of what is there, or "". A branch that is new on the remote
    is compared with the default branch."""
    try:
        urls = _git(repo, "remote", "get-url", "--push", "--all", remote, timeout=5.0)
        for url in urls.stdout.splitlines():
            res = _git(repo, "ls-remote", "--symref", url, "HEAD", f"refs/heads/{branch}", timeout=60.0)
            if res.returncode != 0:
                return f"Push blocked: could not ask '{remote}' what is on {branch}."
            rows = [ln.split("\t", 1) for ln in res.stdout.splitlines() if "\t" in ln]
            tips = {ref: oid for oid, ref in rows if not oid.startswith("ref: ")}
            default = next((oid[5:] for oid, ref in rows if ref == "HEAD" and oid.startswith("ref: ")), "")
            ref = f"refs/heads/{branch}" if f"refs/heads/{branch}" in tips else default
            tip = tips.get(f"refs/heads/{branch}") or tips.get("HEAD")
            if not tip:
                continue  # nothing there yet
            if _git(repo, "cat-file", "-e", f"{tip}^{{commit}}").returncode != 0:  # newer than the last fetch
                name = ref.removeprefix("refs/heads/")
                if not name:
                    return f"Push blocked: {remote}'s default branch has commits this PC doesn't know. Run `git fetch {remote}` first."
                tip = f"refs/remotes/{remote}/{name}"
            # From where the work started: files added on the remote since then are not deletions.
            base = _git(repo, "merge-base", tip, sha)
            if base.returncode == 1:
                continue  # unrelated history: as a new branch it deletes nothing, on an existing one git refuses it
            if base.returncode != 0:
                name = ref.removeprefix("refs/heads/") or "HEAD"
                return f"Push blocked: {remote}/{name} has commits this PC doesn't know. Run `git fetch {remote} {name}` first."
            refused = _mass_delete(repo, base.stdout.strip(), base.stdout.strip(), sha)
            if refused:
                return refused
    except (subprocess.TimeoutExpired, OSError) as exc:
        return f"Push blocked: could not check for deleted files: {exc}"
    return ""


@git_history.logged("push")
def git_safe_push(
    repo: Path, target_branch: str | None = None, workspace: Path | None = None, *, confirm: ConfirmFn | None = None,
) -> tuple[bool, str]:
    """Run risky-filename, secret, and remote checks before pushing (never --force).
    `target_branch` pushes HEAD to that remote branch and leaves the local branch's upstream as it is."""
    if git_policy.mode_for(repo, workspace or DEFAULT_WORKSPACE, git_policy.load()) == "never":
        return False, f"Push blocked: this repo is set to never push ({git_policy.FILENAME})."
    try:
        ls = _git(repo, "ls-files")
    except (subprocess.TimeoutExpired, OSError) as exc:
        return False, f"git ls-files failed: {exc}"
    if ls.returncode != 0:
        return False, (ls.stderr or "git ls-files failed").strip()
    allowed = load_allowlist().get("ignore_secrets_sha256", set())
    for rel in ls.stdout.splitlines():
        rp = rel.replace("\\", "/")
        if any(p.search(rp) for p in SUSPICIOUS_NAME_PATTERNS):
            return False, f"Push blocked: risky tracked filename '{rp}'"
        fp = repo / rel
        try:
            if fp.is_file() and fp.stat().st_size <= 1024 * 1024 and fp.suffix.lower() not in BINARY_SUFFIXES:
                text = fp.read_text(encoding="utf-8", errors="ignore").replace("\0", "")  # NULs: UTF-16 text
                label = _secret_in(text, allowed)
                if label:
                    return False, f"Push blocked: possible {label} in '{rp}'"
        except OSError:
            continue

    safe_target, target_reason = _safe_push_target_check(repo)
    if not safe_target:
        return False, target_reason

    try:
        br = _git(repo, "rev-parse", "--abbrev-ref", "HEAD", timeout=5.0)
    except (subprocess.TimeoutExpired, OSError) as exc:
        return False, f"git rev-parse failed: {exc}"
    branch = br.stdout.strip() if br.returncode == 0 else ""
    if not branch or branch == "HEAD":
        return False, "Cannot push from detached HEAD."

    upstream = _get_upstream_ref(repo)
    remote, remote_branch = upstream if upstream is not None else ("origin", branch)
    remote_branch = target_branch or remote_branch
    try:
        head = _git(repo, "rev-parse", "--verify", "HEAD^{commit}", timeout=5.0)
    except (subprocess.TimeoutExpired, OSError) as exc:
        return False, f"git rev-parse failed: {exc}"
    sha = head.stdout.strip()
    if head.returncode != 0 or not sha:
        return False, "Nothing to push: no commits yet."
    known = _remote_heads(repo, remote)
    if known is None:
        return False, f"Push blocked: could not ask '{remote}' which commits it already has (offline, or no access?)."
    if sha in known:
        local_ref = _git(repo, "rev-parse", "--verify", "-q", f"refs/remotes/{remote}/{remote_branch}").stdout.strip()
        if local_ref == sha:
            return True, f"nothing to push, {remote}/{remote_branch} is up to date"
        try:
            lr = _git(repo, "ls-remote", "--heads", remote, f"refs/heads/{remote_branch}", timeout=15.0)
            if lr.returncode == 0 and any(ln.split()[0] == sha for ln in lr.stdout.splitlines() if ln.strip()):
                return True, f"nothing to push, {remote}/{remote_branch} is up to date"
        except (subprocess.TimeoutExpired, OSError):
            swallow.note("workspace_hygiene.git_safe_push")
    refused = _push_mass_delete(repo, remote, remote_branch, sha)
    if refused and not _allowed(confirm, refused, lambda: refused):  # `sha` can't change
        return False, refused
    revs = "\n".join([sha, *(f"^{k}" for k in known)]) + "\n"
    try:
        cnt_res = subprocess.run(
            ["git", "--no-optional-locks", "-C", str(repo), "rev-list", "--count", "--ignore-missing", "--stdin"],
            input=revs, capture_output=True, text=True, encoding="utf-8", errors="replace",
            timeout=12.0, creationflags=_NO_WINDOW,
        )
        count = cnt_res.stdout.strip() if cnt_res.returncode == 0 and cnt_res.stdout.strip() else "?"
    except (subprocess.TimeoutExpired, OSError):
        count = "?"
    blocked = _scan_outgoing_commits(repo, sha, known)
    if blocked:
        return False, blocked
    # Push exactly the commit that was checked, to a named remote: another agent may have committed meanwhile, and a
    # bare `git push` follows pushRemote/pushDefault.
    push_args = ("push", remote, f"{sha}:refs/heads/{remote_branch}")

    try:
        res = _git(repo, *push_args, timeout=60.0)
    except subprocess.TimeoutExpired:
        return False, "git push timed out after 60 s."
    except OSError as exc:
        return False, f"git push failed to launch: {exc}"

    if res.returncode != 0:
        return False, _compact_git_output(res.stderr or res.stdout or "git push failed")
    if upstream is None and remote_branch == branch:
        try:
            _git(repo, "branch", f"--set-upstream-to={remote}/{remote_branch}", branch, timeout=5.0)
        except (subprocess.TimeoutExpired, OSError):
            swallow.note("workspace_hygiene.git_safe_push")
    return True, f"pushed {count} new commit(s) to {remote}/{remote_branch}"


@git_history.logged("pull")
def git_safe_pull(repo: Path) -> tuple[bool, str]:
    """Pull fast-forward-only updates from the configured upstream branch (never merges/rebases)."""
    if not repo.is_dir():
        return False, f"Not a directory: {repo}"
    try:
        br = _git(repo, "rev-parse", "--abbrev-ref", "HEAD", timeout=5.0)
    except (subprocess.TimeoutExpired, OSError) as exc:
        return False, f"git rev-parse failed: {exc}"
    branch = br.stdout.strip() if br.returncode == 0 else ""
    if not branch or branch == "HEAD":
        return False, "Cannot pull into detached HEAD."
    upstream = _get_upstream_ref(repo)
    if upstream is None:
        return False, f"Branch '{branch}' has no upstream tracking branch configured."
    try:
        res = _git(repo, "pull", "--ff-only", timeout=60.0)
    except subprocess.TimeoutExpired:
        return False, "git pull timed out after 60 s."
    except OSError as exc:
        return False, f"git pull failed to launch: {exc}"
    if res.returncode != 0:
        return False, _compact_git_output(res.stderr or res.stdout or "git pull --ff-only failed")
    out_lines = (res.stdout or res.stderr or "Already up to date.").strip().splitlines()
    return True, (out_lines[-1] if out_lines else "Already up to date.")


def git_push_all_ready(
    workspace: Path,
    emit: EmitFn | None = None,
    stop: threading.Event | None = None,
    ready_repos: list[dict] | None = None,
) -> list[tuple[str, bool, str]]:
    """Push all clean, ahead, non-`upstream` repos in chronological order (newest first)."""
    if ready_repos is None:
        repos = list_git_repos_chronological(workspace)
        ready = [r for r in repos if r["safe_to_push"]]
    else:
        ready = list(ready_repos)
    results: list[tuple[str, bool, str]] = []
    if not ready:
        if emit:
            emit("[INFO] No clean [ahead] repos ready to push.", "info")
        return results
    for info in ready:
        if stop and stop.is_set():
            if emit:
                emit("[WARN] Batch push cancelled by user.", "warn")
            break
        name = info["name"]
        ok, msg = git_safe_push(info["path"])
        results.append((name, ok, msg))
        if emit:
            emit(f"[{'OK' if ok else 'FAIL'}] {name} (↑{info['ahead']}): {msg}", "ok" if ok else "fail")
    return results


@git_history.logged("merge")
def git_merge_branch(repo: Path, source_branch: str, no_ff: bool = False) -> tuple[bool, str]:
    src = source_branch.strip()
    if not src:
        return False, "Source branch cannot be empty."
    cur = _git(repo, "rev-parse", "--abbrev-ref", "HEAD")
    cur_name = cur.stdout.strip() if cur.returncode == 0 else ""
    if src == cur_name:
        return False, f"Cannot merge branch '{src}' into itself."
    args = ["merge"]
    if no_ff:
        args.append("--no-ff")
    args.extend(["--", src])
    res = _git(repo, *args)
    if res.returncode != 0:
        out = (res.stdout + "\n" + res.stderr).strip()
        if "conflict" in out.lower():
            return False, f"Merge conflict merging '{src}' into '{cur_name}'. Resolve in VS Code/GitHub Desktop or run `git merge --abort`."
        return False, out or "git merge failed"
    return True, (res.stdout or f"Merged '{src}' into '{cur_name}'.").strip().splitlines()[0]


AGENT_PROGRAMS = ("claude", "antigravity", "language_server", "gemini", "codex", "cursor")


def _started_by_agent() -> bool:
    """True if an AI app is anywhere above this process, or if that can't be found out."""
    if any(k in ("CLAUDECODE", "GEMINI_CLI") or k.startswith("ANTIGRAVITY_") for k in os.environ):
        return True
    try:
        return any(p.name().lower().startswith(AGENT_PROGRAMS) for p in psutil.Process().parents())
    except psutil.Error:
        return True


def _owner_confirm(repo: Path) -> ConfirmFn:
    """Asks for the project's name to be typed, once for each different deletion. Refuses without asking when there is
    no real terminal or an AI app started this. A strong hint that it is the owner, not proof."""
    answers: dict[str, bool] = {}

    def ask(why: str) -> bool:
        if why not in answers:
            name = Path(os.path.abspath(repo)).name
            if not name or not (sys.stdin and sys.stdin.isatty() and sys.stdout.isatty()) or _started_by_agent():
                return False
            what = why.split(" Only the owner")[0]
            print(what)
            try:
                typed = input(f"To allow it, type the project's name ({name}); anything else stops: ")
            except (EOFError, KeyboardInterrupt):  # NUL also calls itself a terminal on Windows
                typed = ""
            answers[why] = typed.strip() == name
            if answers[why]:
                git_history.record("allow", repo, git_history.OK, f"Allowed by typing the name: {what}")
        return answers[why]
    return ask


def _run_script(script: HygieneScript, workspace: Path, emit: EmitFn, stop: threading.Event, apply: bool) -> int:
    """Run a check or fix; a fix that was applied goes into the history with what it changed."""
    if not apply or script.safety != "CONFIRM":
        return script.fn(workspace, emit, stop, apply)
    done: list[str] = []
    failed: list[str] = []

    def watch(text: str, tag: str = "info") -> None:
        line = text.strip()
        for mark, found in (("[OK]", done), ("[FAIL]", failed)):
            if line.startswith(mark):
                found.append(line.removeprefix(mark).strip())
        emit(text, tag)

    try:
        code = script.fn(workspace, watch, stop, True)
    except Exception as exc:
        git_history.record("fix", None, git_history.FAILED, f"{script.name}: stopped by {type(exc).__name__}")
        raise
    git_history.record("fix", None, git_history.FAILED if code or failed else git_history.OK,
                       f"{script.name}: {'; '.join([*(f'failed: {f}' for f in failed), *done]) or 'nothing changed'}")
    return code


def _cli_emit(text: str, tag: str = "info") -> None:
    _ = tag
    print(text, flush=True)


def run_cli_interactive(workspace: Path) -> int:
    while True:
        print(f"\n=== Workspace Hygiene Menu ({workspace}) ===")
        for idx, s in enumerate(SCRIPTS, 1):
            badge = "CONFIRM  " if s.safety == "CONFIRM" else "READ-ONLY"
            print(f"  {idx:>2}. [{badge}] [{s.category:<8}] {s.name} — {s.summary}")
        print("   q. Quit")
        choice = input("\nSelect script number (or q): ").strip().lower()
        if choice in ("q", "quit", "exit", ""):
            return 0
        if not choice.isdigit() or not (1 <= int(choice) <= len(SCRIPTS)):
            print("Invalid choice.")
            continue
        script = SCRIPTS[int(choice) - 1]
        print(f"\n> {script.name}: {script.details}\n")
        do_apply = False
        if script.safety == "CONFIRM":
            ans = input("Apply changes? [y = apply / Enter = dry-run preview]: ").strip().lower()
            do_apply = ans in ("y", "yes")
        start = time.monotonic()
        rc = _run_script(script, workspace, _cli_emit, threading.Event(), do_apply)
        print(f"\n[Done in {time.monotonic() - start:.1f}s — exit code {rc}]")


def launch_gui(workspace: Path) -> int:
    git_history.in_window = True
    import tkinter as tk
    from tkinter import filedialog, messagebox, scrolledtext, ttk

    BG = "#0e131a"
    CARD = "#161e29"
    PANEL = "#111822"
    BORDER = "#243041"
    FG = "#e6edf3"
    DIM = "#8b9bb0"
    CYAN = "#38bdf8"
    GREEN = "#34d399"
    AMBER = "#fbbf24"
    RED = "#f87171"

    root = tk.Tk()
    root.title("SOL Workspace Hygiene — Python Runner")
    root.geometry("1120x740")
    root.minsize(860, 560)
    root.configure(bg=BG)

    msg_queue: queue.Queue[tuple[str, str]] = queue.Queue()
    stop_event = threading.Event()
    worker_ref: dict[str, threading.Thread | None] = {"thread": None}
    run_started: dict[str, float] = {"at": 0.0}
    selected_id = tk.StringVar(value=SCRIPTS[0].id)
    ws_var = tk.StringVar(value=str(workspace))
    filter_var = tk.StringVar(value="")
    status_var = tk.StringVar(value="Ready — choose a script and click Run.")

    # Top bar
    top = tk.Frame(root, bg=PANEL, highlightthickness=1, highlightbackground=BORDER)
    top.pack(fill="x", padx=12, pady=(12, 8))

    tk.Label(top, text="SOL WORKSPACE HYGIENE", bg=PANEL, fg=CYAN, font=("Segoe UI", 12, "bold")).pack(side="left", padx=(12, 16), pady=10)
    tk.Label(top, text="Workspace:", bg=PANEL, fg=DIM, font=("Segoe UI", 9)).pack(side="left")
    tk.Entry(top, textvariable=ws_var, bg=BG, fg=FG, insertbackground=FG, relief="flat", font=("Consolas", 10), width=36).pack(side="left", padx=8, ipady=4)

    def browse_ws() -> None:
        chosen = filedialog.askdirectory(initialdir=ws_var.get() or str(DEFAULT_WORKSPACE))
        if chosen:
            ws_var.set(chosen)

    tk.Button(top, text="Browse…", command=browse_ws, bg=CARD, fg=FG, activebackground=BORDER, activeforeground=FG, relief="flat", padx=10, pady=4).pack(side="left", padx=(0, 12))

    def _run_all_clicked() -> None:
        select_script("run_all_audits")
        start_run(False)

    def _open_allowlist() -> None:
        target, created = init_allowlist_file()
        status_var.set(f"{'Created' if created else 'Opened'} allowlist: {target}")
        try:
            if hasattr(os, "startfile"):
                os.startfile(str(target))  # type: ignore[attr-defined]
        except OSError as exc:
            status_var.set(f"Allowlist ready at {target} (could not open: {exc})")

    def _open_git_actions() -> None:
        ws_path = Path(ws_var.get().strip() or str(DEFAULT_WORKSPACE))

        def _format_repo_label(info: dict) -> str:
            tags: list[str] = []
            if info["ahead"] > 0:
                tags.append(f"↑{info['ahead']}")
            if info["behind"] > 0:
                tags.append(f"↓{info['behind']}")
            if info["dirty"] > 0:
                tags.append(f"{info['dirty']} dirty")
            if info["not_unpacked"]:
                tags.append(info["not_unpacked"].split(":")[0])
            if not tags:
                tags.append("clean")
            return f"{info['name']}  [{' · '.join(tags)} | {info['last_label']}]"

        label_to_name: dict[str, str] = {}
        all_entries_ref: dict[str, list[dict]] = {"items": []}

        win = tk.Toplevel(root)
        win.title("SOL Git Actions — Chronological Workbench")
        win.geometry("920x740")
        win.minsize(740, 580)
        win.configure(bg=BG)
        win.transient(root)

        repo_var = tk.StringVar(value="Scanning workspace repos…")
        filter_mode_var = tk.StringVar(value="Needs Attention")
        filter_count_var = tk.StringVar(value="")
        branch_var = tk.StringVar(value="")
        new_branch_var = tk.StringVar(value="")
        merge_branch_var = tk.StringVar(value="")
        no_ff_var = tk.BooleanVar(value=False)
        msg_var = tk.StringVar(value="")
        info_var = tk.StringVar(value="Scanning workspace repositories (newest first)…")
        file_vars: list[tuple[tk.BooleanVar, str]] = []
        busy = {"flag": False}
        refresh_seq = {"n": 0}
        diff_seq = {"n": 0}

        def _safe_after(fn: Callable[[], None]) -> None:
            try:
                if win.winfo_exists():
                    win.after(0, fn)
            except tk.TclError:
                pass

        def _log(text: str, tag: str = "info") -> None:
            msg_queue.put((tag, f"[git-actions] {text}"))

        def _cur_repo_name() -> str:
            return label_to_name.get(repo_var.get(), "")

        def _cur_repo() -> Path:
            return ws_path / _cur_repo_name()

        hdr = tk.Frame(win, bg=PANEL, highlightthickness=1, highlightbackground=BORDER)
        hdr.pack(fill="x", padx=12, pady=(12, 8))
        tk.Label(hdr, text="Filter:", bg=PANEL, fg=DIM, font=("Segoe UI", 9, "bold")).pack(side="left", padx=(10, 4), pady=10)
        filter_cb = ttk.Combobox(
            hdr, textvariable=filter_mode_var,
            values=["Needs Attention", "Ahead", "Dirty", "All"],
            state="readonly", width=15,
        )
        filter_cb.pack(side="left", padx=(0, 4), pady=8)
        tk.Label(hdr, textvariable=filter_count_var, bg=PANEL, fg=CYAN, font=("Consolas", 8)).pack(side="left", padx=(0, 8))
        repo_cb = ttk.Combobox(hdr, textvariable=repo_var, values=["Scanning workspace repos…"], state="disabled", width=36)
        repo_cb.pack(side="left", padx=(0, 8), pady=8)

        # Status line
        tk.Label(win, textvariable=info_var, bg=BG, fg=CYAN, font=("Consolas", 9), anchor="w").pack(fill="x", padx=14, pady=(0, 6))

        # Branch row
        br_card = tk.Frame(win, bg=CARD, highlightthickness=1, highlightbackground=BORDER)
        br_card.pack(fill="x", padx=12, pady=(0, 8))
        tk.Label(br_card, text="BRANCHES & MERGE", bg=CARD, fg=DIM, font=("Segoe UI", 8, "bold")).pack(anchor="w", padx=10, pady=(8, 4))

        br_row1 = tk.Frame(br_card, bg=CARD)
        br_row1.pack(fill="x", padx=10, pady=(0, 6))
        tk.Label(br_row1, text="Switch:", bg=CARD, fg=FG, font=("Segoe UI", 9)).pack(side="left")
        branch_cb = ttk.Combobox(br_row1, textvariable=branch_var, state="readonly", width=24)
        branch_cb.pack(side="left", padx=6)

        def do_switch() -> None:
            if busy["flag"]:
                return
            target = branch_var.get().strip()
            if not target:
                return
            ok, out = git_create_or_switch_branch(_cur_repo(), target, create=False)
            _log(out, "ok" if ok else "fail")
            status_var.set(out)
            if not ok:
                messagebox.showerror("Switch Branch Failed", out, parent=win)
            refresh_repo()

        tk.Button(br_row1, text="Checkout", command=do_switch, bg=PANEL, fg=FG, relief="flat", padx=10, pady=3).pack(side="left", padx=(0, 14))
        tk.Label(br_row1, text="New:", bg=CARD, fg=FG, font=("Segoe UI", 9)).pack(side="left")
        tk.Entry(br_row1, textvariable=new_branch_var, bg=BG, fg=FG, insertbackground=FG, relief="flat", font=("Consolas", 9), width=20).pack(side="left", padx=6, ipady=3)

        def do_new_branch() -> None:
            if busy["flag"]:
                return
            name = new_branch_var.get().strip()
            if not name:
                messagebox.showwarning("New Branch", "Enter a new branch name first.", parent=win)
                return
            if not messagebox.askyesno("Confirm New Branch", f"Create and switch to branch '{name}' in {_cur_repo_name()}?", parent=win):
                return
            ok, out = git_create_or_switch_branch(_cur_repo(), name, create=True)
            _log(out, "ok" if ok else "fail")
            status_var.set(out)
            if ok:
                new_branch_var.set("")
            else:
                messagebox.showerror("New Branch Failed", out, parent=win)
            refresh_repo()

        tk.Button(br_row1, text="+ Create", command=do_new_branch, bg="#0284c7", fg="white", relief="flat", padx=10, pady=3).pack(side="left")

        br_row2 = tk.Frame(br_card, bg=CARD)
        br_row2.pack(fill="x", padx=10, pady=(0, 10))
        tk.Label(br_row2, text="Merge into current:", bg=CARD, fg=FG, font=("Segoe UI", 9)).pack(side="left")
        merge_cb = ttk.Combobox(br_row2, textvariable=merge_branch_var, state="readonly", width=24)
        merge_cb.pack(side="left", padx=6)
        tk.Checkbutton(br_row2, text="--no-ff", variable=no_ff_var, bg=CARD, fg=DIM, selectcolor=BG, activebackground=CARD, activeforeground=FG).pack(side="left", padx=(0, 8))

        def do_merge() -> None:
            if busy["flag"]:
                return
            src = merge_branch_var.get().strip()
            if not src:
                messagebox.showwarning("Merge Branch", "Select a source branch to merge.", parent=win)
                return
            if not messagebox.askyesno("Confirm Merge", f"Merge '{src}' into the current branch of {_cur_repo_name()}?", parent=win):
                return
            ok, out = git_merge_branch(_cur_repo(), src, no_ff=no_ff_var.get())
            _log(out, "ok" if ok else "fail")
            status_var.set(out)
            if not ok:
                messagebox.showwarning("Merge Stopped", out, parent=win)
            refresh_repo()

        tk.Button(br_row2, text="Merge…", command=do_merge, bg="#92400e", fg="#fef3c7", relief="flat", padx=10, pady=3).pack(side="left")

        # Commit selected files card
        cm_card = tk.Frame(win, bg=CARD, highlightthickness=1, highlightbackground=BORDER)
        cm_card.pack(fill="both", expand=True, padx=12, pady=(0, 8))
        cm_hdr = tk.Frame(cm_card, bg=CARD)
        cm_hdr.pack(fill="x", padx=10, pady=(8, 4))
        tk.Label(cm_hdr, text="COMMIT SELECTED FILES (never git add -A)", bg=CARD, fg=DIM, font=("Segoe UI", 8, "bold")).pack(side="left")

        def toggle_all(val: bool) -> None:
            for v, _ in file_vars:
                v.set(val)

        tk.Button(cm_hdr, text="None", command=lambda: toggle_all(False), bg=PANEL, fg=DIM, relief="flat", font=("Segoe UI", 8), padx=6).pack(side="right", padx=(4, 0))
        tk.Button(cm_hdr, text="All", command=lambda: toggle_all(True), bg=PANEL, fg=FG, relief="flat", font=("Segoe UI", 8), padx=6).pack(side="right")

        f_canvas = tk.Canvas(cm_card, bg=BG, highlightthickness=0, height=150)
        f_scroll = ttk.Scrollbar(cm_card, orient="vertical", command=f_canvas.yview)
        f_inner = tk.Frame(f_canvas, bg=BG)
        f_inner.bind("<Configure>", lambda _e: f_canvas.configure(scrollregion=f_canvas.bbox("all")))
        f_canvas.create_window((0, 0), window=f_inner, anchor="nw")
        f_canvas.configure(yscrollcommand=f_scroll.set)
        f_canvas.pack(side="top", fill="both", expand=True, padx=10, pady=(0, 6))
        f_scroll.place(in_=f_canvas, relx=1.0, rely=0.0, relheight=1.0, anchor="ne")

        # Inline diff preview
        diff_hdr = tk.Label(cm_card, text="DIFF PREVIEW (click 'Diff' on any file above)", bg=CARD, fg=DIM, font=("Segoe UI", 8, "bold"), anchor="w")
        diff_hdr.pack(fill="x", padx=10, pady=(2, 2))
        diff_box = scrolledtext.ScrolledText(
            cm_card, bg="#0a0f14", fg=FG, font=("Consolas", 8),
            relief="flat", height=8, wrap="none", state="disabled", padx=8, pady=4,
        )
        diff_box.pack(fill="x", padx=10, pady=(0, 8))
        diff_box.tag_config("add", foreground=GREEN)
        diff_box.tag_config("del", foreground=RED)
        diff_box.tag_config("hunk", foreground=CYAN)
        diff_box.tag_config("hdr", foreground=DIM)

        def _set_diff_text(content: str, title: str = "DIFF PREVIEW") -> None:
            diff_hdr.config(text=title)
            diff_box.configure(state="normal")
            diff_box.delete("1.0", "end")
            for ln in content.splitlines():
                if ln.startswith("+++") or ln.startswith("---") or ln.startswith("diff ") or ln.startswith("index ") or ln.startswith("==="):
                    tag = "hdr"
                elif ln.startswith("@@"):
                    tag = "hunk"
                elif ln.startswith("+"):
                    tag = "add"
                elif ln.startswith("-"):
                    tag = "del"
                else:
                    tag = ""
                diff_box.insert("end", ln + "\n", tag if tag else ())
            diff_box.configure(state="disabled")

        def show_file_diff(rel_path: str, code: str) -> None:
            rname = _cur_repo_name()
            if not rname:
                return
            rpath = ws_path / rname
            diff_seq["n"] += 1
            seq = diff_seq["n"]
            _set_diff_text("Loading diff…", f"DIFF PREVIEW — {rel_path}")

            def _worker() -> None:
                text = get_file_diff_preview(rpath, rel_path, code=code)
                _safe_after(lambda: _set_diff_text(text, f"DIFF PREVIEW — {rel_path}") if seq == diff_seq["n"] else None)

            threading.Thread(target=_worker, daemon=True).start()

        msg_row = tk.Frame(cm_card, bg=CARD)
        msg_row.pack(fill="x", padx=10, pady=(0, 10))
        tk.Label(msg_row, text="Message:", bg=CARD, fg=FG, font=("Segoe UI", 9)).pack(side="left")
        tk.Entry(msg_row, textvariable=msg_var, bg=BG, fg=FG, insertbackground=FG, relief="flat", font=("Segoe UI", 9)).pack(side="left", fill="x", expand=True, padx=8, ipady=4)

        def do_commit() -> None:
            if busy["flag"]:
                return
            chosen = [p for v, p in file_vars if v.get()]
            msg = msg_var.get().strip()
            if not chosen:
                messagebox.showwarning("Commit", "Check at least one file to commit.", parent=win)
                return
            if not msg:
                messagebox.showwarning("Commit", "Enter a commit message.", parent=win)
                return
            preview = "\n".join(chosen[:10]) + ("\n…" if len(chosen) > 10 else "")
            if not messagebox.askyesno("Confirm Commit", f"Commit {len(chosen)} file(s) in {_cur_repo_name()}?\n\n{preview}\n\nMessage: {msg}", parent=win):
                return
            rpath = _cur_repo()
            _set_busy(True, f"Committing in {rpath.name} (its pre-commit checks may take minutes)…")

            def _worker() -> None:
                ok, out = git_commit_selected(rpath, chosen, msg)

                def _done() -> None:
                    _set_busy(False)
                    _log(out, "ok" if ok else "fail")
                    status_var.set(out)
                    if ok:
                        msg_var.set("")
                    else:
                        messagebox.showerror("Commit Failed", out, parent=win)
                    refresh_repo()

                _safe_after(_done)

            threading.Thread(target=_worker, daemon=True).start()

        def _set_busy(state: bool, text: str = "") -> None:
            busy["flag"] = state
            btn_state = "disabled" if state else "normal"
            cb_state = "disabled" if (state or not label_to_name) else "readonly"
            repo_cb.configure(state=cb_state)
            filter_cb.configure(state="disabled" if state else "readonly")
            pull_btn.configure(state=btn_state if label_to_name else "disabled")
            push_btn.configure(state=btn_state if label_to_name else "disabled")
            commit_push_btn.configure(state=btn_state if label_to_name else "disabled")
            push_all_btn.configure(state=btn_state if label_to_name else "disabled")
            gi_batch_btn.configure(state=btn_state if label_to_name else "disabled")
            commit_btn.configure(state=btn_state if label_to_name else "disabled")
            refresh_btn.configure(state=btn_state)
            if text:
                info_var.set(text)

        def _filtered_entries(entries: list[dict]) -> list[dict]:
            mode = filter_mode_var.get()
            if mode == "Ahead":
                return [e for e in entries if e["ahead"] > 0]
            if mode == "Dirty":
                return [e for e in entries if e["dirty"] > 0]
            if mode == "Needs Attention":
                return [e for e in entries if e["ahead"] > 0 or e["behind"] > 0 or e["dirty"] > 0 or e["not_unpacked"]]
            return list(entries)

        def _apply_repo_list(entries: list[dict], keep_name: str | None = None, *, allow_fallback: bool = True) -> None:
            all_entries_ref["items"] = list(entries)
            shown = _filtered_entries(entries)
            if not shown and entries and allow_fallback and filter_mode_var.get() != "All":
                filter_mode_var.set("All")
                shown = list(entries)
            filter_count_var.set(f"{len(shown)}/{len(entries)}")
            label_to_name.clear()
            new_values: list[str] = []
            selected_lbl = ""
            for entry in shown:
                lbl = _format_repo_label(entry)
                label_to_name[lbl] = entry["name"]
                new_values.append(lbl)
                if keep_name and entry["name"] == keep_name:
                    selected_lbl = lbl
            if not new_values:
                msg = f"(no repos match '{filter_mode_var.get()}')" if entries else "(no Git repos found)"
                repo_cb["values"] = [msg]
                repo_var.set(msg)
                info_var.set(f"No matching repositories for filter '{filter_mode_var.get()}'.")
                _set_busy(False)
                for w in f_inner.winfo_children():
                    w.destroy()
                file_vars.clear()
                _set_diff_text("", "DIFF PREVIEW")
                tk.Label(f_inner, text=msg, bg=BG, fg=AMBER, font=("Consolas", 9)).pack(anchor="w", padx=8, pady=8)
                return
            repo_cb["values"] = new_values
            if selected_lbl:
                repo_var.set(selected_lbl)
            else:
                repo_var.set(new_values[0])
            _set_busy(False)

        def _on_filter_changed(*_args: object) -> None:
            if busy["flag"] or not all_entries_ref["items"]:
                return
            _apply_repo_list(all_entries_ref["items"], keep_name=_cur_repo_name(), allow_fallback=False)
            if label_to_name:
                refresh_repo()

        def do_commit_and_push() -> None:
            if busy["flag"]:
                return
            rname = _cur_repo_name()
            if not rname:
                return
            chosen = [p for v, p in file_vars if v.get()]
            msg = msg_var.get().strip()
            if not chosen:
                messagebox.showwarning("Commit & Push", "Check at least one file to commit.", parent=win)
                return
            if not msg:
                messagebox.showwarning("Commit & Push", "Enter a commit message.", parent=win)
                return
            preview = "\n".join(chosen[:10]) + ("\n…" if len(chosen) > 10 else "")
            if not messagebox.askyesno(
                "Confirm Commit & Push",
                f"Commit {len(chosen)} file(s) and Safe Push {rname}? (never --force)\n\n{preview}\n\nMessage: {msg}",
                parent=win,
            ):
                return
            rpath = _cur_repo()
            _set_busy(True, f"Committing & pushing {rname}…")

            def _worker() -> None:
                ok_c, out_c = git_commit_selected(rpath, chosen, msg)
                if not ok_c:
                    def _fail_c() -> None:
                        _set_busy(False)
                        _log(f"{rname} commit failed: {out_c}", "fail")
                        status_var.set(out_c)
                        messagebox.showerror("Commit Failed", out_c, parent=win)
                        refresh_repo()
                    _safe_after(_fail_c)
                    return
                ok_p, out_p = git_safe_push(rpath)

                def _done() -> None:
                    _set_busy(False)
                    msg_var.set("")
                    _log(f"{rname}: {out_c}", "ok")
                    _log(f"{rname}: {out_p}", "ok" if ok_p else "fail")
                    status_var.set(out_p if ok_p else f"Committed, push blocked: {out_p}")
                    if not ok_p:
                        messagebox.showwarning("Committed — Push Blocked / Failed", f"Commit succeeded:\n{out_c}\n\nPush failed:\n{out_p}", parent=win)
                    _reload_repo_list_async(keep_name=rname)

                _safe_after(_done)

            threading.Thread(target=_worker, daemon=True).start()

        def do_batch_gitignore() -> None:
            if busy["flag"]:
                return
            _set_busy(True, "Scanning for .gitignore-only repos…")

            def _scan_worker() -> None:
                gi_repos = find_gitignore_only_repos(ws_path)

                def _confirm() -> None:
                    if not gi_repos:
                        _set_busy(False)
                        messagebox.showinfo("Commit .gitignore", "No repos found where .gitignore is the ONLY changed file.", parent=win)
                        refresh_repo()
                        return
                    lines = [f"Commit ONLY .gitignore in {len(gi_repos)} repo(s) with message:\n  \"chore: update .gitignore\"\n"]
                    for r in gi_repos[:15]:
                        lines.append(f"  • {r['name']} ([{r['code']}] {r['rel']})")
                    if len(gi_repos) > 15:
                        lines.append(f"  … and {len(gi_repos) - 15} more")
                    if not messagebox.askyesno("Confirm Batch .gitignore Commit", "\n".join(lines), parent=win):
                        _set_busy(False)
                        refresh_repo()
                        return
                    _set_busy(True, f"Committing .gitignore in {len(gi_repos)} repo(s)…")

                    def _apply_worker() -> None:
                        results = batch_commit_gitignore(
                            gi_repos,
                            emit=lambda text, tag="info": msg_queue.put((tag, f"[gitignore-batch] {text}")),
                        )

                        def _finish() -> None:
                            _set_busy(False)
                            ok_n = sum(1 for _, ok, _ in results if ok)
                            fail_n = len(results) - ok_n
                            summary = [f"Committed .gitignore in {ok_n}/{len(results)} repo(s)."]
                            if fail_n:
                                summary.append("\nFailed:")
                                for name, ok, m in results:
                                    if not ok:
                                        summary.append(f"  • {name}: {m}")
                            else:
                                summary.append("\nThey are now clean & ready for 'Push All Ready'.")
                            messagebox.showinfo("Batch .gitignore Complete", "\n".join(summary), parent=win)
                            _reload_repo_list_async(keep_name=_cur_repo_name())

                        _safe_after(_finish)

                    threading.Thread(target=_apply_worker, daemon=True).start()

                _safe_after(_confirm)

            threading.Thread(target=_scan_worker, daemon=True).start()

        def _reload_repo_list_async(keep_name: str | None = None) -> None:
            if busy["flag"]:
                return
            _set_busy(True, "Scanning workspace repositories (newest first)…")

            def _worker() -> None:
                entries = list_git_repos_chronological(ws_path)

                def _done() -> None:
                    _apply_repo_list(entries, keep_name=keep_name)
                    if entries:
                        refresh_repo()

                _safe_after(_done)

            threading.Thread(target=_worker, daemon=True).start()

        def do_pull() -> None:
            if busy["flag"]:
                return
            rname = _cur_repo_name()
            if not rname:
                return
            rpath = _cur_repo()
            if not messagebox.askyesno("Confirm Safe Pull", f"Run `git pull --ff-only` on {rname}? (refuses to overwrite conflicting local work)", parent=win):
                return
            _set_busy(True, f"Pulling {rname}…")

            def _worker() -> None:
                ok, out = git_safe_pull(rpath)

                def _done() -> None:
                    _set_busy(False)
                    _log(f"{rname} pull: {out}", "ok" if ok else "fail")
                    status_var.set(out)
                    if not ok:
                        messagebox.showwarning("Pull Stopped / Failed", out, parent=win)
                    _reload_repo_list_async(keep_name=rname)

                _safe_after(_done)

            threading.Thread(target=_worker, daemon=True).start()

        def do_push() -> None:
            if busy["flag"]:
                return
            rname = _cur_repo_name()
            if not rname:
                return
            rpath = _cur_repo()
            if not messagebox.askyesno("Confirm Safe Push", f"Run pre-push secret/filename check and push current branch of {rname}? (never --force)", parent=win):
                return
            _set_busy(True, f"Pushing {rname}…")

            def _worker() -> None:
                ok, out = git_safe_push(rpath)

                def _done() -> None:
                    _set_busy(False)
                    _log(f"{rname}: {out}", "ok" if ok else "fail")
                    status_var.set(out)
                    if not ok:
                        messagebox.showwarning("Push Blocked / Failed", out, parent=win)
                    _reload_repo_list_async(keep_name=rname)

                _safe_after(_done)

            threading.Thread(target=_worker, daemon=True).start()

        def do_push_all() -> None:
            if busy["flag"]:
                return
            _set_busy(True, "Scanning workspace repos for ready pushes…")

            def _scan_worker() -> None:
                entries = list_git_repos_chronological(ws_path)
                ready = [e for e in entries if e["safe_to_push"]]
                held = [e for e in entries if e["ahead"] > 0 and not e["safe_to_push"]]

                def _confirm_and_push() -> None:
                    _apply_repo_list(entries, keep_name=_cur_repo_name())
                    if not ready:
                        lines = ["No clean [ahead] repos are ready to push."]
                        if held:
                            lines.append("\nHeld back (commit or resolve manually first):")
                            for h in held[:12]:
                                lines.append(f"  • {h['name']} (↑{h['ahead']}): {h['hold_reason']}")
                        messagebox.showinfo("Push All Ready", "\n".join(lines), parent=win)
                        refresh_repo()
                        return
                    lines = [f"Push {len(ready)} clean repo(s) in chronological order (newest first)?\n"]
                    for r in ready:
                        lines.append(f"  • {r['name']} ({r['branch']} ↑{r['ahead']}, {r['last_label']})")
                    if held:
                        lines.append(f"\nHeld back ({len(held)}):")
                        for h in held[:8]:
                            lines.append(f"  • {h['name']} (↑{h['ahead']}): {h['hold_reason']}")
                    if not messagebox.askyesno("Confirm Push All Ready", "\n".join(lines), parent=win):
                        refresh_repo()
                        return

                    _set_busy(True, f"Pushing {len(ready)} repo(s) (newest first)…")

                    def _push_worker() -> None:
                        results = git_push_all_ready(
                            ws_path,
                            emit=lambda text, tag="info": msg_queue.put((tag, f"[push-all] {text}")),
                            ready_repos=ready,
                        )

                        def _finish() -> None:
                            _set_busy(False)
                            ok_n = sum(1 for _, ok, _ in results if ok)
                            fail_n = len(results) - ok_n
                            summary = [f"Pushed {ok_n}/{len(results)} repo(s) successfully."]
                            if fail_n:
                                summary.append(f"\nFailed / blocked ({fail_n}):")
                                for name, ok, msg in results:
                                    if not ok:
                                        summary.append(f"  • {name}: {msg}")
                            status_var.set(f"Push All done: {ok_n} ok, {fail_n} failed.")
                            messagebox.showinfo("Push All Complete", "\n".join(summary), parent=win)
                            _reload_repo_list_async(keep_name=_cur_repo_name())

                        _safe_after(_finish)

                    threading.Thread(target=_push_worker, daemon=True).start()

                _safe_after(_confirm_and_push)

            threading.Thread(target=_scan_worker, daemon=True).start()

        commit_btn = tk.Button(msg_row, text="Commit Selected", command=do_commit, bg="#0284c7", fg="white", relief="flat", font=("Segoe UI", 9, "bold"), padx=10, pady=4, state="disabled")
        commit_btn.pack(side="left", padx=(0, 6))
        commit_push_btn = tk.Button(msg_row, text="Commit & Push", command=do_commit_and_push, bg="#0369a1", fg="white", relief="flat", font=("Segoe UI", 9, "bold"), padx=10, pady=4, state="disabled")
        commit_push_btn.pack(side="left", padx=(0, 6))
        pull_btn = tk.Button(msg_row, text="⬇ Pull", command=do_pull, bg="#334155", fg="white", relief="flat", font=("Segoe UI", 9, "bold"), padx=10, pady=4, state="disabled")
        pull_btn.pack(side="left", padx=(0, 6))
        push_btn = tk.Button(msg_row, text="⬆ Safe Push", command=do_push, bg="#0f766e", fg="white", relief="flat", font=("Segoe UI", 9, "bold"), padx=10, pady=4, state="disabled")
        push_btn.pack(side="left")

        def refresh_repo(*_args: object) -> None:
            rname = _cur_repo_name()
            if not rname:
                return
            rpath = ws_path / rname
            refresh_seq["n"] += 1
            seq = refresh_seq["n"]
            info_var.set(f"Loading {rname}…")

            def _worker() -> None:
                details = get_repo_git_details(rpath)

                def _render() -> None:
                    if seq != refresh_seq["n"]:
                        return
                    for w in f_inner.winfo_children():
                        w.destroy()
                    file_vars.clear()
                    if details["error"]:
                        info_var.set(f"Error: {details['error']}")
                        return
                    br = details["branch"]
                    branches = details["branches"]
                    branch_cb["values"] = branches
                    merge_cb["values"] = [b for b in branches if b != br]
                    if br in branches:
                        branch_var.set(br)
                    if merge_branch_var.get() == br:
                        merge_branch_var.set("")
                    sync = f"↑{details['ahead']} ↓{details['behind']}"
                    info_var.set(f"Branch: {br}   |   {sync}   |   {len(details['files'])} changed file(s)")
                    _set_diff_text("", "DIFF PREVIEW (click 'Diff' on any file above)")
                    if not details["files"]:
                        text, color = (details["not_unpacked"], AMBER) if details["not_unpacked"] else ("Working tree clean.", GREEN)
                        tk.Label(f_inner, text=text, bg=BG, fg=color, font=("Consolas", 9)).pack(anchor="w", padx=8, pady=8)
                        return
                    for code, rel in details["files"]:
                        var = tk.BooleanVar(value=False)
                        file_vars.append((var, rel))
                        row = tk.Frame(f_inner, bg=BG)
                        row.pack(fill="x", padx=6, pady=1)
                        tk.Checkbutton(
                            row, text=f"[{code}] {rel}", variable=var,
                            bg=BG, fg=FG, selectcolor=CARD, activebackground=BG, activeforeground=CYAN,
                            font=("Consolas", 9), anchor="w",
                        ).pack(side="left", fill="x", expand=True)
                        tk.Button(
                            row, text="Diff", command=lambda r=rel, c=code: show_file_diff(r, c),
                            bg=PANEL, fg=DIM, activebackground=BORDER, activeforeground=FG,
                            relief="flat", font=("Segoe UI", 7), padx=6, pady=0, cursor="hand2",
                        ).pack(side="right", padx=(6, 2))

                _safe_after(_render)

            threading.Thread(target=_worker, daemon=True).start()

        refresh_btn = tk.Button(hdr, text="⟳ Refresh", command=lambda: _reload_repo_list_async(keep_name=_cur_repo_name()), bg=CARD, fg=FG, relief="flat", padx=8, pady=4, state="disabled")
        refresh_btn.pack(side="left", padx=(0, 6))
        gi_batch_btn = tk.Button(hdr, text="Commit .gitignore", command=do_batch_gitignore, bg="#334155", fg=FG, relief="flat", font=("Segoe UI", 8, "bold"), padx=8, pady=4, cursor="hand2", state="disabled")
        gi_batch_btn.pack(side="left", padx=(0, 6))
        push_all_btn = tk.Button(hdr, text="⬆ Push All Ready", command=do_push_all, bg="#0f766e", fg="white", relief="flat", font=("Segoe UI", 8, "bold"), padx=8, pady=4, cursor="hand2", state="disabled")
        push_all_btn.pack(side="left")
        filter_cb.bind("<<ComboboxSelected>>", _on_filter_changed)
        repo_cb.bind("<<ComboboxSelected>>", refresh_repo)
        _reload_repo_list_async()

    tk.Button(top, text="▶ Run All Audits", command=_run_all_clicked, bg="#0f766e", fg="white", activebackground="#115e59", activeforeground="white", relief="flat", font=("Segoe UI", 8, "bold"), padx=10, pady=4, cursor="hand2").pack(side="right", padx=(0, 10))
    tk.Button(top, text="Git Actions…", command=_open_git_actions, bg="#1d4ed8", fg="white", activebackground="#1e40af", activeforeground="white", relief="flat", font=("Segoe UI", 8, "bold"), padx=10, pady=4, cursor="hand2").pack(side="right", padx=(0, 8))
    tk.Button(top, text="Allowlist…", command=_open_allowlist, bg=CARD, fg=FG, activebackground=BORDER, activeforeground=FG, relief="flat", font=("Segoe UI", 8), padx=8, pady=4, cursor="hand2").pack(side="right", padx=(0, 8))
    tk.Label(top, text="READ-ONLY + CONFIRM FIXES", bg="#113128", fg=GREEN, font=("Segoe UI", 8, "bold"), padx=8, pady=4).pack(side="right", padx=(12, 8))

    main = tk.Frame(root, bg=BG)
    main.pack(fill="both", expand=True, padx=12, pady=(0, 8))

    # Left: filter + scrollable script cards
    left = tk.Frame(main, bg=CARD, width=320, highlightthickness=1, highlightbackground=BORDER)
    left.pack(side="left", fill="y", padx=(0, 10))
    left.pack_propagate(False)

    tk.Label(left, text="SCRIPTS", bg=CARD, fg=DIM, font=("Segoe UI", 8, "bold")).pack(anchor="w", padx=12, pady=(10, 4))
    tk.Entry(left, textvariable=filter_var, bg=BG, fg=FG, insertbackground=FG, relief="flat", font=("Segoe UI", 9)).pack(fill="x", padx=10, pady=(0, 6), ipady=3)

    list_canvas = tk.Canvas(left, bg=CARD, highlightthickness=0)
    list_scroll = ttk.Scrollbar(left, orient="vertical", command=list_canvas.yview)
    list_inner = tk.Frame(list_canvas, bg=CARD)
    list_inner.bind("<Configure>", lambda _e: list_canvas.configure(scrollregion=list_canvas.bbox("all")))
    list_win = list_canvas.create_window((0, 0), window=list_inner, anchor="nw")
    list_canvas.bind("<Configure>", lambda e: list_canvas.itemconfigure(list_win, width=e.width))
    list_canvas.configure(yscrollcommand=list_scroll.set)
    list_canvas.pack(side="left", fill="both", expand=True, padx=(4, 0), pady=(0, 6))
    list_scroll.pack(side="right", fill="y", pady=(0, 6))

    def _on_mousewheel(event: object) -> None:
        delta = int(getattr(event, "delta", 0))
        if delta:
            list_canvas.yview_scroll(-1 if delta > 0 else 1, "units")

    list_canvas.bind("<Enter>", lambda _e: list_canvas.bind_all("<MouseWheel>", _on_mousewheel))
    list_canvas.bind("<Leave>", lambda _e: list_canvas.unbind_all("<MouseWheel>"))

    btn_widgets: dict[str, tk.Frame] = {}

    def _update_cli_label() -> None:
        s = SCRIPT_MAP[selected_id.get()]
        flag = " --dry-run" if s.safety == "CONFIRM" else ""
        cli_lbl.config(text=f'CLI: python -m sol_control_hud.workspace_hygiene --run {s.id}{flag} --workspace "{ws_var.get()}"')

    def select_script(script_id: str) -> None:
        selected_id.set(script_id)
        s = SCRIPT_MAP[script_id]
        title_lbl.config(text=s.name)
        meta_lbl.config(text=f"Category: {s.category}   •   Safety: {s.safety}")
        meta_lbl.config(fg=AMBER if s.safety == "CONFIRM" else CYAN)
        desc_lbl.config(text=s.details)
        _update_cli_label()
        apply_btn.config(state="normal" if s.safety == "CONFIRM" else "disabled")
        for sid, frame in btn_widgets.items():
            active = sid == script_id
            frame.config(bg="#1d2d42" if active else CARD, highlightbackground=CYAN if active else BORDER)
            for child in frame.winfo_children():
                child.config(bg="#1d2d42" if active else CARD)

    def render_cards(*_args: object) -> None:
        q = filter_var.get().strip().lower()
        for w in list_inner.winfo_children():
            w.destroy()
        btn_widgets.clear()
        for s in SCRIPTS:
            hay = f"{s.name} {s.category} {s.summary} {s.safety}".lower()
            if q and q not in hay:
                continue
            card = tk.Frame(list_inner, bg=CARD, highlightthickness=1, highlightbackground=BORDER, cursor="hand2")
            card.pack(fill="x", padx=6, pady=3)
            badge_col = AMBER if s.safety == "CONFIRM" else GREEN
            hdr = tk.Label(card, text=f"{s.name}", bg=CARD, fg=FG, font=("Segoe UI", 9, "bold"), anchor="w")
            hdr.pack(fill="x", padx=8, pady=(6, 0))
            sub = tk.Label(card, text=f"[{s.category} · {s.safety}] {s.summary}", bg=CARD, fg=badge_col if s.safety == "CONFIRM" else DIM, font=("Segoe UI", 8), anchor="w", justify="left", wraplength=270)
            sub.pack(fill="x", padx=8, pady=(2, 6))
            for w in (card, hdr, sub):
                w.bind("<Button-1>", lambda _e, sid=s.id: select_script(sid))
            btn_widgets[s.id] = card
        if selected_id.get() in btn_widgets:
            select_script(selected_id.get())

    # Right: description card + live output console
    right = tk.Frame(main, bg=BG)
    right.pack(side="left", fill="both", expand=True)

    info_card = tk.Frame(right, bg=CARD, highlightthickness=1, highlightbackground=BORDER)
    info_card.pack(fill="x", pady=(0, 8))

    title_lbl = tk.Label(info_card, text="", bg=CARD, fg=FG, font=("Segoe UI", 13, "bold"), anchor="w")
    title_lbl.pack(fill="x", padx=14, pady=(10, 2))
    meta_lbl = tk.Label(info_card, text="", bg=CARD, fg=CYAN, font=("Segoe UI", 9), anchor="w")
    meta_lbl.pack(fill="x", padx=14)
    desc_lbl = tk.Label(info_card, text="", bg=CARD, fg=DIM, font=("Segoe UI", 9), anchor="w", justify="left", wraplength=700)
    desc_lbl.pack(fill="x", padx=14, pady=(6, 6))
    cli_lbl = tk.Label(info_card, text="", bg=PANEL, fg=GREEN, font=("Consolas", 8), anchor="w", padx=8, pady=4)
    cli_lbl.pack(fill="x", padx=14, pady=(0, 10))

    actions = tk.Frame(info_card, bg=CARD)
    actions.pack(fill="x", padx=14, pady=(0, 10))

    def append_line(text: str, tag: str = "info") -> None:
        console.configure(state="normal")
        console.insert("end", text + "\n", tag)
        console.see("end")
        console.configure(state="disabled")

    def copy_cli() -> None:
        s = SCRIPT_MAP[selected_id.get()]
        cmd = f'python -m sol_control_hud.workspace_hygiene --run {s.id} --workspace "{ws_var.get()}"'
        root.clipboard_clear()
        root.clipboard_append(cmd)
        status_var.set("Copied CLI command to clipboard.")

    def clear_log() -> None:
        console.configure(state="normal")
        console.delete("1.0", "end")
        console.configure(state="disabled")
        status_var.set("Log cleared.")

    def save_log() -> None:
        content = console.get("1.0", "end").strip()
        if not content:
            status_var.set("Nothing to save yet.")
            return
        stamp = datetime.now().strftime("%Y%m%d-%H%M%S")
        path = filedialog.asksaveasfilename(
            defaultextension=".txt",
            initialfile=f"workspace-hygiene-{selected_id.get()}-{stamp}.txt",
            filetypes=[("Markdown", "*.md"), ("Text files", "*.txt"), ("All files", "*.*")],
        )
        if path:
            Path(path).write_text(content + "\n", encoding="utf-8")
            status_var.set(f"Saved log to {path}")

    def stop_run() -> None:
        stop_event.set()
        status_var.set("Stopping current run…")

    def start_run(do_apply: bool = False) -> None:
        t = worker_ref["thread"]
        if t and t.is_alive():
            status_var.set("A script is already running — wait or press Stop.")
            return
        script = SCRIPT_MAP[selected_id.get()]
        target_ws = Path(ws_var.get().strip() or str(DEFAULT_WORKSPACE))
        if do_apply:
            ok = messagebox.askyesno(
                "Confirm Apply",
                f"Run '{script.name}' with APPLY enabled on:\n{target_ws}\n\n"
                "Tip: Run the preview button first if you haven't reviewed the changes.",
            )
            if not ok:
                status_var.set("Cancelled — no changes made.")
                return
        stop_event.clear()
        run_started["at"] = time.monotonic()
        run_btn.config(state="disabled")
        apply_btn.config(state="disabled")
        stop_btn.config(state="normal")
        mode_tag = " [APPLY]" if do_apply else ""
        status_var.set(f"Running: {script.name}{mode_tag}…")
        append_line(f"\n[{datetime.now().strftime('%H:%M:%S')}] Starting {script.name}{mode_tag}...", "header")

        def worker() -> None:
            def q_emit(text: str, tag: str = "info") -> None:
                msg_queue.put((tag, text))

            try:
                rc = _run_script(script, target_ws, q_emit, stop_event, do_apply)
            except Exception as exc:
                q_emit(f"[FAIL] Unexpected error: {exc}", "fail")
                rc = 1
            elapsed = time.monotonic() - run_started["at"]
            msg_queue.put(("__DONE__", f"{rc}|{elapsed:.1f}|{script.name}"))

        th = threading.Thread(target=worker, daemon=True)
        worker_ref["thread"] = th
        th.start()

    run_btn = tk.Button(actions, text="▶ Run / Preview", command=lambda: start_run(False), bg="#0284c7", fg="white", activebackground="#0369a1", activeforeground="white", relief="flat", font=("Segoe UI", 9, "bold"), padx=14, pady=6, cursor="hand2")
    run_btn.pack(side="left", padx=(0, 8))
    apply_btn = tk.Button(actions, text="✓ Apply Fix…", command=lambda: start_run(True), bg="#92400e", fg="#fef3c7", activebackground="#b45309", activeforeground="white", relief="flat", font=("Segoe UI", 9, "bold"), padx=12, pady=6, state="disabled", cursor="hand2")
    apply_btn.pack(side="left", padx=(0, 8))
    stop_btn = tk.Button(actions, text="■ Stop", command=stop_run, bg=CARD, fg=RED, activebackground=BORDER, activeforeground=RED, relief="flat", font=("Segoe UI", 9), padx=12, pady=6, state="disabled", cursor="hand2")
    stop_btn.pack(side="left", padx=(0, 8))
    tk.Button(actions, text="Copy CLI", command=copy_cli, bg=CARD, fg=FG, activebackground=BORDER, activeforeground=FG, relief="flat", font=("Segoe UI", 9), padx=10, pady=6).pack(side="left", padx=(0, 8))
    tk.Button(actions, text="Clear Log", command=clear_log, bg=CARD, fg=DIM, activebackground=BORDER, activeforeground=FG, relief="flat", font=("Segoe UI", 9), padx=10, pady=6).pack(side="left", padx=(0, 8))
    tk.Button(actions, text="Save Log…", command=save_log, bg=CARD, fg=DIM, activebackground=BORDER, activeforeground=FG, relief="flat", font=("Segoe UI", 9), padx=10, pady=6).pack(side="right")

    feed_card = tk.Frame(right, bg=PANEL, highlightthickness=1, highlightbackground=BORDER)
    feed_card.pack(fill="both", expand=True)
    tk.Label(feed_card, text="LIVE OUTPUT FEED", bg=PANEL, fg=DIM, font=("Segoe UI", 8, "bold")).pack(anchor="w", padx=12, pady=(8, 4))

    console = scrolledtext.ScrolledText(
        feed_card, bg="#0a0f14", fg=FG, insertbackground=FG,
        font=("Consolas", 9), relief="flat", wrap="word", state="disabled", padx=10, pady=8,
    )
    console.pack(fill="both", expand=True, padx=8, pady=(0, 8))
    console.tag_config("header", foreground=CYAN, font=("Consolas", 9, "bold"))
    console.tag_config("ok", foreground=GREEN)
    console.tag_config("warn", foreground=AMBER)
    console.tag_config("fail", foreground=RED)
    console.tag_config("info", foreground=FG)

    tk.Label(root, textvariable=status_var, bg=PANEL, fg=DIM, font=("Segoe UI", 8), anchor="w", padx=12, pady=6).pack(fill="x", side="bottom")

    ttk.Style().theme_use("clam")
    filter_var.trace_add("write", render_cards)
    ws_var.trace_add("write", lambda *_a: _update_cli_label())
    render_cards()
    select_script(SCRIPTS[0].id)
    append_line("Ready. Run any check on the left to stream output here. CONFIRM fixes always preview before applying.", "info")
    latest = load_latest_snapshot()
    if latest:
        append_line("", "info")
        append_line(f"=== Last Scheduled Scan ({latest.get('generated_at', '?')}) ===", "header")
        sc = int(latest.get("score", 0))
        append_line(f"Score: {sc}/100 ({latest.get('grade', '?')})  |  Ahead: {len(latest.get('ahead') or [])}  |  Missing .gitignore: {len(latest.get('missing_gitignore') or [])}  |  Risky files: {len(latest.get('risky_tracked_files') or [])}", "ok" if sc >= 85 else "warn")
        for item in (latest.get("ahead") or [])[:10]:
            append_line(f"  - Ahead: {item.get('repo')} (↑{item.get('count')}) — open Git Actions… to Safe Push", "warn")
        for name in (latest.get("missing_gitignore") or [])[:10]:
            append_line(f"  - Missing .gitignore: {name}", "warn")

    def poll_queue() -> None:
        batch: list[tuple[str, str]] = []
        done_msgs: list[str] = []
        try:
            while len(batch) < 200:
                tag, text = msg_queue.get_nowait()
                if tag == "__DONE__":
                    done_msgs.append(text)
                else:
                    batch.append((tag, text))
        except queue.Empty:
            pass
        if batch:
            console.configure(state="normal")
            for tag, text in batch:
                console.insert("end", text + "\n", tag)
            console.see("end")
            console.configure(state="disabled")
        for text in done_msgs:
            rc_str, elapsed, sname = text.split("|", 2)
            rc = int(rc_str)
            run_btn.config(state="normal")
            apply_btn.config(state="normal" if SCRIPT_MAP[selected_id.get()].safety == "CONFIRM" else "disabled")
            stop_btn.config(state="disabled")
            status_var.set(f"Finished {sname} in {elapsed}s (exit {rc}).")
            append_line(f"--- Finished in {elapsed}s (exit {rc}) ---", "ok" if rc == 0 else "warn")
        root.after(60, poll_queue)

    poll_queue()
    root.mainloop()
    return 0


def _prefer_git_for_windows() -> None:
    """Put Git for Windows first on this run's PATH, hooks included. devkitPro's own git comes first on this PC and
    answers with paths like /d/Workspace/x, which Windows programs can't use."""
    path = os.environ.get("PATH", "")
    first = os.path.normcase(os.path.normpath(path.split(os.pathsep)[0])) if path else ""
    want = os.path.normcase(os.path.normpath(str(GIT_FOR_WINDOWS)))
    if (GIT_FOR_WINDOWS / "git.exe").is_file() and first != want:
        os.environ["PATH"] = f"{GIT_FOR_WINDOWS}{os.pathsep}{path}"


def main(argv: list[str] | None = None) -> int:
    _prefer_git_for_windows()
    parser = argparse.ArgumentParser(description="SOL Workspace Backup & Git Hygiene runner (CLI + GUI)")
    parser.add_argument("--workspace", default=str(DEFAULT_WORKSPACE), help="Workspace root folder (default: D:\\Workspace or SOL_WORKSPACE_DIR)")
    parser.add_argument("--cli", action="store_true", help="Open interactive terminal menu instead of GUI")
    parser.add_argument("--list", action="store_true", help="List available scripts and exit")
    parser.add_argument("--run", dest="run_id", metavar="SCRIPT_ID", help="Run one script by id")
    parser.add_argument("--dry-run", action="store_true", help="Preview only for CONFIRM scripts (default behavior)")
    parser.add_argument("--apply", action="store_true", help="Apply changes for CONFIRM scripts (default is dry-run preview)")
    parser.add_argument("--init-ignore", action="store_true", help="Create a starter git-ignored data/hygiene-ignore.json allowlist")
    parser.add_argument("--save-report", action="store_true", help="Run full read-only audit and save data/hygiene-latest.{json,md}")
    parser.add_argument("--commit", dest="commit_repo", metavar="REPO_PATH", help="Commit selected files in REPO_PATH (requires --message and --files)")
    parser.add_argument("--message", "-m", dest="commit_msg", metavar="MSG", help="Commit message for --commit")
    parser.add_argument("--files", nargs="+", metavar="PATH", help="Relative file path(s) to commit with --commit")
    parser.add_argument("--push", dest="push_repo", metavar="REPO_PATH", help="Run secret/filename/upstream checks and push REPO_PATH (never --force)")
    parser.add_argument("--ship", dest="ship_repo", metavar="REPO_PATH", help="Test, commit (with -m and --files) and push by the repo's setting in data/git-policy.json. Exit 3: needs the owner's OK")
    parser.add_argument("--policy", action="store_true", help="Show each repo's push setting")
    parser.add_argument("--full", action="store_true", help="With --run: also print the lines for repos that are OK")
    parser.add_argument("--pull", dest="pull_repo", metavar="REPO_PATH", help="Run git pull --ff-only on REPO_PATH")
    parser.add_argument("--format", choices=("text", "json", "markdown"), default="text", help="Output format for report/score exports")
    parser.add_argument("--fetch", action="store_true", help="With --save-report or --run: git fetch every repo first, so ahead/behind counts are current")
    for stream in (sys.stdout, sys.stderr):  # piped output is cp1252 on Windows and can't print the arrows in reports
        if (getattr(stream, "encoding", None) or "").lower().replace("-", "") != "utf8" and hasattr(stream, "reconfigure"):
            stream.reconfigure(encoding="utf-8", errors="replace")
    args = parser.parse_args(argv)

    workspace = Path(args.workspace)
    if args.fetch and not (args.save_report or args.run_id):
        parser.error("--fetch needs --save-report or --run")
    if args.commit_repo:
        if not args.commit_msg or not args.files:
            print("Error: --commit requires both --message and --files.", file=sys.stderr)
            return 2
        ok, msg = git_commit_selected(Path(args.commit_repo), args.files, args.commit_msg, confirm=_owner_confirm(Path(args.commit_repo)))
        print(f"[{'OK' if ok else 'FAIL'}] {msg}")
        return 0 if ok else 1
    if args.ship_repo:
        from . import git_ship
        if bool(args.commit_msg) != bool(args.files):
            print("Error: --ship takes both --message and --files, or neither to push what is committed.", file=sys.stderr)
            return 2
        code, msg = git_ship.ship(Path(args.ship_repo), workspace, args.files, args.commit_msg or "",
                                   confirm=_owner_confirm(Path(args.ship_repo)))
        status = {0: "OK", 3: "ASK"}.get(code, "FAIL")
        print(f"[{status}] {msg}")
        return code
    if args.policy:
        policy = git_policy.load()
        for mode in git_policy.MODES:
            names = sorted(n for n, m in policy["repos"].items() if m == mode)
            print(f"{mode} ({len(names)}): {', '.join(names)}")
        print(f"Work branch: {policy['work_branch']}. Repos not listed: ask.")
        return 0
    if args.push_repo:
        ok, msg = git_safe_push(Path(args.push_repo), workspace=workspace, confirm=_owner_confirm(Path(args.push_repo)))
        print(f"[{'OK' if ok else 'FAIL'}] {msg}")
        return 0 if ok else 1
    if args.pull_repo:
        ok, msg = git_safe_pull(Path(args.pull_repo))
        print(f"[{'OK' if ok else 'FAIL'}] {msg}")
        return 0 if ok else 1
    if args.init_ignore:
        target, created = init_allowlist_file()
        print(f"{'Created' if created else 'Already exists'}: {target}")
        return 0
    fetch_info: dict = {}
    if args.fetch and (args.save_report or args.run_id in SCRIPT_MAP):
        fetch_info = fetch_all_remotes(workspace)
        if fetch_info["fetch_failed"]:
            print(f"Fetch failed for: {', '.join(fetch_info['fetch_failed'])}", file=sys.stderr)
    if args.save_report:
        jp, mp, data = save_hygiene_snapshot(workspace, fetch_info=fetch_info)
        print(f"Saved hygiene snapshot: {data['score']}/100 ({data['grade']}) -> {jp.name}, {mp.name}")
        return 0
    if args.list:
        for s in SCRIPTS:
            print(f"{s.id:<18} [{s.safety:<9}] [{s.category:<8}] {s.name} — {s.summary}")
        return 0
    if args.run_id:
        if args.format == "json" and args.run_id in ("hygiene_score", "export_report"):
            print(json.dumps({**_compute_hygiene_data(workspace), **fetch_info}, indent=2))
            return 0
        if args.format == "markdown" and args.run_id in ("hygiene_score", "export_report"):
            print(format_markdown_report({**_compute_hygiene_data(workspace), **fetch_info}))
            return 0
        script = SCRIPT_MAP.get(args.run_id)
        if not script:
            print(f"Unknown script id: {args.run_id}. Use --list to see valid ids.", file=sys.stderr)
            return 2
        hidden = 0

        def _brief_emit(text: str, tag: str = "info") -> None:
            nonlocal hidden
            if not args.full and re.match(r"\[OK\] |  \S.*\[ok\s*\]", text):
                hidden += 1
            else:
                _cli_emit(text, tag)

        code = _run_script(script, workspace, _brief_emit, threading.Event(), args.apply)
        if hidden:
            print(f"({hidden} OK line(s) hidden; --full shows them)")
        return code
    if args.cli:
        return run_cli_interactive(workspace)
    return launch_gui(workspace)


if __name__ == "__main__":
    raise SystemExit(main())
