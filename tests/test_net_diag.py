"""Tests for sol_control_hud.data.collectors.net_diag."""
from __future__ import annotations

import json
from datetime import datetime
from pathlib import Path

from sol_control_hud.data.collectors import net_diag


def _write_cfg(tmp_path: Path, monkeypatch, **overrides) -> Path:
    log_dir = tmp_path / "logs"
    log_dir.mkdir(parents=True, exist_ok=True)
    cfg_path = tmp_path / "net-diag.json"
    cfg = {
        "scripts_dir": str(tmp_path),
        "log_dir": str(log_dir),
        "router_ip": "192.0.2.1",
        "pihole_ip": "192.0.2.2",
        "remote_label": "pi-box",
        "ssh_target": "user@192.0.2.2",
    }
    cfg.update(overrides)
    cfg_path.write_text(json.dumps(cfg), encoding="utf-8")
    monkeypatch.setattr(net_diag, "CONFIG_FILE", cfg_path)
    return log_dir


def test_unconfigured_degrades_cleanly(tmp_path: Path, monkeypatch):
    monkeypatch.setattr(net_diag, "CONFIG_FILE", tmp_path / "missing.json")
    st = net_diag.get_status()
    assert st["configured"] is False
    assert st["running"] == {}
    assert net_diag.bookmark()["ok"] is False


def test_parse_root_cause_csv_and_snapshots(tmp_path: Path):
    csv_path = tmp_path / "root_cause_log_20261229_080000.csv"
    csv_path.write_text(
        "Timestamp,Router_ms,Pihole_ms,Dns_ms,Cloudflare_ms,Google_ms,Rx_Mbps,Tx_Mbps,Cause\n"
        "08:00:01.100,1,1,5,12,14,2.5,0.4,OK\n"
        "08:00:02.100,1,-1,-1,-1,-1,0.0,0.0,PIHOLE_DROP|DNS_TIMEOUT|WAN_BOTH_LOSS\n"
        "08:00:03.100,1,1,6,13,15,1.0,0.2,USER_MARK\n"
        "08:00:03.100,,,,,,,,SNAPSHOT:TCP:game=4 | UDP:game=2\n",
        encoding="utf-8",
    )
    res = net_diag.parse_root_cause_csv(csv_path)
    assert res["samples"] == 3
    assert res["latest"]["cause"] == "USER_MARK"
    assert res["causes"]["WAN_BOTH_LOSS"] == 1
    assert res["causes"]["USER_MARK"] == 1
    assert len(res["bookmarks"]) == 1
    assert "TCP:game=4" in res["bookmarks"][0]["snapshot"]
    # USER_MARK alone must not be counted as a drop row
    assert len(res["drop_rows"]) == 1


def test_parse_flight_and_remote_logs(tmp_path: Path):
    fl = tmp_path / "flight_recorder_20261229_080000.log"
    fl.write_text(
        "[2026-12-29T08:00:00] Flight Recorder started\n"
        "[08:00:10] PING_SPIKE GW=12ms | PiHole=DROP | WAN=50ms\n"
        "[08:00:20] EVENT e2fnexpress/27: Intel(R) Ethernet Controller disconnected\n",
        encoding="utf-8",
    )
    parsed_fl = net_diag.parse_flight_log(fl)
    assert len(parsed_fl["events"]) == 2
    assert parsed_fl["events"][1]["kind"] == "EVENT"

    epoch = datetime(2026, 12, 29, 8, 0, 2).timestamp()
    rem = tmp_path / "remote_wan_drops_20261229_080000.log"
    rem.write_text(
        "PING 8.8.8.8 (8.8.8.8) 56(84) bytes of data.\n"
        f"[{epoch:.6f}] no answer yet for icmp_seq=12\n",
        encoding="utf-8",
    )
    parsed_rem = net_diag.parse_remote_drops(rem)
    assert len(parsed_rem["events"]) == 1
    assert parsed_rem["events"][0]["date"] == "20261229"
    assert "no answer yet" in parsed_rem["events"][0]["detail"]


def test_verdict_cases():
    base_drop = {"ts": "08:00:02.100", "router_ms": 1, "pihole_ms": -1, "cf_ms": -1, "google_ms": -1}
    sol_drop = {"ts": "08:00:02.100", "router_ms": -1, "pihole_ms": -1, "cf_ms": -1, "google_ms": -1}

    # Both drop (same date)
    rem_match = {"file": "remote_wan_drops_20261229_080000.log", "events": [{"date": "20261229", "day_s": 8 * 3600 + 2.5, "detail": "drop"}]}
    v_both = net_diag.compute_verdict({"date": "20261229", "drop_rows": [base_drop]}, rem_match)
    assert v_both["code"] == "both_drop"

    # Different date must NOT falsely match
    rem_other_day = {"file": "remote_wan_drops_20261230_080000.log", "events": [{"date": "20261230", "day_s": 8 * 3600 + 2.5, "detail": "drop"}]}
    v_diff = net_diag.compute_verdict({"date": "20261229", "drop_rows": [sol_drop]}, rem_other_day)
    assert v_diff["code"] == "sol_unverified"

    # Switch port hiccup (router <= 5ms, drops pihole + WAN, no remote match)
    v_sw = net_diag.compute_verdict({"date": "20261229", "drop_rows": [base_drop]}, {"file": None, "events": []})
    assert v_sw["code"] == "switch_hiccup"

    # SOL only (same session date, remote clean)
    v_sol = net_diag.compute_verdict({"date": "20261229", "drop_rows": [sol_drop]}, {"file": "remote_wan_drops_20261229_080000.log", "events": []})
    assert v_sol["code"] == "sol_only"

    # Clean
    v_ok = net_diag.compute_verdict({"date": "20261229", "drop_rows": []}, {"file": "remote.log", "events": []})
    assert v_ok["code"] == "clean"


def test_open_md_report_generates_and_formats_sentinels(tmp_path: Path, monkeypatch):
    log_dir = _write_cfg(tmp_path, monkeypatch)
    csv_path = log_dir / "root_cause_log_20261229_080000.csv"
    csv_path.write_text(
        "Timestamp,Router_ms,Pihole_ms,Dns_ms,Cloudflare_ms,Google_ms,Rx_Mbps,Tx_Mbps,Cause\n"
        "08:00:02.100,1,-99,-2,-1,-1,0.0,0.0,DNS_REFUSED|WAN_BOTH_LOSS\n",
        encoding="utf-8",
    )
    res = net_diag.open_md_report(csv_path.name)
    assert res["ok"] is True
    md_path = csv_path.with_suffix(".md")
    assert md_path.is_file()
    assert "Network Diagnostics Report" in res["markdown"]
    assert "WAN_BOTH_LOSS" in res["markdown"]
    assert "| skip |" in res["markdown"]
    assert "| REFUSED |" in res["markdown"]
    assert "-99" not in res["markdown"]


def test_invalid_terminal_mode(tmp_path: Path, monkeypatch):
    _write_cfg(tmp_path, monkeypatch)
    assert net_diag.open_remote_terminal("bogus")["ok"] is False


def test_history_and_auto_md_on_stop(tmp_path: Path, monkeypatch):
    log_dir = _write_cfg(tmp_path, monkeypatch)
    csv_path = log_dir / "root_cause_log_20261229_080500.csv"
    csv_path.write_text(
        "Timestamp,Router_ms,Pihole_ms,Dns_ms,Cloudflare_ms,Google_ms,Rx_Mbps,Tx_Mbps,Cause\n"
        "08:05:01.000,1,2,5,12,14,1.0,0.2,OK\n"
        "08:05:02.000,1,-1,-1,-1,-1,0.0,0.0,PIHOLE_DROP|WAN_BOTH_LOSS\n",
        encoding="utf-8",
    )
    parsed = net_diag.parse_root_cause_csv(csv_path)
    assert len(parsed["history"]) == 2
    assert parsed["history"][0]["cf_ms"] == 12
    assert parsed["history"][1]["pihole_ms"] == -1

    # Simulate stopping a running root_cause entry
    class _FakeProc:
        def poll(self):
            return 0
        def wait(self, timeout=None):
            return 0

    with net_diag._lock:
        net_diag._procs["root_cause"] = {"proc": _FakeProc()}
    res = net_diag.stop_target("root_cause")
    assert res["ok"] is True
    assert "saved root_cause_log_20261229_080500.md" in res["why"]
    assert csv_path.with_suffix(".md").is_file()


def test_log_dir_fallback_and_non_finite_numbers(tmp_path: Path, monkeypatch):
    monkeypatch.setattr(net_diag, "DATA_DIR", tmp_path)
    assert net_diag._log_dir({}) == tmp_path / "net-diag-logs"
    assert net_diag._log_dir({"scripts_dir": "  "}) == tmp_path / "net-diag-logs"

    assert net_diag._safe_int("inf") is None
    assert net_diag._safe_int("nan") is None
    assert net_diag._safe_float("inf") is None
    assert net_diag._safe_float("nan") is None
    assert net_diag._safe_int("12.9") == 12
    assert net_diag._safe_float("3.5") == 3.5


def test_bookmark_does_not_mutate_last_mark_when_stopped(tmp_path: Path, monkeypatch):
    _write_cfg(tmp_path, monkeypatch)
    monkeypatch.setattr(net_diag, "_last_mark_at", "")
    with net_diag._lock:
        net_diag._procs.pop("root_cause", None)
    res = net_diag.bookmark()
    assert res["ok"] is False
    assert net_diag._last_mark_at == ""


def test_start_root_cause_preserves_mark_when_already_running(tmp_path: Path, monkeypatch):
    log_dir = _write_cfg(tmp_path, monkeypatch)
    (tmp_path / "monitor_root_cause.ps1").write_text("# dummy\n", encoding="utf-8")
    mark_file = log_dir / ".hud_rc.mark"
    mark_file.write_text("08:00:01.000", encoding="utf-8")

    class _AliveProc:
        def poll(self):
            return None

    with net_diag._lock:
        net_diag._procs["root_cause"] = {"proc": _AliveProc()}
    try:
        res = net_diag.start_root_cause()
        assert res["ok"] is True
        assert "already running" in res["why"]
        assert mark_file.is_file()
    finally:
        with net_diag._lock:
            net_diag._procs.pop("root_cause", None)


def test_open_md_report_escapes_pipes_and_rejects_missing_explicit_file(tmp_path: Path, monkeypatch):
    log_dir = _write_cfg(tmp_path, monkeypatch)
    csv_path = log_dir / "root_cause_log_20261229_081000.csv"
    csv_path.write_text(
        "Timestamp,Router_ms,Pihole_ms,Dns_ms,Cloudflare_ms,Google_ms,Rx_Mbps,Tx_Mbps,Cause\n"
        "08:10:02.100,1,-1,-1,-1,-1,0.0,0.0,PIHOLE_DROP|WAN_BOTH_LOSS\n",
        encoding="utf-8",
    )
    res = net_diag.open_md_report(csv_path.name)
    assert res["ok"] is True
    assert r"PIHOLE_DROP\|WAN_BOTH_LOSS" in res["markdown"]

    missing = net_diag.open_md_report("does_not_exist.csv")
    assert missing["ok"] is False
    traversal = net_diag.open_md_report("../net-diag.json")
    assert traversal["ok"] is False


def test_invalid_ssh_target_rejected(tmp_path: Path, monkeypatch):
    _write_cfg(tmp_path, monkeypatch, ssh_target="-oProxyCommand=calc")
    assert net_diag.start_remote()["ok"] is False
    assert net_diag.open_remote_terminal("ssh")["ok"] is False

    _write_cfg(tmp_path, monkeypatch, ssh_target="user@host & calc")
    assert net_diag.start_remote()["ok"] is False
    assert net_diag.open_remote_terminal("ssh")["ok"] is False


def test_shutdown_stops_active_procs(tmp_path: Path, monkeypatch):
    _write_cfg(tmp_path, monkeypatch)
    terminated = []

    class _FakeRunningProc:
        pid = None
        def __init__(self):
            self._rc = None
        def poll(self):
            return self._rc
        def terminate(self):
            terminated.append(True)
            self._rc = 0
        def wait(self, timeout=None):
            return 0

    with net_diag._lock:
        net_diag._procs["remote"] = {"proc": _FakeRunningProc()}
    net_diag.shutdown()
    assert terminated == [True]
    with net_diag._lock:
        assert "remote" not in net_diag._procs


def test_parse_remote_drops_tracks_total_beyond_max_events(tmp_path: Path):
    rem = tmp_path / "remote_wan_drops_20261229_080000.log"
    epoch = datetime(2026, 12, 29, 8, 0, 2).timestamp()
    lines = [f"[{epoch + i:.6f}] no answer yet for icmp_seq={i}" for i in range(25)]
    rem.write_text("\n".join(lines) + "\n", encoding="utf-8")
    parsed = net_diag.parse_remote_drops(rem, max_events=10)
    assert len(parsed["events"]) == 10
    assert parsed["total"] == 25


def test_start_all_propagates_flight_and_remote_failures(tmp_path: Path, monkeypatch):
    _write_cfg(tmp_path, monkeypatch, ssh_target="user@192.0.2.2")
    monkeypatch.setattr(net_diag, "start_root_cause", lambda **kw: {"ok": True, "why": "rc ok"})
    monkeypatch.setattr(net_diag, "start_flight", lambda: {"ok": False, "why": "flight missing"})
    monkeypatch.setattr(net_diag, "start_remote", lambda: {"ok": True, "why": "remote ok"})
    res = net_diag.start_all()
    assert res["ok"] is False
    assert "flight missing" in res["why"]

    monkeypatch.setattr(net_diag, "start_flight", lambda: {"ok": True, "why": "flight ok"})
    monkeypatch.setattr(net_diag, "start_remote", lambda: {"ok": False, "why": "remote failed"})
    res2 = net_diag.start_all()
    assert res2["ok"] is False
    assert "remote failed" in res2["why"]


def test_start_root_cause_handles_mkdir_oserror(tmp_path: Path, monkeypatch):
    _write_cfg(tmp_path, monkeypatch)
    (tmp_path / "monitor_root_cause.ps1").write_text("# dummy\n", encoding="utf-8")
    blocking_file = tmp_path / "not_a_dir"
    blocking_file.write_text("x", encoding="utf-8")
    _write_cfg(tmp_path, monkeypatch, log_dir=str(blocking_file / "child"))
    res = net_diag.start_root_cause()
    assert res["ok"] is False
    assert "failed to create log dir" in res["why"]


def test_open_md_report_matches_same_date_remote_log_and_empty_csv_schema(tmp_path: Path, monkeypatch):
    assert net_diag.parse_root_cause_csv(None)["history"] == []
    log_dir = _write_cfg(tmp_path, monkeypatch)
    old_csv = log_dir / "root_cause_log_20261228_080000.csv"
    old_csv.write_text(
        "Timestamp,Router_ms,Pihole_ms,Dns_ms,Cloudflare_ms,Google_ms,Rx_Mbps,Tx_Mbps,Cause\n"
        "08:00:02.100,-1,-1,-1,-1,-1,0.0,0.0,WAN_BOTH_LOSS\n",
        encoding="utf-8",
    )
    old_epoch = datetime(2026, 12, 28, 8, 0, 2).timestamp()
    (log_dir / "remote_wan_drops_20261228_080000.log").write_text(
        f"[{old_epoch:.6f}] no answer yet for icmp_seq=1\n",
        encoding="utf-8",
    )
    # Newer remote log from the next day should NOT shadow the matching 20261228 remote log
    (log_dir / "remote_wan_drops_20261229_080000.log").write_text("# clean\n", encoding="utf-8")

    res = net_diag.open_md_report(old_csv.name)
    assert res["ok"] is True
    assert "Router / modem / ISP" in res["markdown"]


def test_start_remote_uses_pty_flag(tmp_path: Path, monkeypatch):
    _write_cfg(tmp_path, monkeypatch, ssh_target="user@192.0.2.2")
    captured = []

    class _FakeProc:
        def poll(self):
            return None

    def _fake_popen(cmd, **kw):
        captured.append(cmd)
        return _FakeProc()

    monkeypatch.setattr(net_diag.subprocess, "Popen", _fake_popen)
    try:
        res = net_diag.start_remote()
        assert res["ok"] is True
        assert captured and captured[0][:2] == ["ssh", "-tt"]
    finally:
        with net_diag._lock:
            entry = net_diag._procs.pop("remote", None)
            if entry:
                net_diag._close_entry_fh(entry)
