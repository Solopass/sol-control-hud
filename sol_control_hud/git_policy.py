"""Per-repo push settings for the hygiene tool (`data/git-policy.json`, git-ignored: it names private repos).

    auto    push to the branch's own remote branch without asking (only while GitHub says the repo is private)
    branch  push without asking, but never to main: work on main goes to the `work_branch` ("dev")
    ask     don't push; report that the owner's OK is needed (default, also for unknown repos and bad values)
    never   commit locally only

A repo is listed by its folder name in the workspace, or by its full path ("D:/OBVLT") when it is somewhere else.
"""
from __future__ import annotations

import json
import os
from pathlib import Path

from . import paths

FILENAME = "git-policy.json"
MODES = ("auto", "branch", "ask", "never")
DEFAULT_WORK_BRANCH = "dev"


def _path_key(path: str | Path) -> str:
    return os.path.abspath(path).replace("\\", "/").lower()


def _key(name: str) -> str:
    return _path_key(name) if os.path.isabs(name) else name.lower()


def load(path: Path | None = None) -> dict:
    """{"work_branch": str, "repos": {lowercase folder name or full path: mode}}. An unreadable file means "ask" for everything."""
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
        "repos": {_key(str(k)): v for k, v in repos.items() if v in MODES} if isinstance(repos, dict) else {},
    }


def mode_for(repo: Path, workspace: Path, policy: dict) -> str:
    """A folder directly in the workspace goes by its name; any other needs its full path listed, else it is "ask".
    Links aren't followed: a workspace entry that links to a folder elsewhere still counts."""
    repo, workspace = Path(os.path.abspath(repo)), Path(os.path.abspath(workspace))
    listed = policy["repos"].get(_path_key(repo))
    if listed or repo.parent != workspace:
        return listed or "ask"
    return policy["repos"].get(repo.name.lower(), "ask")
