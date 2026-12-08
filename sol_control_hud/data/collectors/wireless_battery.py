"""Wireless device batteries from BatteryHub's status file.

BatteryHub writes `%LOCALAPPDATA%\\WirelessBattery\\status.json` while it runs and deletes
it on exit. The document is the one in its docs/yasb.md (`version`, `updated`, `source`,
`devices`). `--json` prints a bare array instead; that shape is accepted too. No file, an
empty device list, or JSON that is not either shape means there is nothing to show.
"""
from __future__ import annotations

import json
import os
from dataclasses import dataclass
from pathlib import Path

# Used only when a device object has no `low` field (`--json` omits it). status.json sets `low`.
_LOW_WHEN_OMITTED = 20


@dataclass(frozen=True)
class DeviceBattery:
    key: str
    name: str
    kind: str
    via: str
    percent: int | None
    live: bool
    charging: bool
    asleep: bool
    connected: bool
    low: bool
    level: str
    detail: str
    millivolts: int


def status_path() -> Path | None:
    local = os.environ.get("LOCALAPPDATA")
    if not local:
        return None
    return Path(local) / "WirelessBattery" / "status.json"


def read_batteries(path: Path | None = None) -> list[DeviceBattery]:
    """Devices in file order. Missing, empty, or unreadable input is an empty list."""
    if path is None:
        path = status_path()
    if path is None:
        return []
    try:
        data = json.loads(path.read_text(encoding="utf-8-sig"))
    except (OSError, ValueError):
        return []
    out = []
    for item in _items(data):
        device = _device(item)
        if device is not None:
            out.append(device)
    return out


def _items(data: object) -> list:
    if isinstance(data, dict):
        devices = data.get("devices")
        return devices if isinstance(devices, list) else []
    if isinstance(data, list):
        return data
    return []


def _device(item: object) -> DeviceBattery | None:
    if not isinstance(item, dict):
        return None
    name = _text(item, "name")
    kind = _text(item, "kind")
    level = _text(item, "levelText", "level")
    percent = _percent(item.get("percent"))
    key = _text(item, "key")
    if not any((name, kind, level, key)) and percent is None:
        return None
    charging = _flag(item.get("charging"), False)
    asleep = _flag(item.get("asleep"), False)
    connected = _flag(item.get("connected"), True)
    live_raw = item.get("live")
    live = live_raw if isinstance(live_raw, bool) else percent is not None and not asleep
    low_raw = item.get("low")
    if isinstance(low_raw, bool):
        low = low_raw
    else:
        low = percent is not None and percent <= _LOW_WHEN_OMITTED and not charging
    return DeviceBattery(
        key=key,
        name=name,
        kind=kind,
        via=_text(item, "via"),
        percent=percent,
        live=live,
        charging=charging,
        asleep=asleep,
        connected=connected,
        low=low,
        level=level,
        detail=_text(item, "detail"),
        millivolts=_whole(item.get("millivolts")),
    )


def _text(item: dict, *keys: str) -> str:
    for key in keys:
        value = item.get(key)
        if isinstance(value, str):
            return " ".join(value.split())
    return ""


def _flag(value: object, default: bool) -> bool:
    return value if isinstance(value, bool) else default


def _percent(value: object) -> int | None:
    number = _whole(value, None)
    if number is None or number < 0:
        return None
    return number


def _whole(value: object, default: int | None = 0) -> int | None:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return default
    return int(value)
