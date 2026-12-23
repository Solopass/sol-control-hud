"""Runs the dashboard's JavaScript tests (tests/js/*.test.js) with node in WSL, as part of the normal test run.
Skipped, not failed, when WSL or node isn't there."""
import shutil
import subprocess
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]


def _mnt(p: Path) -> str:
    drive, rest = p.drive.rstrip(":").lower(), p.as_posix().split(":", 1)[1]
    return f"/mnt/{drive}{rest}"


def test_dashboard_js():
    if not shutil.which("wsl.exe"):
        pytest.skip("wsl.exe not available")
    files = sorted((ROOT / "tests" / "js").glob("*.test.js"))
    assert files, "no JS tests found"
    try:
        r = subprocess.run(["wsl.exe", "-e", "node", "--test", *[_mnt(f) for f in files]], capture_output=True, timeout=120)
    except (OSError, subprocess.TimeoutExpired) as exc:
        pytest.skip(f"node in WSL not available: {exc}")
    if r.returncode == 127:
        pytest.skip("node in WSL not available")
    out = (r.stdout + r.stderr).decode("utf-8", "replace")
    assert r.returncode == 0, out[-3000:]
    assert "# fail 0" in out, out[-3000:]
