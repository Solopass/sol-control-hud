"""CLI entry point, interactive menu, and owner confirmation helpers for SOL Workspace Hygiene."""
from __future__ import annotations

import argparse
import json
import os
import sys
import threading
import time
from collections.abc import Callable
from pathlib import Path
from typing import Any

import psutil

from . import git_history, git_policy, paths, swallow
from .workspace_hygiene_core import HygieneScript

EmitFn = Callable[[str, str], None]


def _wh() -> Any:
    """Lazy import of workspace_hygiene so monkeypatching `wh.<name>` in tests keeps working."""
    from . import workspace_hygiene
    return workspace_hygiene


def _started_by_agent() -> bool:
    """True if an AI app is anywhere above this process, or if that can't be found out."""
    if any(k in ("CLAUDECODE", "GEMINI_CLI") or k.startswith("ANTIGRAVITY_") for k in os.environ):
        return True
    try:
        return any(p.name().lower().startswith(_wh().AGENT_PROGRAMS) for p in psutil.Process().parents())
    except psutil.Error:
        return True


def _owner_confirm(repo: Path) -> _wh().ConfirmFn:
    """Asks for the project's name to be typed, once for each different deletion. Refuses without asking when there is
    no real terminal or an AI app started this. A strong hint that it is the owner, not proof."""
    answers: dict[str, bool] = {}

    def ask(why: str) -> bool:
        if why not in answers:
            name = Path(os.path.abspath(repo)).name
            if not name or not (sys.stdin and sys.stdin.isatty() and sys.stdout.isatty()) or _wh()._started_by_agent():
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
        for idx, s in enumerate(_wh().SCRIPTS, 1):
            badge = "CONFIRM  " if s.safety == "CONFIRM" else "READ-ONLY"
            print(f"  {idx:>2}. [{badge}] [{s.category:<8}] {s.name} — {s.summary}")
        print("   q. Quit")
        choice = input("\nSelect script number (or q): ").strip().lower()
        if choice in ("q", "quit", "exit", ""):
            return 0
        if not choice.isdigit() or not (1 <= int(choice) <= len(_wh().SCRIPTS)):
            print("Invalid choice.")
            continue
        script = _wh().SCRIPTS[int(choice) - 1]
        print(f"\n> {script.name}: {script.details}\n")
        do_apply = False
        if script.safety == "CONFIRM":
            ans = input("Apply changes? [y = apply / Enter = dry-run preview]: ").strip().lower()
            do_apply = ans in ("y", "yes")
        start = time.monotonic()
        rc = _run_script(script, workspace, _cli_emit, threading.Event(), do_apply)
        print(f"\n[Done in {time.monotonic() - start:.1f}s — exit code {rc}]")


def main(argv: list[str] | None = None) -> int:
    _wh()._prefer_git_for_windows()
    parser = argparse.ArgumentParser(description="SOL Workspace Backup & Git Hygiene runner (CLI + GUI)")
    parser.add_argument("--workspace", default=str(_wh().DEFAULT_WORKSPACE), help="Workspace root folder (default: D:\\Workspace or SOL_WORKSPACE_DIR)")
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
        ok, msg = _wh().git_commit_selected(Path(args.commit_repo), args.files, args.commit_msg, confirm=_wh()._owner_confirm(Path(args.commit_repo)))
        print(f"[{'OK' if ok else 'FAIL'}] {msg}")
        return 0 if ok else 1
    if args.ship_repo:
        from . import git_ship
        if bool(args.commit_msg) != bool(args.files):
            print("Error: --ship takes both --message and --files, or neither to push what is committed.", file=sys.stderr)
            return 2
        code, msg = git_ship.ship(Path(args.ship_repo), workspace, args.files, args.commit_msg or "",
                                   confirm=_wh()._owner_confirm(Path(args.ship_repo)))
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
        ok, msg = _wh().git_safe_push(Path(args.push_repo), workspace=workspace, confirm=_wh()._owner_confirm(Path(args.push_repo)))
        print(f"[{'OK' if ok else 'FAIL'}] {msg}")
        return 0 if ok else 1
    if args.pull_repo:
        ok, msg = _wh().git_safe_pull(Path(args.pull_repo))
        print(f"[{'OK' if ok else 'FAIL'}] {msg}")
        return 0 if ok else 1
    if args.init_ignore:
        target, created = _wh().init_allowlist_file()
        print(f"{'Created' if created else 'Already exists'}: {target}")
        return 0
    fetch_info: dict = {}
    if args.fetch and (args.save_report or args.run_id in _wh().SCRIPT_MAP):
        fetch_info = _wh().fetch_all_remotes(workspace)
        if fetch_info["fetch_failed"]:
            print(f"Fetch failed for: {', '.join(fetch_info['fetch_failed'])}", file=sys.stderr)
    if args.save_report:
        jp, mp, data = _wh().save_hygiene_snapshot(workspace, fetch_info=fetch_info)
        print(f"Saved hygiene snapshot: {data['score']}/100 ({data['grade']}) -> {jp.name}, {mp.name}")
        return 0
    if args.list:
        for s in _wh().SCRIPTS:
            print(f"{s.id:<18} [{s.safety:<9}] [{s.category:<8}] {s.name} — {s.summary}")
        return 0
    if args.run_id:
        if args.format == "json" and args.run_id in ("hygiene_score", "export_report"):
            print(json.dumps({**_wh()._compute_hygiene_data(workspace), **fetch_info}, indent=2))
            return 0
        if args.format == "markdown" and args.run_id in ("hygiene_score", "export_report"):
            print(_wh().format_markdown_report({**_wh()._compute_hygiene_data(workspace), **fetch_info}))
            return 0
        script = _wh().SCRIPT_MAP.get(args.run_id)
        if not script:
            print(f"Unknown script id: {args.run_id}. Use --list to see valid ids.", file=sys.stderr)
            return 2
        hidden = 0

        def _brief_emit(text: str, tag: str = "info") -> None:
            nonlocal hidden
            if not args.full and _wh().re.match(r"\[OK\] |  \S.*\[ok\s*\]", text):
                hidden += 1
            else:
                _cli_emit(text, tag)

        code = _run_script(script, workspace, _brief_emit, threading.Event(), args.apply)
        if hidden:
            print(f"({hidden} OK line(s) hidden; --full shows them)")
        return code
    if args.cli:
        return run_cli_interactive(workspace)
    return _wh().launch_gui(workspace)
