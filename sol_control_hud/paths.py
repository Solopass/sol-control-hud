"""Where the app keeps its files. One place, so moving a module never breaks a path (sol-hud counted parent
folders from each file).  SOL_CONTROL_DATA overrides the data folder (tests, a second copy side by side)."""
import json
import os
import threading
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[1]                     # the repo folder
DATA_DIR = Path(os.environ.get("SOL_CONTROL_DATA", ROOT / "data"))   # settings, logs, run history (gitignored)
WORKFLOWS = ROOT / "workflows"


def atomic_write_text(path: Path, text: str, encoding: str = "utf-8", *, newline: str | None = None) -> None:
    """Write text atomically using a PID+thread-unique temp file next to `path`."""
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f"{path.stem}.{os.getpid()}.{threading.get_ident()}.tmp")
    try:
        tmp.write_text(text, encoding=encoding, newline=newline)
        tmp.replace(path)
    except OSError:
        try:
            tmp.unlink(missing_ok=True)
        except OSError:
            pass
        raise


def atomic_write_json(path: Path, data: Any, *, encoding: str = "utf-8", **json_kwargs: Any) -> None:
    """Serialize `data` as JSON and write it atomically."""
    atomic_write_text(path, json.dumps(data, **json_kwargs), encoding=encoding)
