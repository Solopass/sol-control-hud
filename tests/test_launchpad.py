"""The Projects and Media APIs cards: what a project is and whether it runs, how the media services are looked at
without waking them, and the launcher's guard rails (names in, nothing else; never start what runs; never stop a job).

Nothing real is started, stopped or opened here: processes, WSL, HTTP and Explorer are all fakes.
"""
from __future__ import annotations

import json
import sqlite3
import time
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from sol_control_hud import hub, launcher
from sol_control_hud.data.collectors import media_apis, projects
from sol_control_hud.views.web.app import Cached

OURS = {"X-SOL-Control": "1"}


# ---------------------------------------------------------------- fixtures
def make_ws(tmp_path: Path) -> Path:
    ws = tmp_path / "Workspace"
    for name in ("alpha", "alpha-old", "beta", "loose", "retired-one", "omni", "media"):
        (ws / name).mkdir(parents=True)
    for name in ("alpha", "alpha-old", "beta", "retired-one", "omni", "media"):
        (ws / name / ".git").mkdir()
    (ws / "alpha" / "README.md").write_text("# Alpha App\n\n![badge](x.svg)\n\nAlpha does a useful thing for the tests. Then more.\n",
                                            encoding="utf-8")
    (ws / "alpha" / ".claude").mkdir()
    (ws / "alpha" / ".claude" / "launch.json").write_text(json.dumps(
        {"configurations": [{"name": "alpha", "runtimeExecutable": "bun", "runtimeArgs": ["run", "dev"], "port": 5173}]}))
    (ws / "retired-one" / "README.md").write_text("# Old\n\n> **Retired on 2026-09-13.**\n", encoding="utf-8")
    (ws / "omni" / "index.html").write_text("<html></html>")
    return ws


def make_reg(ws: Path, **media) -> dict:
    return {
        "workspace": str(ws), "editor": r"C:\fake\Code.exe", "wsl_distro": "Ubuntu-24.04",
        "hidden": {"retired-one": "retired"},
        "projects": {"omni": {"start": {"wsl": "cd /mnt/x && npm run dev"}, "stop": {"wsl": "pkill -f /mnt/x"},
                              "port": 8082, "runs_in": "wsl", "open_file": "index.html"},
                     "media": {"media": "svc"},
                     "beta": {"self": True}},
        "media": media or {"svc": {"title": "Svc", "project": "media", "port": 8080, "runs_in": "wsl", "unit": "svc",
                                   "start": {"shortcut": str(ws / "media" / "go.vbs")}, "shutdown": "/api/shutdown",
                                   "health": "/health", "jobs": "/jobs"}},
    }


def no_git(folder):
    return {"last_commit": 1.0, "subject": "s", "dirty_files": 0, "dirty_days": None, "github": None}


class FakePopen:
    calls: list = []

    def __init__(self, cmd, **kw):
        FakePopen.calls.append((cmd, kw))
        self.pid = 4242


@pytest.fixture(autouse=True)
def fresh_popen():
    FakePopen.calls = []


# ---------------------------------------------------------------- README, launch.json, git remote
def test_readme_title_description_and_status():
    info = projects.readme_info("# My Tool\n\n<div>logo</div>\n[![b](x)](y)\n\nIt **cuts** [video](u) fast on every machine. Second.\n")
    assert info == {"title": "My Tool", "description": "It cuts video fast on every machine.", "status": ""}


def test_status_only_from_headings_callouts_and_the_status_section():
    # cognispan, 10-07: a features table row "Paused tabs" made the card call the project paused
    assert projects.readme_status("# X\n\n| **Paused tabs** | the clock stops |\n") == ""
    assert projects.readme_status("# Suno\n\n## Project status\n\n> **Feature-complete prototype, paused.**\n") == "paused"
    assert projects.readme_status("# HUD\n\n> **Finished (tag `final`).**\n") == "finished"
    assert projects.readme_status("# Old\n\n> [!IMPORTANT]\n> **Retired on 2026-09-13**\n") == "retired"
    assert projects.readme_status("# T\n\nDEPRECATED words in a paragraph\n") == ""


def test_launch_config_reads_unescaped_windows_paths(tmp_path):
    (tmp_path / ".claude").mkdir()
    (tmp_path / ".claude" / "launch.json").write_text(
        '{"configurations": [{"name": "c", "runtimeExecutable": "C:\\Users\\me\\bun.exe", "runtimeArgs": ["run"], "port": 3000}]}')
    assert projects.launch_config(tmp_path) == {"cmd": [r"C:\Users\me\bun.exe", "run"], "port": 3000, "name": "c"}
    assert projects.launch_config(tmp_path / "nope") is None


@pytest.mark.parametrize("remote,url", [
    ("https://github.com/Solopass/speedman.git", "https://github.com/Solopass/speedman"),
    ("git@github.com:Solopass/kiiy2k.git\n", "https://github.com/Solopass/kiiy2k"),
    ("https://gitlab.com/a/b", None), (None, None)])
def test_github_url(remote, url):
    assert projects.github_url(remote) == url


# ---------------------------------------------------------------- what runs
def test_listener_matches_its_folder_not_a_sibling_with_the_same_prefix(tmp_path):
    ws = make_ws(tmp_path)
    folders = {"alpha": ws / "alpha", "alpha-old": ws / "alpha-old"}
    paths = {1: [projects._norm(ws / "alpha-old")], 2: [projects._norm(ws / "alpha" / "node_modules" / "vite.js")],
             3: [projects._norm(ws / "alpha")]}
    rows = [{"pid": 1, "port": 1, "kind": "dev"}, {"pid": 2, "port": 2, "kind": "dev"},
            {"pid": 3, "port": 3, "kind": "system"}]           # Windows services are never a project
    found = projects.match_listeners(folders, rows, paths=lambda pid: paths[pid])
    assert [r["pid"] for r in found["alpha-old"]] == [1]
    assert [r["pid"] for r in found["alpha"]] == [2]



def test_open_link_uses_the_address_the_server_listens_on(tmp_path):
    """Vite's default `localhost` binds only [::1] here: http://127.0.0.1 got no answer, so Open did nothing."""
    ws = make_ws(tmp_path)
    reg = make_reg(ws)
    for addrs, url in ((["::1"], "http://localhost:5173/"), (["127.0.0.1"], "http://127.0.0.1:5173/"),
                       (["0.0.0.0", "::"], "http://127.0.0.1:5173/"), (["::"], "http://localhost:5173/")):
        listening = [{"pid": 7, "port": 5173, "kind": "dev", "name": "bun", "label": "vite", "addrs": addrs}]
        rows = projects.project_rows(reg, listening, {}, git=no_git, paths=lambda pid: [projects._norm(ws / "alpha")])
        assert next(r for r in rows if r["name"] == "alpha")["url"] == url, addrs


def test_project_rows(tmp_path):
    ws = make_ws(tmp_path)
    reg = make_reg(ws)
    listening = [{"pid": 7, "port": 5173, "kind": "dev", "name": "bun", "label": "vite · alpha", "up_seconds": 60}]
    rows = projects.project_rows(reg, listening, {8082: True}, git=no_git,
                                 paths=lambda pid: [projects._norm(ws / "alpha")])
    by = {r["name"]: r for r in rows}
    assert by["loose"]["hidden"] and by["loose"]["why_hidden"] == "not a git repo"   # listed, folded away
    a = by["alpha"]
    assert (a["title"], a["description"], a["port"]) == ("Alpha App", "Alpha does a useful thing for the tests.", 5173)
    assert a["running"]["pid"] == 7 and a["url"] == "http://127.0.0.1:5173/" and a["can_stop"]
    assert by["omni"]["running"] == {"port": 8082, "pid": None, "where": "wsl"} and by["omni"]["can_stop"]
    assert by["retired-one"]["hidden"] and by["retired-one"]["status"] == "retired"
    assert by["beta"]["self"] and not by["beta"]["can_start"]
    assert by["media"]["can_start"] and by["media"]["port"] == 8080    # from its media entry
    assert [r["name"] for r in rows[-2:]] == ["retired-one", "loose"]    # hidden last; no commits at the very end
    assert [r["name"] for r in rows[:2]] == ["alpha", "omni"]       # running first


def test_port_taken_by_someone_else(tmp_path):
    ws = make_ws(tmp_path)
    listening = [{"pid": 9, "port": 5173, "kind": "dev", "name": "node", "label": "vite · other"}]
    rows = projects.project_rows(make_reg(ws), listening, {}, git=no_git, paths=lambda pid: [r"c:\elsewhere"])
    a = next(r for r in rows if r["name"] == "alpha")
    assert a["running"] is None and a["busy_by"] == "node · vite · other"


# ---------------------------------------------------------------- media: looking must not wake anything
def test_wsl_script_never_connects_to_a_service():
    """2026-10-07: a /health read right after a Stop landed in the shutdown second and systemd started it again."""
    media = {"m": {"runs_in": "wsl", "unit": "media-api", "port": 8080, "health": "/api/v1/health"},
             "w": {"runs_in": "windows", "port": 8765}}
    s = media_apis.wsl_script(media, [8082])
    assert "systemctl is-active media-api.service" in s and 'sport = :8082' in s
    assert "curl" not in s and "8080" not in s and "8765" not in s


def test_parse_wsl():
    out = "U media-api active active 1791000000\nU speedman inactive failed 0\nP 8082 1\nP 9 0\njunk\n"
    p = media_apis.parse_wsl(out)
    assert p["units"]["media-api"] == {"service": "active", "socket": "active", "since": 1791000000.0}
    assert p["units"]["speedman"] == {"service": "inactive", "socket": "failed", "since": None}
    assert p["ports"] == {8082: True, 9: False}


def test_probe_never_boots_wsl():
    def run(*a, **k):
        raise AssertionError("wsl.exe must not run while WSL is stopped")
    assert media_apis.wsl_probe({}, [], "U", "Stopped", run=run) == {"running": False, "units": {}, "ports": {}}


def write_jobs(path: Path, statuses):
    path.write_text(json.dumps([{"job_id": str(i), "type": "transcribe", "source": f"https://www.youtube.com/watch?v={i}",
                                 "status": s, "created_at": f"2026-10-0{i + 1}T10:00:00", "error": "boom" if s == "failed" else None}
                                for i, s in enumerate(statuses)]), encoding="utf-8")


def test_tile_states_and_busy_only_while_up(tmp_path):
    jobs = tmp_path / "jobs.json"
    write_jobs(jobs, ["completed", "failed", "running"])
    m = {"title": "Media", "port": 8080, "runs_in": "wsl", "unit": "media-api", "jobs_file": str(jobs),
         "shutdown": "/x", "jobs": "/j", "start": {"shortcut": "x"}}
    now = time.mktime((2026, 10, 7, 0, 0, 0, 0, 0, -1))
    asleep = media_apis.tile("media-api", m, {"running": False}, [], now)
    assert asleep["state"] == "asleep" and asleep["can_start"] and not asleep["can_live"]
    ready = media_apis.tile("media-api", m, {"running": True, "units": {"media-api": {"service": "inactive", "socket": "active"}}}, [], now)
    assert ready["state"] == "ready" and ready["active_jobs"] == 0      # a stale "running" in the file doesn't count
    up = media_apis.tile("media-api", m, {"running": True, "units": {"media-api": {"service": "active", "socket": "active", "since": now - 60}}}, [], now)
    assert up["state"] == "busy" and up["active_jobs"] == 1 and up["can_stop"] and up["can_live"]
    assert round(up["up_seconds"]) == 60
    assert up["recent"][0]["title"] == "youtube.com · watch?v=2" and up["week"] == {"completed": 1, "failed": 1, "running": 1}
    down = media_apis.tile("media-api", m, {"running": True, "units": {"media-api": {"service": "inactive", "socket": "failed"}}}, [], now)
    assert down["state"] == "down" and "failed" in down["note"]


def test_windows_service_is_matched_by_command_line(monkeypatch):
    class P:
        def __init__(self, pid):
            self.pid = pid

        def cmdline(self):
            return ["pythonw.exe", "-m", "vocal_savior", "app"] if self.pid == 1 else ["node", "other.js"]
    monkeypatch.setattr(media_apis.psutil, "Process", P)
    m = {"port": 8765, "runs_in": "windows", "match": "vocal_savior"}
    ours = media_apis.tile("vs", m, {}, [{"pid": 1, "port": 8765, "started": 100.0}], 160.0)
    assert ours["state"] == "up" and ours["up_seconds"] == 60
    other = media_apis.tile("vs", m, {}, [{"pid": 2, "port": 8765, "name": "node"}], 160.0)
    assert other["state"] == "busy_port" and "node" in other["note"] and not other["can_start"]


def test_voice_jobs_reads_the_db_read_only(tmp_path):
    db = tmp_path / "jobs.sqlite"
    con = sqlite3.connect(db)
    con.execute("CREATE TABLE jobs (id INTEGER PRIMARY KEY, song TEXT, preset TEXT, status TEXT, stage TEXT, key_root TEXT,"
                " key_mode TEXT, bpm REAL, message TEXT, created_at REAL)")
    con.executemany("INSERT INTO jobs (song, preset, status, stage, key_root, key_mode, bpm, message, created_at) VALUES (?,?,?,?,?,?,?,?,?)",
                    [("a", "pop", "finished", "done", "A", "minor", 92.4, "", 1000.0),
                     ("b", "rnb", "processing", "tuning", None, None, None, "", 2000.0)])
    con.commit()
    con.close()
    j = media_apis.voice_jobs(db, now=3000.0)
    assert j["active"] == 1 and j["total"] == 2 and j["week"] == {"finished": 1, "processing": 1}
    assert j["recent"][0]["title"] == "b" and j["recent"][1]["detail"] == "A minor · 92 bpm"
    assert media_apis.voice_jobs(tmp_path / "missing.sqlite")["recent"] == []


def test_running_ports_counts_a_socket_service_only_while_it_runs():
    reg = {"media": {"m": {"runs_in": "wsl", "unit": "m", "port": 8080}}}
    assert media_apis.running_ports(reg, {"ports": {8082: True}, "units": {"m": {"service": "inactive"}}}) == {8082: True, 8080: False}
    assert media_apis.running_ports(reg, {"units": {"m": {"service": "active"}}}) == {8080: True}


# ---------------------------------------------------------------- launcher
def test_child_env_drops_what_belongs_to_the_hud():
    env = launcher.child_env({"PORT": "7911", "SOL_CONTROL_DATA": "x", "VIRTUAL_ENV": "v", "PATH": "p", "Port": "1"})
    assert env == {"PATH": "p"}


def rows_for(ws, reg, **kw):
    return projects.project_rows(reg, kw.get("listening", []), kw.get("wsl_ports", {}), git=no_git,
                                 paths=kw.get("paths", lambda pid: [projects._norm(ws / "alpha")]))


def test_start_project_from_launch_json(tmp_path, monkeypatch):
    ws = make_ws(tmp_path)
    reg = make_reg(ws)
    monkeypatch.setattr(launcher, "LOG_DIR", tmp_path / "logs")
    monkeypatch.setattr(launcher, "resolve_exe", lambda n: r"C:\bun\bun.exe")
    monkeypatch.setenv("PORT", "7911")
    r = launcher.start_project(reg, "alpha", rows_for(ws, reg), popen=FakePopen)
    assert r["ok"] and r["pid"] == 4242 and r["auto_open"] and r["port"] == 5173
    cmd, kw = FakePopen.calls[0]
    assert cmd == [r"C:\bun\bun.exe", "run", "dev"] and kw["cwd"] == str(ws / "alpha")
    assert "PORT" not in kw["env"] and kw["creationflags"] & launcher.NO_WINDOW
    assert "started by SOL Control HUD" in (tmp_path / "logs" / "alpha.log").read_text()


def test_start_refuses_or_short_circuits(tmp_path):
    ws = make_ws(tmp_path)
    reg = make_reg(ws)
    running = rows_for(ws, reg, listening=[{"pid": 7, "port": 5173, "kind": "dev", "name": "bun"}])
    r = launcher.start_project(reg, "alpha", running, popen=FakePopen)
    assert r["ok"] and r["url"] == "http://127.0.0.1:5173/" and not FakePopen.calls      # already running: just open
    taken = rows_for(ws, reg, listening=[{"pid": 9, "port": 5173, "kind": "dev", "name": "node", "label": ""}],
                     paths=lambda pid: [r"c:\elsewhere"])
    r = launcher.start_project(reg, "alpha", taken, popen=FakePopen)
    assert not r["ok"] and "taken by node" in r["why"] and not FakePopen.calls
    assert not launcher.start_project(reg, "beta", rows_for(ws, reg), popen=FakePopen)["ok"]       # the HUD itself
    with pytest.raises(launcher.LaunchError):
        launcher.start_project(reg, "..\\Windows", rows_for(ws, reg), popen=FakePopen)


def test_wsl_project_start_and_stop(tmp_path, monkeypatch):
    ws = make_ws(tmp_path)
    reg = make_reg(ws)
    monkeypatch.setattr(launcher, "LOG_DIR", tmp_path / "logs")
    r = launcher.start_project(reg, "omni", rows_for(ws, reg), popen=FakePopen)
    assert r["ok"] and FakePopen.calls[0][0] == ["wsl.exe", "-d", "Ubuntu-24.04", "--exec", "bash", "-lc", "cd /mnt/x && npm run dev"]
    ran = []
    r = launcher.stop_project(reg, "omni", rows_for(ws, reg, wsl_ports={8082: True}), run=lambda cmd, **k: ran.append(cmd))
    assert r["ok"] and ran[0][-1] == "pkill -f /mnt/x"


def test_stop_windows_project_goes_through_close_listener(tmp_path):
    ws = make_ws(tmp_path)
    reg = make_reg(ws)
    rows = rows_for(ws, reg, listening=[{"pid": 7, "port": 5173, "kind": "dev", "name": "bun"}])
    asked = []
    r = launcher.stop_project(reg, "alpha", rows, close=lambda port, pid: asked.append((port, pid)) or {"ok": True, "why": "closed"})
    assert r["ok"] and asked == [(5173, 7)]


def test_stop_windows_project_watcher_terminates_non_port_process(tmp_path, monkeypatch):
    ws = make_ws(tmp_path)
    reg = make_reg(ws)
    rows = [{"name": "alpha", "self": False, "running": {"pid": 9999, "port": None}, "media": None}]
    monkeypatch.setattr(launcher, "DATA_DIR", tmp_path / "data")
    class FakeProcess:
        def __init__(self, pid):
            self.pid = pid
            self.terminated = False
        def children(self, recursive=True):
            return []
        def terminate(self):
            self.terminated = True
    fake_proc = FakeProcess(9999)
    monkeypatch.setattr(launcher.psutil, "Process", lambda pid: fake_proc)
    monkeypatch.setattr(launcher.psutil, "wait_procs", lambda procs, timeout=None: (procs, []))
    r = launcher.stop_project(reg, "alpha", rows)
    assert r["ok"] and fake_proc.terminated and "stopped alpha watcher" in r["why"]


def sidecar_reg(ws):
    reg = make_reg(ws)
    reg["projects"]["alpha"] = {"sidecars": {"logger": {"title": "Lag Logger", "cmd": ["bun", "run", "logger"], "port": 7917}}}
    return reg


def test_sidecar_shows_on_its_row_and_never_counts_as_the_project_running(tmp_path):
    ws = make_ws(tmp_path)
    reg = sidecar_reg(ws)
    rows = rows_for(ws, reg, listening=[{"pid": 31, "port": 7917, "kind": "dev", "name": "bun"}])
    alpha = next(r for r in rows if r["name"] == "alpha")
    assert alpha["running"] is None                    # only the helper runs, not alpha's dev server on :5173
    assert alpha["sidecars"] == [{"name": "logger", "title": "Lag Logger", "port": 7917,
                                  "running": {"pid": 31, "port": 7917}, "busy_by": None}]
    both = rows_for(ws, reg, listening=[{"pid": 31, "port": 7917, "kind": "dev", "name": "bun"},
                                        {"pid": 7, "port": 5173, "kind": "dev", "name": "bun"}])
    alpha = next(r for r in both if r["name"] == "alpha")
    assert alpha["running"]["port"] == 5173 and alpha["sidecars"][0]["running"]["pid"] == 31
    taken = rows_for(ws, reg, listening=[{"pid": 9, "port": 7917, "kind": "dev", "name": "node"}],
                     paths=lambda pid: [r"c:\elsewhere"])
    sc = next(r for r in taken if r["name"] == "alpha")["sidecars"][0]
    assert sc["running"] is None and sc["busy_by"] == "node"


def test_sidecar_start_and_stop_go_by_name_only(tmp_path, monkeypatch):
    ws = make_ws(tmp_path)
    reg = sidecar_reg(ws)
    monkeypatch.setattr(launcher, "LOG_DIR", tmp_path / "logs")
    monkeypatch.setattr(launcher, "DATA_DIR", tmp_path / "data")
    monkeypatch.setattr(launcher, "resolve_exe", lambda n: r"C:\bun\bun.exe")
    r = launcher.start_sidecar(reg, "alpha", "logger", rows_for(ws, reg), popen=FakePopen)
    assert r["ok"] and r["auto_open"] is False and r["port"] == 7917
    cmd, kw = FakePopen.calls[0]
    assert cmd == [r"C:\bun\bun.exe", "run", "logger"] and kw["cwd"] == str(ws / "alpha")
    assert (tmp_path / "logs" / "alpha-logger.log").exists()

    running = rows_for(ws, reg, listening=[{"pid": 31, "port": 7917, "kind": "dev", "name": "bun"}])
    assert launcher.start_sidecar(reg, "alpha", "logger", running, popen=FakePopen)["why"].endswith("already running on :7917")
    asked = []
    r = launcher.stop_sidecar(reg, "alpha", "logger", running, close=lambda port, pid: asked.append((port, pid)) or {"ok": True, "why": "closed"})
    assert r["ok"] and asked == [(7917, 31)]
    assert launcher.stop_sidecar(reg, "alpha", "logger", rows_for(ws, reg), close=lambda *a: 1 / 0)["ok"]   # not running: nothing closed

    taken = rows_for(ws, reg, listening=[{"pid": 9, "port": 7917, "kind": "dev", "name": "node"}], paths=lambda pid: [r"c:\elsewhere"])
    r = launcher.start_sidecar(reg, "alpha", "logger", taken, popen=FakePopen)
    assert not r["ok"] and "taken by node" in r["why"] and len(FakePopen.calls) == 1
    with pytest.raises(launcher.LaunchError):
        launcher.start_sidecar(reg, "alpha", "rm -rf", rows_for(ws, reg), popen=FakePopen)     # only names from the registry


def test_media_start_uses_the_shortcut(tmp_path):
    ws = make_ws(tmp_path)
    reg = make_reg(ws)
    (ws / "media" / "go.vbs").write_text("'")
    opened = []
    tiles = [media_apis.tile("svc", reg["media"]["svc"], {"running": True, "units": {"svc": {"service": "inactive", "socket": "active"}}}, [])]
    r = launcher.start_project(reg, "media", rows_for(ws, reg), tiles, popen=FakePopen, opener=opened.append)
    assert r["ok"] and opened == [ws / "media" / "go.vbs"] and not FakePopen.calls and not r.get("auto_open")


class FakeHttp:
    def __init__(self, jobs=(), status=200, detail=None):
        self.jobs, self.status, self.detail, self.calls = list(jobs), status, detail, []

    def get(self, url, timeout=None):
        self.calls.append(("GET", url))
        return type("R", (), {"json": lambda s: self.jobs if "job" in url else {"active_jobs": 0}, "status_code": 200})()

    def post(self, url, json=None, timeout=None):
        self.calls.append(("POST", url))
        return type("R", (), {"status_code": self.status, "json": lambda s: {"detail": self.detail}})()


def tiles_for(reg, service):
    return [media_apis.tile(n, m, {"running": True, "units": {n: {"service": service, "socket": "active"}}}, [])
            for n, m in reg["media"].items()]


def test_stop_media_never_talks_to_a_sleeping_service(tmp_path):
    reg = make_reg(make_ws(tmp_path))
    http = FakeHttp()
    r = launcher.stop_media(reg, "svc", tiles_for(reg, "inactive"), http=http)
    assert r["ok"] and http.calls == []
    r = launcher.live_media(reg, "svc", tiles_for(reg, "inactive"), http=http)
    assert not r["ok"] and http.calls == []


def test_stop_media_relays_a_busy_refusal_and_checks_jobs_first(tmp_path):
    ws = make_ws(tmp_path)
    reg = make_reg(ws)
    r = launcher.stop_media(reg, "svc", tiles_for(reg, "active"), http=FakeHttp(status=409, detail="2 job(s) running"))
    assert not r["ok"] and r["why"] == "2 job(s) running"
    # a service without its own busy check (speedman): the HUD asks its job list first
    reg2 = make_reg(ws, sp={"title": "Sp", "port": 8081, "runs_in": "wsl", "unit": "sp", "jobs": "/api/v1/jobs",
                            "shutdown": "/api/v1/shutdown"})
    http = FakeHttp(jobs=[{"status": "processing"}, {"status": "completed"}])
    r = launcher.stop_media(reg2, "sp", tiles_for(reg2, "active"), http=http)
    assert not r["ok"] and "1 job(s)" in r["why"] and ("POST", "http://127.0.0.1:8081/api/v1/shutdown") not in http.calls
    http = FakeHttp(jobs=[{"status": "completed"}])
    assert launcher.stop_media(reg2, "sp", tiles_for(reg2, "active"), http=http)["ok"]
    assert http.calls[-1] == ("POST", "http://127.0.0.1:8081/api/v1/shutdown")


def test_live_media_reads_jobs_and_health(tmp_path):
    reg = make_reg(make_ws(tmp_path))
    http = FakeHttp(jobs=[{"source": "https://www.youtube.com/watch?v=x", "type": "download", "status": "running", "progress_percent": 40}])
    r = launcher.live_media(reg, "svc", tiles_for(reg, "active"), http=http)
    assert r["ok"] and r["health"] == {"active_jobs": 0} and r["busy"] == 1
    assert r["jobs"][0]["title"] == "youtube.com · watch?v=x" and r["jobs"][0]["progress"] == 40


def test_open_project(tmp_path):
    ws = make_ws(tmp_path)
    reg = make_reg(ws)
    opened = []
    assert launcher.open_project(reg, "alpha", "folder", opener=opened.append)["ok"] and opened == [ws / "alpha"]
    assert launcher.open_project(reg, "omni", "file", opener=opened.append)["ok"] and opened[-1] == (ws / "omni" / "index.html").resolve()
    reg["projects"]["omni"]["open_file"] = "..\\alpha\\README.md"
    assert not launcher.open_project(reg, "omni", "file", opener=opened.append)["ok"]
    assert not launcher.open_project(reg, "..", "folder", opener=opened.append)["ok"]
    calls = []
    reg["editor"] = str(tmp_path / "Code.exe")
    (tmp_path / "Code.exe").write_text("")
    assert launcher.open_project(reg, "alpha", "editor", popen=lambda cmd, **k: calls.append(cmd))["ok"]
    assert calls == [[str(tmp_path / "Code.exe"), str(ws / "alpha")]]


# ---------------------------------------------------------------- the hub's endpoints
class FakeCollector:
    def __init__(self):
        from sol_control_hud.data.snapshot import Snapshot
        self.snap = Snapshot(sampled_at=1.0)
        self._sampler = type("S", (), {"latest": {"available": False}})()

    def get_snapshot(self):
        return self.snap


@pytest.fixture
def client_and_hub(tmp_path, monkeypatch):
    monkeypatch.setattr(hub, "SETTINGS_FILE", tmp_path / "hub-settings.json")
    ws = make_ws(tmp_path)
    reg = make_reg(ws)
    # like the real one: the registry plus your own tags and hides
    monkeypatch.setattr(projects, "load_registry", lambda path=None: {**json.loads(json.dumps(reg)), "user": projects.load_user()})
    monkeypatch.setattr(projects, "cached_git", no_git)
    h = hub.Hub(dict(hub.DEFAULTS), False, False)
    h.collector = FakeCollector()
    h.guard = hub.LazyGuard(h.collector._sampler)
    app = h.build_app()
    h.collectors["wsl"] = Cached(lambda: {"state": "Stopped"}, 60)          # never run wsl.exe in tests
    h.collectors["ports"] = Cached(lambda: {"listening": []}, 3)
    return TestClient(app), h, ws


def test_projects_and_media_endpoints(client_and_hub):
    client, h, ws = client_and_hub
    d = client.get("/api/projects").json()
    assert d["ok"] and {p["name"] for p in d["projects"]} >= {"alpha", "omni", "retired-one"}
    assert d["counts"]["hidden"] == 2                     # retired-one + the loose folder
    m = client.get("/api/media").json()
    assert m["ok"] and m["tiles"][0]["state"] == "asleep" and m["wsl"] == "Stopped"
    assert client.get("/api/media-live?name=svc").json()["ok"] is False


def test_actions_need_our_header_and_go_by_name(client_and_hub, monkeypatch):
    client, h, ws = client_and_hub
    opened = []
    monkeypatch.setattr(launcher, "_open_path", opened.append)
    monkeypatch.setattr(launcher.open_project, "__defaults__", (launcher.subprocess.Popen, opened.append))
    assert client.post("/api/action", json={"action": "project", "target": "alpha", "op": "folder"}).status_code == 403
    r = client.post("/api/action", json={"action": "project", "target": "alpha", "op": "folder"}, headers=OURS).json()
    assert r["ok"] and opened == [ws / "alpha"]
    r = client.post("/api/action", json={"action": "project", "target": "alpha", "op": "format-c"}, headers=OURS).json()
    assert not r["ok"]


# ---------------------------------------------------------------- your tags and hides (the ⋯ menu)
def test_set_user_tags_hides_and_folds(tmp_path):
    ws = make_ws(tmp_path)
    f = tmp_path / "user.json"
    assert projects.set_user("alpha", "tag", "paused", path=f, workspace=ws)["ok"]
    assert projects.load_user(f)["alpha"] == {"tag": "paused"}
    r = projects.set_user("alpha", "tag", "archived", path=f, workspace=ws)
    assert r["ok"] and projects.load_user(f)["alpha"] == {"tag": "archived", "hidden": True}    # archived folds away
    assert projects.set_user("alpha", "show", path=f, workspace=ws)["ok"]
    assert projects.load_user(f)["alpha"]["hidden"] is False
    assert projects.set_user("alpha", "tag", "", path=f, workspace=ws)["ok"]
    assert "tag" not in projects.load_user(f)["alpha"]
    assert not projects.set_user("alpha", "tag", "<script>", path=f, workspace=ws)["ok"]
    assert not projects.set_user("..", "hide", path=f, workspace=ws)["ok"]
    assert not projects.set_user("nope", "hide", path=f, workspace=ws)["ok"]
    assert not projects.set_user("alpha", "delete", path=f, workspace=ws)["ok"]


def test_your_choices_beat_the_readme_and_the_registry(tmp_path):
    ws = make_ws(tmp_path)
    reg = make_reg(ws)
    reg["user"] = {"retired-one": {"hidden": False, "tag": "idea"}, "alpha": {"hidden": True}}
    by = {r["name"]: r for r in projects.project_rows(reg, [], {}, git=no_git, paths=lambda pid: [])}
    assert not by["retired-one"]["hidden"] and by["retired-one"]["status"] == "idea"
    assert by["retired-one"]["status_from"] == "you"
    assert by["alpha"]["hidden"] and by["alpha"]["why_hidden"] == "you hid it"


# ---------------------------------------------------------------- recording or link -> transcript note
def test_note_source_checks(tmp_path):
    rec = tmp_path / "talk.m4a"
    rec.write_bytes(b"x")
    assert launcher.check_note_source(" https://youtu.be/abc ") == "https://youtu.be/abc"
    assert launcher.check_note_source(f'"{rec}"') == str(rec)
    for bad in ("", "--title=x", "https://a b", str(tmp_path / "missing.wav"), "relative.wav", str(tmp_path)):
        with pytest.raises(launcher.LaunchError):
            launcher.check_note_source(bad)
    (tmp_path / "notes.txt").write_text("x")
    with pytest.raises(launcher.LaunchError):
        launcher.check_note_source(str(tmp_path / "notes.txt"))


def test_start_transcript_note_runs_the_chains_cli(tmp_path, monkeypatch):
    monkeypatch.setattr(launcher, "LOG_DIR", tmp_path / "logs")
    r = launcher.start_transcript_note("https://youtu.be/abc", "  My   talk \n", popen=FakePopen)
    assert r["ok"]
    cmd, kw = FakePopen.calls[0]
    assert cmd[1:] == ["-m", "sol_control_hud.chains", "note", "https://youtu.be/abc", "--title", "My talk"]
    assert not launcher.start_transcript_note("ftp://x", popen=FakePopen)["ok"] and len(FakePopen.calls) == 1


def make_runs_db(path: Path, note: Path) -> None:
    con = sqlite3.connect(path)
    con.execute("CREATE TABLE runs (id INTEGER PRIMARY KEY, workflow TEXT, status TEXT, inputs TEXT, outputs TEXT, error TEXT,"
                " created_at REAL, started_at REAL, finished_at REAL)")
    con.execute("CREATE TABLE events (id INTEGER PRIMARY KEY, run_id INTEGER, at REAL, step TEXT, kind TEXT, data TEXT)")
    con.execute("INSERT INTO runs VALUES (1, 'transcript-note', 'succeeded', ?, ?, NULL, 10, 10, 20)",
                (json.dumps({"source": r"D:\a\talk.m4a", "title": ""}),
                 json.dumps({"transcribe": {"title": "Talk"}, "note": {"path": str(note)}})))
    con.execute("INSERT INTO runs VALUES (2, 'transcript-note', 'running', ?, NULL, NULL, 30, 30, NULL)",
                (json.dumps({"source": "https://www.youtube.com/watch?v=q", "title": ""}),))
    con.execute("INSERT INTO runs VALUES (3, 'chain: other', 'running', '{}', NULL, NULL, 40, 40, NULL)")
    con.executemany("INSERT INTO events (run_id, at, step, kind, data) VALUES (?, ?, ?, ?, ?)",
                    [(2, 31, "transcribe", "step_succeeded", "{}"), (2, 32, "part_notes", "step_started", '{"item": "3/5"}'),
                     (2, 33, "part_notes", "attempt", '{"ok": true}')])     # the latest event has no item: use the start
    con.commit()
    con.close()


def test_note_runs_and_opening_a_note(tmp_path):
    note = tmp_path / "2026-10-07 Talk.md"
    note.write_text("# Talk")
    db = tmp_path / "runs.sqlite"
    make_runs_db(db, note)
    runs = launcher.note_runs(db=db)
    assert [r["id"] for r in runs] == [2, 1]                         # other workflows are not listed
    assert runs[0]["step"] == "part_notes" and runs[0]["item"] == "3/5" and runs[0]["title"] == "youtube.com · watch?v=q"
    assert runs[1]["title"] == "Talk" and runs[1]["note"] == "2026-10-07 Talk" and runs[1]["has_note"]
    opened = []
    assert launcher.open_note_run(1, opener=opened.append, db=db)["ok"] and opened == [note]
    assert not launcher.open_note_run(2, opener=opened.append, db=db)["ok"]
    assert not launcher.open_note_run("x", opener=opened.append, db=db)["ok"]


# ---------------------------------------------------------------- ticker: the APPS slide
def test_apps_slide():
    from sol_control_hud.data.snapshot import Snapshot, format_slides
    assert not [s for s in format_slides(Snapshot()) if s["tag"] == "APPS"]
    snap = Snapshot(apps_running=["a :1", "b :2", "c :3", "d :4"], media_running=["SOL Media Studio"])
    slide = next(s for s in format_slides(snap) if s["tag"] == "APPS")
    assert slide["text"] == "▶ a :1  ·  ▶ b :2  ·  ▶ c :3  ·  +1 more  ·  SOL Media Studio up"


def test_launchpad_summary_never_boots_wsl(tmp_path, monkeypatch):
    ws = make_ws(tmp_path)
    reg = make_reg(ws)
    monkeypatch.setattr(projects, "load_registry", lambda path=None: json.loads(json.dumps(reg)))
    from sol_control_hud.data.collectors import ports
    monkeypatch.setattr(ports, "_rows", lambda own_pid=None, cached=False: [])

    def run(*a, **k):
        raise AssertionError("no wsl.exe while WSL is off")
    assert media_apis.launchpad_summary(False, run=run) == {"apps": [], "media": []}


def test_hub_tag_and_note_actions(client_and_hub, monkeypatch, tmp_path):
    client, h, ws = client_and_hub
    monkeypatch.setattr(projects, "user_file_path", lambda: tmp_path / "user.json")
    r = client.post("/api/action", json={"action": "project", "target": "alpha", "op": "tag", "tag": "idea"}, headers=OURS).json()
    assert r["ok"]
    alpha = next(p for p in client.get("/api/projects").json()["projects"] if p["name"] == "alpha")
    assert alpha["status"] == "idea" and alpha["status_from"] == "you"
    started = []
    monkeypatch.setattr(launcher, "start_transcript_note", lambda src, title="": started.append((src, title)) or {"ok": True, "why": "x"})
    r = client.post("/api/action", json={"action": "media", "target": "media-api", "op": "note", "source": "https://youtu.be/a",
                                         "title": "T"}, headers=OURS).json()
    assert r["ok"] and started == [("https://youtu.be/a", "T")]


def test_real_registry_serves_omni_tools_from_a_build():
    """The Start button runs scripts/omni-tools-serve.sh (vite preview of a build), not the 20 s dev server."""
    reg = projects.load_registry(user_file=Path("does-not-exist.json"))
    cmd = reg["projects"]["omni-tools"]["start"]["wsl"]
    assert "omni-tools-serve.sh" in cmd and "npm run dev" not in cmd
    script = Path(__file__).resolve().parents[1] / "scripts" / "omni-tools-serve.sh"
    raw = script.read_bytes()
    assert b"\r\n" not in raw                       # bash in WSL chokes on CRLF
    assert b"exec npx vite preview" in raw and b"npm run build" in raw


def test_real_registry_lists_edit_maker_on_the_projects_and_media_cards():
    """Edit Maker starts with its own venv Python (no `uv` on the HUD's PATH) and the two cards agree on port and link."""
    reg = projects.load_registry(user_file=Path("does-not-exist.json"))
    proj, tile = reg["projects"]["edit-api"], reg["media"]["edit-api"]
    assert tile["project"] == "edit-api" and tile["runs_in"] == "windows"
    assert tile["port"] == proj["port"] == 8090
    assert tile["url"] == proj["url"] == "http://127.0.0.1:8090/"
    cmd = proj["start"]["cmd"]
    assert cmd[0].lower().endswith("edit-api\\.venv\\scripts\\python.exe") and cmd[1:] == ["-m", "edit_api", "serve"]


# ---------------------------------------------------------------- answer speed and the watcher's heal (logs only)
ROUTER_LOG = """[49170] 1.08.306.174 I slot print_timing: id  0 | task 0 | prompt eval time =     353.76 ms /    60 tokens (    5.90 ms per token,   169.61 tokens per second)
[49170] 1.08.306.180 I slot print_timing: id  0 | task 0 |        eval time =   64149.81 ms /  1463 tokens (   43.88 ms per token,    22.79 tokens per second)
[51000] 1.09.000.000 I slot print_timing: id  0 | task 1 |        eval time =     100.00 ms /    12 tokens (    8.00 ms per token,   120.00 tokens per second)
"""


def test_answer_speed_names_the_model_by_port_and_flags_slow(tmp_path):
    from sol_control_hud.data.collectors import speed
    log = tmp_path / "router.log"
    log.write_text(ROUTER_LOG, encoding="utf-8")
    assert [x["tps"] for x in speed.parse_speeds(ROUTER_LOG)] == [22.8]     # prompt reading and tiny answers skipped
    r = speed.answer_speed({"sol-fast": {"pid": 1, "port": 49170}}, path=log)
    assert r["model"] == "sol-fast" and r["tps"] == 22.8 and r["usual"] == 100 and r["slow"] is True
    assert r["answer_id"] == (49170, 0)                                    # port + task: tells one answer from the next
    r = speed.answer_speed({"sol-fast": {"pid": 1, "port": 1}}, path=log)  # restarted since: unknown process, no verdict
    assert r["model"] is None and r["slow"] is False
    assert speed.answer_speed({}, path=tmp_path / "missing.log") == {"available": False}


def test_heal_status_reads_the_watchers_latest_line(tmp_path):
    from datetime import datetime
    from sol_control_hud.data.collectors import speed
    log = tmp_path / "sol-llm.log"
    log.write_text("\n".join([
        "2026-10-07T04:00:00 [watch] Auto-heal trigger: model spilled (1.2 GB) and others dropped to 4000 MB -> reloading",
        "2026-10-07T04:20:00 [watch] Auto-heal waiting: model spilled (1.3 GB) but a chain is running", ""]), encoding="utf-8")
    now = datetime.fromisoformat("2026-10-07T04:25:00").timestamp()
    h = speed.heal_status(log, now=now)
    assert h["recent"] and h["kind"] == "waiting" and h["text"].endswith("but a chain is running")
    assert speed.heal_status(log, now=now + 3600)["recent"] is False


def test_stuck_and_stalled_jobs():
    now = 100_000.0
    open_jobs = [{"id": "1", "title": "a", "status": "processing", "updated": now - 15 * 60},
                 {"id": "2", "title": "b", "status": "queued", "updated": now - 2 * 60},
                 {"id": "3", "title": "c", "status": "processing", "updated": now - 2 * 3600}]
    asleep = media_apis.stuck_jobs(open_jobs, "asleep", now)
    assert [(j["id"], j["why"]) for j in asleep] == [("1", "stuck"), ("3", "stuck")]   # "b" is only 2 min old
    up = media_apis.stuck_jobs(open_jobs, "busy", now)
    assert [(j["id"], j["why"], j["age_s"]) for j in up] == [("3", "stalled", 7200)]   # running: only an hour of silence
    assert media_apis.stuck_jobs([], "asleep", now) == []


def test_a_crashed_job_shows_as_stuck_on_its_tile(tmp_path):
    jobs = tmp_path / "jobs.json"
    jobs.write_text(json.dumps([{"job_id": "j1", "type": "transcribe", "source": "https://www.youtube.com/watch?v=9",
                                 "status": "processing", "created_at": "2026-10-08T10:00:00",
                                 "updated_at": "2026-10-08T10:05:00"}]), encoding="utf-8")
    m = {"port": 8080, "runs_in": "wsl", "unit": "media-api", "jobs_file": str(jobs)}
    now = time.mktime((2026, 10, 8, 11, 0, 0, 0, 0, -1))
    t = media_apis.tile("media-api", m, {"running": False}, [], now)
    assert t["state"] == "asleep" and t["active_jobs"] == 0
    assert [(s["id"], s["why"], s["title"]) for s in t["stuck"]] == [("j1", "stuck", "youtube.com · watch?v=9")]


def test_voice_jobs_lists_open_ones_with_or_without_updated_at(tmp_path):
    for with_updated in (True, False):
        db = tmp_path / f"v{with_updated}.sqlite"
        con = sqlite3.connect(db)
        extra = ", updated_at REAL" if with_updated else ""
        con.execute("CREATE TABLE jobs (id INTEGER PRIMARY KEY, song TEXT, preset TEXT, status TEXT, stage TEXT, key_root TEXT,"
                    f" key_mode TEXT, bpm REAL, message TEXT, created_at REAL{extra})")
        con.execute("INSERT INTO jobs (song, preset, status, stage, message, created_at) VALUES ('s', 'pop', 'processing', 'x', '', 1000.0)")
        if with_updated:
            con.execute("UPDATE jobs SET updated_at = 1500.0")
        con.commit()
        con.close()
        (o,) = media_apis.voice_jobs(db, now=3000.0)["open"]
        assert o == {"id": "1", "title": "s", "status": "processing", "updated": 1500.0 if with_updated else 1000.0}


# ---------------------------------------------------------------- autostart
def test_autostart_starts_only_marked_projects_that_are_free(tmp_path):
    reg = {"projects": {"a": {"autostart": True}, "b": {"autostart": True}, "c": {"autostart": True},
                        "d": {"autostart": True}, "e": {}, "gone": {"autostart": True}}}
    rows = [{"name": "a", "self": False, "running": None, "busy_by": None, "port": 1},
            {"name": "b", "self": False, "running": {"port": 2, "pid": 5}, "busy_by": None, "port": 2},
            {"name": "c", "self": False, "running": None, "busy_by": "other · x", "port": 3},
            {"name": "d", "self": True, "running": None, "busy_by": None, "port": 4},
            {"name": "e", "self": False, "running": None, "busy_by": None, "port": 5}]
    started = []
    res = launcher.autostart_projects(reg, rows, [], start=lambda r, n, rw, t: started.append(n) or {"ok": True, "why": "starting"})
    by = {r["name"]: r for r in res}
    assert started == ["a"]                                  # not running, free, marked: only this one
    assert by["a"]["ok"] and by["b"]["why"] == "already running" and not by["c"]["ok"] and "other" in by["c"]["why"]
    assert "d" not in by and "e" not in by and not by["gone"]["ok"]


def test_autostart_survives_a_start_that_raises():
    reg = {"projects": {"a": {"autostart": True}}}
    rows = [{"name": "a", "self": False, "running": None, "busy_by": None, "port": 1}]

    def boom(*a):
        raise launcher.LaunchError("no exe")
    assert launcher.autostart_projects(reg, rows, start=boom) == [{"name": "a", "ok": False, "why": "no exe", "started": False}]


def test_launchpad_yaml_autostart_and_sol_projects():
    reg = projects.load_registry(user_file=Path("nonexistent.json"))
    p = reg["projects"]
    assert p["sol-deck"]["autostart"] and not p["sol-cs2"].get("autostart") and not p["sol-control-hud"].get("autostart")
    assert p["sol-deck"]["start"]["cmd"][-1].endswith("run-deck.ps1") and p["sol-cs2"]["stop"]["cmd"][-1] == "-Stop"
    assert p["sol-cs2"]["port"] == 5010


def test_project_rows_carry_autostart(tmp_path):
    ws = make_ws(tmp_path)
    reg = make_reg(ws)
    reg["projects"]["alpha"] = {"autostart": True}
    by = {r["name"]: r for r in rows_for(ws, reg)}
    assert by["alpha"]["autostart"] is True and by["omni"]["autostart"] is False


def test_start_command_from_the_workspace_launch_json(tmp_path):
    """Most preview configs live in D:\Workspace\.claude\launch.json, not the project's own folder."""
    import json as _json
    ws = tmp_path / "ws"
    for n in ("game", "game-data", "rusty", "own"):
        (ws / n / ".claude").mkdir(parents=True)
    (ws / "own" / ".claude" / "launch.json").write_text(_json.dumps({"configurations": [
        {"name": "own", "runtimeExecutable": "bun", "runtimeArgs": ["run", "dev"], "port": 4000}]}))
    (ws / ".claude").mkdir()
    (ws / ".claude" / "launch.json").write_text(_json.dumps({"configurations": [
        {"name": "game", "runtimeExecutable": "bun", "runtimeArgs": [f"--cwd={(ws / 'game').as_posix()}/frontend", "run", "dev"], "port": 5186},
        {"name": "game-dist", "runtimeExecutable": "bun", "runtimeArgs": [f"--cwd={(ws / 'game').as_posix()}", "run", "preview"], "port": 5187},
        {"name": "rusty", "runtimeExecutable": "cargo", "runtimeArgs": ["run", "--manifest-path", f"{(ws / 'rusty').as_posix()}/Cargo.toml"], "port": 3040},
        {"name": "own-elsewhere", "runtimeExecutable": "bun", "runtimeArgs": [f"--cwd={(ws / 'own').as_posix()}"], "port": 9999}]}))
    assert projects.launch_config(ws / "game")["port"] == 5186            # the first entry for it (dev, not dist)
    assert projects.launch_config(ws / "rusty")["cmd"][0] == "cargo"
    assert projects.launch_config(ws / "game-data") is None              # a sibling with the same prefix isn't it
    assert projects.launch_config(ws / "own")["port"] == 4000             # the project's own file wins


def test_a_plain_web_page_gets_an_open_file(tmp_path):
    page, app, both = tmp_path / "page", tmp_path / "app", tmp_path / "both"
    for d in (page, app, both):
        d.mkdir()
        (d / "index.html").write_text("<p>x</p>")
    (app / "package.json").write_text("{}")                      # a Vite app: index.html isn't the thing to open
    assert projects.open_file_for(page, {}) == "index.html"
    assert projects.open_file_for(app, {}) is None
    assert projects.open_file_for(both, {"start": {"cmd": ["x"]}}) is None    # it has a Start: that opens it
    assert projects.open_file_for(app, {"open_file": "docs/a.html"}) == "docs/a.html"


def test_a_project_outside_the_workspace_is_listed_by_path(tmp_path):
    """`path:` in launchpad.yaml lists a folder that lives elsewhere (D:\Meta Scrub, 2026-11-25)."""
    ws = tmp_path / "ws"
    (ws / "alpha").mkdir(parents=True)
    elsewhere = tmp_path / "Meta Scrub"
    elsewhere.mkdir()
    reg = {"workspace": str(ws), "hidden": {}, "media": {}, "user": {},
           "projects": {"Meta Scrub": {"path": str(elsewhere), "title": "Meta Scrub"},
                        "Gone": {"path": str(tmp_path / "missing")}}}
    assert projects.outside_folders(reg) == {"Meta Scrub": elsewhere}
    names = {r["name"] for r in projects.project_rows(reg, [], {}, git=no_git, paths=lambda pid: [], find_proc=None)}
    assert {"alpha", "Meta Scrub"} <= names and "Gone" not in names
    assert launcher._folder(reg, "Meta Scrub") == elsewhere
    with pytest.raises(launcher.LaunchError):
        launcher._folder(reg, "Gone")


def test_pack_project_writes_desktop_md_copies_clipboard_and_makes_shortcut(tmp_path):
    ws = make_ws(tmp_path)
    reg = make_reg(ws)
    desktop = tmp_path / "Desktop"
    calls = []

    class FakeProc:
        returncode = 0
        stdout = "ok"
        stderr = ""

    def fake_run(cmd, **kwargs):
        calls.append((cmd, kwargs))
        if "--config" in cmd:
            cfg = json.loads(Path(cmd[cmd.index("--config") + 1]).read_text(encoding="utf-8"))
            assert cfg["output"]["style"] == "markdown"
            assert cfg["output"]["showLineNumbers"] is True
            assert cfg["output"]["removeComments"] is False
            assert cfg["security"]["enableSecurityCheck"] is True
            out = Path(cfg["output"]["filePath"])
            out.write_text("# Repomix\n\nhello", encoding="utf-8")
        return FakeProc()

    r = launcher.pack_project(reg, "alpha", run=fake_run, desktop_dir=desktop)
    assert r["ok"] is True
    assert Path(r["file"]) == desktop / "Repomix" / "alpha.md"
    assert Path(r["shortcut"]) == desktop / "Copy alpha Context.lnk"
    assert "copied to clipboard" in r["why"]
    assert len(calls) == 3  # repomix, Set-Clipboard, CreateShortcut


def test_pack_project_reports_repomix_error(tmp_path):
    ws = make_ws(tmp_path)
    reg = make_reg(ws)

    class FailProc:
        returncode = 1
        stdout = ""
        stderr = "Secret detected"

    r = launcher.pack_project(reg, "alpha", run=lambda *a, **kw: FailProc(), desktop_dir=tmp_path / "Desktop")
    assert r["ok"] is False
    assert "Secret detected" in r["why"]


def test_pack_project_compressed_passes_flag_and_writes_compressed_outputs(tmp_path):
    ws = make_ws(tmp_path)
    reg = make_reg(ws)
    desktop = tmp_path / "Desktop"
    seen_cmds = []

    class FakeProc:
        returncode = 0
        stdout = "ok"
        stderr = ""

    def fake_run(cmd, **kwargs):
        seen_cmds.append(cmd)
        if "--config" in cmd:
            assert "--compress" in cmd
            cfg = json.loads(Path(cmd[cmd.index("--config") + 1]).read_text(encoding="utf-8"))
            Path(cfg["output"]["filePath"]).write_text("# Compressed", encoding="utf-8")
        return FakeProc()

    r = launcher.pack_project(reg, "alpha", compress=True, run=fake_run, desktop_dir=desktop)
    assert r["ok"] is True
    assert Path(r["file"]) == desktop / "Repomix" / "alpha-compressed.md"
    assert Path(r["shortcut"]) == desktop / "Copy alpha Context (Compressed).lnk"
    assert "(compressed)" in r["why"]


def test_pack_project_split_groups_by_feature_and_embeds_index(tmp_path):
    ws = make_ws(tmp_path)
    reg = make_reg(ws)
    desktop = tmp_path / "Desktop"

    def fake_run(cmd, **kwargs):
        if "--config" in cmd:
            cfg = json.loads(Path(cmd[cmd.index("--config") + 1]).read_text(encoding="utf-8"))
            out = Path(cfg["output"]["filePath"])
            out.write_text(
                "# File Summary\n\n# Files\n\n"
                "## File: package.json\n```json\n{}\n```\n\n"
                "## File: src/engine/calc.ts\n```ts\nexport const x = 1;\n```\n\n"
                "## File: tests/calc.test.ts\n```ts\nexpect(1).toBe(1);\n```\n",
                encoding="utf-8",
            )
        return type("P", (), {"returncode": 0, "stdout": "ok", "stderr": ""})()

    r = launcher.pack_project(reg, "alpha", split=True, run=fake_run, desktop_dir=desktop)
    assert r["ok"] is True
    names = [Path(f).name for f in r["files"]]
    assert names == ["root.md", "src-engine.md", "tests.md"]
    engine_text = Path(r["files"][1]).read_text(encoding="utf-8")
    assert "## Repomix Split Index (All Parts)" in engine_text
    assert "**root.md**" in engine_text and "**tests.md**" in engine_text
    assert Path(r["shortcut"]) == desktop / "alpha Parts.lnk"
    assert "3 part(s)" in r["why"]
    assert r["security"]["safe"] == ["root.md", "src-engine.md", "tests.md"]
    assert Path(r["report"]) == desktop / "Repomix" / "alpha-parts" / "00-SECURITY-REPORT.md"


def test_pack_project_split_flags_risk_and_review_parts_with_redaction(tmp_path):
    ws = make_ws(tmp_path)
    reg = make_reg(ws)
    desktop = tmp_path / "Desktop"
    fake_key = "AIza" + "SyDummyKey1234567890ABCDEF"

    def fake_run(cmd, **kwargs):
        if "--config" in cmd:
            cfg = json.loads(Path(cmd[cmd.index("--config") + 1]).read_text(encoding="utf-8"))
            out = Path(cfg["output"]["filePath"])
            out.write_text(
                "# File Summary\n\n# Files\n\n"
                f"## File: src/auth/keys.ts\n```ts\nconst k = \"{fake_key}\";\n```\n\n"
                "## File: src/utils/paths.ts\n```ts\nconst p = \"C:\\\\Users\\\\alice\\\\notes\";\n```\n\n"
                "## File: src/engine/math.ts\n```ts\nexport const add = (a: number, b: number) => a + b;\n```\n",
                encoding="utf-8",
            )
        return type("P", (), {"returncode": 0, "stdout": "ok", "stderr": ""})()

    r = launcher.pack_project(reg, "alpha", split=True, run=fake_run, desktop_dir=desktop)
    assert r["ok"] is True
    assert r["security"]["risk"] == ["src-auth.md"]
    assert r["security"]["review"] == ["src-utils.md"]
    assert r["security"]["safe"] == ["src-engine.md"]
    q_dir = desktop / "Repomix" / "alpha-parts" / "_QUARANTINE"
    assert (q_dir / "src-auth.md").is_file()
    assert (q_dir / "src-utils.md").is_file()
    assert not (desktop / "Repomix" / "alpha-parts" / "src-auth.md").exists()
    assert (desktop / "Repomix" / "alpha-parts" / "src-engine.md").is_file()
    report = Path(r["report"]).read_text(encoding="utf-8")
    assert fake_key not in report  # secret must be redacted
    assert "AIza…CDEF" in report
    assert "## SAFE Files" in report and "`src-engine.md`" in report


def test_pack_project_separates_test_hits_and_auto_redacts(tmp_path):
    ws = make_ws(tmp_path)
    reg = make_reg(ws)
    desktop = tmp_path / "Desktop"
    fake_key = "AIza" + "SyDummyKey1234567890ABCDEF"

    def fake_run(cmd, **kwargs):
        if "--config" in cmd:
            cfg = json.loads(Path(cmd[cmd.index("--config") + 1]).read_text(encoding="utf-8"))
            out = Path(cfg["output"]["filePath"])
            out.write_text(
                "# File Summary\n\n# Files\n\n"
                f"## File: src/auth/keys.ts\n```ts\nconst k = \"{fake_key}\";\n```\n\n"
                "## File: src/engine/__tests__/net.test.ts\n```ts\nconst ip = \"192.168.1.20\";\n```\n",
                encoding="utf-8",
            )
        return type("P", (), {"returncode": 0, "stdout": "ok", "stderr": ""})()

    # Without redact: test LAN IP goes to 'test' bucket, not 'review'
    r1 = launcher.pack_project(reg, "alpha", split=True, redact=False, run=fake_run, desktop_dir=desktop)
    assert r1["security"]["test"] == ["src-engine.md"]
    assert r1["security"]["review"] == []

    # With redact=True: secrets and LAN IPs are replaced in the generated .md files,
    # while the security report still records what was caught and redacted.
    r2 = launcher.pack_project(reg, "alpha", split=True, redact=True, run=fake_run, desktop_dir=desktop)
    assert r2["security"]["redacted"] >= 2
    assert r2["security"]["risk"] == ["src-auth.md"]
    assert r2["security"]["test"] == ["src-engine.md"]
    auth_md = (desktop / "Repomix" / "alpha-parts" / "_QUARANTINE" / "src-auth.md").read_text(encoding="utf-8")
    assert fake_key not in auth_md
    assert "[REDACTED_SECRET]" in auth_md
    eng_md = (desktop / "Repomix" / "alpha-parts" / "src-engine.md").read_text(encoding="utf-8")
    assert "192.168.1.20" not in eng_md
    assert "[REDACTED_PRIVATE_LAN_IP]" in eng_md
