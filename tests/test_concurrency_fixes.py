from __future__ import annotations

import threading
from pathlib import Path

from sol_control_hud.chains import overnight
from sol_control_hud.chains.store import Store
from sol_control_hud.data.collectors import ai_ops, engines, linux_servers, sessions


def test_store_concurrent_cross_thread_writes_and_reads(tmp_path: Path) -> None:
    store = Store(tmp_path / "runs.db")
    errors: list[BaseException] = []

    def worker(idx: int) -> None:
        try:
            run_id = store.create_run("test-chain", {"i": idx}, source=f"src-{idx}")
            store.claim(run_id)
            store.event(run_id, "step", step=f"s-{idx}", n=idx)
            store.save_output(run_id, f"s-{idx}", {"ok": True})
            store.set_status(run_id, "succeeded")
            assert store.run(run_id) is not None
            assert store.saved_outputs(run_id)[f"s-{idx}"][-1] == {"ok": True}
            assert store.events(run_id)
            assert store.latest_run(f"src-{idx}") is not None
        except BaseException as exc:  # pragma: no cover
            errors.append(exc)

    threads = [threading.Thread(target=worker, args=(i,)) for i in range(16)]
    for t in threads:
        t.start()
    for t in threads:
        t.join(timeout=15)
    store.close()
    assert not errors


def test_overnight_atomic_save_and_read(tmp_path: Path, monkeypatch) -> None:
    state_path = tmp_path / "overnight.json"
    monkeypatch.setattr(overnight, "OVERNIGHT_STATE", state_path)
    errors: list[BaseException] = []

    def writer(step: int) -> None:
        try:
            for j in range(25):
                overnight.save_overnight_state({"active": True, "writer": step, "iter": j})
        except BaseException as exc:  # pragma: no cover
            errors.append(exc)

    def reader() -> None:
        try:
            for _ in range(50):
                data = overnight.get_overnight_state()
                assert isinstance(data, dict)
        except BaseException as exc:  # pragma: no cover
            errors.append(exc)

    threads = [
        *[threading.Thread(target=writer, args=(i,)) for i in range(4)],
        *[threading.Thread(target=reader) for _ in range(4)],
    ]
    for t in threads:
        t.start()
    for t in threads:
        t.join(timeout=15)
    assert not errors
    final = overnight.get_overnight_state()
    assert final.get("active") is True
    assert not list(tmp_path.glob("*.tmp"))


def test_engines_client_thread_safe_init_and_close() -> None:
    errors: list[BaseException] = []

    def use_or_close(i: int) -> None:
        try:
            if i % 5 == 0:
                engines.close_client()
            else:
                client = engines._client()
                assert client is not None
        except BaseException as exc:  # pragma: no cover
            errors.append(exc)

    threads = [threading.Thread(target=use_or_close, args=(i,)) for i in range(20)]
    for t in threads:
        t.start()
    for t in threads:
        t.join(timeout=10)
    engines.close_client()
    assert not errors


def test_collectors_cache_thread_safety(tmp_path: Path, monkeypatch) -> None:
    log_path = tmp_path / "router.log"
    log_path.write_text("2026-11-28T20:00:00Z loaded sol-fast\n", encoding="utf-8")
    monkeypatch.setattr(sessions, "_read_handoffs", lambda: {"proj": {"status": "ok"}})
    monkeypatch.setattr(sessions, "_read_sessions", lambda: {"proj": {"provider": "claude"}})
    monkeypatch.setattr(sessions, "_cache", (0.0, {}, {}))

    errors: list[BaseException] = []

    def worker(i: int) -> None:
        try:
            for _ in range(20):
                ai_ops._router_events(log_path)
                linux_servers.invalidate_cache("srv" if i % 2 == 0 else "")
                sessions.collect_for_projects()
        except BaseException as exc:  # pragma: no cover
            errors.append(exc)

    threads = [threading.Thread(target=worker, args=(i,)) for i in range(6)]
    for t in threads:
        t.start()
    for t in threads:
        t.join(timeout=10)
    assert not errors
