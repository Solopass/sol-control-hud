"""Tests for Process Radar's 'My Work' filter (procfilter.py) and hub._top_processes_payload."""
from types import SimpleNamespace

from sol_control_hud import hub
from sol_control_hud.data.collectors import procfilter, procsnap


def test_classify_excludes_windows_browsers_and_games():
    assert procfilter.classify_metadata("svchost.exe", r"C:\Windows\System32\svchost.exe") == (False, "")
    assert procfilter.classify_metadata("brave.exe", r"C:\Program Files\BraveSoftware\Brave-Browser\Application\brave.exe") == (False, "")
    assert procfilter.classify_metadata("steam.exe", r"C:\Program Files (x86)\Steam\steam.exe") == (False, "")
    assert procfilter.classify_metadata("custom-game.exe", r"D:\SteamLibrary\steamapps\common\Game\custom-game.exe") == (False, "")
    assert procfilter.classify_metadata("powershell.exe", r"C:\Windows\System32\WindowsPowerShell\v1.0\powershell.exe", cwd=r"C:\Users\cohen") == (False, "")


def test_classify_includes_projects_apis_tools_and_wsl():
    ok, detail = procfilter.classify_metadata(
        "esbuild.exe",
        r"D:\Workspace\dnd-forge\node_modules\@esbuild\win32-x64\esbuild.exe",
    )
    assert ok is True and detail == "dnd-forge"

    ok, detail = procfilter.classify_metadata(
        "python.exe",
        r"D:\Workspace\nomorechats\.venv\Scripts\python.exe",
        cmdline=["python", "-m", "uvicorn", "app:app"],
    )
    assert ok is True and detail == "nomorechats"

    ok, detail = procfilter.classify_metadata(
        "powershell.exe",
        r"C:\Windows\System32\WindowsPowerShell\v1.0\powershell.exe",
        cmdline=["powershell.exe", "-File", r"D:\OBVLT\tools\sol-llm.ps1"],
    )
    assert ok is True and detail == "OBVLT"

    ok, detail = procfilter.classify_metadata("sol-watch.exe", r"D:\Workspace\sol-net\bin\sol-watch.exe")
    assert ok is True and detail == "sol-net"

    ok, detail = procfilter.classify_metadata("vmmemWSL", "vmmemWSL")
    assert ok is True and detail == "WSL"

    ok, _ = procfilter.classify_metadata("node.exe", r"C:\Program Files\nodejs\node.exe")
    assert ok is True


def test_parse_wsl_ps_filters_init_and_keeps_user_work():
    sample = "\n".join([
        "    1  0.0  1024 init             init",
        "   14  0.0  2048 systemd-journald systemd-journald",
        "  210  2.5 51200 python3          python3 -m uvicorn media_api:app --port 8080",
        "  315  0.1  8192 speedman         /home/jake/speedman/speedman",
    ])
    rows = procfilter.parse_wsl_ps(sample)
    assert [r["name"] for r in rows] == ["python3", "speedman"]
    assert all(r["where"] == "wsl" for r in rows)
    assert "uvicorn" in rows[0]["detail"]


def test_wsl_processes_never_runs_when_stopped():
    called = []
    out = procfilter.wsl_processes("Stopped", run=lambda *a, **kw: called.append(1))
    assert out == [] and called == []


def test_wsl_processes_uses_create_no_window(monkeypatch):
    import subprocess
    procfilter.reset_caches()
    seen_flags = []

    def fake_run(*a, **kw):
        seen_flags.append(kw.get("creationflags"))
        return SimpleNamespace(returncode=0, stdout="")

    procfilter.wsl_processes("Running", run=fake_run)
    assert seen_flags == [getattr(subprocess, "CREATE_NO_WINDOW", 0)]


def test_top_processes_payload_includes_all_my_procs(monkeypatch):
    procfilter.reset_caches()
    rows = [
        (4, "System", 10.0, 1000),
        (100, "svchost.exe", 5.0, 40 * 1024 * 1024),
        (101, "brave.exe", 8.0, 500 * 1024 * 1024),
        *[(200 + i, "python.exe", 1.0, 20 * 1024 * 1024) for i in range(8)],
    ]
    monkeypatch.setattr(procsnap, "snapshot", lambda: rows)
    monkeypatch.setattr(procfilter, "_inspect_pid", lambda pid, name: (True, "sol-control-hud") if name == "python.exe" else (False, ""))
    h = hub.Hub.__new__(hub.Hub)
    h.collectors = {"gpu": SimpleNamespace(get=lambda: {"pid_chips": {}}), "wsl": SimpleNamespace(get=lambda: {"state": "Stopped"})}
    payload = h._top_processes_payload()
    assert len(payload["top_cpu"]) == 6
    assert len(payload["my_procs"]) == 8
    assert all(p["name"] == "python.exe" and p["detail"] == "sol-control-hud" for p in payload["my_procs"])
