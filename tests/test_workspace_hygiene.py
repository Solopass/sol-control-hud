"""Tests for Workspace Backup & Git Hygiene CLI/GUI runner (never touches live D:\\Workspace)."""
from __future__ import annotations

import subprocess
import threading
from pathlib import Path

from sol_control_hud import workspace_hygiene as wh


def _init_repo(path: Path) -> None:
    path.mkdir(parents=True, exist_ok=True)
    subprocess.run(["git", "init", "-b", "main", str(path)], check=True, capture_output=True)
    subprocess.run(["git", "-C", str(path), "config", "user.email", "test@example.com"], check=True, capture_output=True)
    subprocess.run(["git", "-C", str(path), "config", "user.name", "Test"], check=True, capture_output=True)


def _collect(fn, ws: Path, apply: bool = False) -> tuple[int, list[tuple[str, str]]]:
    out: list[tuple[str, str]] = []
    rc = fn(ws, lambda text, tag: out.append((tag, text)), threading.Event(), apply)
    return rc, out


def test_scripts_metadata_complete() -> None:
    assert len(wh.SCRIPTS) >= 12
    ids = [s.id for s in wh.SCRIPTS]
    assert len(ids) == len(set(ids))
    for s in wh.SCRIPTS:
        assert s.name and s.summary and s.details and s.category
        assert s.safety in ("READ-ONLY", "CONFIRM")
        assert callable(s.fn)


def test_git_health_and_nogit_profiler(tmp_path: Path) -> None:
    repo = tmp_path / "alpha"
    _init_repo(repo)
    (repo / "README.md").write_text("# Alpha\n", encoding="utf-8")
    subprocess.run(["git", "-C", str(repo), "add", "README.md"], check=True, capture_output=True)
    subprocess.run(["git", "-C", str(repo), "commit", "-m", "init"], check=True, capture_output=True)

    nogit = tmp_path / "notes-bundle"
    nogit.mkdir()
    (nogit / "doc.txt").write_text("hello world", encoding="utf-8")

    rc, out = _collect(wh.run_git_health, tmp_path)
    assert rc == 0
    joined = "\n".join(t for _, t in out)
    assert "alpha" in joined
    assert "no-remote" in joined
    assert "No-.git folders       : 1" in joined

    rc2, out2 = _collect(wh.run_nogit_profiler, tmp_path)
    assert rc2 == 0
    joined2 = "\n".join(t for _, t in out2)
    assert "notes-bundle" in joined2
    assert ".txt(1)" in joined2


def test_pre_push_scan_and_history_forensics(tmp_path: Path) -> None:
    repo = tmp_path / "leaky"
    _init_repo(repo)
    (repo / "config.env").write_text("FOO=bar\n", encoding="utf-8")
    fake_tok = "sk-" + ("A" * 24)
    (repo / "app.py").write_text(f"KEY = '{fake_tok}'\n", encoding="utf-8")
    subprocess.run(["git", "-C", str(repo), "add", "config.env", "app.py"], check=True, capture_output=True)
    subprocess.run(["git", "-C", str(repo), "commit", "-m", "seed"], check=True, capture_output=True)

    # Delete config.env in a second commit to verify history forensics still catches it
    subprocess.run(["git", "-C", str(repo), "rm", "config.env"], check=True, capture_output=True)
    subprocess.run(["git", "-C", str(repo), "commit", "-m", "remove env"], check=True, capture_output=True)

    rc, out = _collect(wh.run_pre_push_scan, tmp_path)
    assert rc == 2
    assert "possible OpenAI/API key" in "\n".join(t for _, t in out)

    rc_hist, out_hist = _collect(wh.run_history_forensics, tmp_path)
    assert rc_hist == 0
    assert "config.env" in "\n".join(t for _, t in out_hist)


def test_hygiene_score_and_markdown_export(tmp_path: Path) -> None:
    repo = tmp_path / "pyproj"
    _init_repo(repo)
    (repo / "pyproject.toml").write_text("[project]\nname='x'\n", encoding="utf-8")
    (repo / "AGENTS.md").write_text("line\n" * 220, encoding="utf-8")

    data = wh._compute_hygiene_data(tmp_path)
    assert 0 <= data["score"] < 100
    assert data["grade"] in ("A+", "A", "A-", "B+", "B", "B-", "C+", "C", "D", "F")
    assert "pyproj" in data["missing_gitignore"]
    assert data["bloated_ai_docs"]

    md = wh.format_markdown_report(data)
    assert "# Workspace Hygiene Report" in md
    assert "pyproj" in md


def test_gitignore_repair_dry_run_then_apply(tmp_path: Path) -> None:
    repo = tmp_path / "pyapp"
    _init_repo(repo)
    (repo / "pyproject.toml").write_text("[project]\nname='pyapp'\n", encoding="utf-8")
    gi = repo / ".gitignore"
    gi.write_text("custom.tmp\n", encoding="utf-8")

    rc_dry, _ = _collect(wh.run_gitignore_repair, tmp_path, apply=False)
    assert rc_dry == 0
    assert gi.read_text(encoding="utf-8") == "custom.tmp\n"

    rc_apply, _ = _collect(wh.run_gitignore_repair, tmp_path, apply=True)
    assert rc_apply == 0
    content = gi.read_text(encoding="utf-8")
    assert "custom.tmp" in content
    assert "__pycache__/" in content
    assert ".env" in content


def test_ai_docs_audit_flags_bloated_file(tmp_path: Path) -> None:
    repo = tmp_path / "docs-repo"
    repo.mkdir()
    (repo / "AGENTS.md").write_text("line\n" * 220, encoding="utf-8")
    (repo / "CLAUDE.md").write_text("# Small\n", encoding="utf-8")

    rc, out = _collect(wh.run_ai_docs_audit, tmp_path)
    assert rc == 0
    joined = "\n".join(t for _, t in out)
    assert "[TRIM]" in joined and "AGENTS.md" in joined
    assert "[OK  ]" in joined and "CLAUDE.md" in joined


def test_gitignore_audit_and_cli_list(tmp_path: Path) -> None:
    (tmp_path / "push_temp.ps1").write_text("# temp\n", encoding="utf-8")
    repo = tmp_path / "no-gi"
    _init_repo(repo)

    rc, out = _collect(wh.run_gitignore_audit, tmp_path)
    assert rc == 0
    joined = "\n".join(t for _, t in out)
    assert "push_temp.ps1" in joined
    assert "no-gi: missing .gitignore" in joined

    assert wh.main(["--list"]) == 0


def test_install_secret_hook_skips_existing_and_custom_path(tmp_path: Path) -> None:
    clean_repo = tmp_path / "clean"
    _init_repo(clean_repo)

    custom_repo = tmp_path / "custom"
    _init_repo(custom_repo)
    subprocess.run(["git", "-C", str(custom_repo), "config", "--local", "core.hooksPath", ".githooks"], check=True, capture_output=True)

    existing_repo = tmp_path / "existing"
    _init_repo(existing_repo)
    h = existing_repo / ".git" / "hooks" / "pre-commit"
    h.parent.mkdir(parents=True, exist_ok=True)
    h.write_text("#!/bin/sh\necho custom\n", encoding="utf-8")

    rc_dry, _ = _collect(wh.run_install_secret_hook, tmp_path, apply=False)
    assert rc_dry == 0
    assert not (clean_repo / ".git" / "hooks" / "pre-commit").exists()

    rc_apply, _ = _collect(wh.run_install_secret_hook, tmp_path, apply=True)
    assert rc_apply == 0
    assert (clean_repo / ".git" / "hooks" / "pre-commit").is_file()
    assert not (custom_repo / ".git" / "hooks" / "pre-commit").exists()
    assert "echo custom" in h.read_text(encoding="utf-8")
    assert wh.main(["--run", "install_secret_hook", "--dry-run", "--workspace", str(tmp_path)]) == 0


def test_allowlist_filters_scorecard_and_init_ignore(tmp_path: Path) -> None:
    local_repo = tmp_path / "intentionally-local"
    _init_repo(local_repo)
    (local_repo / ".gitignore").write_text(".env\n", encoding="utf-8")
    (local_repo / "AGENTS.md").write_text("line\n" * 220, encoding="utf-8")

    cfg = tmp_path / "hygiene-ignore.json"
    p, created = wh.init_allowlist_file(cfg)
    assert created and p == cfg
    _, created_again = wh.init_allowlist_file(cfg)
    assert not created_again

    al = {
        "ignore_repos": set(),
        "ignore_local_only": {"intentionally-local"},
        "ignore_risky_files": set(),
        "ignore_ai_docs": {"intentionally-local/AGENTS.md"},
    }
    data_with = wh._compute_hygiene_data(tmp_path, allowlist=al)
    assert "intentionally-local" not in data_with["local_only"]
    assert not data_with["bloated_ai_docs"]
    assert data_with["ignored_count"] == 2
    assert data_with["score"] == 100


def test_run_all_audits_executes_suite(tmp_path: Path) -> None:
    repo = tmp_path / "sample"
    _init_repo(repo)
    (repo / ".gitignore").write_text(".env\n", encoding="utf-8")
    rc, out = _collect(wh.run_all_audits, tmp_path)
    assert rc == 0
    joined = "\n".join(t for _, t in out)
    assert "Audit Suite Summary" in joined
    assert "Workspace Hygiene Scorecard" in joined


def test_cleanup_leftovers_dry_run_and_apply(tmp_path: Path) -> None:
    tmp_script = tmp_path / "push_old_batch.ps1"
    tmp_script.write_text("# leftover\n", encoding="utf-8")
    keep_file = tmp_path / "README.md"
    keep_file.write_text("# keep\n", encoding="utf-8")
    sub = tmp_path / "project"
    sub.mkdir()
    sub_bak = sub / "keep_inside.bak"
    sub_bak.write_text("do not delete", encoding="utf-8")

    rc_dry, out_dry = _collect(wh.run_cleanup_leftovers, tmp_path, apply=False)
    assert rc_dry == 0
    assert tmp_script.exists()
    assert "push_old_batch.ps1" in "\n".join(t for _, t in out_dry)

    rc_apply, _ = _collect(wh.run_cleanup_leftovers, tmp_path, apply=True)
    assert rc_apply == 0
    assert not tmp_script.exists()
    assert keep_file.exists()
    assert sub_bak.exists()


def test_safe_push_cmds_runs_cleanly(tmp_path: Path) -> None:
    repo = tmp_path / "clean-repo"
    _init_repo(repo)
    rc, out = _collect(wh.run_safe_push_cmds, tmp_path)
    assert rc == 0
    assert "Safe Push Command Generator" in "\n".join(t for _, t in out)


def test_git_actions_branch_commit_merge_and_safe_push(tmp_path: Path) -> None:
    bare = tmp_path / "remote.git"
    subprocess.run(["git", "init", "--bare", str(bare)], check=True, capture_output=True)

    repo = tmp_path / "workbench"
    _init_repo(repo)
    subprocess.run(["git", "-C", str(repo), "remote", "add", "origin", str(bare)], check=True, capture_output=True)
    (repo / "app.txt").write_text("v1\n", encoding="utf-8")

    assert wh.list_git_repos(tmp_path) == ["workbench"]
    ok, _ = wh.git_commit_selected(repo, ["app.txt"], "initial commit")
    assert ok

    ok, _ = wh.git_create_or_switch_branch(repo, "feat/demo", create=True)
    assert ok
    (repo / "feature.txt").write_text("feat\n", encoding="utf-8")
    ok, _ = wh.git_commit_selected(repo, ["feature.txt"], "add feature")
    assert ok

    ok, _ = wh.git_create_or_switch_branch(repo, "main", create=False)
    assert ok
    ok, _ = wh.git_merge_branch(repo, "feat/demo", no_ff=True)
    assert ok
    assert (repo / "feature.txt").is_file()

    # Safe push passes pre-push checks and invokes git push (mocked here: MSYS sh is blocked in sandbox)
    real_git = wh._git
    push_calls: list[tuple[str, ...]] = []

    def _fake_git(r: Path, *args: str, timeout: float = 12.0):
        if args and args[0] == "push":
            push_calls.append(args)
            return subprocess.CompletedProcess(["git", *args], 0, stdout="", stderr="To remote\n * [new branch] main -> main\n")
        return real_git(r, *args, timeout=timeout)

    wh._git = _fake_git  # type: ignore[assignment]
    try:
        ok, out = wh.git_safe_push(repo)
        assert ok, out
        assert push_calls and push_calls[0][0] == "push" and "--force" not in push_calls[0]
    finally:
        wh._git = real_git  # type: ignore[assignment]

    # Safe push blocks risky tracked file
    (repo / "secret.env").write_text("TOKEN=123\n", encoding="utf-8")
    ok, _ = wh.git_commit_selected(repo, ["secret.env"], "oops env")
    assert ok
    ok, out = wh.git_safe_push(repo)
    assert not ok and "risky tracked filename" in out

    # Details reflect branch & branches list
    details = wh.get_repo_git_details(repo)
    assert details["branch"] == "main"
    assert "feat/demo" in details["branches"]


def test_hygiene_button_wired_in_hud_static() -> None:
    root = Path(__file__).resolve().parents[1]
    html = (root / "sol_control_hud" / "views" / "web" / "static" / "index.html").read_text(encoding="utf-8")
    header_js = (root / "sol_control_hud" / "views" / "web" / "static" / "app" / "header.js").read_text(encoding="utf-8")
    hub_actions = (root / "sol_control_hud" / "hub_actions.py").read_text(encoding="utf-8")
    assert 'id="qbHygieneBtn"' in html
    assert "open_hygiene" in header_js
    assert 'action == "open_hygiene"' in hub_actions


def test_parse_porcelain_branch_and_quoted_spaces(tmp_path: Path) -> None:
    assert wh._parse_porcelain_branch("## No commits yet on main") == ("main", 0, 0)
    assert wh._parse_porcelain_branch("## HEAD (no branch)") == ("HEAD (detached)", 0, 0)
    assert wh._parse_porcelain_branch("## main...origin/main [ahead 3, behind 1]") == ("main", 3, 1)
    assert wh._parse_porcelain_upstream("## main...origin/main [ahead 3, behind 1]") == ("origin", "main")
    assert wh._parse_porcelain_upstream("## main...upstream/feature/x [ahead 1]") == ("upstream", "feature/x")
    assert wh._parse_porcelain_upstream("## main") is None
    assert wh._parse_porcelain_upstream("## HEAD (no branch)") is None

    repo = tmp_path / "space-repo"
    subprocess.run(["git", "init", "-b", "main", str(repo)], check=True, capture_output=True)
    subprocess.run(["git", "-C", str(repo), "config", "user.name", "Test"], check=True, capture_output=True)
    subprocess.run(["git", "-C", str(repo), "config", "user.email", "t@example.com"], check=True, capture_output=True)
    (repo / "my spaced file.txt").write_text("hello\n", encoding="utf-8")
    details = wh.get_repo_git_details(repo)
    assert details["branch"] == "main"
    assert ("??", "my spaced file.txt") in details["files"]
    ok, _ = wh.git_commit_selected(repo, ["my spaced file.txt"], "add spaced file")
    assert ok


def test_git_safe_push_blocks_upstream_handles_timeout_and_mismatch(tmp_path: Path) -> None:
    repo = tmp_path / "upstream-only"
    _init_repo(repo)
    subprocess.run(["git", "-C", str(repo), "remote", "add", "upstream", "https://example.com/other.git"], check=True, capture_output=True)
    ok, out = wh.git_safe_push(repo)
    assert not ok and "upstream" in out.lower()

    # Origin remote + timeout handling + mismatched local/remote branch refspec
    repo2 = tmp_path / "mismatch"
    _init_repo(repo2)
    (repo2 / "README.md").write_text("hi\n", encoding="utf-8")
    subprocess.run(["git", "-C", str(repo2), "add", "README.md"], check=True, capture_output=True)
    subprocess.run(["git", "-C", str(repo2), "commit", "-m", "init"], check=True, capture_output=True)
    subprocess.run(["git", "-C", str(repo2), "remote", "add", "origin", "https://example.com/me.git"], check=True, capture_output=True)
    real_git = wh._git
    push_calls: list[tuple[str, ...]] = []

    def _timeout_git(r: Path, *args: str, timeout: float = 12.0):
        if args and args[0] == "push":
            raise subprocess.TimeoutExpired(cmd=["git", *args], timeout=timeout)
        return real_git(r, *args, timeout=timeout)

    wh._git = _timeout_git  # type: ignore[assignment]
    try:
        ok, out = wh.git_safe_push(repo2)
        assert not ok and "timed out" in out.lower()
    finally:
        wh._git = real_git  # type: ignore[assignment]

    def _mismatch_git(r: Path, *args: str, timeout: float = 12.0):
        if args and args[0] == "rev-parse" and "@{u}" in args:
            return subprocess.CompletedProcess(["git", *args], 0, stdout="origin/main\n", stderr="")
        if args and args[0] == "rev-parse" and "HEAD" in args:
            return subprocess.CompletedProcess(["git", *args], 0, stdout="master\n", stderr="")
        if args and args[0] == "push":
            push_calls.append(args)
            return subprocess.CompletedProcess(["git", *args], 0, stdout="", stderr="master -> main\n")
        return real_git(r, *args, timeout=timeout)

    wh._git = _mismatch_git  # type: ignore[assignment]
    try:
        ok, out = wh.git_safe_push(repo2)
        assert ok, out
        assert push_calls == [("push", "origin", "master:main")]
    finally:
        wh._git = real_git  # type: ignore[assignment]


def test_list_chronological_and_push_all_ready(tmp_path: Path) -> None:
    import os

    older = tmp_path / "older-repo"
    newer = tmp_path / "newer-repo"
    dirty = tmp_path / "dirty-repo"
    for r in (older, newer, dirty):
        _init_repo(r)
        (r / "README.md").write_text("init\n", encoding="utf-8")
        subprocess.run(["git", "-C", str(r), "add", "README.md"], check=True, capture_output=True)
        subprocess.run(["git", "-C", str(r), "commit", "-m", "init"], check=True, capture_output=True)
        subprocess.run(["git", "-C", str(r), "remote", "add", "origin", f"https://example.com/{r.name}.git"], check=True, capture_output=True)

    # Make older/newer files have distinct mtimes after making dirty file newest
    (dirty / "wip.txt").write_text("wip\n", encoding="utf-8")
    os.utime(dirty / "wip.txt", (2_000_000_000, 2_000_000_000))
    # Untracked .gitignore alone must NOT block push readiness
    (newer / ".gitignore").write_text("*.log\n", encoding="utf-8")

    real_details = wh.get_repo_git_details
    real_git = wh._git
    pushed: list[str] = []

    def _fake_details(r: Path, **_kw: object) -> dict:
        d = real_details(r, **_kw)
        if r == newer:
            d["ahead"] = 2
            d["last_ts"] = 1_900_000_000.0
        elif r == older:
            d["ahead"] = 1
            d["last_ts"] = 1_800_000_000.0
        elif r == dirty:
            d["ahead"] = 1
            d["last_ts"] = 2_000_000_000.0
        return d

    def _fake_git(r: Path, *args: str, timeout: float = 12.0):
        if args and args[0] == "push":
            pushed.append(r.name)
            return subprocess.CompletedProcess(["git", *args], 0, stdout="", stderr="ok\n")
        return real_git(r, *args, timeout=timeout)

    wh.get_repo_git_details = _fake_details  # type: ignore[assignment]
    wh._git = _fake_git  # type: ignore[assignment]
    try:
        ordered = wh.list_git_repos_chronological(tmp_path)
        assert [x["name"] for x in ordered] == ["dirty-repo", "newer-repo", "older-repo"]
        results = wh.git_push_all_ready(tmp_path)
        assert pushed == ["newer-repo", "older-repo"]
        assert [(n, ok) for n, ok, _ in results] == [("newer-repo", True), ("older-repo", True)]

        # Passing ready_repos skips re-scanning the workspace
        pushed.clear()
        calls: list[Path] = []
        real_list = wh.list_git_repos_chronological

        def _fail_if_called(ws: Path) -> list[dict]:
            calls.append(ws)
            return real_list(ws)

        wh.list_git_repos_chronological = _fail_if_called  # type: ignore[assignment]
        try:
            ready_subset = [x for x in ordered if x["safe_to_push"]]
            results2 = wh.git_push_all_ready(tmp_path, ready_repos=ready_subset)
            assert calls == []
            assert pushed == ["newer-repo", "older-repo"]
            assert [(n, ok) for n, ok, _ in results2] == [("newer-repo", True), ("older-repo", True)]
        finally:
            wh.list_git_repos_chronological = real_list  # type: ignore[assignment]
    finally:
        wh.get_repo_git_details = real_details  # type: ignore[assignment]
        wh._git = real_git  # type: ignore[assignment]


def test_allowlist_applies_to_pre_push_and_history_and_suite_writes_snapshot(tmp_path: Path, monkeypatch) -> None:
    import json

    monkeypatch.setattr(wh.paths, "DATA_DIR", tmp_path / "_data")
    ws = tmp_path / "ws"
    ws.mkdir()

    # Repo with a risky file + fake secret key
    noisy = ws / "noisy"
    _init_repo(noisy)
    (noisy / "gm.key").write_text("syntax spec\n", encoding="utf-8")
    (noisy / "cfg.json").write_text('{"k":"' + "AIza" + "B" * 35 + '"}\n', encoding="utf-8")
    subprocess.run(["git", "-C", str(noisy), "add", "gm.key", "cfg.json"], check=True, capture_output=True)
    subprocess.run(["git", "-C", str(noisy), "commit", "-m", "seed"], check=True, capture_output=True)

    # Repo ignored completely
    ignored_repo = ws / "portal-mock"
    _init_repo(ignored_repo)
    (ignored_repo / "secret.key").write_text("dummy\n", encoding="utf-8")
    subprocess.run(["git", "-C", str(ignored_repo), "add", "secret.key"], check=True, capture_output=True)
    subprocess.run(["git", "-C", str(ignored_repo), "commit", "-m", "seed"], check=True, capture_output=True)

    # Allowlist both the repo and the two specific files in `noisy`
    al_path = wh.allowlist_path()
    al_path.parent.mkdir(parents=True, exist_ok=True)
    al_path.write_text(
        json.dumps({
            "ignore_repos": ["portal-mock"],
            "ignore_local_only": [],
            "ignore_risky_files": ["noisy/gm.key", "noisy/cfg.json"],
            "ignore_ai_docs": [],
        }),
        encoding="utf-8",
    )

    rc_pp, out_pp = _collect(wh.run_pre_push_scan, ws)
    joined_pp = "\n".join(t for _, t in out_pp)
    assert rc_pp == 0, joined_pp
    assert "[SKIP] portal-mock: allowlisted" in joined_pp
    assert "Allowlisted (skipped)" in joined_pp

    rc_hist, out_hist = _collect(wh.run_history_forensics, ws)
    joined_hist = "\n".join(t for _, t in out_hist)
    assert rc_hist == 0, joined_hist
    assert "Historical risky files : 0" in joined_hist

    # Also verify run_all_audits emits Next Actions and refreshes hygiene-latest.json
    (ws / "push_temp.ps1").write_text("# leftover\n", encoding="utf-8")
    rc_all, out_all = _collect(wh.run_all_audits, ws)
    joined_all = "\n".join(t for _, t in out_all)
    assert rc_all == 0, joined_all
    assert "=== Next Actions ===" in joined_all
    assert "Clean Up Leftover Temp Scripts" in joined_all
    assert "Stack-Aware .gitignore Repair" in joined_all
    assert (wh.paths.DATA_DIR / wh.LATEST_REPORT_JSON).is_file()
    assert (wh.paths.DATA_DIR / wh.LATEST_REPORT_MD).is_file()


def test_file_diff_preview_and_batch_commit_gitignore(tmp_path: Path) -> None:
    ws = tmp_path / "ws"
    ws.mkdir()

    # Repo 1: ONLY untracked .gitignore -> eligible
    gi_only = ws / "gi-only"
    _init_repo(gi_only)
    (gi_only / "README.md").write_text("hi\n", encoding="utf-8")
    subprocess.run(["git", "-C", str(gi_only), "add", "README.md"], check=True, capture_output=True)
    subprocess.run(["git", "-C", str(gi_only), "commit", "-m", "init"], check=True, capture_output=True)
    (gi_only / ".gitignore").write_text("*.log\n", encoding="utf-8")

    # Repo 2: modified .gitignore + extra dirty file -> NOT eligible
    mixed = ws / "mixed"
    _init_repo(mixed)
    (mixed / ".gitignore").write_text("*.tmp\n", encoding="utf-8")
    subprocess.run(["git", "-C", str(mixed), "add", ".gitignore"], check=True, capture_output=True)
    subprocess.run(["git", "-C", str(mixed), "commit", "-m", "init"], check=True, capture_output=True)
    (mixed / ".gitignore").write_text("*.tmp\n*.log\n", encoding="utf-8")
    (mixed / "wip.txt").write_text("wip\n", encoding="utf-8")

    # Diff preview for untracked and tracked modified files
    untracked_diff = wh.get_file_diff_preview(gi_only, ".gitignore", code="??")
    assert "New untracked file: .gitignore" in untracked_diff
    assert "+*.log" in untracked_diff

    tracked_diff = wh.get_file_diff_preview(mixed, ".gitignore", code="M")
    assert "+*.log" in tracked_diff

    # find_gitignore_only_repos + batch_commit_gitignore
    found = wh.find_gitignore_only_repos(ws)
    assert [r["name"] for r in found] == ["gi-only"]

    results = wh.batch_commit_gitignore(found)
    assert [(n, ok) for n, ok, _ in results] == [("gi-only", True)]
    assert wh.get_repo_git_details(gi_only)["files"] == []
    # mixed repo was untouched
    assert len(wh.get_repo_git_details(mixed)["files"]) == 2


def test_git_safe_pull_and_cli_commit_push_pull(tmp_path: Path, capsys) -> None:
    repo = tmp_path / "r"
    _init_repo(repo)
    (repo / "a.txt").write_text("one\n", encoding="utf-8")

    # --commit missing required args returns 2
    assert wh.main(["--commit", str(repo)]) == 2

    # --commit with valid args commits only that file
    assert wh.main(["--commit", str(repo), "-m", "add a", "--files", "a.txt"]) == 0
    assert "a.txt" not in [rel for _, rel in wh.get_repo_git_details(repo)["files"]]

    # --pull with no upstream refuses cleanly
    assert wh.main(["--pull", str(repo)]) == 1
    out = capsys.readouterr().out
    assert "no upstream" in out.lower()

    # --pull calls git pull --ff-only when upstream exists
    real_git = wh._git
    calls: list[tuple[str, ...]] = []

    def _fake_git(r: Path, *args: str, timeout: float = 12.0):
        calls.append(args)
        if args and args[0] == "rev-parse" and "@{u}" in args:
            return subprocess.CompletedProcess(["git", *args], 0, stdout="origin/main\n", stderr="")
        if args and args[0] == "pull":
            return subprocess.CompletedProcess(["git", *args], 0, stdout="Already up to date.\n", stderr="")
        return real_git(r, *args, timeout=timeout)

    wh._git = _fake_git  # type: ignore[assignment]
    try:
        ok, msg = wh.git_safe_pull(repo)
        assert ok and "up to date" in msg.lower()
        assert ("pull", "--ff-only") in calls
    finally:
        wh._git = real_git  # type: ignore[assignment]

    # --push blocks repo with no remote
    assert wh.main(["--push", str(repo)]) == 1
    assert "no git remote" in capsys.readouterr().out.lower()
