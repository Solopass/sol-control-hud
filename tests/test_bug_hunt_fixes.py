"""Regression tests for bugs found during code review (2026-12-19)."""
from __future__ import annotations

import json
import os
import threading
from pathlib import Path

import httpx
from fastapi.testclient import TestClient

from sol_control_hud import hub, launcher
from sol_control_hud.chains import fix_tools, router
from sol_control_hud.data.collectors import ai_ops
from sol_control_hud.data.snapshot import Snapshot


def _make_hub(tmp_path: Path, monkeypatch) -> tuple[hub.Hub, TestClient]:
    monkeypatch.setattr(hub, "SETTINGS_FILE", tmp_path / "hub-settings.json")
    h = hub.Hub(dict(hub.DEFAULTS), True, False)
    h.collector = type("C", (), {
        "snap": Snapshot(sampled_at=100.0),
        "_sampler": type("S", (), {"latest": {"available": True, "engines": {}}, "last_util": []})(),
        "get_snapshot": lambda self: self.snap,
    })()
    h.ticker = type("T", (), {"user_hidden": False, "_is_hidden_for_fullscreen": False, "theme_name": "cyber-cyan"})()
    h.guard = hub.LazyGuard(h.collector._sampler)
    return h, TestClient(h.build_app())


def test_redact_preserves_code_while_redacting_sensitive_values():
    sample = (
        "# title\n\n# Files (in this part)\n\n"
        "## File: app.py\n"
        "eval(user_expr)\n"
        "exec(code_str)\n"
        "os.system('echo hi')\n"
        "email = 'alice@example.com'\n"
        "ip = '192.168.1.42'\n"
        "home = 'C:\\\\Users\\\\alice\\\\secret'\n"
    )
    out, count = launcher._redact_markdown_content(sample)
    assert count == 3
    assert "eval(user_expr)" in out
    assert "exec(code_str)" in out
    assert "os.system('echo hi')" in out
    assert "[REDACTED_EMAIL_ADDRESS]" in out
    assert "[REDACTED_PRIVATE_LAN_IP]" in out
    assert "[REDACTED_USER_HOME_PATH]" in out


def test_router_client_context_manager_closes_only_owned_http():
    rc = router.RouterClient(registry={})
    assert rc._owns_http is True
    with rc as inside:
        assert inside is rc
    assert rc.http.is_closed

    shared = httpx.Client()
    try:
        rc2 = router.RouterClient(registry={}, http=shared)
        assert rc2._owns_http is False
        with rc2:
            pass
        assert not shared.is_closed
    finally:
        shared.close()


def test_router_chat_preserves_aborted_phase(tmp_path, monkeypatch):
    published: list[dict] = []
    abort_flag = tmp_path / "abort.flag"
    abort_flag.write_text("1", encoding="utf-8")

    monkeypatch.setattr(router, "ABORT_FLAG", abort_flag)
    monkeypatch.setattr(ai_ops, "write_live_thought", lambda data, *a, **k: published.append(dict(data)))

    class AbortStream(httpx.SyncByteStream):
        def __iter__(self):
            yield b'data: {"choices":[{"delta":{"reasoning_content":"think"}}]}\n\n'

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/models":
            return httpx.Response(200, json={"data": [{"id": "sol-fast", "status": {"value": "loaded"}}]})
        return httpx.Response(200, stream=AbortStream())

    client = httpx.Client(transport=httpx.MockTransport(handler))
    try:
        with router.RouterClient(registry={}, http=client) as rc:
            try:
                rc.chat("sol-fast", [{"role": "user", "content": "hi"}])
                raise AssertionError("expected Cancelled")
            except Exception as exc:
                assert exc.__class__.__name__ == "Cancelled"
    finally:
        client.close()

    assert published[-1]["active"] is False
    assert published[-1]["phase"] == "aborted"


def test_router_chat_preserves_error_phase(monkeypatch):
    published: list[dict] = []
    monkeypatch.setattr(ai_ops, "write_live_thought", lambda data, *a, **k: published.append(dict(data)))

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/models":
            return httpx.Response(200, json={"data": [{"id": "sol-fast", "status": {"value": "loaded"}}]})
        return httpx.Response(500, text="boom")

    client = httpx.Client(transport=httpx.MockTransport(handler))
    try:
        with router.RouterClient(registry={}, http=client) as rc:
            try:
                rc.chat("sol-fast", [{"role": "user", "content": "hi"}])
                raise AssertionError("expected LLMError")
            except Exception as exc:
                assert exc.__class__.__name__ == "LLMError"
    finally:
        client.close()

    assert published[-1]["active"] is False
    assert published[-1]["phase"] == "error"


def test_playground_rejects_bad_numeric_params(tmp_path, monkeypatch):
    _, client = _make_hub(tmp_path, monkeypatch)
    headers = {"x-sol-control": "1"}
    r1 = client.post("/api/playground", json={"prompt": "hi", "temperature": "nope"}, headers=headers)
    assert r1.status_code == 200
    assert r1.json() == {"ok": False, "why": "Invalid temperature or max_tokens"}

    r2 = client.post("/api/playground", json={"prompt": "hi", "max_tokens": "abc"}, headers=headers)
    assert r2.status_code == 200
    assert r2.json() == {"ok": False, "why": "Invalid temperature or max_tokens"}


def test_notes_list_uses_dict_count_for_stale_notes(tmp_path, monkeypatch):
    from sol_control_hud.chains import file_tools
    from sol_control_hud.data.collectors import notes

    seen_args: list[dict] = []
    monkeypatch.setattr(notes, "list_notes", lambda **k: [])

    def fake_scan(args):
        seen_args.append(args)
        return {"notes": [{"name": "a.md"}, {"name": "b.md"}, {"name": "c.md"}], "count": 3}

    monkeypatch.setattr(file_tools, "scan_stale_notes", fake_scan)
    _, client = _make_hub(tmp_path, monkeypatch)
    res = client.get("/api/notes?vault=OBVLT").json()
    assert res["ok"] is True
    assert res["stale_count"] == 3
    assert seen_args[0]["days"] == 30


def test_parse_summary_marks_all_failed_runs_as_having_summary():
    py_res = fix_tools.parse_summary("2 failed in 0.45s\n", stack="pytest")
    assert py_res["has_summary"] is True
    assert py_res["failed"] == 2

    bun_res = fix_tools.parse_summary(" 0 pass\n 3 fail\n", stack="bun")
    assert bun_res["has_summary"] is True
    assert bun_res["failed"] == 3


def test_write_live_thought_leaves_no_tmp_file(tmp_path):
    target = tmp_path / "live_thought.json"
    ai_ops.write_live_thought({"active": True, "phase": "thinking"}, path=target)
    assert json.loads(target.read_text(encoding="utf-8"))["phase"] == "thinking"
    leftover = [p.name for p in tmp_path.glob("*.tmp")]
    assert leftover == []
    expected_tmp = f"{target.stem}.{os.getpid()}.{threading.get_ident()}.tmp"
    assert not (tmp_path / expected_tmp).exists()
