"""Audit, scan, scoring, and repair check functions for SOL Workspace Hygiene."""
from __future__ import annotations

import hashlib
import json
import os
import re
import shutil
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.request
import zipfile
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import datetime
from pathlib import Path
from typing import Any

from . import git_history, git_policy, paths, swallow

EmitFn = Callable[[str, str], None]


def _wh() -> Any:
    """Lazy import of workspace_hygiene so monkeypatching `wh.<name>` in tests keeps working."""
    from . import workspace_hygiene
    return workspace_hygiene


def _compute_hygiene_data(
    workspace: Path,
    stop: threading.Event | None = None,
    allowlist: dict[str, set[str]] | None = None,
) -> dict:
    """Gather structured workspace hygiene metrics for scoring & report export."""
    al = allowlist if allowlist is not None else _wh().load_allowlist()
    dirs = _wh()._iter_project_dirs(workspace)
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
        if mode == "branch" and _wh()._git(folder, "merge-base", "--is-ancestor", "HEAD", ref).returncode == 0:
            return f"saved on origin/{policy['work_branch']}"
        return ""

    def _inspect_scorecard_folder(folder: Path) -> dict:
        if stop and stop.is_set():
            return {"kind": "stopped"}
        if folder.name in al["ignore_repos"]:
            return {"kind": "ignored_repo"}
        has_git, git_err = _wh()._has_git(folder)
        if git_err == "access_denied":
            return {"kind": "access_denied", "name": folder.name}
        if not has_git:
            return {"kind": "no_git", "name": folder.name}

        info = _wh()._repo_status_snapshot(folder)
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
        ls = _wh()._git(folder, "ls-files")
        if ls.returncode == 0:
            for rel in ls.stdout.splitlines():
                rp = rel.replace("\\", "/")
                key = f"{folder.name}/{rp}"
                if any(p.search(rp) for p in _wh().SUSPICIOUS_NAME_PATTERNS):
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
    doc_paths: list[Path] = [workspace / n for n in _wh().AI_DOC_NAMES if (workspace / n).is_file()]
    for folder in dirs:
        if folder.name in al["ignore_repos"]:
            continue
        for n in _wh().AI_DOC_NAMES:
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
    summary["grade"] = _wh()._letter_grade(summary["score"])
    summary["deductions"] = deductions
    return summary


def fetch_all_remotes(workspace: Path) -> dict:
    """`git fetch` in every repo with a remote (updates remote-tracking refs only, never files or branches)."""
    ignored = _wh().load_allowlist()["ignore_repos"]

    def _fetch_one(folder: Path) -> str | None:
        if folder.name in ignored or not _wh()._has_git(folder)[0]:
            return None
        try:
            rem = _wh()._git(folder, "remote")
            if rem.returncode == 0 and not rem.stdout.strip():
                return None
            res = _wh()._git_slow(folder, "fetch", "--quiet", "--no-recurse-submodules", timeout=_wh().FETCH_TIMEOUT_S)
        except (subprocess.TimeoutExpired, OSError):
            return folder.name
        return folder.name if res.returncode != 0 else None

    with ThreadPoolExecutor(max_workers=8) as pool:
        failed = [name for name in pool.map(_fetch_one, _wh()._iter_project_dirs(workspace)) if name]
    return {"fetched_at": datetime.now().isoformat(timespec="seconds"), "fetch_failed": failed}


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
    dirs = _wh()._iter_project_dirs(workspace)
    if not dirs:
        emit(f"[FAIL] Workspace folder not found or empty: {workspace}", "fail")
        return 1

    def _check_one(folder: Path) -> dict:
        if stop.is_set():
            return {"kind": "stopped"}
        has_git, git_err = _wh()._has_git(folder)
        if git_err == "access_denied":
            return {"kind": "denied", "name": folder.name}
        if git_err:
            return {"kind": "other", "name": folder.name, "err": git_err}
        if not has_git:
            return {"kind": "no_git", "name": folder.name}
        info = _wh()._repo_status_snapshot(folder)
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
    dirs = _wh()._iter_project_dirs(workspace)
    if not dirs:
        emit(f"[FAIL] Workspace folder not found or empty: {workspace}", "fail")
        return 1

    al = _wh().load_allowlist()

    def _scan_one(folder: Path) -> dict:
        if stop.is_set():
            return {"kind": "stopped"}
        if folder.name in al["ignore_repos"]:
            return {"kind": "ignored_repo", "name": folder.name}
        has_git, _ = _wh()._has_git(folder)
        if not has_git:
            return {"kind": "skip"}
        ls = _wh()._git(folder, "ls-files")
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
            for pat in _wh().SUSPICIOUS_NAME_PATTERNS:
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
                msgs.append((sev, f"{tag} {folder.name}: large file ({_wh()._fmt_bytes(size)}) -> {rel_posix}"))
                large += 1
                continue

            if size <= 1024 * 1024 and full.suffix.lower() not in _wh().BINARY_SUFFIXES:
                try:
                    text = full.read_text(encoding="utf-8", errors="ignore")
                except OSError:
                    continue
                if _wh()._COMBINED_SECRET_RX.search(text):
                    label = _wh()._secret_in(text, al.get("ignore_secrets_sha256", set()))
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
    dirs = _wh()._iter_project_dirs(workspace)
    if not dirs:
        emit(f"[FAIL] Workspace folder not found or empty: {workspace}", "fail")
        return 1

    al = _wh().load_allowlist()

    def _scan_one(folder: Path) -> dict:
        if stop.is_set():
            return {"kind": "stopped"}
        if folder.name in al["ignore_repos"]:
            return {"kind": "ignored_repo", "name": folder.name}
        has_git, _ = _wh()._has_git(folder)
        if not has_git:
            return {"kind": "skip"}
        try:
            proc = _wh()._git(folder, "log", "--all", "--diff-filter=A", "--name-only", "--pretty=format:", timeout=20.0)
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
            if any(rx.search(p) for rx in _wh().SUSPICIOUS_NAME_PATTERNS):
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
    dirs = _wh()._iter_project_dirs(workspace)
    if not dirs:
        emit(f"[FAIL] Workspace folder not found or empty: {workspace}", "fail")
        return 1

    candidates: list[Path] = [workspace / n for n in _wh().AI_DOC_NAMES if (workspace / n).is_file()]
    for folder in dirs:
        if stop.is_set():
            emit("[WARN] Scan cancelled by user.", "warn")
            return 130
        for name in _wh().AI_DOC_NAMES:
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
        emit(f"  [{'TRIM' if is_bloat else 'OK  '}] {_wh()._fmt_bytes(size):>9}  {lines:>5} lines  {rel}", "warn" if is_bloat else "ok")

    emit("", "info")
    emit("--- Summary ---", "header")
    emit(f"Total instruction files : {len(rows)}", "info")
    emit(f"Combined size           : {_wh()._fmt_bytes(total_bytes)}", "info")
    emit(f"Flagged (>12 KB/200 ln) : {bloated}", "warn" if bloated else "ok")
    return 0


def run_nogit_profiler(workspace: Path, emit: EmitFn, stop: threading.Event, apply: bool = False) -> int:
    _ = apply
    emit(f"=== No-.git Folder Profiler: {workspace} ===", "header")
    emit("Profiles size, file count, top extensions, and README presence.", "info")
    dirs = _wh()._iter_project_dirs(workspace)
    if not dirs:
        emit(f"[FAIL] Workspace folder not found or empty: {workspace}", "fail")
        return 1

    rows: list[tuple[int, int, str, str, bool]] = []
    for folder in dirs:
        if stop.is_set():
            emit("[WARN] Scan cancelled by user.", "warn")
            return 130
        has_git, git_err = _wh()._has_git(folder)
        if has_git or git_err == "access_denied":
            continue

        total_size = 0
        file_count = 0
        exts: _wh().Counter[str] = _wh().Counter()
        has_readme = False
        capped = False

        for root, subdirs, files in os.walk(folder):
            if stop.is_set():
                emit("[WARN] Scan cancelled by user.", "warn")
                return 130
            subdirs[:] = [d for d in subdirs if d not in _wh().SKIP_WALK_DIRS]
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
        emit(f"  {_wh()._fmt_bytes(size):>9}  {count:>6} files  {name:<30} [{doc_flag}]  {top_ext}", "warn" if size >= 50 * 1024 * 1024 else "info")

    emit("", "info")
    emit("--- Summary ---", "header")
    emit(f"No-.git folders : {len(rows)}", "info")
    emit(f"Combined size   : {_wh()._fmt_bytes(combined)}", "info")
    return 0


def run_ahead_summary(workspace: Path, emit: EmitFn, stop: threading.Event, apply: bool = False) -> int:
    _ = apply
    emit(f"=== Ahead / Behind & Branch Audit: {workspace} ===", "header")
    flagged = 0
    for folder in _wh()._iter_project_dirs(workspace):
        if stop.is_set():
            emit("[WARN] Scan cancelled by user.", "warn")
            return 130
        has_git, _ = _wh()._has_git(folder)
        if not has_git:
            continue
        info = _wh()._repo_status_snapshot(folder)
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
            log = _wh()._git(folder, "log", "-n", "3", "--oneline", "@{u}..HEAD")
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
        capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=10.0, creationflags=_wh()._NO_WINDOW,
    )
    entries = [ln.strip() for ln in proc.stdout.splitlines() if ln.strip()]
    emit(f"Configured global safe.directory entries ({len(entries)}):", "info")
    for e in entries:
        emit(f"  - {e}", "ok")
    if not entries:
        emit("  (none configured)", "info")

    emit("", "info")
    dubious: list[Path] = []
    for folder in _wh()._iter_project_dirs(workspace):
        if stop.is_set():
            emit("[WARN] Scan cancelled by user.", "warn")
            return 130
        has_git, _ = _wh()._has_git(folder)
        if not has_git:
            continue
        if _wh()._repo_status_snapshot(folder)["dubious"]:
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
            capture_output=True, text=True, timeout=10.0, creationflags=_wh()._NO_WINDOW,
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
    for folder in _wh()._iter_project_dirs(workspace):
        if stop.is_set():
            emit("[WARN] Scan cancelled by user.", "warn")
            return 130
        has_git, _ = _wh()._has_git(folder)
        if not has_git:
            continue
        stacks, missing = _wh()._missing_gitignore_rules(folder)
        gi = folder / ".gitignore"
        if (gi.is_file() and not missing) or _wh()._checkout_problem(folder):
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

    for folder in _wh()._iter_project_dirs(workspace):
        if stop.is_set():
            emit("[WARN] Scan cancelled by user.", "warn")
            return 130
        has_git, _ = _wh()._has_git(folder)
        if not has_git:
            continue
        gi = folder / ".gitignore"
        if not gi.is_file():
            missing_gi += 1
            emit(f"[WARN] {folder.name}: missing .gitignore", "warn")
            continue
        st = _wh()._git(folder, "status", "--short", "--", ".gitignore")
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
        capture_output=True, text=True, timeout=10.0, creationflags=_wh()._NO_WINDOW,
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
        capture_output=True, text=True, timeout=12.0, creationflags=_wh()._NO_WINDOW,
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
    md = _wh().format_markdown_report(data)
    for ln in md.splitlines():
        tag = "header" if ln.startswith("#") else ("warn" if ln.startswith("- `") else "info")
        emit(ln, tag)
    emit("", "info")
    emit("[OK] Use 'Save Log…' in the GUI or '--format markdown / json' in CLI to write this to disk.", "ok")
    return 0


def run_install_secret_hook(workspace: Path, emit: EmitFn, stop: threading.Event, apply: bool = False) -> int:
    mode_lbl = "APPLY" if apply else "DRY-RUN"
    emit(f"=== Secret-Scan Pre-Commit Hook Installer ({mode_lbl}): {workspace} ===", "header")
    emit("Skips any repo that already has a pre-commit hook or custom core.hooksPath.", "info")
    if not apply:
        emit("Dry-run only: pass --apply (or click Apply Fix… in GUI) to install hooks.", "info")

    eligible = 0
    skipped = 0
    installed = 0
    for folder in _wh()._iter_project_dirs(workspace):
        if stop.is_set():
            emit("[WARN] Cancelled by user.", "warn")
            return 130
        has_git, git_err = _wh()._has_git(folder)
        if not has_git or git_err:
            continue
        hp = _wh()._git(folder, "config", "--local", "--get", "core.hooksPath")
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
            hook_path.write_text(_wh().SECRET_PRE_COMMIT_HOOK, encoding="utf-8", newline="\n")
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
        f"Register-ScheduledTask -TaskName '{_wh().SCHEDULE_TASK_NAME}' -Action $a -Trigger $t -Force | Out-Null"
    )
    emit(f"Task name  : {_wh().SCHEDULE_TASK_NAME}", "info")
    emit(f"Schedule   : Daily at 09:00 (read-only, silent pythonw)", "info")
    emit(f"WorkingDir : {repo_root}", "info")
    emit(f"Command    : \"{exe}\" {arg_str}", "info")
    emit(f"Remove     : schtasks /Delete /TN {_wh().SCHEDULE_TASK_NAME} /F", "info")
    if not apply:
        emit("", "info")
        emit("Dry-run only: pass --apply (or click Apply Fix… in GUI) to register the daily task.", "warn")
        return 0
    res = subprocess.run(
        ["powershell", "-NoProfile", "-Command", ps_script],
        capture_output=True, text=True, timeout=20.0, creationflags=_wh()._NO_WINDOW,
    )
    if res.returncode == 0:
        emit(f"[OK] Registered Windows scheduled task '{_wh().SCHEDULE_TASK_NAME}'.", "ok")
        return 0
    emit(f"[FAIL] Register-ScheduledTask failed: {(res.stderr or res.stdout).strip()}", "fail")
    return 1


def run_safe_push_cmds(workspace: Path, emit: EmitFn, stop: threading.Event, apply: bool = False) -> int:
    _ = apply
    emit(f"=== Safe Push Command Generator: {workspace} ===", "header")
    emit("Read-only: prints exact PowerShell commands only for clean, verified [ahead] repos.", "info")
    dirs = _wh()._iter_project_dirs(workspace)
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
        has_git, _ = _wh()._has_git(folder)
        if not has_git:
            continue
        info = _wh()._repo_status_snapshot(folder)
        if info["error"] or not info["has_remote"] or info["ahead"] <= 0:
            continue
        if git_policy.mode_for(folder, workspace, policy) == "never":
            continue
        reasons: list[str] = []
        if info["dirty"]:
            details = _wh().get_repo_git_details(folder)
            blocking_dirty = [
                (code, rel) for code, rel in details["files"]
                if not _wh()._is_ignored_untracked_gitignore(code, rel)
            ]
            if blocking_dirty:
                reasons.append(f"{len(blocking_dirty)} dirty file(s)")
        if info["not_unpacked"]:
            reasons.append(info["not_unpacked"].split(":")[0])
        if info["behind"]:
            reasons.append(f"behind {info['behind']}")
        ls = _wh()._git(folder, "ls-files")
        if ls.returncode == 0:
            risky = [rel for rel in ls.stdout.splitlines() if any(p.search(rel.replace("\\", "/")) for p in _wh().SUSPICIOUS_NAME_PATTERNS)]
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
            size = _wh()._fmt_bytes(f.stat().st_size)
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
        actions.append(("info", f"Trim {len(data['bloated_ai_docs'])} oversized AI doc(s) (largest: {top_doc['file']}, {_wh()._fmt_bytes(top_doc['bytes'])})."))

    emit("", "info")
    emit("=== Next Actions ===", "header")
    if not actions:
        emit("  [OK] Nothing urgent — workspace looks healthy!", "ok")
    else:
        for sev, msg in actions:
            emit(f"  - {msg}", sev)


def run_all_audits(workspace: Path, emit: EmitFn, stop: threading.Event, apply: bool = False) -> int:
    _ = apply
    emit(f"=== Full Read-Only Audit Suite ({len(_wh().ALL_AUDIT_IDS)} checks): {workspace} ===", "header")
    results: list[tuple[str, int]] = []
    score_data: dict | None = None
    for sid in _wh().ALL_AUDIT_IDS:
        if stop.is_set():
            emit("[WARN] Audit suite cancelled by user.", "warn")
            return 130
        s = _wh().SCRIPT_MAP[sid]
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
            _wh()._write_hygiene_snapshot(score_data)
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
