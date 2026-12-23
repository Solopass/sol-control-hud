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


from .workspace_hygiene_core import HygieneScript  # noqa: E402,F401 - re-exported for callers & tests


# A commit or push is stopped when it deletes at least this many files and at least half of the project.
MASS_DELETE_MIN = 20
BAD_WINDOWS_NAME = re.compile(r'[:*?"<>|\\]|[. ](/|$)|(^|/)(con|prn|aux|nul|com[1-9]|lpt[1-9])(\.[^/]*)?(/|$)', re.IGNORECASE)


from .workspace_hygiene_core import (  # noqa: E402,F401 - re-exported for callers & tests
    _fmt_bytes,
    _letter_grade,
)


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


from .workspace_hygiene_core import (  # noqa: E402,F401 - re-exported for callers & tests
    _checkout_problem,
    _detect_stacks,
    _has_git,
    _iter_project_dirs,
    _missing_gitignore_rules,
    _parse_branch_line,
    _repo_status_snapshot,
)


from .workspace_hygiene_snapshot import (  # noqa: E402,F401 - re-exported for callers & tests
    _secret_in,
    allowlist_path,
    init_allowlist_file,
    load_allowlist,
)


from .workspace_hygiene_checks import (  # noqa: E402,F401 - re-exported for callers & tests
    _compute_hygiene_data,
    _emit_next_actions,
    fetch_all_remotes,
    run_ahead_summary,
    run_ai_docs_audit,
    run_all_audits,
    run_backup_status,
    run_cleanup_leftovers,
    run_export_report,
    run_git_health,
    run_gitignore_audit,
    run_gitignore_repair,
    run_history_forensics,
    run_hygiene_score,
    run_install_schedule,
    run_install_secret_hook,
    run_nogit_profiler,
    run_pre_push_scan,
    run_safe_push_cmds,
    run_sid_check,
)




from .workspace_hygiene_snapshot import format_markdown_report  # noqa: E402,F401 - re-exported


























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


from .workspace_hygiene_snapshot import (  # noqa: E402,F401 - re-exported for callers & tests
    _write_hygiene_snapshot,
    load_latest_snapshot,
    save_hygiene_snapshot,
)











SCRIPT_MAP: dict[str, HygieneScript] = {s.id: s for s in SCRIPTS}


from .workspace_hygiene_git_ops import (  # noqa: E402,F401 - re-exported for callers & tests
    _allowed,
    _compact_git_output,
    _fmt_short_ts,
    _get_upstream_ref,
    _is_ignored_untracked_gitignore,
    _is_whole_repo,
    _mass_delete,
    _parse_porcelain_branch,
    _parse_porcelain_upstream,
    _parse_porcelain_z_files,
    _push_mass_delete,
    _remote_heads,
    _repo_last_edited_ts,
    _safe_push_target_check,
    _scan_outgoing_commits,
    _scan_repo_entry,
    batch_commit_gitignore,
    find_gitignore_only_repos,
    get_file_diff_preview,
    get_repo_git_details,
    git_commit_selected,
    git_create_or_switch_branch,
    git_merge_branch,
    git_push_all_ready,
    git_safe_pull,
    git_safe_push,
    list_git_repos,
    list_git_repos_chronological,
)


AGENT_PROGRAMS = ("claude", "antigravity", "language_server", "gemini", "codex", "cursor")


from .workspace_hygiene_cli import (  # noqa: E402,F401 - re-exported for callers & tests
    _cli_emit,
    _owner_confirm,
    _run_script,
    _started_by_agent,
    run_cli_interactive,
)


def launch_gui(workspace: Path) -> int:
    from .workspace_hygiene_gui import launch_gui as _launch_gui
    return _launch_gui(workspace)


from .workspace_hygiene_git_ops import _prefer_git_for_windows  # noqa: E402,F401 - re-exported


from .workspace_hygiene_cli import main  # noqa: E402,F401 - re-exported for callers & tests


if __name__ == "__main__":
    raise SystemExit(main())
