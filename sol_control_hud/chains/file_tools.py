"""Safe file tools for chains (OBVLT plans/LOCAL_AI_AUTOMATION_PLAN.md phase 1.5).

Tools (tool steps; arguments come only from the workflow, never from model output):
  list_files  {folder, glob="*.md", recursive=true, max_files=500, chunk_tokens=null, since_days=null}
              -> [{name, path, rel, size, modified, part, parts, start, end}]  (no text: it's read per item, lazily)
  read_text   {path} -> {name, path, text, no_text}          (md/txt/code; PDF via pypdf; scans -> no_text)
  git_changes {repo, since=null (7 days), max_file_lines=1500}
              -> {repo, base, head, files: [{file, status, added, deleted, diff | skipped}]}
  save_note   {path | folder+name, text, frontmatter={}} -> {path}   (name = any title; made into one safe file name)

Rules (checked on the real path: `..`, symlinks and junctions are resolved first):
- reads only under READ_ROOTS; writes only under WRITE_ROOTS; nothing is ever deleted;
- never reads .git/.venv/node_modules/.obsidian or secret-looking files (.env, keys, tokens, credentials);
- save_note only replaces a file this tool wrote itself (frontmatter `made_by: sol-chain`), never your own notes.
"""
from __future__ import annotations

import fnmatch
import json
import os
import re
import subprocess
import threading
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from pathlib import Path

import yaml

# pythonw has no console: without this every git call flashes a console window (09-26, the Code review gather)
NO_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0)
CHARS_PER_TOKEN = 3.0  # conservative, same as llm.py
MARKER = "sol-chain"


class FileToolError(Exception):
    pass


@dataclass
class Policy:
    read_roots: list[str] = field(default_factory=lambda: [r"D:\OBVLT", r"D:\Polymatica Vault", r"D:\Workspace", r"D:\Output",
                                                           r"D:\AI\Vault",
                                                           # Claude Code session logs, read-only, for the Daily work
                                                           # summary chain (Jake allowed it 2026-11-23); not all of AI\Cache
                                                           r"D:\AI\Cache\claude-log"])
    write_roots: list[str] = field(default_factory=lambda: [r"D:\OBVLT\1Notebook", r"D:\Output\chains", r"D:\AI\Vault\Chains"])
    repo_roots: list[str] = field(default_factory=lambda: [r"D:\Workspace"])


POLICY = Policy()
DENY_DIRS = {".git", ".venv", "venv", "node_modules", "__pycache__", ".obsidian", ".pytest_cache", ".trash"}
DENY_FILES = ["*.env", ".env*", "*.pem", "*.key", "*.pfx", "*.p12", "id_rsa*", "id_ed25519*", "*secret*", "*credential*",
              "*token*", "*.sqlite", "*.sqlite-*", "*.db", "*.kdbx"]
TEXT_EXT = {".md", ".txt", ".py", ".ps1", ".psm1", ".js", ".jsx", ".ts", ".tsx", ".json", ".yaml", ".yml", ".toml", ".ini",
            ".cfg", ".html", ".css", ".scss", ".sh", ".bat", ".cmd", ".rs", ".go", ".java", ".c", ".h", ".cpp", ".cs", ".sql",
            ".csv", ".xml", ".base", ".canvas", ".srt", ".vtt", ".log",
            ".jsonl"}   # JSON Lines: the Claude Code session logs the Daily work summary reads (2026-11-24)
# code review skip rules (plan pre-flight change 3): vendored / generated / lock files aren't reviewed
LOCK_FILES = {"package-lock.json", "yarn.lock", "pnpm-lock.yaml", "bun.lockb", "bun.lock", "poetry.lock", "uv.lock",
              "Cargo.lock", "composer.lock", "Gemfile.lock"}
VENDOR_PARTS = {"vendor", "vendors", "node_modules", "dist", "build", "third_party", "external", ".next", "coverage"}


def _real(path: str | Path) -> Path:
    return Path(os.path.realpath(os.path.expandvars(str(path))))


def _under(p: Path, roots: list[str]) -> bool:
    pn = os.path.normcase(str(p))
    for r in roots:
        rn = os.path.normcase(str(_real(r)))
        if pn == rn or pn.startswith(rn.rstrip("\\/") + os.sep):
            return True
    return False


def _denied(p: Path) -> str | None:
    if any(part.lower() in DENY_DIRS for part in p.parts):
        return "a tool/system folder"
    name = p.name.lower()
    if any(fnmatch.fnmatch(name, pat) for pat in DENY_FILES):
        return "a secret-looking or database file"
    return None


def check_read(path: str | Path, policy: Policy | None = None) -> Path:
    policy = policy or POLICY  # looked up at call time, so it can be changed (tests, config)
    p = _real(path)
    if not _under(p, policy.read_roots):
        raise FileToolError(f"not allowed to read {path} (outside {', '.join(policy.read_roots)})")
    why = _denied(p)
    if why:
        raise FileToolError(f"not allowed to read {path}: {why}")
    return p


def check_write(path: str | Path, policy: Policy | None = None) -> Path:
    policy = policy or POLICY
    p = _real(path)
    if not _under(p, policy.write_roots):
        raise FileToolError(f"not allowed to write {path} (chains write only under {', '.join(policy.write_roots)})")
    if _denied(p):
        raise FileToolError(f"not allowed to write {path}")
    return p


def safe_name(name: str, limit: int = 120) -> str:
    """A file name from any text (e.g. a title): no path separators, reserved characters or trailing dots."""
    name = re.sub(r'[<>:"/\\|?*\x00-\x1f]', " ", str(name))
    name = re.sub(r"\s+", " ", name).strip().strip(".")
    return (name[:limit].rstrip() or "untitled")


# ---- reading
def _read_pdf(p: Path) -> str:
    from pypdf import PdfReader
    reader = PdfReader(str(p))
    return "\n\n".join((page.extract_text() or "").strip() for page in reader.pages).strip()


def read_file(path: str | Path, policy: Policy | None = None) -> dict:
    p = check_read(path, policy)
    if not p.is_file():
        raise FileToolError(f"no such file: {path}")
    if p.suffix.lower() == ".pdf":
        text = _read_pdf(p)
    elif p.suffix.lower() in TEXT_EXT or not p.suffix:
        text = p.read_text(encoding="utf-8-sig", errors="replace")
    else:
        raise FileToolError(f"can't read {p.suffix} files as text: {path}")
    return {"name": p.name, "path": str(p), "text": text, "no_text": not text.strip()}


def read_item(item: dict, policy: Policy | None = None) -> str:
    """Text of one list_files item (only its part, if the file was split)."""
    f = read_file(item["path"], policy)
    if f["no_text"]:
        return "(this file has no text layer, e.g. a scanned PDF; nothing to read)"
    start, end = item.get("start"), item.get("end")
    return f["text"][start:end] if start is not None else f["text"]


def _split_points(text: str, max_chars: int) -> list[tuple[int, int]]:
    """Cut into parts of at most max_chars, at a paragraph or line break where possible."""
    parts, start = [], 0
    while len(text) - start > max_chars:
        cut = text.rfind("\n\n", start + max_chars // 2, start + max_chars)
        if cut == -1:
            cut = text.rfind("\n", start + max_chars // 2, start + max_chars)
        if cut == -1:
            cut = start + max_chars
        parts.append((start, cut)); start = cut
    parts.append((start, len(text)))
    return parts


def list_files(args: dict, ctx=None, policy: Policy | None = None) -> list[dict]:
    folder = check_read(args["folder"], policy)
    if not folder.is_dir():
        raise FileToolError(f"no such folder: {args['folder']}")
    globs = [g.strip() for g in str(args.get("glob") or "*.md").split(",") if g.strip()]
    recursive = bool(args.get("recursive", True))
    max_files = int(args.get("max_files", 500))
    chunk_tokens = args.get("chunk_tokens")
    since_days = args.get("since_days")
    cutoff = (datetime.now() - timedelta(days=float(since_days))).timestamp() if since_days not in (None, "") else None
    found: list[Path] = []
    for root, dirs, files in os.walk(folder):
        dirs[:] = sorted(d for d in dirs if d.lower() not in DENY_DIRS)
        for f in sorted(files):
            p = Path(root) / f
            if any(fnmatch.fnmatch(f.lower(), g.lower()) for g in globs) and not _denied(p) \
                    and (cutoff is None or p.stat().st_mtime >= cutoff):
                found.append(p)
        if not recursive:
            break
    if len(found) > max_files:
        raise FileToolError(f"{len(found)} files match in {folder} (limit {max_files}); narrow the glob or raise max_files")
    items = []
    for p in found:
        st = p.stat()
        base = {"name": p.name, "path": str(p), "rel": str(p.relative_to(folder)), "size": st.st_size,
                "modified": datetime.fromtimestamp(st.st_mtime).strftime("%Y-%m-%d %H:%M"), "part": 1, "parts": 1}
        if chunk_tokens and p.suffix.lower() in TEXT_EXT | {".pdf"}:
            try:
                text = read_file(p, policy)["text"]
            except (FileToolError, OSError, ValueError):
                text = ""
            spans = _split_points(text, int(int(chunk_tokens) * CHARS_PER_TOKEN)) if text else [(0, 0)]
            if len(spans) > 1:
                for n, (a, b) in enumerate(spans, 1):
                    items.append({**base, "name": f"{p.name} (part {n}/{len(spans)})", "part": n, "parts": len(spans),
                                  "start": a, "end": b})
                continue
        items.append(base)
    if ctx is not None:
        ctx.note(f"{len(found)} file(s), {len(items)} item(s)")
    return items


def read_text(args: dict, ctx=None, policy: Policy | None = None) -> dict:
    return read_file(args["path"], policy)


# ---- writing
def _made_by_us(p: Path) -> bool:
    try:
        head = p.read_text(encoding="utf-8-sig", errors="replace")[:2000]
    except OSError:
        return False
    m = re.match(r"^---\r?\n(.*?)\r?\n---", head, re.S)
    if not m:
        return False
    try:
        return (yaml.safe_load(m.group(1)) or {}).get("made_by") == MARKER
    except yaml.YAMLError:
        return False


def save_note(args: dict, ctx=None, policy: Policy | None = None) -> dict:
    if args.get("name") is not None:  # a title (maybe from model output): always one file name inside `folder`
        target = Path(str(args["folder"])) / (safe_name(args["name"]) + ".md")
    else:
        target = Path(str(args["path"]))
        target = target.with_name(safe_name(target.stem) + (target.suffix or ".md"))
    p = check_write(target, policy)
    if p.exists() and not _made_by_us(p):
        raise FileToolError(f"{p} already exists and wasn't written by a chain; not overwriting your note")
    front = {"made_by": MARKER, **(args.get("frontmatter") or {})}
    body = str(args.get("text") or "")
    text = "---\n" + yaml.safe_dump(front, sort_keys=False, allow_unicode=True).strip() + "\n---\n" + body.rstrip() + "\n"
    p.parent.mkdir(parents=True, exist_ok=True)
    tmp = p.with_name(f"{p.name}.{os.getpid()}.{threading.get_ident()}.tmp")
    try:
        tmp.write_text(text, encoding="utf-8")
        os.replace(tmp, p)  # atomic: Obsidian never sees a half-written note
    except Exception:
        try:
            tmp.unlink(missing_ok=True)
        except OSError:
            pass
        raise
    if ctx is not None:
        ctx.note(f"wrote {p}")
    return {"path": str(p)}


# A tool that had nothing to do (an empty inbox) returns {IDLE_KEY: True}; for a `kind: ingest` chain whose steps all say
# so, the runner leaves the result note alone and the daemon logs "idle" instead of "succeeded".
IDLE_KEY = "nothing_to_do"


# ---- git (code review)
def _git(repo: Path, *a: str) -> str:
    r = subprocess.run(["git", "-C", str(repo), *a], capture_output=True, text=True, encoding="utf-8", errors="replace",
                       timeout=120, creationflags=NO_WINDOW)
    if r.returncode != 0:
        raise FileToolError(f"git {' '.join(a[:2])} failed in {repo}: {r.stderr.strip()[:200]}")
    return r.stdout


def skip_reason(path: str, added: int | None, deleted: int | None, max_lines: int) -> str | None:
    name = path.rsplit("/", 1)[-1]
    parts = {x.lower() for x in path.split("/")[:-1]}
    if added is None:
        return "binary"
    if name in LOCK_FILES:
        return "lock file"
    if ".min." in name.lower() or name.lower().endswith((".map", ".wasm")):
        return "minified/generated"
    if parts & VENDOR_PARTS or (("public" in parts or "static" in parts) and name.lower().endswith((".js", ".css", ".wasm"))):
        return "vendored/build output"
    if _denied(Path(path)):
        return "secret-looking file"
    if (added or 0) + (deleted or 0) > max_lines:
        return f"too big ({added + deleted} changed lines; likely generated)"
    return None


def git_changes(args: dict, ctx=None, policy: Policy | None = None) -> dict:
    policy = policy or POLICY
    repo = check_read(args["repo"], policy)
    if not _under(repo, policy.repo_roots) or not (repo / ".git").exists():
        raise FileToolError(f"{args['repo']} isn't a git repo under {', '.join(policy.repo_roots)}")
    max_lines = int(args.get("max_file_lines", 1500))
    head = _git(repo, "rev-parse", "HEAD").strip()
    since = args.get("since")
    if since and re.fullmatch(r"[0-9a-f]{7,40}", str(since)):
        base = str(since)
    else:
        when = str(since) if since else (datetime.now() - timedelta(days=7)).strftime("%Y-%m-%d %H:%M")
        base = _git(repo, "rev-list", "-1", f"--before={when}", "HEAD").strip()
        if not base:  # the repo is younger than that: compare against Git's empty tree
            base = "4b825dc642cb6eb9a060e54bf8d69288fbee4904"
    files = []
    if base != head:
        status = {}
        for line in _git(repo, "diff", "--name-status", "--no-renames", base, head).splitlines():
            st, _, f = line.partition("\t")
            status[f] = st[:1]
        for line in _git(repo, "diff", "--numstat", "--no-renames", base, head).splitlines():
            a, d, f = line.split("\t", 2)
            added, deleted = (None, None) if a == "-" else (int(a), int(d))
            entry = {"file": f, "status": status.get(f, "M"), "added": added, "deleted": deleted}
            why = skip_reason(f, added, deleted, max_lines)
            if why:
                entry["skipped"] = why
            elif entry["status"] == "D":
                entry["diff"] = "(file deleted)"
            else:
                entry["diff"] = _git(repo, "diff", "-U3", "--no-renames", base, head, "--", f)
            files.append(entry)
    if ctx is not None:
        ctx.note(f"{repo.name}: {len(files)} changed file(s), {sum(1 for f in files if 'skipped' in f)} skipped")
    return {"repo": str(repo), "name": repo.name, "base": base, "head": head, "files": files,
            "reviewable": [f for f in files if "diff" in f]}


def scan_stale_notes(args: dict, ctx=None, policy: Policy | None = None) -> dict:
    """Scans notes older than `days` (default 30) under 1Notebook or specified folder for condensation."""
    policy = policy or POLICY
    folder = check_read(args.get("folder", r"D:\OBVLT\1Notebook"), policy)
    nested = args.get("args") if isinstance(args.get("args"), dict) else {}
    days = int(args.get("days") or nested.get("days") or 30)
    cutoff = datetime.now() - timedelta(days=days)
    candidates = []
    limit = int(args.get("limit") or nested.get("limit") or 25)

    subdirs = args.get("subdirs") or ["Reviews", "Answers", "Daily", "Scratch"]
    protected = {"chains", "ideas", "school", "research", "projects", "guides", "templates", "archive", "digests"}

    search_dirs = []
    if folder.is_dir():
        search_dirs.append(folder)
        for s in subdirs:
            sub = folder / s
            if sub.is_dir() and sub.name.lower() not in protected:
                search_dirs.append(sub)

    seen_paths = set()
    for d in search_dirs:
        for p in d.glob("*.md"):
            if not p.is_file() or p.name.startswith("_") or p.name.startswith("."):
                continue
            if any(part.lower() in protected for part in p.parts):
                continue
            real_p = _real(p)
            if real_p in seen_paths:
                continue
            seen_paths.add(real_p)

            mtime = datetime.fromtimestamp(p.stat().st_mtime)
            if mtime > cutoff:
                continue

            try:
                checked = check_read(p, policy)
            except FileToolError:
                continue

            try:
                head = checked.read_text(encoding="utf-8-sig", errors="replace")[:2000]
                fm_m = re.match(r"^---\r?\n(.*?)\r?\n---", head, re.S)
                fm = yaml.safe_load(fm_m.group(1)) if fm_m else {}
                if not isinstance(fm, dict):
                    fm = {}
            except Exception:
                fm = {}

            if fm.get("archive") is False or fm.get("keep") is True or str(fm.get("status", "")).lower() in ("permanent", "active"):
                continue

            try:
                text = read_file(checked, policy).get("text", "")
            except FileToolError:
                continue
            month = mtime.strftime("%Y-%m")
            delta = datetime.now() - mtime
            days_old = int(delta.total_seconds() / 86400)
            candidates.append({
                "name": p.name,
                "path": str(p),
                "month": month,
                "days_old": days_old,
                "text": text[:8000],
            })
            if len(candidates) >= limit:
                break
        if len(candidates) >= limit:
            break

    if ctx is not None:
        ctx.note(f"scanned {len(candidates)} stale note(s) older than {days} days")
    return {"notes": candidates, "count": len(candidates)}


def archive_note(args: dict, ctx=None, policy: Policy | None = None) -> dict:
    """Safely relocates a note into Archive/<month>/ with a backlink banner (never deletes)."""
    policy = policy or POLICY
    src = check_write(args["path"], policy)
    if not src.is_file():
        raise FileToolError(f"file does not exist: {src}")

    mtime = datetime.fromtimestamp(src.stat().st_mtime)
    month = str(args.get("month") or mtime.strftime("%Y-%m"))
    dest_dir = check_write(args.get("dest_folder") or ((src.parent if src.parent.name == "1Notebook" else src.parents[1]) / "Archive" / month), policy)
    dest_dir.mkdir(parents=True, exist_ok=True)

    target = dest_dir / src.name
    if target.exists():
        target = dest_dir / f"{src.stem}_{int(datetime.now().timestamp())}{src.suffix}"

    digest = str(args.get("digest") or f"Digests/{month} Summary")
    banner = f"> [!NOTE] Archived Note\n> Condensed into [[{digest}]] on {datetime.now().strftime('%Y-%m-%d')}.\n\n"

    content = src.read_text(encoding="utf-8-sig", errors="replace")
    fm_m = re.match(r"^(---\r?\n.*?\r?\n---(?:\r?\n)?)", content, re.S)
    if fm_m:
        new_content = fm_m.group(1) + banner + content[len(fm_m.group(1)):]
    else:
        new_content = banner + content

    from ..paths import atomic_write_text
    atomic_write_text(target, new_content)
    src.unlink()

    manifest = dest_dir / "_archived.md"
    if not manifest.exists():
        manifest.write_text(f"# Archived {month}\n\n| File | From | Digest | Archived |\n|---|---|---|---|\n", encoding="utf-8")
    with open(manifest, "a", encoding="utf-8") as f:
        f.write(f"| {src.name} | {src.parent.name} | [[{digest}]] | {datetime.now().strftime('%Y-%m-%d')} |\n")

    if ctx is not None:
        ctx.note(f"archived {src.name} -> {target}")
    return {"archived": str(target), "source": str(src), "month": month}


def sync_tasks(args: dict, ctx=None, policy: Policy | None = None) -> dict:
    """Sync a list of tasks into 1Notebook/Tasks.md, deduplicating against existing open tasks."""
    raw_tasks = args.get("tasks")
    if isinstance(raw_tasks, dict):
        raw_tasks = raw_tasks.get("tasks") or []
    elif isinstance(raw_tasks, str):
        text = raw_tasks.strip()
        fenced = re.fullmatch(r"```[a-zA-Z]*\s*(.*?)\s*```", text, re.S)   # a model often wraps its JSON in a code fence
        if fenced:
            text = fenced.group(1).strip()
        try:
            parsed = json.loads(text)
            raw_tasks = parsed.get("tasks") if isinstance(parsed, dict) else (parsed if isinstance(parsed, list) else [raw_tasks])
        except (ValueError, TypeError):
            if text[:1] in "[{":   # broken/truncated JSON: never write it into Tasks.md as a "task"
                raise FileToolError("sync_tasks: the task list is not valid JSON (cut off?); nothing was written") from None
            raw_tasks = [raw_tasks]
        if not isinstance(raw_tasks, list):
            raw_tasks = []
    elif not isinstance(raw_tasks, list):
        raw_tasks = []

    target_file = Path(args.get("file") or r"D:\OBVLT\1Notebook\Tasks.md")
    p = check_write(target_file, policy)

    existing_text = ""
    before_mtime: int | None = None
    if p.exists():
        try:
            before_mtime = p.stat().st_mtime_ns
            existing_text = p.read_bytes().decode("utf-8")
        except (OSError, UnicodeDecodeError):
            pass
    eol = "\r\n" if "\r\n" in existing_text else "\n"

    existing_open = []
    for line in existing_text.splitlines():
        if line.strip().startswith("- [ ]"):
            cleaned = re.sub(r"^- \[ \]\s*", "", line.strip()).lower()
            cleaned = re.sub(r"\s*\(.*?\)\s*$", "", cleaned).strip()
            if cleaned:
                existing_open.append(cleaned)

    added = []
    lines_to_add = []
    for item in raw_tasks:
        if isinstance(item, dict):
            task_str = str(item.get("task") or "").strip()
            due = str(item.get("due") or "").strip()
            loop = str(item.get("loop") or "").strip()
            src = str(item.get("source") or "").strip()
            meta = []
            if due and due.lower() not in ("none", "null", ""):
                meta.append(f"due: {due}")
            if loop and loop.lower() not in ("none", "null", ""):
                meta.append(f"loop: {loop}")
            if src and src.lower() not in ("none", "null", ""):
                meta.append(f"from: {src}")
            suffix = f" ({', '.join(meta)})" if meta else ""
        else:
            task_str = str(item).strip()
            suffix = ""

        if not task_str:
            continue

        clean_task = task_str.lower()
        if any(clean_task == ex or (len(clean_task) > 10 and clean_task in ex) for ex in existing_open):
            continue

        line = f"- [ ] {task_str}{suffix}"
        lines_to_add.append(line)
        added.append(task_str)
        existing_open.append(clean_task)

    if lines_to_add:
        if not existing_text.strip():
            new_text = f"# Tasks{eol}{eol}## Open{eol}" + eol.join(lines_to_add) + f"{eol}{eol}## Completed{eol}"
        else:
            lines = existing_text.replace("\r\n", "\n").split("\n")
            open_idx = -1
            for idx, ln in enumerate(lines):
                if ln.strip().lower() == "## open":
                    open_idx = idx
                    break
            if open_idx != -1:
                lines[open_idx + 1:open_idx + 1] = lines_to_add
                new_text = eol.join(lines)
            else:
                new_text = existing_text.rstrip("\r\n") + f"{eol}{eol}## Open{eol}" + eol.join(lines_to_add) + eol

        p.parent.mkdir(parents=True, exist_ok=True)
        tmp = p.with_name(f"{p.stem}.{os.getpid()}.{threading.get_ident()}.tmp")
        try:
            tmp.write_bytes(new_text.encode("utf-8"))
            cur_mtime = p.stat().st_mtime_ns if p.exists() else None
            if cur_mtime != before_mtime:
                raise FileToolError(f"{p.name} changed on disk during sync_tasks")
            os.replace(tmp, p)
        finally:
            try:
                tmp.unlink(missing_ok=True)
            except OSError:
                pass

    total_open = len(existing_open)
    if ctx is not None:
        ctx.note(f"synced tasks: {len(added)} added, {total_open} total open")
    return {"ok": True, "added": len(added), "total_open": total_open, "tasks": added}


TOOLS = {"list_files": list_files, "read_text": read_text, "save_note": save_note, "git_changes": git_changes,
         "scan_stale_notes": scan_stale_notes, "archive_note": archive_note, "sync_tasks": sync_tasks}

