"""Tests for Phase 4.1: typed action registry."""
import pytest

from sol_control_hud.action_registry import ActionRegistry


def test_action_registry_duplicate_detection_and_catalog():
    reg = ActionRegistry()

    @reg.register("demo_ping", category="system", description="Ping check")
    def _ping(hub, target="", body=None):
        return {"ok": True, "target": target}

    assert reg.has("demo_ping")
    assert reg.catalog() == [{
        "name": "demo_ping",
        "category": "system",
        "description": "Ping check",
        "schema": None,
    }]

    with pytest.raises(ValueError, match="Duplicate"):
        @reg.register("demo_ping")
        def _dup(hub, target="", body=None):
            return {"ok": True}


def test_action_registry_schema_validation():
    reg = ActionRegistry()

    @reg.register(
        "snooze_test",
        category="alerts",
        description="Snooze alert kind",
        schema={"kind": {"type": str, "required": True}, "minutes": {"type": int, "required": False}},
    )
    def _snooze(hub, target="", body=None):
        return {"ok": True, "kind": body["kind"], "minutes": body.get("minutes", 60)}

    bad_missing = reg.dispatch("snooze_test", None, body={})
    assert bad_missing["ok"] is False and "kind" in bad_missing["why"]

    bad_type = reg.dispatch("snooze_test", None, body={"kind": "vram", "minutes": "sixty"})
    assert bad_type["ok"] is False and "minutes" in bad_type["why"]

    bad_bool = reg.dispatch("snooze_test", None, body={"kind": "vram", "minutes": True})
    assert bad_bool["ok"] is False and "minutes" in bad_bool["why"]

    good = reg.dispatch("snooze_test", None, body={"kind": "vram", "minutes": 30})
    assert good == {"ok": True, "kind": "vram", "minutes": 30}

    assert reg.dispatch("unknown_action", None) is None
