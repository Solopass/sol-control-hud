"""Per-repo push settings for the hygiene tool (`data/git-policy.json`, git-ignored: it names private repos).

    auto    push to the branch's own remote branch without asking (only while GitHub says the repo is private)
    branch  push without asking, but never to main: work on main goes to the `work_branch` ("dev")
    ask     don't push; report that the owner's OK is needed (default, also for unknown repos and bad values)
    never   commit locally only
"""
from __future__ import annotations

import json
import os
from pathlib import Path

from . import paths

FILENAME = "git-policy.json"
MODES = ("auto", "branch", "ask", "never")
DEFAULT_WORK_BRANCH = "dev"


def load(path: Path | None = None) -> dict:
    """{"work_branch": str, "repos": {lowercase folder name: mode}}. An unreadable file means "ask" for everything."""
    target = path or paths.DATA_DIR / FILENAME
    try:
        raw = json.loads(target.read_text(encoding="utf-8-sig"))
    except (OSError, ValueError):
        raw = {}
    raw = raw if isinstance(raw, dict) else {}
    repos = raw.get("repos")
    branch = raw.get("work_branch")
    return {
        "work_branch": branch if isinstance(branch, str) and branch.strip() else DEFAULT_WORK_BRANCH,
        "repos": {str(k).lower(): v for k, v in repos.items() if v in MODES} if isinstance(repos, dict) else {},
    }


def mode_for(repo: Path, workspace: Path, policy: dict) -> str:
    """Only a folder directly in the workspace has a setting: a nested repo or a copy elsewhere is "ask".
    Links aren't followed: a workspace entry that links to a folder elsewhere still counts."""
    repo, workspace = Path(os.path.abspath(repo)), Path(os.path.abspath(workspace))
    if repo.parent != workspace:
        return "ask"
    return policy["repos"].get(repo.name.lower(), "ask")
