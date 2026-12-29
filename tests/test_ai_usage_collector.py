import datetime
import json
import pytest
from fastapi.testclient import TestClient

from sol_control_hud import hub
from sol_control_hud.data.collectors import ai_usage


def test_ai_usage_collector_missing_file(monkeypatch, tmp_path):
    monkeypatch.setattr(ai_usage, "SUMMARY_FILE", tmp_path / "nonexistent.json")
    res = ai_usage.get_ai_usage()
    assert res["available"] is False
    assert "not found" in res["why"]


def test_ai_usage_collector_with_data(monkeypatch, tmp_path):
    today_str = datetime.date.today().isoformat()
    summary_path = tmp_path / "summary.json"
    data = {
        "week_id": "2026-W45",
        "last_updated": f"{today_str} 17:30",
        "weekly_totals": {
            "total_turns": 500,
            "claude": {"exact_tokens": 1200000, "fresh_tokens": 200000, "estimated_cost_usd": 4.5, "turns": 150},
            "antigravity": {"estimated_tokens": 800000, "turns": 350},
            "gemini_app": {
                "turns": 42,
                "tool_calls": 310,
                "tools_by_name": {"view_file": 120, "run_command": 80},
                "tokens_available": False,
            },
        },
        "daily": {
            today_str: {
                "date": today_str,
                "providers": {
                    "claude": {
                        "turn_count": 40,
                        "input_tokens": 100,
                        "output_tokens": 5000,
                        "cache_read_tokens": 20000,
                        "thinking_tokens": 1200,
                        "tool_calls": 12,
                    },
                    "antigravity": {
                        "turn_count": 80,
                        "input_tokens": 200,
                        "output_tokens": 15000,
                        "tool_calls": 25,
                    },
                    "gemini_app": {
                        "turn_count": 9,
                        "tool_calls": 64,
                    },
                },
                "models": [{"model": "Gemini 3.8 Flash", "turns": 80}],
                "projects": ["sol-control-hud"],
            }
        },
    }
    summary_path.write_text(json.dumps(data), encoding="utf-8")
    monkeypatch.setattr(ai_usage, "SUMMARY_FILE", summary_path)

    res = ai_usage.get_ai_usage()
    assert res["available"] is True
    assert res["week_id"] == "2026-W45"
    assert res["weekly"]["claude_tokens"] == 1200000
    assert res["weekly"]["claude_fresh_tokens"] == 200000
    assert res["weekly"]["claude_estimated_cost_usd"] == 4.5
    assert res["weekly"]["gemini_app_turns"] == 42
    assert res["weekly"]["gemini_app_tool_calls"] == 310
    assert res["weekly"]["gemini_app_tools_by_name"] == {"view_file": 120, "run_command": 80}
    assert res["today"]["claude"]["turns"] == 40
    assert res["today"]["claude"]["cache_read_tokens"] == 20000
    assert res["today"]["antigravity"]["turns"] == 80
    assert res["today"]["gemini_app"]["turns"] == 9
    assert res["today"]["gemini_app"]["tool_calls"] == 64


def test_ai_usage_api_endpoint(monkeypatch, tmp_path):
    # Setup test hub
    monkeypatch.setattr(hub, "SETTINGS_FILE", tmp_path / "hub-settings.json")
    h = hub.Hub(dict(hub.DEFAULTS), True, False)
    h.collector = type("C", (), {"_sampler": type("S", (), {"latest": {}})(), "health_alert": ""})()
    h.ticker = type("T", (), {"user_hidden": False, "_is_hidden_for_fullscreen": False, "theme_name": "nordic-frost"})()
    h.guard = hub.LazyGuard(h.collector._sampler)

    # Mock collector data
    monkeypatch.setattr(ai_usage, "get_ai_usage", lambda: {"available": True, "week_id": "2026-W45", "today": {}, "weekly": {}})

    app = h.build_app()
    client = TestClient(app)
    r = client.get("/api/ai-usage")
    assert r.status_code == 200
    body = r.json()
    assert body["ok"] is True
    assert body["week_id"] == "2026-W45"


def test_primary_ai_usage_selects_active_provider():
    assert ai_usage.primary_ai_usage(None) is None
    assert ai_usage.primary_ai_usage({"available": False}) is None

    empty = ai_usage.primary_ai_usage({"available": True, "today": {"claude": {}, "antigravity": {}}})
    assert empty == {"provider": "none", "weekly": {}}

    now = datetime.datetime.fromisoformat("2026-11-28T17:00-05:00")
    ag_primary = ai_usage.primary_ai_usage({
        "available": True,
        "sunday": "2026-11-29",
        "today": {
            "claude": {"turns": 20, "output_tokens": 12000},
            "antigravity": {"turns": 85, "output_tokens": 45000, "input_tokens": 500000, "is_estimated": False},
        },
        "weekly": {"antigravity_turns": 100},
        "history": {"weeks": [
            {"period": "2026-11-16", "antigravity": {"output_tokens": 4000000}},
            {"period": "2026-11-23", "antigravity": {"output_tokens": 2200000}},
        ]},
    }, now=now)
    assert ag_primary["provider"] == "antigravity"
    assert ag_primary["turns"] == 85
    assert ag_primary["output_tokens"] == 45000
    assert ag_primary["weekly_pct_left"] == 50  # 2.2M / (4.0M * 1.1 = 4.4M) -> 50% left
    assert ag_primary["weekly_reset_hours"] == pytest.approx(31.0)

    claude_primary = ai_usage.primary_ai_usage({
        "available": True,
        "sunday": "2026-11-29",
        "today": {
            "claude": {"turns": 90, "output_tokens": 63723, "input_tokens": 200, "cache_write_tokens": 1000},
            "antigravity": {"turns": 15, "output_tokens": 8000, "is_estimated": False},
        },
        "windows": {"current": {"end": "2026-11-28T19:30-05:00"}},
        "insights": {"pace": {"window": {"level": "ok", "share_of_p90": 0.25}}},
    }, now=now)
    assert claude_primary["provider"] == "claude"
    assert claude_primary["turns"] == 90
    assert claude_primary["window_minutes_left"] == 150
    assert claude_primary["pace_high"] is False
    assert claude_primary["weekly_reset_hours"] == pytest.approx(31.0)


def test_usage_slide_only_shows_primary_provider():
    from sol_control_hud.data.snapshot import Snapshot, format_slides

    snap_ag = Snapshot(ai_usage={
        "available": True,
        "sunday": "2026-11-29",
        "today": {
            "claude": {"turns": 10, "output_tokens": 5000},
            "antigravity": {"turns": 120, "output_tokens": 82400, "input_tokens": 1200000, "is_estimated": False},
        },
        "history": {"weeks": [{"period": "2026-11-23", "antigravity": {"output_tokens": 2000000}}]},
    })
    slides_ag = {s["tag"]: s for s in format_slides(snap_ag)}
    assert "USAGE" in slides_ag
    assert "Antigravity" in slides_ag["USAGE"]["text"]
    assert "% left" in slides_ag["USAGE"]["text"]
    assert "rst " in slides_ag["USAGE"]["text"]
    assert "Claude" not in slides_ag["USAGE"]["text"]
    assert slides_ag["USAGE"]["level"] == "info"

    snap_cl = Snapshot(ai_usage={
        "available": True,
        "today": {
            "claude": {"turns": 100, "output_tokens": 64200},
            "antigravity": {"turns": 5, "output_tokens": 1000, "is_estimated": False},
        },
    })
    slides_cl = {s["tag"]: s for s in format_slides(snap_cl)}
    assert "Claude" in slides_cl["USAGE"]["text"]
    assert "Antigravity" not in slides_cl["USAGE"]["text"]
    assert slides_cl["USAGE"]["level"] == "info"

    snap_idle = Snapshot(ai_usage={"available": True, "today": {"claude": {}, "antigravity": {}}})
    slides_idle = {s["tag"]: s for s in format_slides(snap_idle)}
    assert slides_idle["USAGE"]["level"] == "quiet"
