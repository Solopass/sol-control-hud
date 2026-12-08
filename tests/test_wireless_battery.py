"""BatteryHub status.json on the ticker: a normal file, an empty list, a missing file, bad JSON."""
from __future__ import annotations

import json
from pathlib import Path

from sol_control_hud.data.collectors.wireless_battery import read_batteries
from sol_control_hud.data.snapshot_model import CYAN, MUTED, RED, TEXT, Snapshot
from sol_control_hud.data.snapshot_text import format_slides

FIXTURES = Path(__file__).parent / "fixtures" / "batteryhub"
SHOWN = "Arctis 12%  ·  CX Wireless mouse 85%  ·  DualSense 60%  ·  G305 40%  ·  K8 Full"


def _bat(path: Path | None = None, devices=None):
    if devices is None:
        devices = read_batteries(path)
    slides = [s for s in format_slides(Snapshot(wireless_batteries=devices)) if s["tag"] == "BAT"]
    return devices, slides


def test_normal_status_file_shows_levels():
    devices, slides = _bat(FIXTURES / "normal.json")
    by_name = {d.name: d for d in devices}
    assert len(devices) == 6
    assert by_name["Arctis"].percent == 12 and by_name["Arctis"].low and by_name["Arctis"].kind == "headset"
    assert by_name["CX Wireless mouse"].detail == "L 80%, R 75%" and by_name["CX Wireless mouse"].millivolts == 4029
    assert by_name["DualSense"].charging and by_name["DualSense"].kind == "gamepad"
    assert by_name["G305"].asleep and by_name["G305"].live is False and by_name["G305"].percent == 40
    assert by_name["K8"].percent is None and by_name["K8"].level == "Full"
    assert by_name["Mystery pad"].percent is None and by_name["Mystery pad"].level == ""

    assert len(slides) == 1
    slide = slides[0]
    assert slide["text"] == SHOWN
    assert slide["segments"] == [
        ("Arctis 12%", RED),
        ("  ·  ", MUTED),
        ("CX Wireless mouse 85%", TEXT),
        ("  ·  ", MUTED),
        ("DualSense 60%", CYAN),
        ("  ·  ", MUTED),
        ("G305 40%", MUTED),
        ("  ·  ", MUTED),
        ("K8 Full", TEXT),
    ]
    assert "L 80%, R 75%" in slide["detail"]
    assert "charging" in slide["detail"] and "asleep" in slide["detail"]
    assert "Mystery pad" not in slide["text"]


def test_empty_list_shows_nothing():
    devices, slides = _bat(FIXTURES / "empty.json")
    assert devices == []
    assert slides == []


def test_bare_array_empty_shows_nothing(tmp_path):
    path = tmp_path / "status.json"
    path.write_text("[]", encoding="utf-8")
    devices, slides = _bat(path)
    assert devices == []
    assert slides == []


def test_missing_file_shows_nothing(tmp_path, monkeypatch):
    devices, slides = _bat(tmp_path / "status.json")
    assert devices == []
    assert slides == []

    monkeypatch.delenv("LOCALAPPDATA", raising=False)
    assert read_batteries() == []

    monkeypatch.setenv("LOCALAPPDATA", str(tmp_path))
    assert read_batteries() == []


def test_malformed_shows_nothing(tmp_path):
    devices, slides = _bat(FIXTURES / "malformed.json")
    assert devices == []
    assert slides == []

    for text in ("", "null", "{\"devices\": \"nope\"}", "{\"version\": 1}", "[1, \"x\", {}]"):
        path = tmp_path / "status.json"
        path.write_text(text, encoding="utf-8")
        devices, slides = _bat(path)
        assert devices == [] and slides == [], text


def test_json_array_shape(tmp_path):
    path = tmp_path / "status.json"
    path.write_text(json.dumps([
        {"key": "hs", "name": "Headset", "via": "Bluetooth", "kind": "headset",
         "percent": 10, "level": "", "detail": "", "charging": False, "asleep": False,
         "connected": True, "millivolts": 3600, "graceSec": 1800},
        {"key": "kysona:373B:1085", "name": "CX Wireless mouse", "via": "2.4 GHz receiver",
         "kind": "mouse", "percent": 85, "level": "", "detail": "", "charging": False,
         "asleep": False, "connected": True, "millivolts": 4029, "graceSec": 1800},
    ]), encoding="utf-8")
    devices, slides = _bat(path)
    assert [d.percent for d in devices] == [10, 85]
    assert devices[0].low and devices[1].low is False
    assert len(slides) == 1
    assert slides[0]["text"] == "Headset 10%  ·  CX Wireless mouse 85%"
    assert slides[0]["segments"][0] == ("Headset 10%", RED)
    assert slides[0]["segments"][2] == ("CX Wireless mouse 85%", TEXT)


def test_zero_percent_is_shown(tmp_path):
    path = tmp_path / "status.json"
    path.write_text(json.dumps({"version": 1, "source": "snapshot", "devices": [{
        "key": "m", "name": "Mouse", "kind": "mouse", "via": "", "percent": 0, "live": True,
        "charging": False, "asleep": False, "connected": True, "low": True, "levelText": "",
        "detail": "", "millivolts": 3300,
    }]}), encoding="utf-8")
    devices, slides = _bat(path)
    assert devices[0].percent == 0
    assert slides[0]["text"] == "Mouse 0%"
    assert slides[0]["segments"] == [("Mouse 0%", RED)]
