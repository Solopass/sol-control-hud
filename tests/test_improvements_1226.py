"""Regression tests for reliability fixes and new dashboard endpoints (2026-12-26)."""
from __future__ import annotations

import json
import subprocess
import urllib.error
from pathlib import Path
from unittest.mock import patch

from sol_control_hud import hub, notify
from sol_control_hud.data.collectors import network, projects
from sol_control_hud.views.web.app import Cached


def test_cached_stats_records_timing():
    c = Cached(lambda: {"ok": True}, ttl=0)
    assert c.stats()["runs"] == 0
    assert c.get() == {"ok": True}
    st = c.stats()
    assert st["runs"] == 1
    assert st["last_ms"] >= 0.0
    assert st["max_ms"] >= st["last_ms"]
    assert st["total_ms"] >= st["last_ms"]


def test_autostart_handles_subprocess_timeout():
    h = hub.Hub.__new__(hub.Hub)
    h.autostart_results = {}
    with patch.object(projects, "load_registry", return_value={"projects": {}, "media": {}}), \
         patch.object(h, "_refresh_launchpad"), \
         patch.object(h, "projects_payload", side_effect=subprocess.TimeoutExpired(["git"], 15)), \
         patch.object(hub, "_swallowed") as sw:
        h._autostart(0.0)
    sw.assert_called_once_with("hub.autostart")


def test_projects_cached_git_catches_subprocess_error(tmp_path: Path):
    repo = tmp_path / "slow-repo"
    (repo / ".git").mkdir(parents=True)
    with patch.object(projects, "_git_info", side_effect=subprocess.TimeoutExpired(["git"], 15)):
        res = projects.cached_git(repo)
    assert res is None


def test_deck_json_backoff_circuit_breaker():
    network._reset_deck_backoff()
    calls = 0

    def fail_open(*_a, **_kw):
        nonlocal calls
        calls += 1
        raise urllib.error.URLError("connection refused")

    with patch("urllib.request.urlopen", side_effect=fail_open):
        assert network._deck_json("/api/pihole/stats") is None
        assert calls == 1
        # Second call skips HTTP while backoff is active
        assert network._deck_json("/api/pihole/stats") is None
        assert calls == 1
        # force=True bypasses backoff (user-triggered actions)
        assert network._deck_json("/api/pihole/toggle", {"action": "enable"}, force=True) is None
        assert calls == 2
    network._reset_deck_backoff()


def test_top_recent_dirs_finds_recent_and_skips_system(tmp_path: Path):
    (tmp_path / "$Recycle.Bin").mkdir()
    recent = tmp_path / "Downloads"
    recent.mkdir()
    (recent / "bigfile.iso").write_bytes(b"x")
    found = notify.top_recent_dirs(str(tmp_path), max_age_s=3600.0, limit=3)
    assert any("Downloads" in x for x in found)
    assert all("$Recycle.Bin" not in x for x in found)


def test_hygiene_summary_endpoint(tmp_path: Path, monkeypatch):
    from fastapi.testclient import TestClient
    from sol_control_hud import hub_web

    monkeypatch.setattr(hub, "DATA_DIR", tmp_path)
    h = hub.Hub.__new__(hub.Hub)
    h.url = "http://127.0.0.1:7900"
    h.port = 7900
    h.collector = type("C", (), {"_sampler": type("S", (), {"latest": {}, "last_util": {}})()})()
    h.guard = type("G", (), {"loop": None})()
    h._health_logs = type("L", (), {"get": lambda self: {"restarts": {}, "errors": [], "handled": {}}})()
    h.last_web = 0.0
    h.projects_payload = lambda: {"projects": []}
    h.media_payload = lambda: {"tiles": []}
    h.deck_services_payload = lambda: {"services": []}
    h._top_processes_payload = lambda: {"procs": []}
    app = hub_web.build_app(h)
    client = TestClient(app)

    assert client.get("/api/hygiene-summary").json()["ok"] is False

    (tmp_path / "hygiene-latest.json").write_text(json.dumps({
        "generated_at": "2026-12-26T20:00:00",
        "score": 96,
        "grade": "A",
        "dirty": [{"repo": "demo", "count": 2}],
        "ahead": [],
        "behind": [],
    }), encoding="utf-8")
    r = client.get("/api/hygiene-summary").json()
    assert r["ok"] is True
    assert r["grade"] == "A"
    assert r["score"] == 96
    assert r["dirty"] == [{"repo": "demo", "count": 2}]
