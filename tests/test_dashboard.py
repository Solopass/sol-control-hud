"""Phase 3 dashboard: who may press its buttons, what it gets pushed, the history and activity feed behind it."""
import json
import time

import pytest
from fastapi.testclient import TestClient

from sol_control_hud import hub
from sol_control_hud.data.snapshot import Snapshot
from sol_control_hud.views.web import feed
from sol_control_hud.views.web.app import Cached

OURS = {"X-SOL-Control": "1"}


class FakeCollector:
    def __init__(self):
        self.snap = Snapshot(ai_state="loaded", ai_model="sol-fast", gpu_load=40.0, vram_used_gb=9.5,
                             vram_total_gb=16.0, ram_used_gb=30.0, cpu_percent=12.0, gpu_temp=60, sampled_at=100.0)
        self._sampler = type("S", (), {"latest": {"available": True, "engines": {"3D": 40.0}}})()

    def get_snapshot(self):
        return self.snap


@pytest.fixture
def app_hub(tmp_path, monkeypatch):
    monkeypatch.setattr(hub, "SETTINGS_FILE", tmp_path / "hub-settings.json")
    h = hub.Hub(dict(hub.DEFAULTS), True, False)
    h.collector = FakeCollector()
    h.ticker = type("T", (), {"user_hidden": False, "_is_hidden_for_fullscreen": False, "theme_name": "nordic-frost"})()
    h.guard = hub.LazyGuard(h.collector._sampler)
    app = h.build_app()
    fixed = {"llama_swap": {"up": True, "running": [{"model": "sol-fast", "state": "loaded"}]},
             "wsl": {"available": True, "state": "Stopped"}, "stability": {"available": True, "since": "2026-09-25T20:35:15"},
             "vram": {"available": False}, "away": {"mode": "desk", "queued": [], "running": []},
             "chains": {"running": None, "pending": [], "scheduled": []}, "activity": []}
    for k, v in fixed.items():
        h.collectors[k] = Cached(lambda v=v: v, 999)
    return h, TestClient(app)


def test_only_our_page_can_press_buttons(app_hub):
    h, c = app_hub
    assert c.post("/api/action", json={"action": "open", "target": "RUN"}).status_code == 403          # no header
    evil = {**OURS, "Origin": "https://evil.example"}
    assert c.post("/api/action", json={"action": "open", "target": "RUN"}, headers=evil).status_code == 403
    ok = c.post("/api/action", json={"action": "open", "target": "RUN"}, headers={**OURS, "Origin": h.url})
    assert ok.json() == {"ok": True} and h.cmds.get_nowait() == ("open", "RUN")
    bad = c.post("/api/action", json={"action": "open", "target": "C:\\Windows"}, headers=OURS).json()
    assert bad["ok"] is False                                             # only the ticker's own targets
    assert c.post("/api/action", json={"action": "rm -rf"}, headers=OURS).json()["ok"] is False


def test_stop_ai_only_while_away(app_hub, tmp_path, monkeypatch):
    h, c = app_hub
    llm = tmp_path / "llm"; llm.mkdir()
    monkeypatch.setenv("SOL_LLM_DIR", str(llm))
    monkeypatch.setattr(hub, "Path", lambda p: llm if "Cache" in str(p) else __import__("pathlib").Path(p))
    (llm / "state.json").write_text(json.dumps({"mode": "desk"}))
    assert c.post("/api/action", json={"action": "stop_ai"}, headers=OURS).json()["ok"] is False
    (llm / "state.json").write_text(json.dumps({"mode": "away"}))
    assert c.post("/api/action", json={"action": "stop_ai"}, headers=OURS).json()["ok"] is True
    assert (llm / "away-stop.flag").exists()                             # the same safe path as the Away panel


def test_the_pushed_message_has_everything_the_page_draws(app_hub):
    h, c = app_hub
    h.history.add(h.collector.snap)
    p = h.dashboard_payload()
    assert "rows" not in p                                                  # unused by the page: not sent
    for key in ("snapshot", "attention", "slides", "views", "gpu", "vram_guard", "router", "wsl", "stability",
                "away", "chains", "activity", "point"):
        assert key in p, key
    assert p["views"]["theme"] == "nordic-frost" and p["point"]["gpu"] == 40.0
    json.dumps(p, default=str)
    meta = c.get("/api/meta").json()
    assert "nordic-frost" in meta["themes"] and meta["theme"] == "nordic-frost"
    assert c.get("/static/app.js").status_code == 200 and c.get("/static/app.css").status_code == 200
    page = c.get("/").text
    for part in ("c-gpu", "c-vram", "c-ai", "c-chains", "c-awayq", "c-system", "c-disks", "c-stab", "c-svc", "c-work", "c-activity"):
        assert f'id="{part}"' in page, part


def test_history_keeps_an_hour_and_thins_for_the_charts():
    hist = feed.History(seconds=3600)
    for i in range(2000):
        assert hist.add(Snapshot(gpu_load=float(i % 100), sampled_at=1000.0 + i * 2))
    assert not hist.add(Snapshot(sampled_at=1000.0 + 1999 * 2))          # the same sample twice: ignored
    t = [p[0] for p in hist.points]
    assert t[-1] - t[0] <= 3600                                           # older points dropped
    out = hist.export(max_points=300)
    assert len(out["t"]) == 300 and out["t"][-1] == t[-1] and set(out) == {"t", *feed.SERIES}
    assert hist.latest()["t"] == t[-1]


def test_activity_feed_merges_away_and_chain_events(tmp_path):
    away = tmp_path / "away.jsonl"
    away.write_text("\n".join(json.dumps(e) for e in [
        {"time": "2026-09-26T02:57:25", "event": "away-start", "model": "sol-away-27b"},
        {"time": "2026-09-26T03:14:10", "event": "job-done", "job": "hard-evals"},
        {"time": "2026-09-26T12:24:02", "event": "job-requeued", "job": "evals", "why": "stopped by you"}]) + "\n")
    chains = tmp_path / "chains.log"
    chains.write_text("2026-09-26T12:24:05 start Code review.md (status: queued, lane away)\n"
                      "2026-09-26T12:28:05 Code review.md: run 15 cancelled: cancelled by user\n")
    items = feed.activity(away, chains)
    assert [i["text"] for i in items] == [
        "chain Code review: cancelled", "chain Code review started", "job back in the queue: evals (stopped by you)",
        "job done: hard-evals", "Away started: sol-away-27b"]
    assert items[-2]["color"] == feed.GREEN and items[0]["color"] == feed.AMBER


def test_away_info_reads_state_progress_and_queue(tmp_path):
    llm, q = tmp_path / "llm", tmp_path / "q"
    (q / "running").mkdir(parents=True); llm.mkdir()
    (llm / "state.json").write_text(json.dumps({"mode": "away", "until": "2026-09-26T12:57:23", "present": True}))
    (llm / "progress.json").write_text(json.dumps({"state": "running", "job": "evals", "done": 3, "total": 15}))
    (q / "pick.json").write_text("{}"); (q / "running" / "evals.json").write_text("{}")
    a = feed.away_info(llm, q)
    assert a["mode"] == "away" and a["present"] and a["queued"] == ["pick"] and a["running"] == ["evals"]
    assert a["progress"]["done"] == 3


def test_stream_takes_no_parameters(app_hub):
    # 09-26: `Request` imported inside a function + postponed annotations -> FastAPI saw a required query parameter
    # and every stream request got 422 (the page sat on "connecting…")
    h, c = app_hub
    route = next(r for r in c.app.routes if getattr(r, "path", "") == "/api/stream")
    assert not route.dependant.query_params and not route.dependant.body_params


def test_page_files_are_revalidated(app_hub):
    h, c = app_hub
    assert c.get("/static/app.js").headers["cache-control"] == "no-cache"
    assert c.get("/").headers["cache-control"] == "no-store"


def test_stream_sends_everything_once_then_only_changes():
    from sol_control_hud.hub import stream_message
    p1 = {"snapshot": {"gpu_load": 10.0, "ai_model": "sol-fast", "sampled_at": 1.0}, "views": {"ticker": True}, "chains": {"a": 1}}
    msg, st = stream_message(None, p1)
    assert msg == {"full": p1}
    p2 = {"snapshot": {"gpu_load": 12.0, "ai_model": "sol-fast", "sampled_at": 3.0}, "views": {"ticker": True}, "chains": {"a": 2}}
    msg, st = stream_message(st, p2)
    assert msg == {"patch": {"chains": {"a": 2}}, "snap": {"gpu_load": 12.0, "sampled_at": 3.0}}   # not ai_model, not views
    msg, st = stream_message(st, p2)
    assert msg == {}                                                        # nothing changed: an empty heartbeat


def test_activity_feed_includes_doctor_and_tasks(tmp_path):
    away = tmp_path / "away.jsonl"
    away.write_text("")
    chains = tmp_path / "chains.log"
    chains.write_text("")
    doctor = tmp_path / "doctor.log"
    doctor.write_text("2026-10-23T12:00:05 exit=1 -> D:\\reports\\doctor\\2026-10-23.json\n")
    tasks = tmp_path / "tasks.json"
    tasks.write_text(json.dumps({"active": {"task": "Daily Doctor", "desc": "Health check", "started": "2026-10-23T12:00:01"}}))
    items = feed.activity(away, chains, doctor_log=doctor, tasks_file=tasks)
    assert len(items) == 2
    assert any("task: Daily Doctor (Health check) running" in i["text"] for i in items)
    assert any("doctor: stability check warnings (exit 1)" in i["text"] for i in items)


def test_quickbar_and_doctor_api(app_hub):
    h, c = app_hub
    page = c.get("/").text
    assert 'id="quickbar"' in page and 'id="qbPresets"' in page and 'id="qbCats"' in page and 'id="doctorModal"' in page
    doc = c.get("/api/doctor").json()
    assert doc["ok"] is True and isinstance(doc["checks"], list) and doc["checks"]


def test_overhaul_cards_and_apis(app_hub):
    h, c = app_hub
    page = c.get("/").text
    assert 'id="c-playground"' in page
    assert 'id="c-procs"' in page
    assert 'id="c-media-ctl"' in page

    # Verify top-processes returns ok and expected lists
    procs = c.get("/api/top-processes").json()
    assert procs["ok"] is True
    assert "top_cpu" in procs and "top_mem" in procs and "top_gpu" in procs

    # Verify media-session API returns ok and menu
    sess = c.get("/api/media-session").json()
    assert sess["ok"] is True
    assert "menu" in sess and "target" in sess

    # Verify playground validation
    pg_err = c.post("/api/playground", json={"prompt": ""}, headers={"x-sol-control": "1"}).json()
    assert pg_err["ok"] is False

    # Verify kill_process safety block
    kill_sys = c.post("/api/action", json={"action": "kill_process", "target": "4"}, headers={"x-sol-control": "1"}).json()
    assert kill_sys["ok"] is False
    assert "cannot kill system or HUD process" in kill_sys["why"]

    # Verify search API
    s_res = c.get("/api/search?q=test&k=2").json()
    assert s_res["ok"] is True
    assert "hits" in s_res


def _pg(c, **body):
    return c.post("/api/playground", json=body, headers={"x-sol-control": "1"}).json()


def test_playground_cloud_model_never_gets_local_context(app_hub, monkeypatch):
    from sol_control_hud import gemini_solver
    from sol_control_hud.chains import index_tools
    h, c = app_hub
    searched, sent = [], []
    monkeypatch.setattr(index_tools, "search", lambda *a, **k: searched.append(a) or [])
    monkeypatch.setattr(gemini_solver, "get_api_key", lambda *a, **k: "fake")
    monkeypatch.setattr(gemini_solver, "chat_text_model", lambda prompt, **k: (sent.append(prompt) or "hi", "gemini-3.6-flash"))
    r = _pg(c, model="gemini-3.8-flash", prompt="my private question", use_context=True)
    assert r["ok"] is True and r["text"] == "hi" and r["model"] == "gemini-3.6-flash"   # the model that answered
    assert searched == []
    assert sent == ["my private question"]
    assert r["context_skipped"] is True and "cloud" in r["context_note"]
    assert r["citations"] == []


def test_playground_gemini_without_key_says_so(app_hub, monkeypatch):
    from sol_control_hud import gemini_solver
    h, c = app_hub
    monkeypatch.setattr(gemini_solver, "get_api_key", lambda *a, **k: None)
    monkeypatch.setattr(gemini_solver, "chat_text_model", lambda *a, **k: pytest.fail("no key: no call"))
    assert _pg(c, model="gemini-3.8-flash", prompt="hi") == {"ok": False, "why": "no Gemini API key set"}


def test_playground_gemini_error_never_shows_the_key(app_hub, monkeypatch):
    from sol_control_hud import gemini_solver
    h, c = app_hub
    monkeypatch.setattr(gemini_solver, "get_api_key", lambda *a, **k: "SECRETKEY123")

    def boom(*a, **k):
        raise gemini_solver.GeminiError("failed for https://x/y?key=SECRETKEY123 with SECRETKEY123")
    monkeypatch.setattr(gemini_solver, "chat_text_model", boom)
    r = _pg(c, model="gemini-3.8-flash", prompt="hi")
    assert r["ok"] is False and "SECRETKEY123" not in json.dumps(r)


def _fake_router(monkeypatch, seen):
    from sol_control_hud.chains import router
    from sol_control_hud.chains.llm import ChatResult

    def fake_chat(self, model, messages, **kw):
        seen.append({"model": model, "messages": messages, **kw})
        return ChatResult(content="ok", finish_reason="stop", completion_tokens=1, thinking="hm", model=model)
    monkeypatch.setattr(router.RouterClient, "__init__", lambda self, *a, **k: None)
    monkeypatch.setattr(router.RouterClient, "chat", fake_chat)


def test_playground_local_model_streams_through_the_live_thought_client(app_hub, monkeypatch):
    # The console goes through RouterClient.chat (streaming), the call that feeds the Live AI Thinking card
    h, c = app_hub
    seen = []
    _fake_router(monkeypatch, seen)
    r = _pg(c, model="sol-smart", prompt="why", use_context=False)
    assert r["ok"] is True and r["text"] == "ok" and r["thought"] == "hm"
    assert r["usage"] == {"completion_tokens": 1}
    assert seen[0]["model"] == "sol-smart" and "AI console" in seen[0]["task"]


def test_playground_local_model_adds_context(app_hub, monkeypatch):
    from sol_control_hud.chains import index_tools
    h, c = app_hub
    seen = []
    _fake_router(monkeypatch, seen)
    monkeypatch.setattr(index_tools, "search", lambda q, k=3, **kw: [{"path": "D:/n/a.md", "start": 1, "end": 4, "snippet": "SNIP"}])
    r = _pg(c, model="sol-fast", prompt="q", use_context=True)
    assert r["ok"] is True and r["context_skipped"] is False and r["context_note"] == ""
    assert "SNIP" in seen[0]["messages"][-1]["content"]
    assert r["citations"][0]["path"] == "D:/n/a.md"


def test_playground_search_failure_answers_without_context(app_hub, monkeypatch):
    from sol_control_hud.chains import index_tools
    h, c = app_hub
    seen = []
    _fake_router(monkeypatch, seen)

    def boom(*a, **k):
        raise index_tools.IndexError_("no index")
    monkeypatch.setattr(index_tools, "search", boom)
    r = _pg(c, model="sol-fast", prompt="q", use_context=True)
    assert r["ok"] is True and r["text"] == "ok"
    assert seen[0]["messages"][-1]["content"] == "q"
    assert "index" in r["context_note"] and r["citations"] == []


def test_shared_payload_builds_once_per_tick_for_many_streams():
    import asyncio
    from sol_control_hud.hub import SharedPayload, stream_message
    now = [0.0]
    calls = []
    def build():
        calls.append(1)
        return {"snapshot": {"n": len(calls)}, "chains": {"a": 1}}
    sp = SharedPayload(build, 1.8, clock=lambda: now[0])

    async def run():
        # 5 "tabs" ask at once: one build, the same payload for all
        got = await asyncio.gather(*[sp.get() for _ in range(5)])
        assert len(calls) == 1 and all(g is got[0] for g in got)
        # each client diffs on its own: first message full, then only changes
        states, msgs = [None] * 5, []
        for i, g in enumerate(got):
            m, states[i] = stream_message(states[i], g)
            msgs.append(m)
        assert all("full" in m for m in msgs)
        now[0] = 0.5
        await asyncio.gather(*[sp.get() for _ in range(5)])
        assert len(calls) == 1                                    # still inside the tick
        now[0] = 2.0
        got = await asyncio.gather(*[sp.get() for _ in range(5)])
        assert len(calls) == 2                                    # next tick: one more build
        for i, g in enumerate(got):
            m, states[i] = stream_message(states[i], g)
            assert m == {"snap": {"n": 2}}
        n = len(calls)
        now[0] = 10.0                                             # nobody connected: nothing builds
        await asyncio.sleep(0.05)
        assert len(calls) == n
    asyncio.run(run())


def test_stream_route_uses_shared_payload_and_stops_with_last_client(app_hub, monkeypatch):
    h, c = app_hub
    builds = []
    monkeypatch.setattr(h, "dashboard_payload", lambda: builds.append(1) or {"snapshot": {"x": 1}, "chains": {}})
    h.shared_payload.value, h.shared_payload.at = None, -1e9
    import asyncio
    route = next(r for r in c.app.routes if getattr(r, "path", "") == "/api/stream")

    class Req:
        def __init__(self): self.n = 0
        async def is_disconnected(self):
            self.n += 1
            return self.n > 1                                     # gone after the first message
    async def run():
        resp = await route.endpoint(Req())
        chunks = [x async for x in resp.body_iterator]
        assert len(chunks) == 1 and chunks[0].startswith("data: ") and '"full"' in chunks[0]
        await asyncio.sleep(0.05)
    asyncio.run(run())
    assert len(builds) == 1                                       # the loop ended; no further builds


def test_ai_inbox_action_passes_only_text_and_line(app_hub, monkeypatch):
    from sol_control_hud.data.collectors import ai_inbox
    h, c = app_hub
    seen = []
    monkeypatch.setattr(ai_inbox, "tick_task", lambda text, line, tasks=None: seen.append((text, line)) or {"ok": True, "why": "x"})
    monkeypatch.setattr(ai_inbox, "open_note", lambda note_id, **k: seen.append(note_id) or {"ok": True})
    h.do_action("ai_inbox_tick", "", {"text": "a", "line": 2, "path": "C:/evil"})
    h.do_action("ai_inbox_open", "digest", {})
    assert seen == [("a", 2), "digest"]
