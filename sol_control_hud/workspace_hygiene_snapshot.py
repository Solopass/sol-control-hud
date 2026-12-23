"""Allowlist, Markdown report formatting, and snapshot I/O for SOL Workspace Hygiene."""
from __future__ import annotations

import hashlib
import json
from pathlib import Path

from . import paths, swallow


def allowlist_path() -> Path:
    from . import workspace_hygiene as _wh
    return paths.DATA_DIR / _wh.ALLOWLIST_FILENAME


def load_allowlist(config_path: Path | None = None) -> dict[str, set[str]]:
    """Load optional git-ignored hygiene allowlist from data/hygiene-ignore.json."""
    target = config_path or allowlist_path()
    empty: dict[str, set[str]] = {
        "ignore_repos": set(),
        "ignore_local_only": set(),
        "ignore_risky_files": set(),
        "ignore_ai_docs": set(),
        "ignore_secrets_sha256": set(),
    }
    if not target.is_file():
        return empty
    try:
        raw = json.loads(target.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        swallow.note("workspace_hygiene.load_allowlist")
        return empty
    if not isinstance(raw, dict):
        return empty
    for key in empty:
        vals = raw.get(key)
        if isinstance(vals, list):
            if key == "ignore_secrets_sha256":
                empty[key] = {str(v).strip().lower() for v in vals if str(v).strip()}
            else:
                empty[key] = {str(v).strip().replace("\\", "/") for v in vals if str(v).strip()}
    return empty


def _secret_in(text: str, allowed: set[str]) -> str:
    """The label of the first secret in `text`, or "". `allowed` holds SHA-256 hashes of exact values that are known
    fakes (`ignore_secrets_sha256`), so the list itself never contains one; any other value still counts."""
    from . import workspace_hygiene as _wh
    for label, rx in _wh.SECRET_CONTENT_PATTERNS:
        for m in rx.finditer(text):
            if not allowed or hashlib.sha256(m[0].encode()).hexdigest() not in allowed:
                return label
    return ""


def init_allowlist_file(config_path: Path | None = None) -> tuple[Path, bool]:
    """Create a starter git-ignored hygiene-ignore.json if missing. Returns (path, created)."""
    target = config_path or allowlist_path()
    if target.exists():
        return target, False
    target.parent.mkdir(parents=True, exist_ok=True)
    template = {
        "ignore_repos": [],
        "ignore_local_only": [],
        "ignore_risky_files": [],
        "ignore_ai_docs": [],
        "ignore_secrets_sha256": [],
    }
    paths.atomic_write_text(target, json.dumps(template, indent=2) + "\n", encoding="utf-8")
    return target, True


def format_markdown_report(data: dict) -> str:
    from .workspace_hygiene import _fmt_bytes
    lines = [
        f"# Workspace Hygiene Report — `{data['workspace']}`",
        "",
        f"- **Generated:** {data['generated_at']}",
        f"- **Remotes fetched:** {data.get('fetched_at') or 'no (ahead/behind as of the last fetch)'}",
        f"- **Hygiene Score:** **{data['score']}/100 ({data['grade']})**",
        f"- **Folders:** {data['total_folders']} total | {data['repos_with_remote']} w/ remote | {len(data['local_only'])} local-only | {len(data['no_git'])} no-`.git`",
        "",
    ]
    if data["deductions"]:
        lines.append("## Score Deductions")
        for d in data["deductions"]:
            lines.append(f"- {d}")
        lines.append("")
    if data.get("fetch_failed"):
        lines.append("## Fetch Failed (ahead/behind may be old)")
        lines.append(", ".join(f"`{r}`" for r in data["fetch_failed"]))
        lines.append("")
    if data["ahead"]:
        lines.append("## Ahead of Remote")
        for item in data["ahead"]:
            lines.append(f"- `{item['repo']}` (+{item['count']} — `{item['branch']}`)")
        lines.append("")
    if data.get("not_on_main"):
        lines.append("## Not on main yet (by setting)")
        for item in data["not_on_main"]:
            lines.append(f"- `{item['repo']}` (+{item['count']}, {item['where']})")
        lines.append("")
    if data.get("not_unpacked"):
        lines.append("## Files Not Unpacked")
        for item in data["not_unpacked"]:
            lines.append(f"- `{item['repo']}`: {item['why']}")
        lines.append("")
    if data["local_only"]:
        lines.append("## Local-Only Git Repos")
        lines.append(", ".join(f"`{r}`" for r in data["local_only"]))
        lines.append("")
    if data["dubious"]:
        lines.append("## Dubious Ownership (SID Mismatch)")
        lines.append(", ".join(f"`{r}`" for r in data["dubious"]))
        lines.append("")
    if data["missing_gitignore"]:
        lines.append("## Missing `.gitignore`")
        lines.append(", ".join(f"`{r}`" for r in data["missing_gitignore"]))
        lines.append("")
    if data["bloated_ai_docs"]:
        lines.append("## Oversized AI Instruction Docs (>12 KB / >200 lines)")
        for doc in data["bloated_ai_docs"]:
            lines.append(f"- `{doc['file']}` — {_fmt_bytes(doc['bytes'])}, {doc['lines']} lines")
        lines.append("")
    if data["risky_tracked_files"]:
        lines.append("## Risky Tracked Filenames")
        for f in data["risky_tracked_files"]:
            lines.append(f"- `{f}`")
        lines.append("")
    return "\n".join(lines).rstrip() + "\n"


def _write_hygiene_snapshot(data: dict, data_dir: Path | None = None) -> tuple[Path, Path]:
    from . import workspace_hygiene as _wh
    target_dir = data_dir or paths.DATA_DIR
    target_dir.mkdir(parents=True, exist_ok=True)
    json_path = target_dir / _wh.LATEST_REPORT_JSON
    md_path = target_dir / _wh.LATEST_REPORT_MD
    paths.atomic_write_text(json_path, json.dumps(data, indent=2) + "\n", encoding="utf-8")
    paths.atomic_write_text(md_path, format_markdown_report(data), encoding="utf-8")
    return json_path, md_path


def save_hygiene_snapshot(workspace: Path, data_dir: Path | None = None, fetch_info: dict | None = None) -> tuple[Path, Path, dict]:
    from . import workspace_hygiene as _wh
    data = {**_wh._compute_hygiene_data(workspace), **(fetch_info or {})}
    json_path, md_path = _write_hygiene_snapshot(data, data_dir=data_dir)
    return json_path, md_path, data


def load_latest_snapshot(data_dir: Path | None = None) -> dict | None:
    from . import workspace_hygiene as _wh
    target = (data_dir or paths.DATA_DIR) / _wh.LATEST_REPORT_JSON
    if not target.is_file():
        return None
    try:
        raw = json.loads(target.read_text(encoding="utf-8"))
        return raw if isinstance(raw, dict) else None
    except (OSError, json.JSONDecodeError):
        swallow.note("workspace_hygiene.load_latest_snapshot")
        return None
