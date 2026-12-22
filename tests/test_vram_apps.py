from pathlib import Path

from sol_control_hud import vram_apps


def test_state_and_toggle_roundtrip(tmp_path: Path):
    sf = tmp_path / "vram-closed-apps.json"
    st = vram_apps.load_state(sf)
    assert st == {"relaunch_on_done": False, "closed": []}

    r = vram_apps.set_relaunch_toggle(True, path=sf)
    assert r["ok"] is True
    assert r["relaunch_on_done"] is True
    assert vram_apps.load_state(sf)["relaunch_on_done"] is True

    r2 = vram_apps.set_relaunch_toggle(False, path=sf)
    assert r2["relaunch_on_done"] is False


def test_status_reports_starter_apps(tmp_path: Path, monkeypatch):
    sf = tmp_path / "vram-closed-apps.json"
    monkeypatch.setattr(vram_apps, "_find_procs", lambda app_id: [])
    res = vram_apps.status(
        vram_processes=[
            {"name": "handy", "dedicated_gb": 0.8},
            {"name": "steamwebhelper", "dedicated_gb": 0.4},
            {"name": "Grok Bot", "dedicated_gb": 0.3},
        ],
        path=sf,
    )
    ids = [a["id"] for a in res["apps"]]
    assert ids == ["handy", "steam", "grok-bot"]
    assert res["relaunch_on_done"] is False
    by_id = {a["id"]: a for a in res["apps"]}
    assert by_id["handy"]["mb"] == 819
    assert by_id["steam"]["mb"] == 410
    assert by_id["grok-bot"]["mb"] == 307


def test_close_apps_not_running_returns_ok(tmp_path: Path, monkeypatch):
    sf = tmp_path / "vram-closed-apps.json"
    monkeypatch.setattr(vram_apps, "_find_procs", lambda app_id: [])
    res = vram_apps.close_apps(["handy", "steam"], path=sf)
    assert res["ok"] is True
    assert res["closed"] == []


def test_relaunch_empty_returns_ok(tmp_path: Path):
    sf = tmp_path / "vram-closed-apps.json"
    res = vram_apps.relaunch_apps(path=sf)
    assert res["ok"] is True
    assert res["relaunched"] == []


def test_status_combines_exe_and_stem_without_dropping(tmp_path: Path, monkeypatch):
    sf = tmp_path / "vram-closed-apps.json"
    monkeypatch.setattr(vram_apps, "_find_procs", lambda app_id: [])
    res = vram_apps.status(
        vram_processes=[
            {"name": "steam.exe", "dedicated_gb": 0.25},
            {"name": "steam", "dedicated_gb": 0.25},
            {"name": "steamwebhelper", "dedicated_gb": 0.5},
        ],
        path=sf,
    )
    by_id = {a["id"]: a for a in res["apps"]}
    assert by_id["steam"]["mb"] == 1024


def test_relaunch_reports_missing_executable(tmp_path: Path):
    sf = tmp_path / "vram-closed-apps.json"
    vram_apps.save_state(
        {"relaunch_on_done": False, "closed": [{"id": "unknown-app", "label": "MissingApp", "path": str(tmp_path / "nope.exe"), "args": []}]},
        path=sf,
    )
    res = vram_apps.relaunch_apps(path=sf)
    assert res["ok"] is False
    assert res["relaunched"] == []
    assert "MissingApp" in res["why"]
    assert vram_apps.load_state(sf)["closed"] == []
