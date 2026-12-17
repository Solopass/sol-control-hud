"""Unit tests for sol_control_hud.torlink_bridge."""

from __future__ import annotations

import base64
import subprocess
from types import SimpleNamespace

import pytest

from sol_control_hud import torlink_bridge


def test_sanitize_filename():
    assert torlink_bridge.sanitize_filename("../../evil name?.torrent") == "evil_name_.torrent"
    assert torlink_bridge.sanitize_filename("ubuntu-24.04") == "ubuntu-24.04.torrent"
    assert torlink_bridge.sanitize_filename("...") == "download.torrent"


def test_decode_torrent_b64():
    raw = b"d8:announce15:http://test.lan4:infod4:name4:teste"
    b64 = base64.b64encode(raw).decode("ascii")
    assert torlink_bridge.decode_torrent_b64(b64) == raw
    assert torlink_bridge.decode_torrent_b64(f"data:application/x-bittorrent;base64,{b64}") == raw

    with pytest.raises(ValueError, match="missing"):
        torlink_bridge.decode_torrent_b64("")
    with pytest.raises(ValueError, match="invalid base64"):
        torlink_bridge.decode_torrent_b64("not!valid!b64!")


def test_validate_magnet():
    m = "magnet:?xt=urn:btih:0123456789abcdef0123456789abcdef01234567&dn=test"
    assert torlink_bridge.validate_magnet(m) == m
    assert torlink_bridge.validate_magnet("0123456789abcdef0123456789abcdef01234567") == (
        "magnet:?xt=urn:btih:0123456789abcdef0123456789abcdef01234567"
    )
    with pytest.raises(ValueError, match="invalid magnet"):
        torlink_bridge.validate_magnet("magnet:?xt=bad\nrm -rf /")
    with pytest.raises(ValueError, match="expected"):
        torlink_bridge.validate_magnet("https://example.com/file.torrent")


def test_send_torrent_uploads_and_launches(monkeypatch):
    monkeypatch.setattr(torlink_bridge, "popos_ssh_target", lambda: "popos")
    calls = []

    def fake_run(cmd, input=None, **kwargs):
        calls.append((cmd, input))
        return SimpleNamespace(returncode=0, stdout=b"", stderr=b"")

    b64 = base64.b64encode(b"torrent-bytes").decode("ascii")
    res = torlink_bridge.send_torrent("My Movie.torrent", b64, run=fake_run)
    assert res["ok"] is True
    assert res["filename"] == "My_Movie.torrent"
    assert len(calls) == 2
    assert calls[0][1] == b"torrent-bytes"
    assert "cat > ~/docker/torlink/config/torrents/My_Movie.torrent" in calls[0][0][-1]
    assert "DISPLAY=:0 nohup xfce4-terminal -x /home/jake/bin/torlink.sh /config/torrents/My_Movie.torrent" in calls[1][0][-1]


def test_send_magnet_timeout(monkeypatch):
    monkeypatch.setattr(torlink_bridge, "popos_ssh_target", lambda: "popos")

    def fake_run(cmd, **kwargs):
        raise subprocess.TimeoutExpired(cmd, 6.0)

    res = torlink_bridge.send_magnet("magnet:?xt=urn:btih:0123456789abcdef0123456789abcdef01234567", run=fake_run)
    assert res["ok"] is False
    assert "timed out" in res["why"].lower()


def test_get_downloads_parses_and_caches(monkeypatch):
    monkeypatch.setattr(torlink_bridge, "popos_ssh_target", lambda: "popos")
    torlink_bridge._dl_cache["at"] = 0.0
    torlink_bridge._dl_cache["res"] = None

    calls = 0

    def fake_run(cmd, **kwargs):
        nonlocal calls
        calls += 1
        payload = b'[{"id":"abc","name":"Game","status":"downloading","totalBytes":1000,"downloadedBytes":250,"pct":25.0,"speed":100,"peers":3}]'
        return SimpleNamespace(returncode=0, stdout=payload, stderr=b"")

    r1 = torlink_bridge.get_downloads(run=fake_run)
    assert r1["ok"] is True
    assert len(r1["downloads"]) == 1
    assert r1["downloads"][0]["pct"] == 25.0

    r2 = torlink_bridge.get_downloads(run=fake_run)
    assert r2 is r1
    assert calls == 1

    r3 = torlink_bridge.get_downloads(force=True, run=fake_run)
    assert r3["ok"] is True
    assert calls == 2
