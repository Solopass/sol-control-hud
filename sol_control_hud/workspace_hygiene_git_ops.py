"""Git porcelain parsers, commit/branch/merge/push/pull safety helpers for SOL Workspace Hygiene."""
from __future__ import annotations

import os
import re
import subprocess
import threading
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime
from pathlib import Path
from typing import Any

from . import git_history, git_policy, swallow

ConfirmFn = Callable[[str], bool]
EmitFn = Callable[[str, str], None]


def _wh() -> Any:
    """Lazy import of workspace_hygiene so monkeypatching `wh.<name>` in tests keeps working."""
    from . import workspace_hygiene
    return workspace_hygiene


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
        log = _wh()._git(repo, "log", "-1", "--format=%ct", timeout=5.0)
        if log.returncode == 0 and log.stdout.strip().isdigit():
            latest = max(latest, float(log.stdout.strip()))
    except (subprocess.TimeoutExpired, OSError):
        pass  # hygiene: ok (falls back to repo mtime)
    if latest == 0.0:
        try:
            latest = repo.stat().st_mtime
        except OSError:
            pass  # hygiene: ok (optional stat fallback)
    return latest


def _fmt_short_ts(ts: float) -> str:
    if ts <= 0:
        return "?"
    return datetime.fromtimestamp(ts).strftime("%m/%d %H:%M")


def _get_upstream_ref(repo: Path) -> tuple[str, str] | None:
    """Return (remote, remote_branch) for HEAD's upstream tracking branch, or None."""
    try:
        up = _wh()._git(repo, "rev-parse", "--abbrev-ref", "--symbolic-full-name", "@{u}", timeout=5.0)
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
        rem = _wh()._git(repo, "remote", timeout=5.0)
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
        st = _wh()._git(repo, "status", "--porcelain=v1", "-z", "--branch")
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
        out["not_unpacked"] = _wh()._checkout_problem(repo)
    if out["not_unpacked"]:
        out["files"] = [(code, rel) for code, rel in out["files"] if code != "D"]
    out["last_ts"] = _repo_last_edited_ts(repo, out["files"])
    if include_branches:
        try:
            br = _wh()._git(repo, "for-each-ref", "--format=%(refname:short)", "refs/heads")
            if br.returncode == 0:
                out["branches"] = [b.strip() for b in br.stdout.splitlines() if b.strip()]
        except (subprocess.TimeoutExpired, OSError):
            pass  # hygiene: ok (optional branch listing)
    return out


def _is_ignored_untracked_gitignore(code: str, rel: str) -> bool:
    """Untracked `.gitignore` files should not hold back a repo from being pushed."""
    return code == "??" and Path(rel).name.lower() == ".gitignore"


def _scan_repo_entry(folder: Path) -> dict:
    details = _wh().get_repo_git_details(folder, include_branches=False)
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
    for folder in _wh()._iter_project_dirs(workspace):
        has_git, err = _wh()._has_git(folder)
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
    chk = _wh()._git(repo, "check-ref-format", "--branch", name)
    if chk.returncode != 0:
        return False, f"Invalid branch name: {name}"
    cmd = ("checkout", "-b", name) if create else ("checkout", name)
    res = _wh()._git(repo, *cmd)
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
        tree = _wh()._git(repo, "ls-tree", "-r", "-z", "--name-only", base, timeout=60.0)
        diff = _wh()._git(repo, "diff", "--no-ext-diff", "-M", "--diff-filter=D", "--name-only", "-z", *diff_args, timeout=60.0)
    except (subprocess.TimeoutExpired, OSError) as exc:
        return f"Stopped: could not check for deleted files: {exc}"
    if tree.returncode != 0 or diff.returncode != 0:
        return f"Stopped: could not check for deleted files: {_compact_git_output(tree.stderr or diff.stderr)}"
    total, gone = tree.stdout.count("\0"), diff.stdout.count("\0")
    if gone < _wh().MASS_DELETE_MIN or gone * 2 < total:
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
    problem = _wh()._checkout_problem(repo)
    if problem:
        return False, f"Stopped, {problem}"
    if any(_is_whole_repo(repo, p) for p in clean_paths):
        return False, "Stopped: name the files or folders to commit, not the whole repo."
    try:
        # -N registers new files without staging their content: the index is shared, and during a slow pre-commit hook
        # another agent's plain `git commit` would otherwise take these files under its own message.
        # Only untracked paths: `add` fails on a path already removed with `git rm` or `git mv`; commit handles those.
        new = _wh()._git(repo, "ls-files", "--others", "--exclude-standard", "-z", "--", *clean_paths, timeout=60.0)
        if new.returncode != 0:
            return False, _compact_git_output(new.stderr or "git ls-files failed")
        # A file taken out of Git with `git rm --cached` is untracked but still in HEAD: commit handles it, and
        # touching it here would undo that. Literal: a name like `[id].tsx` would otherwise match `i.tsx` too.
        in_head = set(_wh()._git(repo, "ls-tree", "-r", "-z", "--name-only", "HEAD", timeout=60.0).stdout.split("\0"))
        new_paths = [n for n in new.stdout.split("\0") if n and n not in in_head]
        for i in range(0, len(new_paths), 100):
            add_res = _wh()._git(repo, "--literal-pathspecs", "add", "-N", "--", *new_paths[i:i + 100], timeout=60.0)
            if add_res.returncode != 0:
                return False, _compact_git_output(add_res.stderr or add_res.stdout or "git add failed")
        # After `add -N`, so that a moved file's new path is seen and the move isn't taken for a deletion.
        if _wh()._git(repo, "rev-parse", "--verify", "-q", "HEAD").returncode == 0:
            refused = _mass_delete(repo, "HEAD", "HEAD", "--", *clean_paths)
            if refused and not _allowed(confirm, refused, lambda: _mass_delete(repo, "HEAD", "HEAD", "--", *clean_paths)):
                for i in range(0, len(new_paths), 100):
                    _wh()._git(repo, "--literal-pathspecs", "reset", "-q", "--", *new_paths[i:i + 100], timeout=60.0)
                return False, refused
        cm_res = _wh()._git_slow(repo, "commit", "-m", msg, "--", *clean_paths, timeout=_wh().COMMIT_TIMEOUT_S)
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
            _wh()._git(repo, "--literal-pathspecs", "reset", "-q", "--", *clean_paths)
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
            if fp.suffix.lower() in _wh().BINARY_SUFFIXES:
                return f"(binary file: {rel_path}, {_wh()._fmt_bytes(fp.stat().st_size)})"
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
        res = _wh()._git(repo, "diff", "HEAD", "--", rel_path, timeout=8.0)
        text = res.stdout if res.returncode == 0 else ""
        if not text.strip():
            res2 = _wh()._git(repo, "diff", "--cached", "--", rel_path, timeout=8.0)
            text = res2.stdout if res2.returncode == 0 else ""
        if not text.strip():
            res3 = _wh()._git(repo, "diff", "--", rel_path, timeout=8.0)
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
    for folder in _wh()._iter_project_dirs(workspace):
        has_git, err = _wh()._has_git(folder)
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
        urls = _wh()._git(repo, "remote", "get-url", "--push", "--all", remote, timeout=5.0)
        targets = urls.stdout.splitlines() if urls.returncode == 0 else []
        known: set[str] | None = None
        for url in targets:
            res = _wh()._git(repo, "ls-remote", "--heads", url, timeout=60.0)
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
            creationflags=_wh()._NO_WINDOW,
        ) as proc:
            def _expire() -> None:
                timed_out.set()
                _wh()._kill_tree(proc)

            timer = threading.Timer(_wh().HISTORY_SCAN_TIMEOUT_S, _expire)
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
                        _wh()._kill_tree(proc)
                        return found
                rc = proc.wait()
            finally:
                timer.cancel()
        if timed_out.is_set():
            return f"Push blocked: checking unpushed commits took over {_wh().HISTORY_SCAN_TIMEOUT_S:.0f} s."
        return "" if rc == 0 else "Push blocked: could not read the unpushed commits to check them."

    allowed = _wh().load_allowlist().get("ignore_secrets_sha256", set())
    commit = path = ""
    in_message = in_header = False

    def _check_messages_and_names(line: str) -> str:
        nonlocal commit, in_message
        if line.startswith("\x01"):
            commit, in_message = line[1:], True
        elif in_message:
            label = _wh()._secret_in(line, allowed)
            if label:
                return f"Push blocked: possible {label} in the message of unpushed commit {commit}"
            if line.endswith("\x02"):
                in_message = False
        else:
            name = line.strip('"')
            if any(p.search(name) for p in _wh().SUSPICIOUS_NAME_PATTERNS):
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
            label = _wh()._secret_in(line[1:], allowed)
            if label:
                return (f"Push blocked: possible {label} in '{path}' in unpushed commit {commit} "
                        "(removing it in a later commit does not take it out of the history)")
        return ""

    # --text also covers files Git treats as binary (UTF-16, `-diff` in .gitattributes); real binaries are left out by
    # suffix as elsewhere in this file. --full-history: a path filter must not make git skip reverted side branches.
    patch_args = ["-p", "--text", "--full-history", "--unified=0", "--no-ext-diff", "--no-textconv",
                  "--src-prefix=a/", "--dst-prefix=b/", "--format=%x01%h", "--", ":(top)",
                  *(f":(top,exclude,icase)*{sfx}" for sfx in sorted(_wh().BINARY_SUFFIXES))]
    try:
        return (_run(["--name-only", "--diff-filter=ACMR", "--format=%x01%h%n%B%x02"], _check_messages_and_names)
                or _run(patch_args, _check_patch))
    except OSError as exc:
        return f"Push blocked: could not check unpushed commits: {exc}"


def _push_mass_delete(repo: Path, remote: str, branch: str, sha: str) -> str:
    """Why pushing `sha` to `branch` would delete too much of what is there, or "". A branch that is new on the remote
    is compared with the default branch."""
    try:
        urls = _wh()._git(repo, "remote", "get-url", "--push", "--all", remote, timeout=5.0)
        for url in urls.stdout.splitlines():
            res = _wh()._git(repo, "ls-remote", "--symref", url, "HEAD", f"refs/heads/{branch}", timeout=60.0)
            if res.returncode != 0:
                return f"Push blocked: could not ask '{remote}' what is on {branch}."
            rows = [ln.split("\t", 1) for ln in res.stdout.splitlines() if "\t" in ln]
            tips = {ref: oid for oid, ref in rows if not oid.startswith("ref: ")}
            default = next((oid[5:] for oid, ref in rows if ref == "HEAD" and oid.startswith("ref: ")), "")
            ref = f"refs/heads/{branch}" if f"refs/heads/{branch}" in tips else default
            tip = tips.get(f"refs/heads/{branch}") or tips.get("HEAD")
            if not tip:
                continue  # nothing there yet
            if _wh()._git(repo, "cat-file", "-e", f"{tip}^{{commit}}").returncode != 0:  # newer than the last fetch
                name = ref.removeprefix("refs/heads/")
                if not name:
                    return f"Push blocked: {remote}'s default branch has commits this PC doesn't know. Run `git fetch {remote}` first."
                tip = f"refs/remotes/{remote}/{name}"
            # From where the work started: files added on the remote since then are not deletions.
            base = _wh()._git(repo, "merge-base", tip, sha)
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
    if git_policy.mode_for(repo, workspace or _wh().DEFAULT_WORKSPACE, git_policy.load()) == "never":
        return False, f"Push blocked: this repo is set to never push ({git_policy.FILENAME})."
    try:
        ls = _wh()._git(repo, "ls-files")
    except (subprocess.TimeoutExpired, OSError) as exc:
        return False, f"git ls-files failed: {exc}"
    if ls.returncode != 0:
        return False, (ls.stderr or "git ls-files failed").strip()
    allowed = _wh().load_allowlist().get("ignore_secrets_sha256", set())
    for rel in ls.stdout.splitlines():
        rp = rel.replace("\\", "/")
        if any(p.search(rp) for p in _wh().SUSPICIOUS_NAME_PATTERNS):
            return False, f"Push blocked: risky tracked filename '{rp}'"
        fp = repo / rel
        try:
            if fp.is_file() and fp.stat().st_size <= 1024 * 1024 and fp.suffix.lower() not in _wh().BINARY_SUFFIXES:
                text = fp.read_text(encoding="utf-8", errors="ignore").replace("\0", "")  # NULs: UTF-16 text
                label = _wh()._secret_in(text, allowed)
                if label:
                    return False, f"Push blocked: possible {label} in '{rp}'"
        except OSError:
            continue

    safe_target, target_reason = _safe_push_target_check(repo)
    if not safe_target:
        return False, target_reason

    try:
        br = _wh()._git(repo, "rev-parse", "--abbrev-ref", "HEAD", timeout=5.0)
    except (subprocess.TimeoutExpired, OSError) as exc:
        return False, f"git rev-parse failed: {exc}"
    branch = br.stdout.strip() if br.returncode == 0 else ""
    if not branch or branch == "HEAD":
        return False, "Cannot push from detached HEAD."

    upstream = _get_upstream_ref(repo)
    remote, remote_branch = upstream if upstream is not None else ("origin", branch)
    remote_branch = target_branch or remote_branch
    try:
        head = _wh()._git(repo, "rev-parse", "--verify", "HEAD^{commit}", timeout=5.0)
    except (subprocess.TimeoutExpired, OSError) as exc:
        return False, f"git rev-parse failed: {exc}"
    sha = head.stdout.strip()
    if head.returncode != 0 or not sha:
        return False, "Nothing to push: no commits yet."
    known = _remote_heads(repo, remote)
    if known is None:
        return False, f"Push blocked: could not ask '{remote}' which commits it already has (offline, or no access?)."
    if sha in known:
        local_ref = _wh()._git(repo, "rev-parse", "--verify", "-q", f"refs/remotes/{remote}/{remote_branch}").stdout.strip()
        if local_ref == sha:
            return True, f"nothing to push, {remote}/{remote_branch} is up to date"
        try:
            lr = _wh()._git(repo, "ls-remote", "--heads", remote, f"refs/heads/{remote_branch}", timeout=15.0)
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
            timeout=12.0, creationflags=_wh()._NO_WINDOW,
        )
        count = cnt_res.stdout.strip() if cnt_res.returncode == 0 and cnt_res.stdout.strip() else "?"
    except (subprocess.TimeoutExpired, OSError):
        count = "?"
    blocked = _wh()._scan_outgoing_commits(repo, sha, known)
    if blocked:
        return False, blocked
    # Push exactly the commit that was checked, to a named remote: another agent may have committed meanwhile, and a
    # bare `git push` follows pushRemote/pushDefault.
    push_args = ("push", remote, f"{sha}:refs/heads/{remote_branch}")

    try:
        res = _wh()._git(repo, *push_args, timeout=60.0)
    except subprocess.TimeoutExpired:
        return False, "git push timed out after 60 s."
    except OSError as exc:
        return False, f"git push failed to launch: {exc}"

    if res.returncode != 0:
        return False, _compact_git_output(res.stderr or res.stdout or "git push failed")
    if upstream is None and remote_branch == branch:
        try:
            _wh()._git(repo, "branch", f"--set-upstream-to={remote}/{remote_branch}", branch, timeout=5.0)
        except (subprocess.TimeoutExpired, OSError):
            swallow.note("workspace_hygiene.git_safe_push")
    return True, f"pushed {count} new commit(s) to {remote}/{remote_branch}"


@git_history.logged("pull")
def git_safe_pull(repo: Path) -> tuple[bool, str]:
    """Pull fast-forward-only updates from the configured upstream branch (never merges/rebases)."""
    if not repo.is_dir():
        return False, f"Not a directory: {repo}"
    try:
        br = _wh()._git(repo, "rev-parse", "--abbrev-ref", "HEAD", timeout=5.0)
    except (subprocess.TimeoutExpired, OSError) as exc:
        return False, f"git rev-parse failed: {exc}"
    branch = br.stdout.strip() if br.returncode == 0 else ""
    if not branch or branch == "HEAD":
        return False, "Cannot pull into detached HEAD."
    upstream = _get_upstream_ref(repo)
    if upstream is None:
        return False, f"Branch '{branch}' has no upstream tracking branch configured."
    try:
        res = _wh()._git(repo, "pull", "--ff-only", timeout=60.0)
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
        repos = _wh().list_git_repos_chronological(workspace)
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
        ok, msg = _wh().git_safe_push(info["path"])
        results.append((name, ok, msg))
        if emit:
            emit(f"[{'OK' if ok else 'FAIL'}] {name} (↑{info['ahead']}): {msg}", "ok" if ok else "fail")
    return results


@git_history.logged("merge")
def git_merge_branch(repo: Path, source_branch: str, no_ff: bool = False) -> tuple[bool, str]:
    src = source_branch.strip()
    if not src:
        return False, "Source branch cannot be empty."
    cur = _wh()._git(repo, "rev-parse", "--abbrev-ref", "HEAD")
    cur_name = cur.stdout.strip() if cur.returncode == 0 else ""
    if src == cur_name:
        return False, f"Cannot merge branch '{src}' into itself."
    args = ["merge"]
    if no_ff:
        args.append("--no-ff")
    args.extend(["--", src])
    res = _wh()._git(repo, *args)
    if res.returncode != 0:
        out = (res.stdout + "\n" + res.stderr).strip()
        if "conflict" in out.lower():
            return False, f"Merge conflict merging '{src}' into '{cur_name}'. Resolve in VS Code/GitHub Desktop or run `git merge --abort`."
        return False, out or "git merge failed"
    return True, (res.stdout or f"Merged '{src}' into '{cur_name}'.").strip().splitlines()[0]


def _prefer_git_for_windows() -> None:
    """Put Git for Windows first on this run's PATH, hooks included. devkitPro's own git comes first on this PC and
    answers with paths like /d/Workspace/x, which Windows programs can't use."""
    path = os.environ.get("PATH", "")
    first = os.path.normcase(os.path.normpath(path.split(os.pathsep)[0])) if path else ""
    want = os.path.normcase(os.path.normpath(str(_wh().GIT_FOR_WINDOWS)))
    if (_wh().GIT_FOR_WINDOWS / "git.exe").is_file() and first != want:
        os.environ["PATH"] = f"{_wh().GIT_FOR_WINDOWS}{os.pathsep}{path}"
