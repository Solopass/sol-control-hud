"""Unit tests for sol_control_hud.vt_scanner."""

from __future__ import annotations

import base64
import urllib.error

import pytest

from sol_control_hud import vt_scanner


@pytest.fixture(autouse=True)
def _isolated_vt_dir(tmp_path, monkeypatch):
    monkeypatch.setattr(vt_scanner, "_VT_DIR", tmp_path)
    monkeypatch.setattr(vt_scanner, "load_api_key", lambda: "test-key")


def test_check_target_hash_found_and_cached():
    calls = 0

    def fake_req(url, api_key, **kwargs):
        nonlocal calls
        calls += 1
        return {
            "data": {
                "attributes": {
                    "meaningful_name": "setup.exe",
                    "last_analysis_stats": {"malicious": 2, "suspicious": 0, "undetected": 68, "harmless": 0},
                }
            }
        }

    digest = "a" * 64
    res = vt_scanner.check_target(digest, request=fake_req)
    assert res["ok"] is True
    assert res["found"] is True
    assert res["verdict"] == "FLAGGED"
    assert res["malicious"] == 2
    assert res["total"] == 70
    assert res["quota"]["day_used"] == 1

    # Second lookup hits cache and consumes 0 quota
    res2 = vt_scanner.check_target(digest, request=fake_req)
    assert res2["cached"] is True
    assert calls == 1
    assert vt_scanner.quota_status()["day_used"] == 1


def test_rate_limit_4_per_min():
    def fake_req(url, api_key, **kwargs):
        raise urllib.error.HTTPError(url, 404, "Not Found", {}, None)

    for i in range(4):
        r = vt_scanner.check_target(f"{i}" * 64, request=fake_req)
        assert r["ok"] is True

    blocked = vt_scanner.check_target("5" * 64, request=fake_req)
    assert blocked["ok"] is False
    assert "4/min" in blocked["why"]


def test_upload_and_poll():
    def fake_upload(url, api_key, **kwargs):
        assert kwargs["method"] == "POST"
        return {"data": {"id": "ana-123"}}

    b64 = base64.b64encode(b"hello-world").decode("ascii")
    up = vt_scanner.upload_payload("hello.exe", file_b64=b64, request=fake_upload)
    assert up["ok"] is True
    assert up["pending"] is True
    assert up["analysis_id"] == "ana-123"

    def fake_poll(url, api_key, **kwargs):
        return {
            "data": {
                "attributes": {
                    "status": "completed",
                    "stats": {"malicious": 0, "suspicious": 0, "undetected": 70, "harmless": 0},
                }
            }
        }

    done = vt_scanner.poll_analysis("ana-123", sha256=up["sha256"], filename="hello.exe", request=fake_poll)
    assert done["ok"] is True
    assert done["verdict"] == "CLEAN"
