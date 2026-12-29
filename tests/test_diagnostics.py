"""Tests for Phase 1.4: 1-click secret-scrubbed diagnostic snapshot bundle."""
from types import SimpleNamespace

from sol_control_hud import diagnostics


class _FakeCollector:
    def __init__(self, val):
        self._val = val

    def get(self):
        return self._val


class _FakeHub:
    def __init__(self):
        self.collectors = {
            "llama_swap": _FakeCollector({"up": True, "running": [{"model": "sol-fast"}]}),
            "ollama": _FakeCollector({"up": True, "version": "0.1-llamacpp-shim", "loaded": []}),
            "gpu": _FakeCollector({"available": True, "name": "RX 9070 XT", "load_percent": 12, "vram_used_gb": 8, "vram_total_gb": 16}),
            "vram": _FakeCollector({"available": True, "evicted": False, "ai": {"dedicated_gb": 8, "shared_gb": 0}, "verdict": "OK", "spare_gb": 4, "others_gb": 2}),
            "displays": _FakeCollector({"available": False}),
            "speed": _FakeCollector({"available": True, "model": "sol-fast", "tps": 85.0, "usual": 90, "slow": False}),
            "memory": _FakeCollector({"used_gb": 24.0, "total_gb": 96.0, "percent": 25.0}),
            "disks": _FakeCollector([{"drive": "C", "free_gb": 500, "percent": 40}]),
            "backups": _FakeCollector({"latest": "b.tar", "age_hours": 1.0, "stale": False}),
            "wsl": _FakeCollector({"available": True, "state": "Running", "failed_units": []}),
            "stability": _FakeCollector({"available": True, "whea": 0, "unexpected_reboots": 0, "gpu_driver_resets": 0}),
            "top_procs": _FakeCollector({"processes": [{"name": "python.exe", "pid": 123, "cpu": 4.2, "ram_mb": 200}]}),
        }
        self.snapshot = SimpleNamespace(
            gpu_load=12, gpu_temp=50, gpu_hotspot=60,
            vram_used_gb=8.0, vram_total_gb=16.0, vram_spilled_gb=0.0,
            ai_mode="desk", ai_model="sol-fast", ai_tps=85.0,
            ram_used_gb=24.0, ram_total_gb=96.0, ram_percent=25.0,
            disks=[{"drive": "C", "free_gb": 500}],
        )

    def health_report(self):
        return {
            "level": "ok",
            "pid": 999,
            "restarts": {"day": 0, "week": 1},
            "stale": [],
            "timing": [{"name": "gpu", "avg_ms": 15}],
            "errors": [{"source": "hub.log", "text": "api_key=my_super_secret_value_12345"}],
            "handled": {"recent": [{"where": "git", "text": "Bearer eyJhbGciOiJIUzI1NiIsInR5cCI6IkpXVCJ9"}]},
        }


def test_scrub_secrets_redacts_tokens_and_luks():
    fake_google = "AIza" + "SyDummyKeyValue1234567890abcdef"
    fake_openai = "sk-" + "1234567890abcdefghijklmnop"
    fake_gh = "ghp_" + "1234567890abcdefghijklmnop"
    raw = (
        f"key={fake_google} "
        f"openai={fake_openai} "
        f"gh={fake_gh} "
        "auth: Bearer abcdef1234567890 "
        "pass=superSecretPassword "
        "luks_val=MyPrivateLuksPassphrase"
    )
    out = diagnostics.scrub_secrets(raw, extra_secrets=["MyPrivateLuksPassphrase"])
    assert "AIzaSyDummyKeyValue" not in out
    assert "sk-1234567890" not in out
    assert "ghp_1234567890" not in out
    assert "abcdef1234567890" not in out
    assert "superSecretPassword" not in out
    assert "MyPrivateLuksPassphrase" not in out


def test_build_diagnostic_bundle_format_cap_and_scrub():
    md = diagnostics.build_diagnostic_bundle(_FakeHub(), extra_secrets=[])
    assert md.startswith("# SOL Control HUD Diagnostic Snapshot")
    assert "## Doctor Checks" in md
    assert "## HUD Health" in md
    assert "## Snapshot" in md
    assert len(md.encode("utf-8")) < 12_000
    assert "my_super_secret_value_12345" not in md
    assert "eyJhbGciOiJIUzI1NiIsInR5cCI6IkpXVCJ9" not in md
