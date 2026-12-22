"""--ship and the per-repo push settings (temp repos and local bare remotes only; GitHub is never asked)."""
from __future__ import annotations

import json
import os
import shutil
import subprocess
import threading
from pathlib import Path

import pytest

from sol_control_hud import git_policy, git_ship, paths, workspace_hygiene as wh


def _g(repo: Path, *args: str) -> str:
    return subprocess.run(["git", "-C", str(repo), *args], check=True, capture_output=True, text=True).stdout.strip()


@pytest.fixture
def ws(tmp_path: Path, monkeypatch) -> Path:
    data = tmp_path / "data"
    data.mkdir()
    monkeypatch.setattr(paths, "DATA_DIR", data)
    (data / "cmds.json").write_text("{}", encoding="utf-8")
    monkeypatch.setattr(git_ship, "TEST_COMMANDS", data / "cmds.json")
    monkeypatch.setattr(git_ship, "_github", lambda *a: ("PUBLIC", "main"))
    root = tmp_path / "ws"
    root.mkdir()
    monkeypatch.setattr(wh, "DEFAULT_WORKSPACE", root)
    bare, repo = tmp_path / "remote.git", root / "proj"
    subprocess.run(["git", "init", "-q", "--bare", "-b", "main", str(bare)], check=True)
    subprocess.run(["git", "init", "-q", "-b", "main", str(repo)], check=True)
    for k, v in (("user.email", "t@example.com"), ("user.name", "T"), ("core.autocrlf", "false")):
        _g(repo, "config", k, v)
    _g(repo, "remote", "add", "origin", str(bare))
    (repo / "a.txt").write_text("a\n", encoding="utf-8")
    _g(repo, "add", "a.txt")
    _g(repo, "commit", "-q", "-m", "base")
    _g(repo, "push", "-q", "-u", "origin", "main")
    return root


def _set(mode: str, **extra: object) -> None:
    (paths.DATA_DIR / git_policy.FILENAME).write_text(json.dumps({"repos": {"proj": mode}, **extra}), encoding="utf-8")


def _heads(ws: Path) -> dict[str, str]:
    out = _g(ws.parent / "remote.git", "for-each-ref", "--format=%(refname:short) %(objectname)")
    return dict(ln.split() for ln in out.splitlines())


def _ship(ws: Path, name: str = "b.py", text: str = "b = 1\n") -> tuple[int, str]:
    (ws / "proj" / name).write_text(text, encoding="utf-8")
    return git_ship.ship(ws / "proj", ws, [name], "add b")


def test_branch_mode_saves_main_work_on_dev_and_leaves_main_alone(ws: Path) -> None:
    _set("branch")
    before = _heads(ws)["main"]
    code, msg = _ship(ws)
    assert code == 0 and "pushed 1 new commit(s) to origin/dev" in msg and "\n" not in msg
    head = _g(ws / "proj", "rev-parse", "HEAD")
    assert _heads(ws) == {"main": before, "dev": head}
    assert _g(ws / "proj", "rev-parse", "--abbrev-ref", "@{u}") == "origin/main"
    code, msg = git_ship.ship(ws / "proj", ws)
    assert code == 0 and "nothing to push" in msg
    data = wh._compute_hygiene_data(ws)
    assert data["ahead"] == [] and data["not_on_main"] == [{"repo": "proj", "count": 1, "where": "saved on origin/dev"}]


def test_branch_mode_pushes_a_feature_branch_under_its_own_name(ws: Path) -> None:
    _set("branch")
    _g(ws / "proj", "checkout", "-q", "-b", "feat/x")
    code, msg = _ship(ws)
    assert code == 0 and "origin/feat/x" in msg
    assert "dev" not in _heads(ws)
    # a feature branch that tracks main must not end up on main
    _g(ws / "proj", "checkout", "-q", "-b", "feat/y", "--track", "origin/main")
    before = _heads(ws)["main"]
    code, msg = _ship(ws, "c.py")
    assert code == 0 and "origin/dev" in msg and _heads(ws)["main"] == before


def test_branch_mode_refuses_main_as_work_branch(ws: Path) -> None:
    _set("branch", work_branch="main")
    before = _heads(ws)
    code, _ = _ship(ws)
    assert code == 1 and _heads(ws) == before


@pytest.mark.parametrize(("seen", "want"), [("PRIVATE", 0), ("PUBLIC", 3), ("", 3)])
def test_auto_mode_pushes_only_while_private(ws: Path, monkeypatch, seen: str, want: int) -> None:
    _set("auto")
    monkeypatch.setattr(git_ship, "_github", lambda *a: (seen, "main" if seen else ""))
    before = _heads(ws)
    code, msg = _ship(ws)
    assert code == want, msg
    assert (_heads(ws) != before) == (want == 0)


def test_ask_is_the_default_and_never_blocks_every_push(ws: Path) -> None:
    before = _heads(ws)
    code, msg = _ship(ws)
    assert code == 3 and "1 commit(s) for origin/main" in msg
    _set("never")
    code, msg = _ship(ws, "c.py")
    assert code == 0 and "not pushed" in msg
    ok, msg = wh.git_safe_push(ws / "proj")
    assert not ok and "never push" in msg
    assert _heads(ws) == before


def test_secret_stops_the_work_branch_too(ws: Path) -> None:
    _set("branch")
    before = _heads(ws)
    code, msg = _ship(ws, "k.py", "k = 'ghp_" + "A" * 36 + "'\n")
    assert code == 1 and "GitHub token" in msg and _heads(ws) == before


def test_failing_tests_stop_the_commit_and_docs_skip_them(ws: Path, monkeypatch) -> None:
    _set("branch")
    monkeypatch.setattr(git_ship, "_run_tests", lambda repo: (False, "1 failed"))
    head = _g(ws / "proj", "rev-parse", "HEAD")
    code, msg = _ship(ws)
    assert code == 1 and "1 failed" in msg and _g(ws / "proj", "rev-parse", "HEAD") == head
    code, msg = _ship(ws, "notes.md", "hi\n")
    assert code == 0, msg


def test_run_tests_uses_the_shared_command_list(ws: Path, monkeypatch) -> None:
    if not Path(git_ship.GIT_BASH).is_file():
        pytest.skip("Git Bash not installed")
    cmds = paths.DATA_DIR / "cmds.json"
    monkeypatch.setattr(git_ship, "TEST_COMMANDS", cmds)
    cmds.write_text(json.dumps({"proj": {"cmd": "test -f a.txt"}}), encoding="utf-8")
    assert git_ship._run_tests(ws / "proj") == (True, "tests passed")
    cmds.write_text(json.dumps({"proj": {"cmd": "echo boom; exit 4"}}), encoding="utf-8")
    ok, text = git_ship._run_tests(ws / "proj")
    assert not ok and "boom" in text


def test_nested_or_outside_repo_and_bad_file_mean_ask(tmp_path: Path) -> None:
    policy = {"work_branch": "dev", "repos": {"proj": "auto"}}
    assert git_policy.mode_for(tmp_path / "PROJ", tmp_path, policy) == "auto"
    assert git_policy.mode_for(tmp_path / "x" / "proj", tmp_path, policy) == "ask"
    bad = tmp_path / "p.json"
    bad.write_text("{oops", encoding="utf-8")
    assert git_policy.load(bad)["repos"] == {}
    bad.write_text('{"repos": {"proj": "yolo"}}', encoding="utf-8")
    assert git_policy.load(bad)["repos"] == {}


def test_cli_ship_exit_code_and_brief_audit(ws: Path, capsys) -> None:
    (ws / "proj" / "b.py").write_text("b\n", encoding="utf-8")
    assert wh.main(["--workspace", str(ws), "--ship", str(ws / "proj"), "-m", "x"]) == 2
    assert wh.main(["--workspace", str(ws), "--ship", str(ws / "proj"), "-m", "x", "--files", "b.py"]) == 3
    assert capsys.readouterr().out.startswith("[ASK] proj: no test command listed; committed ")
    _g(ws / "proj", "push", "-q")
    wh.main(["--workspace", str(ws), "--run", "git_health"])
    brief = capsys.readouterr().out
    assert "hidden" in brief and "main...origin/main" not in brief
    wh.main(["--workspace", str(ws), "--run", "git_health", "--full"])
    assert "main...origin/main" in capsys.readouterr().out


def test_branch_mode_protects_githubs_default_branch_or_stops(ws: Path, monkeypatch) -> None:
    _set("branch")
    _g(ws / "proj", "checkout", "-q", "-b", "feat/live")
    monkeypatch.setattr(git_ship, "_github", lambda *a: ("PUBLIC", "feat/live"))
    code, msg = _ship(ws)
    assert code == 0 and "origin/dev" in msg and "feat/live" not in _heads(ws)
    before = _heads(ws)
    monkeypatch.setattr(git_ship, "_github", lambda *a: ("", ""))
    code, msg = _ship(ws, "c.py")
    assert code == 1 and "could not ask GitHub" in msg and _heads(ws) == before


def test_earlier_untested_code_is_tested_before_a_push(ws: Path, monkeypatch) -> None:
    _set("branch")
    before = _heads(ws)
    (ws / "proj" / "code.py").write_text("x = 1\n", encoding="utf-8")
    _g(ws / "proj", "add", "code.py")
    _g(ws / "proj", "commit", "-q", "-m", "untested")
    monkeypatch.setattr(git_ship, "_run_tests", lambda repo: (False, "1 failed"))
    assert git_ship.ship(ws / "proj", ws)[0] == 1
    assert _ship(ws, "notes.md", "hi\n")[0] == 1
    assert _heads(ws) == before


def test_unreadable_test_list_stops_and_missing_entry_is_said(ws: Path) -> None:
    _set("branch")
    git_ship.TEST_COMMANDS.write_text("{oops", encoding="utf-8")
    code, msg = _ship(ws)
    assert code == 1 and "could not read" in msg
    git_ship.TEST_COMMANDS.write_text("{}", encoding="utf-8")
    code, msg = _ship(ws)
    assert code == 0 and "no test command listed" in msg


def test_hook_counts_only_when_its_code_runs_tests(ws: Path) -> None:
    hook = ws / "proj" / ".git" / "hooks" / "pre-commit"
    hook.parent.mkdir(exist_ok=True)
    hook.write_text("#!/bin/sh\n# check the tests: pytest\nexit 0\n", encoding="utf-8")
    assert not git_ship._hook_runs_tests(ws / "proj")
    hook.write_text("#!/bin/sh\nbun run check || exit 1\n", encoding="utf-8")
    assert git_ship._hook_runs_tests(ws / "proj")


def test_two_push_urls_are_never_confirmed(ws: Path, monkeypatch) -> None:
    monkeypatch.undo()
    for name in ("a", "b"):
        _g(ws / "proj", "remote", "set-url", "--add", "--push", "origin", f"https://github.com/x/{name}.git")
    assert git_ship._github(ws / "proj", "origin") == ("", "")


def test_older_push_tools_respect_the_setting(ws: Path) -> None:
    import threading

    (ws / "proj" / "b.py").write_text("b\n", encoding="utf-8")
    _g(ws / "proj", "add", "b.py")
    _g(ws / "proj", "commit", "-q", "-m", "b")
    for mode, ready, listed in (("ask", True, True), ("branch", False, True), ("never", False, False)):
        _set(mode)
        assert wh._scan_repo_entry(ws / "proj")["safe_to_push"] is ready
        out: list[str] = []
        wh.run_safe_push_cmds(ws, lambda text, tag: out.append(text), threading.Event())
        text = "\n".join(out)
        assert "git -C" not in text and ("--ship" in text) is listed


def test_only_the_exact_allowed_fake_secret_passes(ws: Path) -> None:
    import hashlib

    _set("branch")
    fake, other = "ghp_" + "G" * 36, "ghp_" + "H" * 36
    (paths.DATA_DIR / wh.ALLOWLIST_FILENAME).write_text(
        json.dumps({"ignore_secrets_sha256": [hashlib.sha256(fake.encode()).hexdigest()]}), encoding="utf-8")
    code, msg = _ship(ws, "k.py", f"k = '{fake}'\n")
    assert code == 0, msg
    before = _heads(ws)
    code, msg = _ship(ws, "k.py", f"k = '{fake} {other}'\n")
    assert code == 1 and "GitHub token" in msg and _heads(ws) == before


def _add_files(repo: Path, folder: str, count: int) -> None:
    (repo / folder).mkdir()
    for i in range(count):
        (repo / folder / f"f{i}.txt").write_text(f"file {i}\n", encoding="utf-8")
    _g(repo, "add", folder)
    _g(repo, "commit", "-q", "-m", f"add {folder}")
    _g(repo, "push", "-q", "origin", "main")


def _empty_clone(ws: Path) -> Path:
    repo = ws / "proj"
    _g(ws.parent, "clone", "-q", "--no-checkout", str(ws.parent / "remote.git"), str(ws / "empty"))
    for k in ("user.email", "user.name"):
        _g(ws / "empty", "config", k, _g(repo, "config", k))
    return ws / "empty"


def test_unpacked_clone_is_reported_as_such_and_cannot_be_committed(ws: Path) -> None:
    repo = _empty_clone(ws)
    (paths.DATA_DIR / git_policy.FILENAME).write_text(json.dumps({"repos": {"empty": "branch"}}), encoding="utf-8")
    data = wh._compute_hygiene_data(ws)
    assert [i["repo"] for i in data["not_unpacked"]] == ["empty"] and data["dirty"] == [] and "empty" not in data["missing_gitignore"]
    assert "## Files Not Unpacked" in wh.format_markdown_report(data)
    lines: list[str] = []
    assert wh.run_git_health(ws, lambda text, tag="info": lines.append(text), threading.Event()) == 0
    assert any("empty" in ln and "[not unpacked" in ln for ln in lines)
    entry = next(e for e in wh.list_git_repos_chronological(ws) if e["name"] == "empty")
    assert entry["not_unpacked"] and entry["dirty"] == 0 and entry["hold_reason"] == "not unpacked"
    (repo / "new.txt").write_text("n\n", encoding="utf-8")
    assert wh._repo_status_snapshot(repo)["dirty"] == 1
    before, head = _heads(ws), _g(repo, "rev-parse", "HEAD")
    for confirm in (None, lambda why: True):
        ok, msg = wh.git_commit_selected(repo, ["new.txt"], "x", confirm=confirm)
        assert not ok and "not unpacked" in msg
        code, msg = git_ship.ship(repo, ws, ["new.txt"], "x", confirm=confirm)
        assert code == 1 and "not unpacked" in msg
    assert _heads(ws) == before and _g(repo, "rev-parse", "HEAD") == head and not (repo / ".git" / "index").exists()
    (repo / "new.txt").unlink()
    _g(repo, "checkout", "HEAD")  # the fix the message names
    assert (repo / "a.txt").is_file() and not wh._checkout_problem(repo)


def test_new_repo_and_partial_checkout_are_not_called_unpacked(ws: Path) -> None:
    _add_files(ws / "proj", "docs", 25)
    _g(ws.parent, "init", "-q", str(ws / "fresh"))
    part = _empty_clone(ws)
    _g(part, "sparse-checkout", "set", "--cone")
    _g(part, "checkout", "HEAD")
    assert not (part / "docs").exists() and (part / "a.txt").is_file()
    data = wh._compute_hygiene_data(ws)
    assert data["not_unpacked"] == [] and data["dirty"] == []
    (part / "a.txt").write_text("changed\n", encoding="utf-8")
    ok, msg = wh.git_commit_selected(part, ["a.txt"], "edit")
    assert ok, msg
    assert len(_g(part, "ls-tree", "-r", "--name-only", "HEAD").splitlines()) == 26


@pytest.mark.parametrize("spec", [".", "./", "*", ":/", "sub/.."])
def test_commit_refuses_the_whole_repo_as_a_path(ws: Path, spec: str) -> None:
    repo = ws / "proj"
    (repo / "sub").mkdir()
    (repo / "b.txt").write_text("b\n", encoding="utf-8")
    for path in (spec, str(repo)):
        ok, msg = wh.git_commit_selected(repo, ["b.txt", path], "all")
        assert not ok and "not the whole repo" in msg
    assert _g(repo, "status", "--short") == "?? b.txt"


def test_mass_delete_is_refused_at_commit_until_allowed(ws: Path) -> None:
    _set("branch")
    repo = ws / "proj"
    _add_files(repo, "docs", 25)
    before = _heads(ws)
    shutil.rmtree(repo / "docs")
    (repo / "new.txt").write_text("n\n", encoding="utf-8")
    code, msg = git_ship.ship(repo, ws, ["docs", "new.txt"], "clean out")
    assert code == 1 and "delete 25 of the project's 26 files" in msg and "type the project's name" in msg
    assert _heads(ws) == before and "?? new.txt" in _g(repo, "status", "--short")  # nothing left staged
    code, msg = git_ship.ship(repo, ws, ["docs", "new.txt"], "clean out", confirm=lambda why: True)
    assert code == 0 and "origin/dev" in msg
    assert _g(ws.parent / "remote.git", "ls-tree", "-r", "--name-only", "dev").split() == ["a.txt", "new.txt"]


def test_mass_delete_made_with_plain_git_is_refused_at_push(ws: Path, monkeypatch) -> None:
    repo = ws / "proj"
    _add_files(repo, "docs", 25)
    _set("auto")
    _g(repo, "rm", "-q", "-r", "docs")
    _g(repo, "commit", "-q", "-m", "gone")
    before = _heads(ws)
    for target in (None, "dev"):  # an existing branch, and one that is new on the remote
        ok, msg = wh.git_safe_push(repo, target_branch=target)
        assert not ok and "delete 25 of the project's 26 files" in msg
    assert _heads(ws) == before
    assert wh.main(["--workspace", str(ws), "--push", str(repo)]) == 1
    monkeypatch.setattr(wh, "_owner_confirm", lambda r: lambda why: True)
    assert wh.main(["--workspace", str(ws), "--push", str(repo)]) == 0
    assert _heads(ws)["main"] == _g(repo, "rev-parse", "HEAD")


def test_ordinary_deletes_and_a_moved_folder_still_go_through(ws: Path) -> None:
    repo = ws / "proj"
    _add_files(repo, "docs", 60)
    _set("auto")
    (repo / "docs").rename(repo / "manual")  # moved outside git: old paths missing, new ones untracked
    ok, msg = wh.git_commit_selected(repo, ["docs", "manual"], "move")
    assert ok, msg
    for i in range(25):  # over the count, under half
        (repo / "manual" / f"f{i}.txt").unlink()
    ok, msg = wh.git_commit_selected(repo, ["manual"], "trim")
    assert ok, msg
    ok, msg = wh.git_safe_push(repo)
    assert ok, msg


def test_files_added_on_the_remote_meanwhile_are_not_deletions(ws: Path) -> None:
    repo = ws / "proj"
    _g(repo, "checkout", "-q", "-b", "feat/x")
    (repo / "b.txt").write_text("b\n", encoding="utf-8")
    _g(repo, "add", "b.txt")
    _g(repo, "commit", "-q", "-m", "b")
    _g(repo, "checkout", "-q", "main")
    _add_files(repo, "docs", 25)
    _g(repo, "checkout", "-q", "feat/x")
    _set("auto")
    ok, msg = wh.git_safe_push(repo)
    assert ok and "origin/feat/x" in msg, msg


def test_missing_index_with_files_present_gets_advice_that_keeps_edits(ws: Path) -> None:
    repo = ws / "proj"
    (repo / ".git" / "index").unlink()
    (repo / "a.txt").write_text("my edit\n", encoding="utf-8")
    ok, msg = wh.git_commit_selected(repo, ["a.txt"], "x")
    assert not ok and "index missing" in msg and "git reset" in msg and "checkout" not in msg
    _g(repo, "reset", "-q")
    assert (repo / "a.txt").read_text(encoding="utf-8") == "my edit\n"
    ok, msg = wh.git_commit_selected(repo, ["a.txt"], "x")
    assert ok, msg


@pytest.mark.skipif(os.name != "nt", reason="these names are fine elsewhere")
def test_clone_with_a_name_windows_cannot_use_is_not_told_to_check_out(ws: Path) -> None:
    repo = ws / "proj"
    blob = _g(repo, "rev-parse", "HEAD:a.txt")
    _g(repo, "-c", "core.protectNTFS=false", "update-index", "--add", "--cacheinfo", f"100644,{blob},es/es:g.csv")
    _g(repo, "commit", "-q", "-m", "odd name")
    _g(repo, "push", "-q", "origin", "main")
    subprocess.run(["git", "clone", "-q", str(ws.parent / "remote.git"), str(ws / "odd")], capture_output=True)
    why = wh._checkout_problem(ws / "odd")
    assert why.startswith("not unpacked:") and "'es/es:g.csv'" in why and "checkout" not in why


def test_refused_mass_delete_keeps_what_was_staged(ws: Path) -> None:
    repo = ws / "proj"
    _add_files(repo, "docs", 25)
    shutil.rmtree(repo / "docs")
    _g(repo, "rm", "-q", "--cached", "a.txt")
    for name in ("i.tsx", "[id].tsx"):
        (repo / name).write_text("x\n", encoding="utf-8")
    _g(repo, "add", "i.tsx")
    before = _g(repo, "status", "--short")
    ok, msg = wh.git_commit_selected(repo, ["docs", "a.txt", "[id].tsx"], "x")
    assert not ok and "delete" in msg
    assert _g(repo, "status", "--short") == before


def test_push_names_the_branch_to_fetch(ws: Path) -> None:
    repo = ws / "proj"
    _g(repo, "push", "-q", "origin", "main:side")
    single = ws / "single"
    _g(ws.parent, "clone", "-q", "--single-branch", "-b", "side", str(ws.parent / "remote.git"), str(single))
    _add_files(repo, "docs", 2)  # main moves on; the single-branch clone never hears of it
    _g(single, "checkout", "-q", "-b", "feat")
    for k in ("user.email", "user.name"):
        _g(single, "config", k, "t@example.com")
    (single / "b.txt").write_text("b\n", encoding="utf-8")
    ok, msg = wh.git_commit_selected(single, ["b.txt"], "b")
    assert ok, msg
    ok, msg = wh.git_safe_push(single)
    assert not ok and "`git fetch origin main`" in msg
    _g(single, "fetch", "-q", "origin", "main")
    ok, msg = wh.git_safe_push(single)
    assert ok, msg
