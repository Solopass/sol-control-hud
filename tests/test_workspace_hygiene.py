"""Tests for Workspace Backup & Git Hygiene CLI/GUI runner (never touches live D:\\Workspace)."""
from __future__ import annotations

import os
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
        if args and args[0] == "ls-remote":  # no network in tests
            return subprocess.CompletedProcess(["git", *args], 0, stdout="", stderr="")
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
        if args and args[0] == "ls-remote":  # no network in tests
            return subprocess.CompletedProcess(["git", *args], 0, stdout="", stderr="")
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
        sha = _run_git(repo2, "rev-parse", "HEAD").strip()
        assert push_calls == [("push", "origin", f"{sha}:refs/heads/main")]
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
        if args and args[0] == "ls-remote":  # no network in tests
            return subprocess.CompletedProcess(["git", *args], 0, stdout="", stderr="")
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


def _run_git(repo: Path, *args: str) -> str:
    return subprocess.run(["git", "-C", str(repo), *args], check=True, capture_output=True, text=True).stdout


def _repo_with_remote(tmp_path: Path) -> tuple[Path, Path]:
    bare, repo = tmp_path / "remote.git", tmp_path / "work"
    subprocess.run(["git", "init", "--bare", "-b", "main", str(bare)], check=True, capture_output=True)
    _init_repo(repo)
    _run_git(repo, "config", "core.autocrlf", "false")
    _run_git(repo, "remote", "add", "origin", str(bare))
    return bare, repo


def _commit_file(repo: Path, name: str, text: str, msg: str) -> None:
    (repo / name).write_text(text, encoding="utf-8")
    ok, out = wh.git_commit_selected(repo, [name], msg)
    assert ok, out


def test_safe_push_blocks_secret_removed_in_a_later_commit(tmp_path: Path) -> None:
    bare, repo = _repo_with_remote(tmp_path)
    fake = "ghp_" + "A" * 36
    _commit_file(repo, "conf.txt", f"token={fake}\n", "one")
    _commit_file(repo, "conf.txt", "token=\n", "two")
    ok, out = wh.git_safe_push(repo)
    assert not ok and "GitHub token" in out and "conf.txt" in out and fake not in out
    assert _run_git(bare, "for-each-ref") == ""


def test_safe_push_blocks_risky_file_removed_in_a_later_commit(tmp_path: Path) -> None:
    _, repo = _repo_with_remote(tmp_path)
    _commit_file(repo, ".env", "A=1\n", "one")
    _run_git(repo, "rm", "-q", ".env")
    _run_git(repo, "commit", "-q", "-m", "two")
    ok, out = wh.git_safe_push(repo)
    assert not ok and "risky filename '.env'" in out


def test_safe_push_checks_only_commits_the_remote_lacks(tmp_path: Path) -> None:
    bare, repo = _repo_with_remote(tmp_path)
    _commit_file(repo, "old.txt", "ghp_" + "B" * 36 + "\n", "already public")
    _run_git(repo, "push", "-q", "-u", "origin", "main")
    _commit_file(repo, "old.txt", "clean\n", "clean up")
    ok, out = wh.git_safe_push(repo)
    assert ok, out
    assert _run_git(bare, "rev-parse", "main") == _run_git(repo, "rev-parse", "main")


def test_safe_push_stops_when_history_check_cannot_finish(tmp_path: Path, monkeypatch) -> None:
    bare, repo = _repo_with_remote(tmp_path)
    _commit_file(repo, "a.txt", "a\n", "one")
    monkeypatch.setattr(wh, "HISTORY_SCAN_TIMEOUT_S", 0.0)
    ok, out = wh.git_safe_push(repo)
    assert not ok and "Push blocked" in out
    assert _run_git(bare, "for-each-ref") == ""


def test_commit_waits_for_hook_and_does_not_stage_content(tmp_path: Path) -> None:
    repo = tmp_path / "hooked"
    _init_repo(repo)
    (repo / "a.txt").write_text("a\n", encoding="utf-8")
    seen: list[str] = []
    real = wh._git_slow

    def _spy(r: Path, *args: str, timeout: float):
        assert timeout >= 600  # this repo's own hook takes about 2.5 min
        seen.append(_run_git(r, "diff", "--cached", "--name-only"))
        return real(r, *args, timeout=timeout)

    wh._git_slow = _spy  # type: ignore[assignment]
    try:
        ok, out = wh.git_commit_selected(repo, ["a.txt"], "add a")
    finally:
        wh._git_slow = real  # type: ignore[assignment]
    assert ok, out
    assert seen == [""]
    assert _run_git(repo, "show", "HEAD:a.txt").strip() == "a"
    # deleting a tracked file by path still works
    (repo / "a.txt").unlink()
    ok, out = wh.git_commit_selected(repo, ["a.txt"], "drop a")
    assert ok, out
    assert _run_git(repo, "ls-files") == ""


def test_commit_timeout_is_reported_and_stops_the_hook(tmp_path: Path, monkeypatch) -> None:
    import time

    repo = tmp_path / "stuck"
    _init_repo(repo)
    hook = repo / ".git" / "hooks" / "pre-commit"
    hook.parent.mkdir(exist_ok=True)
    hook.write_bytes(b"#!/bin/sh\nsleep 5\necho done > hook-finished.txt\n")
    hook.chmod(0o755)
    (repo / "a.txt").write_text("a\n", encoding="utf-8")
    monkeypatch.setattr(wh, "COMMIT_TIMEOUT_S", 1.5)
    ok, out = wh.git_commit_selected(repo, ["a.txt"], "x")
    assert not ok and "commit timed out" in out and "nothing was committed" in out
    time.sleep(5)
    assert not (repo / "hook-finished.txt").exists()


def test_piped_output_survives_cp1252() -> None:
    import os
    import sys

    env = {**os.environ, "PYTHONIOENCODING": "cp1252"}
    env.pop("PYTHONUTF8", None)
    res = subprocess.run([sys.executable, "-m", "sol_control_hud.workspace_hygiene", "--list"],
                         cwd=Path(__file__).resolve().parents[1], env=env, capture_output=True)
    assert res.returncode == 0, res.stderr.decode("utf-8", "replace")
    assert "safe_push_cmds" in res.stdout.decode("utf-8")


def test_fetch_updates_behind_count_and_reports_failures(tmp_path: Path, monkeypatch, capsys) -> None:
    import json

    monkeypatch.setattr(wh, "load_allowlist", lambda *a: {
        "ignore_repos": set(), "ignore_local_only": set(), "ignore_risky_files": set(), "ignore_ai_docs": set()})
    remotes, ws = tmp_path / "remotes", tmp_path / "ws"
    remotes.mkdir()
    ws.mkdir()
    bare, author = _repo_with_remote(remotes)
    _commit_file(author, "a.txt", "1\n", "one")
    _run_git(author, "push", "-q", "-u", "origin", "main")
    subprocess.run(["git", "clone", "-q", str(bare), str(ws / "clone")], check=True, capture_output=True)
    _commit_file(author, "a.txt", "2\n", "two")
    _run_git(author, "push", "-q")
    _init_repo(ws / "broken")
    _run_git(ws / "broken", "remote", "add", "origin", str(tmp_path / "missing.git"))

    base = ["--workspace", str(ws), "--run", "hygiene_score", "--format", "json"]
    assert wh.main(base) == 0
    stale = json.loads(capsys.readouterr().out)
    assert stale["fetched_at"] is None and stale["behind"] == []
    assert wh.main([*base, "--fetch"]) == 0
    fresh = json.loads(capsys.readouterr().out)
    assert fresh["fetched_at"] and [b["repo"] for b in fresh["behind"]] == ["clone"]
    assert fresh["fetch_failed"] == ["broken"]


def test_safe_push_finds_secrets_git_hides_from_plain_diffs(tmp_path: Path) -> None:
    fake = "ghp_" + "C" * 36
    cases = {
        "cr": ("log.txt", f"progress\r{fake}\n".encode()),
        "utf16": ("out.txt", f"token\r\n{fake}\r\n".encode("utf-16")),
        "nodiff": ("deps.lock", f"{fake}\n".encode()),
    }
    for case, (name, data) in cases.items():
        (tmp_path / case).mkdir()
        bare, repo = _repo_with_remote(tmp_path / case)
        _commit_file(repo, ".gitattributes", "*.lock -diff\n", "attrs")
        (repo / name).write_bytes(data)
        ok, out = wh.git_commit_selected(repo, [name], "one")
        assert ok, out
        _commit_file(repo, name, "clean\n", "two")
        ok, out = wh.git_safe_push(repo)
        assert not ok and "GitHub token" in out and name in out, (case, out)
        assert _run_git(bare, "for-each-ref") == ""


def test_safe_push_checks_commit_messages(tmp_path: Path) -> None:
    _, repo = _repo_with_remote(tmp_path)
    _commit_file(repo, "a.txt", "a\n", "subject\n\nused ghp_" + "D" * 36)
    ok, out = wh.git_safe_push(repo)
    assert not ok and "message of unpushed commit" in out


def test_safe_push_finds_secret_in_a_reverted_side_branch(tmp_path: Path) -> None:
    _, repo = _repo_with_remote(tmp_path)
    _commit_file(repo, "a.txt", "a\n", "base")
    _run_git(repo, "checkout", "-q", "-b", "side")
    _commit_file(repo, "a.txt", "ghp_" + "E" * 36 + "\n", "leak")
    _commit_file(repo, "a.txt", "a\n", "undo")
    _run_git(repo, "checkout", "-q", "main")
    _run_git(repo, "merge", "-q", "--no-ff", "-m", "merge side", "side")
    ok, out = wh.git_safe_push(repo)
    assert not ok and "GitHub token" in out


def test_safe_push_sends_only_the_checked_commit_and_sets_upstream(tmp_path: Path, monkeypatch) -> None:
    bare, repo = _repo_with_remote(tmp_path)
    _commit_file(repo, "a.txt", "a\n", "checked")
    checked = _run_git(repo, "rev-parse", "HEAD")
    real = wh._scan_outgoing_commits

    def _commit_during_scan(*a: object) -> str:
        res = real(*a)  # type: ignore[arg-type]
        _commit_file(repo, "b.txt", "b\n", "another agent")
        return res

    monkeypatch.setattr(wh, "_scan_outgoing_commits", _commit_during_scan)
    ok, out = wh.git_safe_push(repo)
    assert ok, out
    assert _run_git(bare, "rev-parse", "main") == checked
    assert wh._get_upstream_ref(repo) == ("origin", "main")


def test_safe_push_ignores_tracking_refs_of_a_replaced_remote(tmp_path: Path) -> None:
    _, repo = _repo_with_remote(tmp_path)
    _commit_file(repo, "a.txt", "ghp_" + "F" * 36 + "\n", "private only")
    _run_git(repo, "push", "-q", "-u", "origin", "main")
    _commit_file(repo, "a.txt", "clean\n", "clean up")
    public = tmp_path / "public.git"
    subprocess.run(["git", "init", "--bare", "-b", "main", str(public)], check=True, capture_output=True)
    _run_git(repo, "remote", "set-url", "origin", str(public))
    ok, out = wh.git_safe_push(repo)
    assert not ok and "GitHub token" in out
    _run_git(repo, "remote", "set-url", "origin", str(tmp_path / "missing.git"))
    ok, out = wh.git_safe_push(repo)
    assert not ok and "could not ask 'origin'" in out


def test_commit_staged_delete_and_rename_by_path(tmp_path: Path) -> None:
    repo = tmp_path / "moves"
    _init_repo(repo)
    _commit_file(repo, "gone.txt", "x\n", "one")
    _commit_file(repo, "old.txt", "y\n", "two")
    _run_git(repo, "rm", "-q", "gone.txt")
    _run_git(repo, "mv", "old.txt", "new.txt")
    ok, out = wh.git_commit_selected(repo, ["gone.txt", "old.txt", "new.txt"], "move")
    assert ok, out
    assert _run_git(repo, "ls-files").split() == ["new.txt"]
    assert _run_git(repo, "status", "--short") == ""


def test_git_for_windows_goes_before_another_git_on_path(tmp_path: Path, monkeypatch) -> None:
    other, right = tmp_path / "msys", tmp_path / "Git" / "cmd"
    for folder in (other, right):
        folder.mkdir(parents=True)
        (folder / "git.exe").write_bytes(b"")
    monkeypatch.setenv("PATH", str(other))
    monkeypatch.setattr(wh, "GIT_FOR_WINDOWS", tmp_path / "absent")
    wh._prefer_git_for_windows()
    assert os.environ["PATH"] == str(other)                          # not installed there: leave PATH alone
    monkeypatch.setattr(wh, "GIT_FOR_WINDOWS", right)
    for _ in range(2):
        assert wh.main(["--list"]) == 0
    assert os.environ["PATH"] == os.pathsep.join([str(right), str(other)])
