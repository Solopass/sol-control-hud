"""`--ship`: test, commit, check and push one repo by its setting in git_policy, and say what happened in one line."""
from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import subprocess
import sys
import time
from pathlib import Path

from . import git_history, git_policy, paths, workspace_hygiene as wh

TEST_COMMANDS = Path.home() / ".claude" / "hooks" / "test-commands.json"  # shared with Claude's test-gate hook
GIT_BASH = r"C:\Program Files\Git\bin\bash.exe"
PROTECTED = {"main", "master", "gh-pages"}
DOC_SUFFIXES = {".md"}
OK, FAIL, NEEDS_OK = 0, 1, 3
PASS_FILE = "ship-tests.json"  # in the repo's .git folder
PASS_SECONDS = 3600  # not longer: git-ignored files (.env, installed packages) can change without a trace here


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
    return bool(re.search(r"\bpytest\b|\bpython3?\s+-m\s+unittest\b|\b(run|go|cargo|bun|npm|pnpm|yarn)\s+(test|check)\b", code))


def _outgoing_files(repo: Path, remote: str) -> list[str]:
    known = wh._remote_heads(repo, remote)
    if known is not None:
        revs = "\n".join(["HEAD", *(f"^{k}" for k in known)]) + "\n"
        try:
            res = subprocess.run(
                ["git", "--no-optional-locks", "-C", str(repo), "log", "-m", "--name-only", "--format=", "--ignore-missing", "--stdin"],
                input=revs, capture_output=True, text=True, encoding="utf-8", errors="replace",
                timeout=12.0, creationflags=wh._NO_WINDOW,
            )
            if res.returncode == 0:
                return [ln.strip('"') for ln in res.stdout.splitlines() if ln]
        except (subprocess.TimeoutExpired, OSError):
            pass  # hygiene: ok (falls back to git log)
    out = _out(repo, "log", "-m", "--name-only", "--format=", "HEAD", "--not", f"--remotes={remote}")
    return [ln.strip('"') for ln in out.splitlines() if ln]


def _files_key(repo: Path) -> str:
    """A hash of every file's content as it is on disk, committed or not, without the ignored ones. Committing doesn't
    change it. "" when that can't be told (conflicts, nested repos, links, git trouble)."""
    def git(*args: str, stdin: bytes | None = None) -> bytes:
        return subprocess.run(["git", "--no-optional-locks", "-C", str(repo), *args], input=stdin, capture_output=True,
                              check=True, timeout=30.0, creationflags=wh._NO_WINDOW).stdout

    try:
        if any(row[:1] != b"H" for row in git("ls-files", "-v", "-z").split(b"\0")[:-1]):
            return ""  # conflicts, or files Git was told not to look at (skip-worktree, assume-unchanged)
        files: dict[bytes, tuple[bytes, bytes]] = {}
        for row in git("ls-files", "-s", "-z").split(b"\0")[:-1]:
            info, path = row.split(b"\t", 1)
            mode, oid, stage = info.split()
            if stage != b"0" or mode not in (b"100644", b"100755"):
                return ""
            files[path] = (mode, oid)
        edited = set(git("diff-files", "--name-only", "-z").split(b"\0")[:-1])
        edited |= set(git("ls-files", "-o", "--exclude-standard", "-z").split(b"\0")[:-1])
        present = []
        for path in sorted(edited):
            full = repo / os.fsdecode(path)
            if path.endswith(b"/") or b"\n" in path or full.is_symlink():
                return ""
            if full.is_file():
                present.append(path)
            else:
                files.pop(path, None)
        if present:
            oids = git("hash-object", "--stdin-paths", stdin=b"\n".join(present) + b"\n").split()
            if len(oids) != len(present):
                return ""
            for path, oid in zip(present, oids):
                files[path] = (files.get(path, (b"100644", b""))[0], oid)
    except (subprocess.SubprocessError, OSError, ValueError):
        return ""
    return hashlib.sha256(b"\0".join(b"%s %s %s" % (*files[p], p) for p in sorted(files))).hexdigest()


def _passed_at(memory: Path, key: str, cmd: str) -> str:
    """When `cmd` last passed on exactly these files ("14:05"), or "" if it didn't or that was too long ago."""
    try:
        last = json.loads(memory.read_text(encoding="utf-8"))
        if key and last["key"] == key and last["cmd"] == cmd and 0 <= time.time() - last["at"] < PASS_SECONDS:
            return time.strftime("%H:%M", time.localtime(last["at"]))
    except (OSError, ValueError, KeyError, TypeError):
        pass  # hygiene: ok (optional pass cache)
    return ""


def _run_tests(repo: Path) -> tuple[bool, str]:
    """Run the project's command from test-commands.json, unless it just passed on the same files."""
    try:
        listed = json.loads(TEST_COMMANDS.read_text(encoding="utf-8"))
        # Windows keeps a folder name the way it was typed: "meta scrub" is "Meta Scrub".
        entry = {name.lower(): value for name, value in listed.items()}.get(repo.name.lower())
    except (OSError, ValueError, AttributeError) as exc:
        return False, f"could not read {TEST_COMMANDS}: {exc}"
    if not isinstance(entry, dict) or not entry.get("cmd"):
        return True, "no test command listed"
    timeout = float(entry.get("timeout_s", 600))
    memory = Path(_out(repo, "rev-parse", "--absolute-git-dir") or repo / ".git") / PASS_FILE
    key = _files_key(repo)
    at = _passed_at(memory, key, entry["cmd"])
    if at:
        return True, f"tests already passed at {at} on the same files"
    try:
        memory.unlink(missing_ok=True)
    except OSError:
        return False, f"could not clear the last test result: {memory}"
    try:
        proc = subprocess.Popen([GIT_BASH, "-lc", entry["cmd"]], cwd=repo, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                                stderr=subprocess.STDOUT, text=True, encoding="utf-8", errors="replace",
                                creationflags=wh._NO_WINDOW)
    except OSError as exc:
        return False, f"could not launch {GIT_BASH}: {exc}"
    try:
        out, _ = proc.communicate(timeout=timeout)
    except subprocess.TimeoutExpired:
        wh._kill_tree(proc)
        return False, f"timed out after {timeout:.0f} s"
    if proc.returncode == 0:
        if key and _files_key(repo) == key:  # not when something was edited while the tests ran
            try:
                paths.atomic_write_json(memory, {"key": key, "cmd": entry["cmd"], "at": time.time()})
            except OSError:
                pass  # hygiene: ok (only means the tests run again next time)
        return True, "tests passed"
    log = paths.DATA_DIR / "ship-tests.log"
    log.parent.mkdir(parents=True, exist_ok=True)
    log.write_text(out, encoding="utf-8")
    return False, "\n".join([ln[:200] for ln in out.splitlines() if ln.strip()][-12:] + [f"Full output: {log}"])


def ship(repo: Path, workspace: Path, files: list[str] | None = None, message: str = "", *,
         confirm: wh.ConfirmFn | None = None) -> tuple[int, str]:
    repo = Path(os.path.abspath(repo))
    top = _out(repo, "rev-parse", "--show-toplevel") if repo.is_dir() else ""
    if not top or Path(top).resolve() != repo.resolve():
        return FAIL, f"Not the top folder of a Git repository: {repo}"
    policy = git_policy.load()
    mode = git_policy.mode_for(repo, workspace, policy)
    done: list[str] = []

    def result(code: int, text: str, *, logged: bool = False) -> tuple[int, str]:
        """`logged`: the commit or push that failed has written its own line in the history."""
        if code != OK and not logged:
            git_history.record("ship", repo, git_history.WAITING if code == NEEDS_OK else git_history.FAILED, text.splitlines()[0])
        return code, f"{repo.name}: " + "; ".join([*done, text])

    branch = _out(repo, "rev-parse", "--abbrev-ref", "HEAD")
    if not branch or branch == "HEAD":
        return result(FAIL, "cannot ship from detached HEAD")
    problem = wh._checkout_problem(repo)
    if problem:
        return result(FAIL, f"nothing committed or pushed, {problem}")
    remote, target = wh._get_upstream_ref(repo) or ("origin", branch)
    # Everything that would go out, not only `files`: earlier commits may never have been tested.
    needs_tests = any(Path(f).suffix.lower() not in DOC_SUFFIXES for f in (files or []))
    if not needs_tests and mode != "never":
        needs_tests = any(Path(f).suffix.lower() not in DOC_SUFFIXES for f in _outgoing_files(repo, remote))
    if needs_tests and not _hook_runs_tests(repo):
        ok, text = _run_tests(repo)
        if not ok:
            return result(FAIL, f"tests failed, nothing committed or pushed\n{text}")
        done.append(text)
    if files:
        ok, text = wh.git_commit_selected(repo, files, message, confirm=confirm)
        if not ok:
            return result(FAIL, f"commit failed: {text}", logged=True)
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
        known = wh._remote_heads(repo, remote)
        if known is not None:
            revs = "\n".join(["HEAD", *(f"^{k}" for k in known)]) + "\n"
            try:
                cnt_res = subprocess.run(
                    ["git", "--no-optional-locks", "-C", str(repo), "rev-list", "--count", "--ignore-missing", "--stdin"],
                    input=revs, capture_output=True, text=True, encoding="utf-8", errors="replace",
                    timeout=12.0, creationflags=wh._NO_WINDOW,
                )
                count = cnt_res.stdout.strip() if cnt_res.returncode == 0 and cnt_res.stdout.strip() else "?"
            except (subprocess.TimeoutExpired, OSError):
                count = "?"
        else:
            count = _out(repo, "rev-list", "--count", "HEAD", "--not", f"--remotes={remote}") or "?"
        if count == "0":
            return result(OK, "nothing to push")
        return result(NEEDS_OK, f"needs the owner's OK: {count} commit(s) for {remote}/{target}. After a yes: --push")

    ok, text = wh.git_safe_push(repo, target_branch=target, workspace=workspace, confirm=confirm)
    return result(OK if ok else FAIL, text if ok else f"not pushed: {text}", logged=True)


def main(argv: list[str] | None = None) -> int:
    """The short `ship` command: like `workspace_hygiene --ship`, for the project the shell is in."""
    wh._prefer_git_for_windows()
    for stream in (sys.stdout, sys.stderr):
        if hasattr(stream, "reconfigure"):
            stream.reconfigure(encoding="utf-8", errors="replace")
    parser = argparse.ArgumentParser(prog="ship", description="Test, commit and push this project by its setting. "
                                     "Without -m/--files: push what is committed. Exit 0 done, 1 failed, 3 needs the owner's OK.")
    parser.add_argument("-m", "--message", action="append", help="Commit message; repeat it for more paragraphs")
    parser.add_argument("--files", nargs="+", metavar="PATH", help="Files to commit, relative to the current folder")
    parser.add_argument("--push", action="store_true", help="Push after the owner said yes to an [ASK]")
    parser.add_argument("-C", dest="folder", default=".", metavar="FOLDER", help="Project folder (default: the current one)")
    args = parser.parse_args(argv)
    if bool(args.message) != bool(args.files):
        parser.error("give both -m and --files, or neither to push what is committed")
    if args.push and args.files:
        parser.error("--push takes no -m or --files")

    here = Path(os.path.abspath(args.folder))
    up = wh._git(here, "rev-parse", "--show-cdup") if here.is_dir() else None
    if up is None or up.returncode != 0:
        print(f"[FAIL] not in a Git project: {here}")
        return FAIL
    repo = Path(os.path.abspath(here / up.stdout.strip()))
    if Path(_out(here, "rev-parse", "--show-toplevel")).resolve() != repo.resolve():
        print(f"[FAIL] {here} is a link into another project; run it from that project's own folder")
        return FAIL
    workspace = Path(os.path.abspath(wh.DEFAULT_WORKSPACE))
    if repo == workspace and here != repo:
        print(f"[FAIL] {here} is not a Git project of its own")
        return FAIL
    try:
        files = [os.path.relpath(here / f, repo).replace("\\", "/") for f in args.files or []]
    except ValueError:  # another drive
        files = [".."]
    if any(f == ".." or f.startswith("../") for f in files):
        print(f"[FAIL] --files has a path outside {repo}")
        return FAIL
    confirm = wh._owner_confirm(repo)
    if args.push:
        ok, text = wh.git_safe_push(repo, workspace=workspace, confirm=confirm)
        code, text = OK if ok else FAIL, f"{repo.name}: {text}"
    else:
        code, text = ship(repo, workspace, files, "\n\n".join(args.message or []), confirm=confirm)
    status = {OK: "OK", NEEDS_OK: "ASK"}.get(code, "FAIL")
    print(f"[{status}] {text}")
    return code
