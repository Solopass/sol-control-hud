"""Find and safely clear stuck Windows pytest temp symlinks/junctions (e.g. %TEMP%\\pytest-of-*\\pytest-current)."""
from __future__ import annotations

import os
import stat
import sys
import tempfile
from pathlib import Path
from typing import Any

_REPARSE_ATTR = getattr(stat, "FILE_ATTRIBUTE_REPARSE_POINT", 0x0400)
_DIR_ATTR = getattr(stat, "FILE_ATTRIBUTE_DIRECTORY", 0x0010)


def _temp_root(override: Path | None = None) -> Path:
    return Path(override) if override is not None else Path(tempfile.gettempdir())


def _is_reparse_or_link(path: Path) -> tuple[bool, bool]:
    """Return (is_link_or_reparse, is_dir_like) using lstat so we never follow the link."""
    try:
        st = os.lstat(path)
    except OSError:
        return False, False
    attrs = getattr(st, "st_file_attributes", 0)
    is_link = stat.S_ISLNK(st.st_mode) or bool(attrs & _REPARSE_ATTR)
    is_dir = stat.S_ISDIR(st.st_mode) or bool(attrs & _DIR_ATTR)
    return is_link, is_dir


def _is_allowed_target(path: Path, temp_root: Path | None = None) -> bool:
    """Strictly allowlist direct children of `<temp_root>/pytest-of-*` without following symlinks."""
    root = os.path.normcase(os.path.abspath(str(_temp_root(temp_root))))
    norm = os.path.normcase(os.path.abspath(str(path)))
    parent = os.path.dirname(norm)
    grandparent = os.path.dirname(parent)
    parent_name = os.path.basename(parent)
    return (
        grandparent == root
        and parent_name.startswith("pytest-of-")
        and bool(os.path.basename(norm))
    )


def _read_link_target(path: Path) -> str:
    try:
        return os.readlink(path)
    except OSError:
        return ""


def _probe_link_status(path: Path) -> str | None:
    """Return a short reason string if the link looks stuck/broken, else None."""
    name = path.name.lower()
    target = _read_link_target(path)
    try:
        # Try stating the target; broken symlinks raise FileNotFoundError/OSError.
        os.stat(path)
        if name == "pytest-current":
            return "stale pytest-current link"
        return None
    except PermissionError:
        return "access denied"
    except FileNotFoundError:
        return f"broken link ({target})" if target else "broken link"
    except OSError as exc:
        return f"unreadable ({type(exc).__name__})"


def find_stuck_pytest_links(temp_root: Path | None = None) -> list[dict[str, str]]:
    """Scan `<temp_root>/pytest-of-*` for stuck or broken pytest symlinks/junctions."""
    root = _temp_root(temp_root)
    if not root.is_dir():
        return []
    found: list[dict[str, str]] = []
    try:
        parents = sorted(p for p in root.iterdir() if p.is_dir() and p.name.lower().startswith("pytest-of-"))
    except OSError:
        return []
    for parent in parents:
        try:
            entries = sorted(parent.iterdir())
        except OSError:
            continue
        for entry in entries:
            is_link, _is_dir = _is_reparse_or_link(entry)
            if not is_link:
                continue
            reason = _probe_link_status(entry)
            if reason is None:
                continue
            found.append({
                "path": str(entry),
                "name": entry.name,
                "parent": parent.name,
                "target": _read_link_target(entry),
                "reason": reason,
            })
    return found


def clear_stuck_link(raw_path: str, temp_root: Path | None = None, *, allow_uac: bool = True) -> dict[str, Any]:
    """Remove an allowlisted pytest temp link itself (never its target contents).

    Tries normal `rmdir`/`unlink` first; on Windows `PermissionError` (WinError 5),
    requests a single UAC prompt via ShellExecuteW('runas') for that exact path.
    """
    raw = str(raw_path or "").strip()
    if not raw:
        return {"ok": False, "why": "missing path"}
    path = Path(raw)
    if not _is_allowed_target(path, temp_root):
        return {"ok": False, "why": "path is outside %TEMP%\\pytest-of-*"}
    is_link, is_dir = _is_reparse_or_link(path)
    if not is_link:
        if not path.exists():
            return {"ok": True, "why": f"{path.name} is already gone"}
        return {"ok": False, "why": f"{path.name} is not a symlink or junction"}

    try:
        if is_dir:
            os.rmdir(path)
        else:
            os.unlink(path)
        return {"ok": True, "elevated": False, "why": f"Cleared {path.name}"}
    except FileNotFoundError:
        return {"ok": True, "elevated": False, "why": f"{path.name} is already gone"}
    except PermissionError as exc:
        if allow_uac and sys.platform == "win32":
            import ctypes
            verb = "rmdir" if is_dir else "del /f /q"
            params = f'/c {verb} "{path}"'
            rc = ctypes.windll.shell32.ShellExecuteW(None, "runas", "cmd.exe", params, None, 0)
            if rc > 32:
                return {
                    "ok": True,
                    "elevated": True,
                    "why": f"Requested admin approval (UAC) to clear {path.name}",
                }
            return {"ok": False, "elevated": False, "why": f"UAC prompt declined or failed (code {rc})"}
        return {"ok": False, "elevated": False, "why": f"Access denied clearing {path.name}: {exc}"}
    except OSError as exc:
        return {"ok": False, "elevated": False, "why": f"Could not clear {path.name}: {exc}"}
