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
