"""The dashboard's Settings panel: everything you can change about the app, in one place.

Before this, the settings were spread out: start at login and notifications in the dashboard footer, the ticker's
performance preset / slides / timing / font only in the ticker's right-click dialog, and newer switches (the HUD's
own spill heal) nowhere at all.

Each change arrives as one (key, value). It is checked here; ticker changes go through the hub's command queue so
the Tk thread applies them (the ticker is not thread-safe), and always as the ticker's full settings with the one
change merged in: `apply_new_settings` treats a missing key as "back to the default".
"""
from __future__ import annotations

from .views.settings_dialog import PRESETS
from .views.ticker import FONT_SCALES, SLIDE_LABELS

PRESET_KEYS = ("poll_pace", "interval_seconds", "scan_interval", "stability_interval", "monitor_self")
TICKER_BOOLS = {"auto_hide_fullscreen": True, "alerts_pulse": True, "alerts_sound": False}


class SettingError(ValueError):
    pass


def _preset_of(settings: dict) -> str:
    for key, p in PRESETS.items():
        if all(settings.get(k, p[k]) == p[k] for k in PRESET_KEYS if k != "monitor_self"):
            return key
    return "custom"


def read(hub) -> dict:
    t = getattr(hub, "ticker", None)
    ts = dict(getattr(t, "settings", {}) or {})
    enabled = dict(getattr(t, "slides_enabled", {}) or {})
    views = hub.views()
    return {
        "app": {
            "ticker_shown": bool(views.get("ticker")),
            "start_at_login": bool(views.get("start_at_login")),
            "dashboard_at_start": bool(hub.settings.get("dashboard_at_start")),
            "notify": bool(views.get("notify")),
            "hud_heal": bool(hub.settings.get("hud_heal", False)),
        },
        "appearance": {
            "card_hover_lift": bool((hub.settings.get("appearance") or {}).get("card_hover_lift", True)),
            "card_accents": bool((hub.settings.get("appearance") or {}).get("card_accents", True)),
            "xs_chip_style": bool((hub.settings.get("appearance") or {}).get("xs_chip_style", True)),
            "frosted_glass": bool((hub.settings.get("appearance") or {}).get("frosted_glass", True)),
        },
        "alert_rules": _alert_rules(hub),
        "ticker": {
            "available": t is not None,
            "preset": _preset_of(ts),
            "presets": [{"key": k, "name": p["name"], "desc": p["desc"]} for k, p in PRESETS.items()],
            "interval_seconds": int(ts.get("interval_seconds", 6)),
            "font_scale": str(getattr(t, "font_scale", ts.get("font_scale", "normal"))),
            "font_scales": [{"key": k, "name": v["name"]} for k, v in FONT_SCALES.items()],
            "slides": [{"tag": tag, "label": label, "on": bool(enabled.get(tag, True))} for tag, label in SLIDE_LABELS],
            **{k: bool(ts.get(k, d)) for k, d in TICKER_BOOLS.items()},
        },
        "gpu": _gpu_state(),
    }


ALERT_RULE_BOUNDS = {
    "gpu_hotspot_c": (60, 110, int),
    "ram_percent": (50, 99, int),
    "disk_min_free_gb": (5, 500, int),
    "disk_fast_gb_hr": (1.0, 200.0, float),
    "claude_weekly_warn_pct": (10, 100, int),
}


def _alert_rules(hub) -> dict:
    from .notify import DEFAULT_ALERT_RULES
    saved = hub.settings.get("alert_rules") or {}
    return {**DEFAULT_ALERT_RULES, **{k: v for k, v in saved.items() if k in DEFAULT_ALERT_RULES}}


def _gpu_state() -> dict:
    from . import gpu_prefs
    try:
        return {"available": True, **gpu_prefs.state()}
    except Exception as e:  # noqa: BLE001 - the rest of the panel must still load
        return {"available": False, "error": f"{type(e).__name__}: {e}"}


def _bool(value) -> bool:
    if isinstance(value, bool):
        return value
    if str(value).lower() in ("true", "1", "on", "yes"):
        return True
    if str(value).lower() in ("false", "0", "off", "no"):
        return False
    raise SettingError("expected on or off")


def change(hub, key: str, value) -> dict:
    """Apply one change. Returns {"ok", "why"}; raises SettingError for anything not on the list."""
    t = getattr(hub, "ticker", None)

    def ticker_merge(update: dict) -> None:
        if t is None:
            raise SettingError("the ticker isn't running")
        hub.cmds.put(("ticker_settings", {**(t.settings or {}), **update}))

    if key == "ticker_shown":
        hub.show_ticker() if _bool(value) else hub.hide_ticker()
        return {"ok": True, "why": "ticker shown" if _bool(value) else "ticker hidden (still in the tray)"}
    if key == "start_at_login":
        return hub.do_action("login_start", "on" if _bool(value) else "off")
    if key == "notify":
        return hub.do_action("notify", "on" if _bool(value) else "off")
    if key == "dashboard_at_start":
        hub.cmds.put(("dashboard_at_start", _bool(value)))
        return {"ok": True, "why": f"open the dashboard when SOL starts: {'on' if _bool(value) else 'off'}"}
    if key == "hud_heal":
        from .hub import save_settings
        hub.settings["hud_heal"] = _bool(value)
        save_settings(hub.settings)
        return {"ok": True, "why": "the HUD's own spill heal is " + ("on (the watcher heals too: two may reload)"
                                                                     if _bool(value) else "off (the watcher heals)")}
    if key == "alert_rules:reset":
        from .hub import save_settings
        from .notify import DEFAULT_ALERT_RULES
        hub.settings["alert_rules"] = dict(DEFAULT_ALERT_RULES)
        if getattr(hub, "notifier", None) is not None:
            hub.notifier.rules = dict(DEFAULT_ALERT_RULES)
        save_settings(hub.settings)
        return {"ok": True, "why": "Alert rules reset to defaults."}
    if key.startswith("alert_rule:"):
        from .hub import save_settings
        field = key.split(":", 1)[1]
        rules = _alert_rules(hub)
        if field == "watched_containers":
            items = value if isinstance(value, list) else [x.strip() for x in str(value or "").split(",") if x.strip()]
            rules["watched_containers"] = [str(x)[:80] for x in items[:20]]
        elif field in ALERT_RULE_BOUNDS:
            lo, hi, cast = ALERT_RULE_BOUNDS[field]
            try:
                num = cast(value)
            except (TypeError, ValueError) as e:
                raise SettingError(f"{field} must be a number") from e
            if not lo <= num <= hi:
                raise SettingError(f"{field} must be between {lo} and {hi}")
            rules[field] = num
        else:
            raise SettingError(f"unknown alert rule {field!r}")
        hub.settings["alert_rules"] = rules
        if getattr(hub, "notifier", None) is not None:
            hub.notifier.rules = rules
        save_settings(hub.settings)
        return {"ok": True, "why": f"Alert rule {field} updated"}
    if key.startswith("appearance:"):
        from .hub import save_settings
        target = key.split(":", 1)[1]
        valid = {"card_hover_lift", "card_accents", "xs_chip_style", "frosted_glass"}
        if target not in valid:
            raise SettingError(f"unknown appearance setting {target!r}")
        appr = dict(hub.settings.get("appearance") or {})
        val = _bool(value)
        appr[target] = val
        hub.settings["appearance"] = appr
        save_settings(hub.settings)
        return {"ok": True, "why": f"{target.replace('_', ' ')}: {'on' if val else 'off'}"}
    if key == "preset":
        if value not in PRESETS:
            raise SettingError(f"unknown preset {value!r}")
        ticker_merge({k: PRESETS[value][k] for k in PRESET_KEYS})
        return {"ok": True, "why": f"ticker: {PRESETS[value]['name']}"}
    if key == "interval_seconds":
        try:
            secs = int(value)
        except (TypeError, ValueError) as e:
            raise SettingError("seconds must be a whole number") from e
        if not 2 <= secs <= 60:
            raise SettingError("pick between 2 and 60 seconds")
        ticker_merge({"interval_seconds": secs})
        return {"ok": True, "why": f"each slide shows for {secs} s"}
    if key == "font_scale":
        if value not in FONT_SCALES:
            raise SettingError(f"unknown size {value!r}")
        if t is None:
            raise SettingError("the ticker isn't running")
        hub.cmds.put(("font_scale", value))
        return {"ok": True, "why": f"ticker text: {FONT_SCALES[value]['name']}"}
    if key in TICKER_BOOLS:
        ticker_merge({key: _bool(value)})
        return {"ok": True, "why": f"{key.replace('_', ' ')}: {'on' if _bool(value) else 'off'}"}
    if key.startswith("gpu:"):                 # which graphics chip an app uses (gpu_prefs.py)
        from . import gpu_prefs
        from .hub import save_settings
        choice = str(value)
        if choice not in gpu_prefs.CHOICES:
            raise SettingError("pick intel, amd or auto")
        if choice == "intel" and not gpu_prefs.intel_available():
            raise SettingError("the Intel graphics chip is off: enable iGPU Multi-Monitor in the BIOS first")
        target = key.split(":", 1)[1]
        installed = [a["key"] for a in gpu_prefs.APPS if gpu_prefs.app_paths(a)]
        keys = installed if target == "all" else [target]
        if target != "all" and target not in installed:
            raise SettingError(f"unknown or not installed app {target!r}")
        labels = gpu_prefs.set_choice(keys, choice)
        saved = dict(hub.settings.get("gpu_choices") or {})
        saved.update({k: choice for k in keys})
        hub.settings["gpu_choices"] = saved
        save_settings(hub.settings)
        chip = {"intel": "the Intel chip", "amd": "the AMD card", "auto": "Windows' choice"}[choice]
        return {"ok": True, "why": f"{', '.join(labels)} → {chip}. Restart {'them' if len(labels) > 1 else 'it'} to switch."}
    if key.startswith("slide:"):
        tag = key.split(":", 1)[1]
        if tag not in dict(SLIDE_LABELS):
            raise SettingError(f"unknown slide {tag!r}")
        if t is None:
            raise SettingError("the ticker isn't running")
        on = _bool(value)
        if not on and sum(1 for g, _ in SLIDE_LABELS if t.slides_enabled.get(g, True)) <= 1:
            raise SettingError("keep at least one slide on")
        hub.cmds.put(("slide", (tag, on)))
        return {"ok": True, "why": f"{dict(SLIDE_LABELS)[tag]}: {'shown' if on else 'hidden'}"}
    raise SettingError(f"unknown setting {key!r}")
