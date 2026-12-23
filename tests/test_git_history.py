"""The Git tool's history: what gets a line, what never does, and who can allow a mass delete."""
from __future__ import annotations

import dataclasses
import io
import os
import subprocess
import threading
from pathlib import Path

import pytest

from sol_control_hud import git_history, git_ship, layouts, paths, workspace_hygiene as wh


def _g(repo: Path, *args: str) -> str:
    return subprocess.run(["git", "-C", str(repo), *args], check=True, capture_output=True, text=True).stdout.strip()


@pytest.fixture
def repo(tmp_path: Path, monkeypatch) -> Path:
    monkeypatch.setattr(paths, "DATA_DIR", tmp_path / "data")
    for k in ("CLAUDECODE", "GEMINI_CLI"):
        monkeypatch.delenv(k, raising=False)
    monkeypatch.setattr(git_history, "in_window", False)
    r = tmp_path / "proj"
    subprocess.run(["git", "init", "-q", "-b", "main", str(r)], check=True)
    for k, v in (("user.email", "t@example.com"), ("user.name", "T"), ("core.autocrlf", "false")):
        _g(r, "config", k, v)
    (r / "a.txt").write_text("a\n", encoding="utf-8")
    return r


def _log() -> list[dict]:
    return git_history.read()["entries"]


def test_commit_branch_push_and_pull_get_a_line_and_nothing_to_push_does_not(repo: Path, tmp_path: Path) -> None:
    assert wh.git_commit_selected(repo, ["a.txt"], "first")[0]
    assert wh.git_commit_selected(repo, ["."], "all")[0] is False
    assert wh.git_create_or_switch_branch(repo, "feat")[0]
    subprocess.run(["git", "init", "-q", "--bare", "-b", "main", str(tmp_path / "r.git")], check=True)
    _g(repo, "remote", "add", "origin", str(tmp_path / "r.git"))
    assert wh.git_safe_push(repo)[0] and wh.git_safe_push(repo)[0] and wh.git_safe_pull(repo)[0]
    assert [(e["action"], e["result"]) for e in reversed(_log())] == [
        ("commit", "ok"), ("commit", "blocked"), ("branch", "ok"), ("push", "ok")]
    first = _log()[-1]
    assert first["repo"] == "proj" and first["branch"] == "main" and first["commit"] == _g(repo, "rev-parse", "--short", "HEAD")
    assert "first" in first["text"] and first["who"] == ""
    assert [e["action"] for e in git_history.read(problems=True)["entries"]] == ["commit"]
    assert git_history.read(repo="other")["entries"] == [] and git_history.read()["repos"] == ["proj"]


def test_ship_logs_each_problem_once(repo: Path, monkeypatch) -> None:
    paths.DATA_DIR.mkdir()
    _g(repo, "commit", "-q", "--allow-empty", "-m", "start")
    monkeypatch.setattr(git_ship, "TEST_COMMANDS", paths.DATA_DIR / "cmds.json")
    (paths.DATA_DIR / "cmds.json").write_text("{}", encoding="utf-8")
    code, _ = git_ship.ship(repo, repo.parent, ["a.txt"], "first")   # not listed: needs an OK
    assert code == git_ship.NEEDS_OK
    assert [(e["action"], e["result"]) for e in _log()] == [("ship", "waiting"), ("commit", "ok")]
    code, _ = git_ship.ship(repo, repo.parent, ["."], "all")
    assert code == git_ship.FAIL and [e["action"] for e in _log()][:2] == ["commit", "ship"]


def test_keys_and_url_passwords_stay_out(repo: Path) -> None:
    fake = "ghp_" + "a1B2" * 9
    assert wh.git_commit_selected(repo, ["a.txt"], f"use {fake}")[0]
    git_history.record("push", repo, "failed", "fatal: https://jake:hunter2@github.com/x/y not found\nline two")
    raw = git_history.log_path().read_text(encoding="utf-8")
    assert fake not in raw and "hunter2" not in raw and "https://github.com/x/y" in raw and len(raw.splitlines()) == 2


def test_a_log_that_cannot_be_written_does_not_stop_a_commit(repo: Path) -> None:
    git_history.log_path().mkdir(parents=True)                       # a folder where the file should be
    ok, msg = wh.git_commit_selected(repo, ["a.txt"], "first")
    assert ok, msg


def test_keeps_the_newest_and_survives_broken_lines_and_parallel_writers(repo: Path, monkeypatch) -> None:
    monkeypatch.setattr(git_history, "KEEP", 20)
    monkeypatch.setattr(git_history, "TRIM_AT", 25)
    monkeypatch.setattr(git_history, "_where", lambda r: ("", ""))
    ts = [threading.Thread(target=lambda n=n: [git_history.record("fix", None, "ok", f"{n}-{i}") for i in range(4)]) for n in range(6)]
    [t.start() for t in ts], [t.join() for t in ts]
    assert len(git_history.log_path().read_text(encoding="utf-8").splitlines()) == 24
    with open(git_history.log_path(), "a", encoding="utf-8") as fh:
        fh.write("{broken\n")
    git_history.record("fix", None, "ok", "last")
    assert len(git_history.log_path().read_text(encoding="utf-8").splitlines()) == 20
    assert _log()[0]["text"] == "last" and len(_log()) == 19


def test_applied_fixes_are_logged_and_previews_are_not(repo: Path) -> None:
    (repo / "pyproject.toml").write_text("", encoding="utf-8")
    script = wh.SCRIPT_MAP["gitignore_repair"]
    for apply in (False, True):
        assert wh._run_script(script, repo.parent, lambda text, tag="info": None, threading.Event(), apply) == 0
    assert [(e["action"], e["result"]) for e in _log()] == [("fix", "ok")] and "Updated proj" in _log()[0]["text"]


class _Tty(io.StringIO):
    def isatty(self) -> bool:
        return True


def test_only_a_name_typed_in_a_terminal_allows_a_mass_delete(repo: Path, monkeypatch) -> None:
    monkeypatch.setattr(wh, "_started_by_agent", lambda: False)

    def ask(typed: str, tty: bool = True) -> bool:
        monkeypatch.setattr("sys.stdin", (_Tty if tty else io.StringIO)(typed))
        monkeypatch.setattr("sys.stdout", _Tty())
        return wh._owner_confirm(repo)("Stopped: this would delete 25 of 26. Only the owner can")
    assert ask("proj\n") and not ask("y\n") and not ask("") and not ask("proj\n", tty=False)
    assert [e["action"] for e in _log()] == ["allow"]
    monkeypatch.setattr("builtins.input", lambda prompt: (_ for _ in ()).throw(KeyboardInterrupt))
    assert not ask("proj\n")
    monkeypatch.undo()
    with pytest.raises(SystemExit):
        wh.main(["--push", str(repo), "--allow-mass-delete"])


def test_route_and_card(repo: Path, monkeypatch) -> None:
    from test_bug_hunt_fixes import _make_hub
    git_history.record("fix", None, "failed", "<b>x</b>")
    _h, client = _make_hub(repo.parent, monkeypatch)
    d = client.get("/api/git-history?problems=1").json()
    assert d["total"] == 1 and d["entries"][0]["text"] == "<b>x</b>"
    assert client.get("/api/git-history?limit=-5").json()["total"] == 1


def test_a_yes_covers_one_deletion_and_no_agent_is_asked(repo: Path, monkeypatch) -> None:
    monkeypatch.setattr(wh, "_started_by_agent", lambda: False)
    monkeypatch.setattr("sys.stdin", _Tty("proj\nno\n"))
    monkeypatch.setattr("sys.stdout", _Tty())
    ask = wh._owner_confirm(repo)
    assert ask("delete 30 of 31") and ask("delete 30 of 31") and not ask("delete 90 of 91")
    monkeypatch.setattr("sys.stdin", _Tty("\n"))
    assert not wh._owner_confirm(Path(repo.anchor))("x")             # a drive root has no name to type
    monkeypatch.undo()

    class _P:
        def __init__(self, name: str) -> None: self._n = name
        def name(self) -> str: return self._n
        def parents(self) -> list: return [_P("powershell.exe"), _P(self._n)]
    for k in [k for k in os.environ if k in ("CLAUDECODE", "GEMINI_CLI") or k.startswith("ANTIGRAVITY_")]:
        monkeypatch.delenv(k)
    for name, agent in (("explorer.exe", False), ("Antigravity.exe", True), ("claude.exe", True)):
        monkeypatch.setattr(wh.psutil, "Process", lambda name=name: _P(name))
        assert wh._started_by_agent() is agent
    monkeypatch.setenv("ANTIGRAVITY_LS_ADDRESS", "x")
    monkeypatch.setattr(wh.psutil, "Process", lambda: _P("explorer.exe"))
    assert wh._started_by_agent()


def test_a_yes_does_not_cover_files_gone_while_waiting_or_an_unchecked_delete(repo: Path) -> None:
    for i in range(60):
        (repo / f"f{i}.txt").write_text(f"{i}\n", encoding="utf-8")
    _g(repo, "add", ".")
    _g(repo, "commit", "-q", "-m", "base")
    names = [f"f{i}.txt" for i in range(60)]
    for n in names[:40]:
        (repo / n).unlink()

    def slow_yes(why: str) -> bool:
        for n in names[40:]:
            (repo / n).unlink()
        return True
    head = _g(repo, "rev-parse", "HEAD")
    ok, msg = wh.git_commit_selected(repo, names, "x", confirm=slow_yes)
    assert not ok and "delete 40 of" in msg and _g(repo, "rev-parse", "HEAD") == head
    assert not wh._allowed(lambda why: True, "Stopped: could not check for deleted files: x", lambda: "")


def test_hook_output_stays_out_and_a_rejected_push_says_why(repo: Path, tmp_path: Path) -> None:
    hook = repo / ".git" / "hooks" / "pre-commit"
    hook.write_text("#!/bin/sh\necho 'assert password=hunter2abc'\nexit 1\n", encoding="utf-8", newline="\n")
    ok, msg = wh.git_commit_selected(repo, ["a.txt"], "first")
    assert not ok and "hunter2abc" in msg                            # the person running it still sees it
    assert "hunter2abc" not in git_history.log_path().read_text(encoding="utf-8") and "own checks" in _log()[0]["text"]
    why = git_history._why_failed("push", "To x\n ! [rejected]  main -> main (fetch first)\nerror: failed\nhint: see docs")
    assert why == "! [rejected]  main -> main (fetch first)"


def test_failed_and_crashed_fixes_are_logged_as_failed(repo: Path) -> None:
    def fix(fn) -> wh.HygieneScript:
        return dataclasses.replace(wh.SCRIPT_MAP["gitignore_repair"], fn=fn)
    wh._run_script(fix(lambda w, emit, s, a: emit("  [FAIL] proj: denied", "fail") or 0), repo.parent, lambda *a: None, threading.Event(), True)
    with pytest.raises(OSError):
        wh._run_script(fix(lambda *a: (_ for _ in ()).throw(OSError("x"))), repo.parent, lambda *a: None, threading.Event(), True)
    assert [e["result"] for e in _log()] == ["failed", "failed"] and "proj: denied" in _log()[1]["text"]


def test_a_slow_git_only_costs_the_branch_name(repo: Path, monkeypatch) -> None:
    def slow(*a, **k):
        raise subprocess.TimeoutExpired("git", 5)
    monkeypatch.setattr(wh, "_git", slow)
    git_history.record("push", repo, "ok", "pushed")
    assert _log()[0]["text"] == "pushed" and _log()[0]["branch"] == ""


def test_a_saved_dev_layout_gets_the_card(repo: Path) -> None:
    data = layouts.default_data()
    for p in data["presets"]:
        p["widgets"] = [w for w in p["widgets"] if w["id"] != "c-git-history"]
    shown = {p["name"]: [w["id"] for w in p["widgets"] if not w["hidden"]] for p in layouts.merge(data)["presets"]}
    assert "c-git-history" in shown["Dev"] and "c-git-history" in shown["Everyday"] and "c-git-history" not in shown["Gaming"]


def test_read_filters_by_range_action_who_query_and_summarizes(repo: Path) -> None:
    import json
    from datetime import datetime, timedelta
    now = datetime.now().astimezone().replace(hour=15, minute=0, second=0, microsecond=0)
    rows = [
        {"at": now.isoformat(timespec="seconds"), "repo": "alpha", "action": "commit", "result": "ok", "text": "fix bug", "branch": "main", "commit": "abc1234", "who": "Claude"},
        {"at": (now - timedelta(days=3)).isoformat(timespec="seconds"), "repo": "alpha", "action": "push", "result": "ok", "text": "pushed 1", "branch": "main", "commit": "def5678", "who": "Gemini"},
        {"at": (now - timedelta(days=12)).isoformat(timespec="seconds"), "repo": "beta", "action": "push", "result": "blocked", "text": "secret found", "branch": "main", "commit": "999aaaa", "who": ""},
        {"at": (now - timedelta(days=45)).isoformat(timespec="seconds"), "repo": "beta", "action": "pull", "result": "failed", "text": "conflict", "branch": "main", "commit": "", "who": "window"},
    ]
    p = git_history.log_path()
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text("\n".join(json.dumps(r) for r in rows) + "\n", encoding="utf-8")

    assert git_history.read(range_key="today", now=now)["total"] == 1
    assert git_history.read(range_key="week", now=now)["total"] == 2
    assert git_history.read(range_key="month", now=now)["total"] == 3
    full = git_history.read(range_key="all", now=now)
    assert full["total"] == 4
    assert full["summary"] == {"commits": 1, "pushes": 1, "blocked": 1, "failed": 1, "waiting": 0}
    assert full["actions"] == ["commit", "pull", "push"]
    assert full["sources"] == ["Claude", "Gemini", "manual", "window"]

    assert git_history.read(action="push", now=now)["total"] == 2
    assert git_history.read(who="manual", now=now)["entries"][0]["repo"] == "beta"
    assert git_history.read(q="def5678", now=now)["entries"][0]["who"] == "Gemini"


def test_policy_of_a_repo_listed_by_full_path(repo: Path) -> None:
    import json
    from sol_control_hud import git_policy
    git_history.log_path().parent.mkdir(parents=True, exist_ok=True)
    git_history.log_path().write_text(json.dumps({"repo": "OBVLT", "action": "push", "result": "ok"}) + "\n", encoding="utf-8")
    (paths.DATA_DIR / git_policy.FILENAME).write_text(json.dumps({"repos": {"D:/OBVLT": "auto"}}), encoding="utf-8")
    assert git_history.read()["policy"] == {"OBVLT": "auto"}
