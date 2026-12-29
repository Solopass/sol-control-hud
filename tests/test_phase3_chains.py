"""Tests for Phase 3: chain step timeline, rerun-from-step, and workstation event triggers."""
from datetime import datetime

from sol_control_hud.chains import chain_daemon, events_trigger
from sol_control_hud.chains.store import Store


def test_store_recent_runs_with_steps_and_rerun_from_step(tmp_path):
    st = Store(tmp_path / "runs.sqlite", auto_prune=False)
    try:
        rid = st.create_run("demo", {"x": 1}, source="demo.md")
        st.set_status(rid, "running")
        st.event(rid, "step_started", "outline", model="sol-fast")
        st.event(rid, "attempt", "outline", model="sol-fast", prompt_tokens=100, completion_tokens=50)
        st.save_output(rid, "outline", "Step 1 outline text")
        st.event(rid, "step_succeeded", "outline")

        st.event(rid, "step_started", "draft", model="sol-smart")
        st.save_output(rid, "draft", "Partial draft")
        st.event(rid, "step_failed", "draft", error="context exceeded")
        st.set_status(rid, "failed", error="context exceeded")

        runs = st.recent_runs_with_steps(workflow="demo", limit=5)
        assert len(runs) == 1
        steps = runs[0]["steps"]
        assert [s["name"] for s in steps] == ["outline", "draft"]
        assert steps[0]["status"] == "succeeded"
        assert steps[0]["completion_tokens"] == 50
        assert steps[1]["status"] == "failed"
        assert steps[1]["error"] == "context exceeded"

        # Running runs cannot be re-queued mid-flight
        st.set_status(rid, "running")
        blocked = st.prepare_rerun_from_step(rid, 1)
        assert blocked["ok"] is False and "running" in blocked["why"]

        st.set_status(rid, "failed", error="context exceeded")
        # Rerun from step 1 ("draft") keeps "outline" output and drops "draft"
        res = st.prepare_rerun_from_step(rid, 1)
        assert res["ok"] is True
        assert res["kept_steps"] == ["outline"]
        assert res["dropped_steps"] == ["draft"]
        saved = st.saved_outputs(rid)
        assert "outline" in saved and "draft" not in saved
        assert st.run(rid)["status"] == "queued"
    finally:
        st.close()


def test_parse_event_schedules_and_trigger_matching(tmp_path):
    s_wake = chain_daemon.parse_schedule("on wake")
    s_game = chain_daemon.parse_schedule("on after-game")
    s_ship = chain_daemon.parse_schedule("on repo-ship sol-control-hud")

    assert s_wake == {"kind": "event", "event": "wake", "target": ""}
    assert s_game == {"kind": "event", "event": "after-game", "target": ""}
    assert s_ship == {"kind": "event", "event": "repo-ship", "target": "sol-control-hud"}
    assert chain_daemon.next_occurrence(s_wake, datetime.now()) is None
    assert chain_daemon.last_occurrence(s_wake, datetime.now()) is None

    assert events_trigger.match_trigger(s_wake, {"kind": "wake", "detail": ""}) is True
    assert events_trigger.match_trigger(s_game, {"kind": "after-game", "detail": ""}) is True
    assert events_trigger.match_trigger(s_ship, {"kind": "repo-ship", "detail": "D:\\Workspace\\sol-control-hud"}) is True
    assert events_trigger.match_trigger(s_ship, {"kind": "repo-ship", "detail": "other-repo"}) is False

    # Cooldown deduplication
    last = {}
    assert events_trigger.should_fire("c1", last, 1000.0, cooldown_s=900.0) is True
    assert events_trigger.should_fire("c1", last, 1200.0, cooldown_s=900.0) is False
    assert events_trigger.should_fire("c1", last, 1901.0, cooldown_s=900.0) is True

    # Emit helper writes bounded jsonl
    tfile = tmp_path / "events-trigger.jsonl"
    assert events_trigger.emit_trigger("wake", "resumed", path=tfile, at=1234.0) is True
    assert tfile.exists()
