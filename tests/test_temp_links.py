"""Unit tests for sol_control_hud.temp_links (no real %TEMP% mutation, no UAC prompts)."""
from __future__ import annotations

import os
from pathlib import Path
from unittest import mock

from sol_control_hud import temp_links


def test_is_allowed_target_strict_scope(tmp_path: Path):
    parent = tmp_path / "pytest-of-tester"
    parent.mkdir()
    ok = parent / "pytest-current"
    assert temp_links._is_allowed_target(ok, temp_root=tmp_path) is True
    assert temp_links._is_allowed_target(tmp_path / "other" / "pytest-current", temp_root=tmp_path) is False
    assert temp_links._is_allowed_target(parent / "sub" / "pytest-current", temp_root=tmp_path) is False
    assert temp_links._is_allowed_target(parent / ".." / "outside", temp_root=tmp_path) is False


def test_clear_refuses_outside_allowlist(tmp_path: Path):
    outside = tmp_path / "not-pytest" / "link"
    res = temp_links.clear_stuck_link(str(outside), temp_root=tmp_path, allow_uac=False)
    assert res["ok"] is False
    assert "outside" in res["why"]


def test_clear_refuses_real_directory(tmp_path: Path):
    parent = tmp_path / "pytest-of-tester"
    real_dir = parent / "pytest-current"
    real_dir.mkdir(parents=True)
    res = temp_links.clear_stuck_link(str(real_dir), temp_root=tmp_path, allow_uac=False)
    assert res["ok"] is False
    assert "not a symlink or junction" in res["why"]
    assert real_dir.is_dir()


def test_find_and_clear_broken_symlink(tmp_path: Path):
    parent = tmp_path / "pytest-of-tester"
    parent.mkdir()
    link = parent / "pytest-current"
    target = parent / "does-not-exist"
    try:
        os.symlink(target, link, target_is_directory=True)
    except (OSError, NotImplementedError):
        # Windows without symlink privilege; verify clear handles PermissionError path via mock instead.
        with mock.patch.object(temp_links, "_is_reparse_or_link", return_value=(True, True)), \
             mock.patch("os.rmdir", side_effect=PermissionError("Access is denied")):
            res = temp_links.clear_stuck_link(str(link), temp_root=tmp_path, allow_uac=False)
            assert res["ok"] is False
            assert "Access denied" in res["why"]
        return

    found = temp_links.find_stuck_pytest_links(temp_root=tmp_path)
    assert len(found) == 1
    assert found[0]["name"] == "pytest-current"
    assert "broken link" in found[0]["reason"]

    res = temp_links.clear_stuck_link(str(link), temp_root=tmp_path, allow_uac=False)
    assert res["ok"] is True
    assert not link.exists() and not link.is_symlink()


def test_windows_dir_symlink_uses_rmdir(tmp_path: Path):
    import stat as _stat
    from types import SimpleNamespace

    parent = tmp_path / "pytest-of-tester"
    parent.mkdir()
    link = parent / "pytest-current"
    fake_stat = SimpleNamespace(
        st_mode=_stat.S_IFLNK | 0o777,
        st_file_attributes=temp_links._REPARSE_ATTR | temp_links._DIR_ATTR,
    )
    with mock.patch("os.lstat", return_value=fake_stat), \
         mock.patch("os.rmdir") as mock_rmdir, \
         mock.patch("os.unlink") as mock_unlink:
        res = temp_links.clear_stuck_link(str(link), temp_root=tmp_path, allow_uac=False)
    assert res["ok"] is True
    mock_rmdir.assert_called_once_with(link)
    mock_unlink.assert_not_called()
