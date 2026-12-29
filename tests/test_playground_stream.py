"""Tests for Phase 2.2: SSE streaming multi-turn Quick AI Console endpoint."""
import json
from types import SimpleNamespace
from unittest.mock import patch

from fastapi.testclient import TestClient

from sol_control_hud import hub


def _parse_sse(raw: str) -> list[dict]:
    events = []
    for block in raw.split("\n\n"):
        for line in block.splitlines():
            if line.startswith("data: "):
                events.append(json.loads(line[6:]))
    return events


def test_playground_stream_emits_ordered_events_and_blocks_cloud_context(tmp_path, monkeypatch):
    monkeypatch.setattr(hub, "SETTINGS_FILE", tmp_path / "hub-settings.json")
    h = hub.Hub(dict(hub.DEFAULTS), True, False)
    h.collector = SimpleNamespace(_sampler=None)
    h.guard = None
    with patch("sol_control_hud.views.web.app.build_collectors", return_value={}):
        client = TestClient(h.build_app())

    headers = {"x-sol-control": "1"}
    # 1. Cloud model never receives local context
    with patch("sol_control_hud.gemini_solver.get_api_key", return_value="fake-key"), \
         patch("sol_control_hud.gemini_solver.chat_text_model", return_value=("Cloud reply", "gemini-3.8-flash")), \
         patch("sol_control_hud.chains.index_tools.search", side_effect=AssertionError("must not search local index for cloud model")):
        resp = client.post("/api/playground/stream", headers=headers, json={
            "model": "gemini-3.8-flash",
            "messages": [{"role": "user", "content": "hello"}],
            "use_context": True,
        })
    assert resp.status_code == 200
    evs = _parse_sse(resp.text)
    assert evs[0]["type"] == "context" and evs[0]["context_skipped"] is True
    assert evs[1]["type"] == "token" and evs[1]["delta"] == "Cloud reply"
    assert evs[-1]["type"] == "done"

    # 2. Local model streams thought -> token -> done
    class _FakeRouter:
        def __init__(self, timeout=300.0):
            pass

        def __enter__(self):
            return self

        def __exit__(self, *a):
            pass

        def chat(self, model, messages, max_tokens=2048, temperature=None, task=None):
            return SimpleNamespace(content="Local answer", thinking="Step 1", prompt_tokens=10, completion_tokens=5)

    with patch("sol_control_hud.chains.router.RouterClient", _FakeRouter), \
         patch("sol_control_hud.chains.gpulock.gpu_lock") as lock_mock:
        lock_mock.return_value.__enter__.return_value = None
        lock_mock.return_value.__exit__.return_value = None
        resp = client.post("/api/playground/stream", headers=headers, json={
            "model": "sol-fast",
            "messages": [
                {"role": "user", "content": "hi"},
                {"role": "assistant", "content": "hey"},
                {"role": "user", "content": "explain"},
            ],
            "use_context": False,
        })
    assert resp.status_code == 200
    evs = _parse_sse(resp.text)
    types = [e["type"] for e in evs]
    assert types == ["context", "thought", "token", "done"]
    assert evs[1]["delta"] == "Step 1"
    assert evs[2]["delta"] == "Local answer"
