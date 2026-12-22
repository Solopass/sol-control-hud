"""`--ship`: test, commit, check and push one repo by its setting in git_policy, and say what happened in one line."""
from __future__ import annotations

import json
import os
import re
import subprocess
from pathlib import Path

from . import git_policy, paths, workspace_hygiene as wh

TEST_COMMANDS = Path.home() / ".claude" / "hooks" / "test-commands.json"  # shared with Claude's test-gate hook
GIT_BASH = r"C:\Program Files\Git\bin\bash.exe"
PROTECTED = {"main", "master", "gh-pages"}
DOC_SUFFIXES = {".md"}
OK, FAIL, NEEDS_OK = 0, 1, 3


def _out(repo: Path, *args: str) -> str:
    res = wh._git(repo, *args)
    return res.stdout.strip() if res.returncode == 0 else ""


def _github(repo: Path, remote: str) -> tuple[str, str]:
    """(visibility, default branch) from GitHub right now, or ("", "") when it can't be confirmed. git pushes to every
    push URL of a remote, so more than one is never confirmed."""
    urls = _out(repo, "remote", "get-url", "--push", "--all", remote).splitlines()
    m = re.search(r"github\.com[:/]+([^/\s]+/[^/\s]+?)(?:\.git)?/?$", urls[0]) if len(urls) == 1 else None
    if not m:
        return "", ""
    try:
        res = subprocess.run(["gh", "repo", "view", m[1], "--json", "visibility,defaultBranchRef"],
                             capture_output=True, text=True, encoding="utf-8", timeout=20.0, creationflags=wh._NO_WINDOW)
        data = json.loads(res.stdout) if res.returncode == 0 else {}
    except (subprocess.TimeoutExpired, OSError, ValueError):
        return "", ""
    return str(data.get("visibility") or "").upper(), str((data.get("defaultBranchRef") or {}).get("name") or "")


def _hook_runs_tests(repo: Path) -> bool:
    hooks = _out(repo, "rev-parse", "--git-path", "hooks")
    try:
        lines = (repo / hooks / "pre-commit").read_text(encoding="utf-8", errors="replace").splitlines()
    except OSError:
        return False
    code = "\n".join(ln for ln in lines if not ln.lstrip().startswith("#"))
    return bool(re.search(r"\bpytest\b|\b(run|go|cargo|bun|npm) (test|check)\b", code))


def _outgoing_files(repo: Path, remote: str) -> list[str]:
    out = _out(repo, "log", "-m", "--name-only", "--format=", "HEAD", "--not", f"--remotes={remote}")
    return [ln.strip('"') for ln in out.splitlines() if ln]


def _run_tests(repo: Path) -> tuple[bool, str]:
    """Run the project's command from test-commands.json."""
    try:
        entry = json.loads(TEST_COMMANDS.read_text(encoding="utf-8")).get(repo.name)
    except (OSError, ValueError, AttributeError) as exc:
        return False, f"could not read {TEST_COMMANDS}: {exc}"
    if not isinstance(entry, dict) or not entry.get("cmd"):
        return True, "no test command listed"
    timeout = float(entry.get("timeout_s", 600))
    proc = subprocess.Popen([GIT_BASH, "-lc", entry["cmd"]], cwd=repo, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                            stderr=subprocess.STDOUT, text=True, encoding="utf-8", errors="replace",
                            creationflags=wh._NO_WINDOW)
    try:
        out, _ = proc.communicate(timeout=timeout)
    except subprocess.TimeoutExpired:
        wh._kill_tree(proc)
        return False, f"timed out after {timeout:.0f} s"
    if proc.returncode == 0:
        return True, "tests passed"
    log = paths.DATA_DIR / "ship-tests.log"
    log.parent.mkdir(parents=True, exist_ok=True)
    log.write_text(out, encoding="utf-8")
    return False, "\n".join([ln[:200] for ln in out.splitlines() if ln.strip()][-12:] + [f"Full output: {log}"])


def ship(repo: Path, workspace: Path, files: list[str] | None = None, message: str = "") -> tuple[int, str]:
    repo = Path(os.path.abspath(repo))
    top = _out(repo, "rev-parse", "--show-toplevel") if repo.is_dir() else ""
    if not top or Path(top).resolve() != repo.resolve():
        return FAIL, f"Not the top folder of a Git repository: {repo}"
    policy = git_policy.load()
    mode = git_policy.mode_for(repo, workspace, policy)
    done: list[str] = []

    def result(code: int, text: str) -> tuple[int, str]:
        return code, f"{repo.name}: " + "; ".join([*done, text])

    branch = _out(repo, "rev-parse", "--abbrev-ref", "HEAD")
    remote, target = wh._get_upstream_ref(repo) or ("origin", branch)
    # Everything that would go out, not only `files`: earlier commits may never have been tested.
    changed = [*(files or []), *_outgoing_files(repo, remote)]
    if any(Path(f).suffix.lower() not in DOC_SUFFIXES for f in changed) and not _hook_runs_tests(repo):
        ok, text = _run_tests(repo)
        if not ok:
            return result(FAIL, f"tests failed, nothing committed or pushed\n{text}")
        done.append(text)
    if files:
        ok, text = wh.git_commit_selected(repo, files, message)
        if not ok:
            return result(FAIL, f"commit failed: {text}")
        done.append(f"committed {_out(repo, 'rev-parse', '--short', 'HEAD')}")
    if mode == "never":
        return result(OK, "not pushed (setting: never)")

    if mode in ("auto", "branch"):
        seen, default = _github(repo, remote)
        if mode == "auto" and seen != "PRIVATE":
            mode = "ask"
            done.append(f"set to auto, but GitHub says {seen}" if seen else "set to auto, but could not confirm it is private")
        elif mode == "branch":
            if not default:
                return result(FAIL, "not pushed: could not ask GitHub which branch is the main one")
            if target in PROTECTED | {default}:
                target = policy["work_branch"]
            if target in PROTECTED | {default}:
                return result(FAIL, f"not pushed: work_branch '{target}' in {git_policy.FILENAME} is a main branch")
    if mode == "ask":
        count = _out(repo, "rev-list", "--count", "HEAD", "--not", f"--remotes={remote}") or "?"
        if count == "0":
            return result(OK, "nothing to push")
        return result(NEEDS_OK, f"needs the owner's OK: {count} commit(s) for {remote}/{target}. After a yes: --push")

    ok, text = wh.git_safe_push(repo, target_branch=target)
    return result(OK if ok else FAIL, text if ok else f"not pushed: {text}")
