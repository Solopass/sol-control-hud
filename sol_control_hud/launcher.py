"""Start, stop and open projects and media services from the dashboard.

Same contract as the Localhost card's close button: the page sends a *name* and nothing else that matters. Commands,
folders and URLs are looked up here, in `launchpad.yaml` or the project's own `.claude/launch.json`, and the current
state is re-read before acting (already running -> say so; port taken by something else -> refuse).

Started processes are detached (no console window, a process group of their own, outside the HUD's job object if
Windows allows it), so they keep running when the HUD restarts. Their output goes to data/launch-logs/<name>.log.
Stopping a Windows dev server goes through `ports.close_listener`, which re-checks that it may be closed.
"""
from __future__ import annotations

import json
import os
import psutil
import re
import shutil
import sqlite3
import subprocess
import tempfile
import time
from pathlib import Path

from .data.collectors import projects as projects_mod
from .paths import DATA_DIR

LOG_DIR = DATA_DIR / "launch-logs"
NO_WINDOW = 0x08000000
NEW_GROUP = 0x00000200
BREAKAWAY = 0x01000000
BUN_FALLBACK = Path(os.environ.get("LOCALAPPDATA", "")) / ("Microsoft/WinGet/Packages/Oven-sh.Bun_Microsoft.Winget.Source_"
                                                           "8wekyb3d8bbwe/bun-windows-x64/bun.exe")
BUSY_STATUSES = {"queued", "running", "processing", "downloading", "transcribing", "pending"}
HTTP_TIMEOUT = 4.0


class LaunchError(Exception):
    pass


# ---------------------------------------------------------------- processes
def resolve_exe(name: str) -> str:
    """An absolute path for the first word of a command: as given if it exists, else from PATH, else bun's winget home
    (the HUD may run with a PATH that has no bun on it)."""
    if Path(name).is_absolute():
        if Path(name).exists():
            return name
        raise LaunchError(f"{name} doesn't exist")
    found = shutil.which(name)
    if found:
        return found
    if name.lower() in ("bun", "bun.exe") and BUN_FALLBACK.exists():
        return str(BUN_FALLBACK)
    raise LaunchError(f"can't find {name!r} on this PC")


LEAKY_ENV = {"PORT", "HOST", "VIRTUAL_ENV", "PYTHONHOME", "PYTHONPATH"}


def child_env(env: dict | None = None) -> dict:
    """The HUD's environment minus what belongs to the HUD: an inherited PORT made a Bun dev server ignore its own
    --port (it took the HUD's), and the HUD's Python venv must not leak into another project's Python."""
    env = dict(os.environ if env is None else env)
    return {k: v for k, v in env.items() if k.upper() not in LEAKY_ENV and not k.upper().startswith("SOL_CONTROL")}


def spawn(cmd: list[str], cwd: Path | str | None, log_name: str, popen=subprocess.Popen) -> int:
    """Start a detached process with no window; stdout and stderr go to its log. Returns the pid."""
    LOG_DIR.mkdir(parents=True, exist_ok=True)
    log = open(LOG_DIR / f"{log_name}.log", "ab")       # noqa: SIM115 - handed to the child, closed below
    try:
        log.write(f"\n==== {time.strftime('%Y-%m-%d %H:%M:%S')} started by SOL Control HUD: {' '.join(cmd)}\n".encode())
        log.flush()
        kw = dict(cwd=str(cwd) if cwd else None, stdin=subprocess.DEVNULL, stdout=log, stderr=subprocess.STDOUT,
                  close_fds=True, env=child_env())
        try:
            p = popen(cmd, creationflags=NO_WINDOW | NEW_GROUP | BREAKAWAY, **kw)
        except OSError:
            p = popen(cmd, creationflags=NO_WINDOW | NEW_GROUP, **kw)    # the job doesn't allow breakaway
        try:
            pids_dir = DATA_DIR / "launch-pids"
            pids_dir.mkdir(parents=True, exist_ok=True)
            (pids_dir / f"{log_name}.pid").write_text(str(p.pid), encoding="utf-8")
        except OSError:
            from . import swallow
            swallow.note("launcher.spawn_detached.pid")
        return p.pid
    finally:
        log.close()


def _wsl(script: str, distro: str) -> list[str]:
    return ["wsl.exe", "-d", distro, "--exec", "bash", "-lc", script]


def _open_path(path: Path) -> None:
    if Path(path).is_dir():                       # a folder: Explorer, brought to the front (explorer_open.py)
        from .explorer_open import open_folder
        open_folder(path)
        return
    os.startfile(str(path))   # noqa: S606 - a path from the registry, never from the request


# ---------------------------------------------------------------- lookups
def _folder(reg: dict, name: str) -> Path:
    ws = Path(reg["workspace"])
    if not name or "/" in name or "\\" in name or name.startswith("."):
        raise LaunchError("not a project folder")
    spec = (reg.get("projects") or {}).get(name) or {}
    folder = Path(spec["path"]) if spec.get("path") else (ws / name)      # `path:` = a project outside the workspace
    if not folder.is_dir():
        raise LaunchError(f"no project called {name!r}")
    return folder


def _row(rows: list[dict], name: str) -> dict:
    row = next((r for r in rows if r["name"] == name), None)
    if row is None:
        raise LaunchError(f"no project called {name!r}")
    return row


def _tile(tiles: list[dict], name: str) -> dict:
    t = next((t for t in tiles if t["name"] == name), None)
    if t is None:
        raise LaunchError(f"no media service called {name!r}")
    return t


def project_start_spec(reg: dict, name: str) -> dict | None:
    spec = reg["projects"].get(name) or {}
    if spec.get("start"):
        return spec["start"]
    launch = projects_mod.launch_config(_folder(reg, name))
    return {"cmd": launch["cmd"]} if launch else None


# ---------------------------------------------------------------- projects
def start_project(reg: dict, name: str, rows: list[dict], tiles: list[dict] | None = None, popen=subprocess.Popen,
                  opener=_open_path) -> dict:
    row = _row(rows, name)
    if row["self"]:
        return {"ok": False, "why": "that's this dashboard: it's already running"}
    if row["running"]:
        return {"ok": True, "why": f"{name} is already running on :{row['running']['port']}", "url": row["url"]}
    if row.get("media"):
        return start_media(reg, row["media"], tiles or [], rows, popen=popen, opener=opener)
    if row["busy_by"]:
        return {"ok": False, "why": f":{row['port']} is taken by {row['busy_by']} - close it first (Localhost card)"}
    spec = project_start_spec(reg, name)
    if not spec:
        return {"ok": False, "why": f"{name} has no start command (no .claude/launch.json and nothing in launchpad.yaml)"}
    return _run_spec(reg, name, spec, _folder(reg, name), popen, opener, port=row["port"])


def autostart_projects(reg: dict, rows: list[dict], tiles: list[dict] | None = None, start=None) -> list[dict]:
    """Start every project marked `autostart: true` in launchpad.yaml that isn't running. Never this app itself;
    start_project refuses when the port is taken by something else. Returns [{name, ok, why}] for the log."""
    start = start or start_project
    out = []
    for name, spec in (reg.get("projects") or {}).items():
        if not (spec or {}).get("autostart"):
            continue
        row = next((r for r in rows if r["name"] == name), None)
        if row is None:
            out.append({"name": name, "ok": False, "why": "no such project folder"})
        elif row.get("self"):
            continue
        elif row.get("running"):
            out.append({"name": name, "ok": True, "why": "already running", "started": False})
        elif row.get("busy_by"):
            out.append({"name": name, "ok": False, "why": f":{row.get('port')} is taken by {row['busy_by']}"})
        else:
            try:
                r = start(reg, name, rows, tiles or [])
            except (LaunchError, OSError) as e:
                r = {"ok": False, "why": str(e)}
            out.append({"name": name, "ok": bool(r.get("ok")), "why": r.get("why", ""), "started": bool(r.get("ok"))})
    return out


def _run_spec(reg: dict, name: str, spec: dict, cwd: Path | None, popen, opener, port: int | None = None) -> dict:
    where = f" on :{port}" if port else ""
    if spec.get("shortcut"):
        target = Path(spec["shortcut"])
        if not target.exists():
            return {"ok": False, "why": f"{target} doesn't exist"}
        opener(target)
        return {"ok": True, "why": f"starting {name}{where}", "port": port}
    try:
        if spec.get("wsl"):
            cmd = _wsl(str(spec["wsl"]), reg.get("wsl_distro", "Ubuntu-24.04"))
        else:
            cmd = [resolve_exe(str(spec["cmd"][0])), *[str(a) for a in spec["cmd"][1:]]]
        pid = spawn(cmd, cwd, name, popen=popen)
    except LaunchError as e:
        return {"ok": False, "why": str(e)}
    except OSError as e:
        return {"ok": False, "why": f"couldn't start {name}: {e}"}
    return {"ok": True, "why": f"starting {name}{where} (log: data\\launch-logs\\{name}.log)", "pid": pid, "port": port,
            "auto_open": bool(port and not spec.get("opens_itself"))}     # the page opens it once the port answers


def stop_project(reg: dict, name: str, rows: list[dict], tiles: list[dict] | None = None, close=None,
                 run=subprocess.run, http=None) -> dict:
    row = _row(rows, name)
    if row["self"]:
        return {"ok": False, "why": "the dashboard can't stop itself from here (use Exit in the tray)"}
    if row.get("media"):
        return stop_media(reg, row["media"], tiles or [], rows, close=close, run=run, http=http)
    if not row["running"]:
        return {"ok": True, "why": f"{name} isn't running"}
    spec = reg["projects"].get(name) or {}
    if row["running"].get("pid"):
        if row["running"].get("port"):
            if close is None:
                from .data.collectors.ports import close_listener as close
            return close(row["running"]["port"], row["running"]["pid"])
        # Stop non-port watcher / process
        pid = row["running"]["pid"]
        try:
            proc = psutil.Process(pid)
            kids = proc.children(recursive=True)
            proc.terminate()
            if psutil.wait_procs([proc], timeout=2.0)[1]:
                proc.kill()
            for kid in kids:
                try:
                    kid.kill()
                except (psutil.NoSuchProcess, psutil.AccessDenied):
                    pass
            pid_file = DATA_DIR / "launch-pids" / f"{name}.pid"
            if pid_file.exists():
                try:
                    pid_file.unlink()
                except OSError:
                    pass
            return {"ok": True, "why": f"stopped {name} watcher (pid {pid})"}
        except psutil.NoSuchProcess:
            pid_file = DATA_DIR / "launch-pids" / f"{name}.pid"
            if pid_file.exists():
                try:
                    pid_file.unlink()
                except OSError:
                    pass
            return {"ok": True, "why": f"{name} had already stopped"}
        except (psutil.AccessDenied, psutil.Error, OSError) as e:
            return {"ok": False, "why": f"could not stop {name} (pid {pid}): {e}"}
    if spec.get("stop", {}).get("wsl"):
        try:
            run(_wsl(str(spec["stop"]["wsl"]), reg.get("wsl_distro", "Ubuntu-24.04")), capture_output=True, timeout=10,
                creationflags=NO_WINDOW)
        except (OSError, subprocess.SubprocessError) as e:
            return {"ok": False, "why": f"couldn't stop {name}: {e}"}
        return {"ok": True, "why": f"stopping {name}"}
    return {"ok": False, "why": f"don't know how to stop {name}"}


# ---------------------------------------------------------------- project sidecars
def _sidecar_state(reg: dict, project: str, sidecar: str, rows: list[dict]) -> tuple[dict, dict]:
    """(registry spec, current row state) for one sidecar; only names from launchpad.yaml are accepted."""
    spec = ((reg["projects"].get(project) or {}).get("sidecars") or {}).get(sidecar)
    if not spec or not spec.get("cmd"):
        raise LaunchError(f"{project} has no helper called {sidecar!r}")
    state = next((s for s in (_row(rows, project).get("sidecars") or []) if s["name"] == sidecar), None) or {}
    return spec, state


def start_sidecar(reg: dict, project: str, sidecar: str, rows: list[dict], popen=subprocess.Popen,
                  opener=_open_path) -> dict:
    spec, state = _sidecar_state(reg, project, sidecar, rows)
    title = spec.get("title") or sidecar
    if state.get("running"):
        return {"ok": True, "why": f"{title} is already running on :{state['running']['port']}"}
    if state.get("busy_by"):
        return {"ok": False, "why": f":{spec.get('port')} is taken by {state['busy_by']} - close it first (Localhost card)"}
    r = _run_spec(reg, f"{project}-{sidecar}", {"cmd": spec["cmd"]}, _folder(reg, project), popen, opener,
                  port=spec.get("port"))
    r["auto_open"] = False                      # a background helper, not a page to open
    return r


def stop_sidecar(reg: dict, project: str, sidecar: str, rows: list[dict], close=None) -> dict:
    spec, state = _sidecar_state(reg, project, sidecar, rows)
    run = state.get("running")
    if not run:
        return {"ok": True, "why": f"{spec.get('title') or sidecar} isn't running"}
    if close is None:
        from .data.collectors.ports import close_listener as close
    return close(run["port"], run["pid"])


def open_project(reg: dict, name: str, how: str, popen=subprocess.Popen, opener=_open_path) -> dict:
    """Open the folder in Explorer, the project in VS Code, or its standalone file (`open_file`)."""
    try:
        folder = _folder(reg, name)
    except LaunchError as e:
        return {"ok": False, "why": str(e)}
    if how == "folder":
        opener(folder)
        return {"ok": True, "why": f"opened {folder}"}
    if how == "editor":
        editor = reg.get("editor") or "code"
        try:
            exe = resolve_exe(editor)
        except LaunchError as e:
            return {"ok": False, "why": str(e)}
        popen([exe, str(folder)], creationflags=NO_WINDOW, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
              stderr=subprocess.DEVNULL, close_fds=True)
        return {"ok": True, "why": f"opening {name} in VS Code"}
    if how == "file":
        rel = projects_mod.open_file_for(folder, reg["projects"].get(name) or {})
        if not rel:
            return {"ok": False, "why": f"{name} has no file to open"}
        target = (folder / rel).resolve()
        try:
            target.relative_to(folder.resolve())
        except ValueError:
            return {"ok": False, "why": "that file is outside the project"}
        if not target.exists():
            return {"ok": False, "why": f"{rel} doesn't exist"}
        opener(target)
        return {"ok": True, "why": f"opened {rel}"}
    return {"ok": False, "why": f"can't open {how!r}"}


_REPOMIX_IGNORE = [
    "bun.lockb", "package-lock.json", "yarn.lock", "pnpm-lock.yaml",
    "dist/", "build/", ".next/", "out/",
    "node_modules/", ".venv/", "__pycache__/",
    ".env*", "*.db", "*.sqlite*",
    "*.png", "*.jpg", "*.ico", "*.mp3", "*.wav", "*.woff2",
    "repomix-output.xml",
]


def _ps_exe() -> str:
    return shutil.which("pwsh") or shutil.which("powershell") or "powershell.exe"


def _repomix_cmd() -> list[str]:
    if exe := shutil.which("repomix"):
        return [exe]
    bun_bin = Path.home() / ".bun" / "bin" / "repomix.exe"
    if bun_bin.is_file():
        return [str(bun_bin)]
    return [resolve_exe("bun"), "x", "repomix"]


def _copy_file_to_clipboard(path: Path, run=subprocess.run) -> None:
    escaped = str(path).replace("'", "''")
    cmd = f"Set-Clipboard -Value ([System.IO.File]::ReadAllText('{escaped}', [System.Text.Encoding]::UTF8))"
    run([_ps_exe(), "-NoProfile", "-WindowStyle", "Hidden", "-Command", cmd],
        check=True, capture_output=True, text=True, creationflags=NO_WINDOW)


def _create_copy_shortcut(shortcut_path: Path, xml_path: Path, description: str, run=subprocess.run) -> None:
    ps = _ps_exe()
    xml_esc = str(xml_path).replace("'", "''")
    lnk_esc = str(shortcut_path).replace("'", "''")
    desc_esc = description.replace("'", "''")
    ps_esc = ps.replace("'", "''")
    inner = f"Set-Clipboard -Value ([System.IO.File]::ReadAllText(''{xml_esc}'', [System.Text.Encoding]::UTF8))"
    script = (
        f"$s = (New-Object -ComObject WScript.Shell).CreateShortcut('{lnk_esc}');"
        f"$s.TargetPath = '{ps_esc}';"
        f"$s.Arguments = '-NoProfile -WindowStyle Hidden -Command \"{inner}\"';"
        f"$s.WindowStyle = 7;"
        f"$s.Description = '{desc_esc}';"
        "$s.Save()"
    )
    run([ps, "-NoProfile", "-WindowStyle", "Hidden", "-Command", script],
        check=True, capture_output=True, text=True, creationflags=NO_WINDOW)


def _create_open_shortcut(shortcut_path: Path, folder_path: Path, description: str, run=subprocess.run) -> None:
    ps = _ps_exe()
    lnk_esc = str(shortcut_path).replace("'", "''")
    tgt_esc = str(folder_path).replace("'", "''")
    desc_esc = description.replace("'", "''")
    script = (
        f"$s = (New-Object -ComObject WScript.Shell).CreateShortcut('{lnk_esc}');"
        f"$s.TargetPath = '{tgt_esc}';"
        f"$s.Description = '{desc_esc}';"
        "$s.Save()"
    )
    run([ps, "-NoProfile", "-WindowStyle", "Hidden", "-Command", script],
        check=True, capture_output=True, text=True, creationflags=NO_WINDOW)


def _group_name(rel_path: str) -> str:
    parts = [p for p in rel_path.replace("\\", "/").split("/") if p]
    if len(parts) <= 1:
        raw = "root"
    elif parts[0].lower() in ("src", "app", "lib", "packages") and len(parts) >= 3:
        raw = f"{parts[0]}-{parts[1]}"
    else:
        raw = parts[0]
    return re.sub(r"[^A-Za-z0-9._-]+", "-", raw).strip("-") or "root"


def _split_repomix_markdown(md_text: str, project_name: str, max_bytes: int = 300_000) -> list[tuple[str, str]]:
    """Split Repomix markdown into feature-grouped ~300KB files, embedding the full part index in every file."""
    m_files = re.search(r"^# Files\r?\n", md_text, re.MULTILINE)
    if not m_files:
        return [(f"{project_name}.md", md_text)]

    files_body = md_text[m_files.end():]
    matches = list(re.finditer(r"^## File: (.+?)\r?$", files_body, re.MULTILINE))
    if not matches:
        return [(f"{project_name}.md", md_text)]

    grouped: dict[str, list[tuple[str, str]]] = {}
    for idx, m in enumerate(matches):
        rel = m.group(1).strip()
        end = matches[idx + 1].start() if idx + 1 < len(matches) else len(files_body)
        section = files_body[m.start():end].strip() + "\n"
        grouped.setdefault(_group_name(rel), []).append((rel, section))

    raw_parts: list[tuple[str, list[tuple[str, str]]]] = []
    for grp, items in grouped.items():
        chunks: list[list[tuple[str, str]]] = []
        cur: list[tuple[str, str]] = []
        cur_bytes = 0
        for rel, sec in items:
            sec_bytes = len(sec.encode("utf-8"))
            if cur and cur_bytes + sec_bytes > max_bytes:
                chunks.append(cur)
                cur = []
                cur_bytes = 0
            cur.append((rel, sec))
            cur_bytes += sec_bytes
        if cur:
            chunks.append(cur)
        if len(chunks) == 1:
            raw_parts.append((f"{grp}.md", chunks[0]))
        else:
            for i, ch in enumerate(chunks, 1):
                raw_parts.append((f"{grp}.{i}.md", ch))

    index_lines = ["## Repomix Split Index (All Parts)"]
    for fname, items in raw_parts:
        kb = sum(len(s.encode("utf-8")) for _, s in items) / 1024
        paths_preview = ", ".join(f"`{r}`" for r, _ in items[:12])
        if len(items) > 12:
            paths_preview += f", … (+{len(items) - 12} more)"
        index_lines.append(f"- **{fname}** ({kb:.1f} KB, {len(items)} file(s)): {paths_preview}")
    index_block = "\n".join(index_lines)

    total = len(raw_parts)
    result: list[tuple[str, str]] = []
    for i, (fname, items) in enumerate(raw_parts, 1):
        header = (
            f"# {project_name} — {fname}\n\n"
            f"> **Current file:** `{fname}` (Part {i} of {total})\n\n"
            f"{index_block}\n\n"
            f"# Files (in this part)\n\n"
        )
        body = "\n".join(sec for _, sec in items)
        result.append((fname, header + body))
    return result


_SECURITY_RULES: list[tuple[str, str, re.Pattern[str]]] = [
    ("RISK", "Private key block", re.compile(r"-----BEGIN [A-Z0-9 ]*PRIVATE KEY-----")),
    ("RISK", "Google/Gemini API key", re.compile(r"\bAIza[0-9A-Za-z_-]{20,}\b")),
    ("RISK", "OpenAI/Stripe-style key", re.compile(r"\bsk-(?:proj-|live-|test-)?[0-9A-Za-z_-]{20,}\b")),
    ("RISK", "GitHub token", re.compile(r"\b(?:ghp|gho|ghu|ghs|ghr)_[0-9A-Za-z]{20,}\b")),
    ("RISK", "AWS access key", re.compile(r"\bAKIA[0-9A-Z]{16}\b")),
    ("RISK", "Slack/Discord webhook", re.compile(r"https://(?:hooks\.slack\.com/services|discord(?:app)?\.com/api/webhooks)/[^\s`\"']+")),
    ("RISK", "Database URL with credentials", re.compile(r"\b(?:postgres(?:ql)?|mysql|mongodb(?:\+srv)?|redis)://[^:\s/]+:[^@\s]+@[^\s`\"']+")),
    ("RISK", "Hardcoded secret/token/password", re.compile(r"(?i)\b(?:api_?key|secret_?key|access_?token|auth_?token|client_?secret|password|passwd)\b\s*[:=]\s*['\"][^'\"\n]{8,}['\"]")),
    ("RISK", "Bearer/JWT token", re.compile(r"\bBearer\s+[A-Za-z0-9._-]{20,}|\beyJ[A-Za-z0-9_-]{10,}\.[A-Za-z0-9_-]{10,}\.[A-Za-z0-9_-]{10,}\b")),
    ("RISK", "Encoded PowerShell / shell pipe", re.compile(r"(?i)(?:powershell(?:\.exe)?\s+[^\n]*\s-(?:e|enc|encodedcommand)\s+[A-Za-z0-9+/=]{16,}|(?:curl|wget)\s+[^\n|]+\|\s*(?:ba)?sh\b)")),
    ("REVIEW", "Dynamic code / shell execution", re.compile(r"\b(?:eval|exec)\s*\(|new\s+Function\s*\(|subprocess\.[A-Za-z_]+\([^\n]*shell\s*=\s*True|\bos\.system\s*\(")),
    ("REVIEW", "User home path", re.compile(r"(?i)(?:C:\\{1,2}Users\\{1,2}[^\\\s`\"']+|/home/[^/\s`\"']+)")),
    ("REVIEW", "Private LAN IP", re.compile(r"\b(?:192\.168\.\d{1,3}\.\d{1,3}|10\.\d{1,3}\.\d{1,3}\.\d{1,3})\b")),
    ("REVIEW", "Email address", re.compile(r"\b[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}\b")),
]

_SENSITIVE_FILENAMES = re.compile(
    r"(?i)(?:^|/)(?:\.env(?:\.[^/]+)?|.*(?:secret|credential|service[-_]?account|private[-_]?key).*|.*\.(?:pem|key|p12|pfx)|id_rsa.*)$"
)
_TEST_FILE_RE = re.compile(r"(?i)(?:^|/)(?:__tests__|tests?|fixtures?)/|\.(?:test|spec)\.[^/]+$")


def _is_test_file(rel_path: str) -> bool:
    return bool(_TEST_FILE_RE.search(rel_path.replace("\\", "/")))


def _redact_match(s: str) -> str:
    s = s.strip()
    if len(s) <= 10:
        return "***"
    return f"{s[:4]}…{s[-4:]}"


_NON_REDACT_RULES = frozenset({"Dynamic code / shell execution"})


def _redact_markdown_content(text: str) -> tuple[str, int]:
    """Replace matched secrets, user paths, LAN IPs, and emails inside '# Files' with [REDACTED_<RULE>]."""
    m_files = re.search(r"^# Files(?: \(in this part\))?\s*$", text, re.MULTILINE)
    if not m_files:
        return text, 0
    prefix = text[:m_files.end()]
    body = text[m_files.end():]
    count = 0
    out_lines: list[str] = []
    for line in body.splitlines(keepends=True):
        if line.startswith("## File: "):
            out_lines.append(line)
            continue
        for level, rule, pat in _SECURITY_RULES:
            if rule in _NON_REDACT_RULES:
                continue
            tag = "[REDACTED_SECRET]" if level == "RISK" else f"[REDACTED_{rule.upper().replace(' ', '_')}]"
            line, n = pat.subn(tag, line)
            count += n
        out_lines.append(line)
    return prefix + "".join(out_lines), count


def _scan_repomix_parts(parts: list[Path]) -> dict:
    """Scan generated Repomix .md parts and classify each as SAFE, TEST, REVIEW, or RISK."""
    risk_parts: list[dict] = []
    review_parts: list[dict] = []
    test_parts: list[dict] = []
    safe_parts: list[str] = []

    for part in parts:
        text = part.read_text(encoding="utf-8", errors="replace")
        # Skip the embedded index header so we only scan actual file contents
        m_files = re.search(r"^# Files(?: \(in this part\))?\s*$", text, re.MULTILINE)
        scan_text = text[m_files.end():] if m_files else text

        findings: list[dict] = []
        current_file = "(unknown)"
        for line_no, line in enumerate(scan_text.splitlines(), 1):
            if line.startswith("## File: "):
                current_file = line[9:].strip()
                if _SENSITIVE_FILENAMES.search(current_file.replace("\\", "/")):
                    findings.append({
                        "level": "RISK",
                        "rule": "Sensitive filename",
                        "file": current_file,
                        "line": line_no,
                        "sample": current_file,
                        "is_test": _is_test_file(current_file),
                    })
                continue
            in_test = _is_test_file(current_file)
            for level, rule, pat in _SECURITY_RULES:
                eff_level = "TEST" if (level == "REVIEW" and in_test) else level
                for m in pat.finditer(line):
                    findings.append({
                        "level": eff_level,
                        "rule": rule,
                        "file": current_file,
                        "line": line_no,
                        "sample": _redact_match(m.group(0)),
                        "is_test": in_test,
                    })
                    if len(findings) >= 25:
                        break
                if len(findings) >= 25:
                    break
            if len(findings) >= 25:
                break

        if any(f["level"] == "RISK" for f in findings):
            risk_parts.append({"name": part.name, "findings": findings})
        elif any(f["level"] == "REVIEW" for f in findings):
            review_parts.append({"name": part.name, "findings": findings})
        elif findings:
            test_parts.append({"name": part.name, "findings": findings})
        else:
            safe_parts.append(part.name)

    return {"risk": risk_parts, "review": review_parts, "test": test_parts, "safe": safe_parts}


def _write_security_report(report_path: Path, project_name: str, scan: dict, redacted_count: int = 0) -> None:
    lines = [
        f"# Security Scan Report — {project_name}",
        "",
        f"- **RISK (scan/redact before uploading):** {len(scan['risk'])} file(s)",
        f"- **REVIEW (non-test local paths / emails / LAN IPs):** {len(scan['review'])} file(s)",
        f"- **TEST (test/fixture-only local paths / emails / LAN IPs):** {len(scan['test'])} file(s)",
        f"- **SAFE (no findings):** {len(scan['safe'])} file(s)",
    ]
    if redacted_count:
        lines.append(f"- **Auto-redacted:** {redacted_count} match(es) replaced with `[REDACTED_*]`")
    lines.append("")
    if scan["risk"]:
        lines.append("## RISK Files (Moved to `_QUARANTINE/` — Do Not Upload Without Reviewing)")
        for item in scan["risk"]:
            lines.append(f"\n### `{item['name']}`")
            for f in item["findings"]:
                test_tag = " (test file)" if f.get("is_test") else ""
                lines.append(f"- **[{f['level']}] {f['rule']}** in `{f['file']}`{test_tag} (part line {f['line']}): `{f['sample']}`")
        lines.append("")
    if scan["review"]:
        lines.append("## REVIEW Files (Moved to `_QUARANTINE/` — Suspicious / Local Info)")
        for item in scan["review"]:
            lines.append(f"\n### `{item['name']}`")
            for f in item["findings"]:
                lines.append(f"- **[{f['level']}] {f['rule']}** in `{f['file']}` (part line {f['line']}): `{f['sample']}`")
        lines.append("")
    if scan["test"]:
        lines.append("## TEST Findings (Test / Fixture Files Only)")
        for item in scan["test"]:
            lines.append(f"\n### `{item['name']}`")
            for f in item["findings"]:
                lines.append(f"- **[TEST] {f['rule']}** in `{f['file']}` (part line {f['line']}): `{f['sample']}`")
        lines.append("")
    lines.append("## SAFE Files (Ready to Upload)")
    if scan["safe"]:
        for name in scan["safe"]:
            lines.append(f"- `{name}`")
    else:
        lines.append("- *(none)*")
    report_path.write_text("\n".join(lines) + "\n", encoding="utf-8")


def pack_project(reg: dict, name: str, compress: bool = False, split: bool = False, redact: bool = False,
                 run=subprocess.run, desktop_dir: Path | None = None) -> dict:
    """Pack a project with Repomix into Desktop\\Repomix\\<name>.md (or feature-grouped ~300KB parts), copy to clipboard, and create a shortcut."""
    try:
        folder = _folder(reg, name)
        cmd = _repomix_cmd()
    except LaunchError as e:
        return {"ok": False, "why": str(e)}

    desktop = desktop_dir or (Path.home() / "Desktop")
    out_dir = desktop / "Repomix"
    stem = f"{name}-compressed" if compress else name
    tmp_full: Path | None = None
    if split:
        target_dir = out_dir / f"{stem}-parts"
        quarantine_dir = target_dir / "_QUARANTINE"
        target_dir.mkdir(parents=True, exist_ok=True)
        for old in target_dir.glob("*.md"):
            old.unlink(missing_ok=True)
        if quarantine_dir.is_dir():
            for old in quarantine_dir.glob("*.md"):
                old.unlink(missing_ok=True)
        with tempfile.NamedTemporaryFile("w", suffix=".md", encoding="utf-8", delete=False) as tf_md:
            tmp_full = Path(tf_md.name)
        out_file = tmp_full
        shortcut_path = desktop / f"{name} Parts{' (Compressed)' if compress else ''}.lnk"
    else:
        out_dir.mkdir(parents=True, exist_ok=True)
        out_file = out_dir / f"{stem}.md"
        shortcut_path = desktop / (f"Copy {name} Context (Compressed).lnk" if compress else f"Copy {name} Context.lnk")

    custom_patterns = list(_REPOMIX_IGNORE)
    proj_cfg_path = folder / "repomix.config.json"
    if proj_cfg_path.is_file():
        try:
            proj_cfg = json.loads(proj_cfg_path.read_text(encoding="utf-8"))
            extra = (proj_cfg.get("ignore") or {}).get("customPatterns") or []
            for pat in extra:
                if pat not in custom_patterns:
                    custom_patterns.append(pat)
        except (OSError, ValueError):
            pass  # hygiene: ok (optional patterns file)

    cfg = {
        "output": {
            "filePath": str(out_file),
            "style": "markdown",
            "removeComments": False,
            "showLineNumbers": True,
        },
        "security": {"enableSecurityCheck": True},
        "ignore": {
            "useGitignore": True,
            "useDefaultPatterns": True,
            "customPatterns": custom_patterns,
        },
    }
    cli_flags = ["--compress"] if compress else []
    tmp_path: Path | None = None
    try:
        with tempfile.NamedTemporaryFile("w", suffix=".json", encoding="utf-8", delete=False) as tf:
            json.dump(cfg, tf)
            tmp_path = Path(tf.name)
        proc = run([*cmd, "--config", str(tmp_path), *cli_flags, str(folder)],
                   cwd=str(folder), capture_output=True, text=True, encoding="utf-8", errors="replace",
                   creationflags=NO_WINDOW, timeout=120)
    except (subprocess.SubprocessError, OSError) as e:
        if tmp_full is not None:
            try:
                tmp_full.unlink(missing_ok=True)
            except OSError:
                pass
        return {"ok": False, "why": f"repomix failed: {e}"}
    finally:
        if tmp_path is not None:
            try:
                tmp_path.unlink(missing_ok=True)
            except OSError:
                pass

    if getattr(proc, "returncode", 1) != 0 or not out_file.exists():
        err = (getattr(proc, "stderr", "") or getattr(proc, "stdout", "") or f"repomix exited {getattr(proc, 'returncode', 1)}").strip()
        err = re.sub(r"\x1b\[[0-9;]*m", "", err)
        if tmp_full is not None:
            try:
                tmp_full.unlink(missing_ok=True)
            except OSError:
                pass
        return {"ok": False, "why": err[:240]}

    try:
        text = out_file.read_text(encoding="utf-8", errors="replace")
    finally:
        if tmp_full is not None:
            try:
                tmp_full.unlink(missing_ok=True)
            except OSError:
                pass

    if split:
        split_parts = _split_repomix_markdown(text, name)
        parts: list[Path] = []
        for fname, content in split_parts:
            p = target_dir / fname
            p.write_text(content, encoding="utf-8")
            parts.append(p)
        scan = _scan_repomix_parts(parts)
        redacted_total = 0
        if redact:
            for p in parts:
                orig = p.read_text(encoding="utf-8", errors="replace")
                cleaned, n = _redact_markdown_content(orig)
                if n:
                    p.write_text(cleaned, encoding="utf-8")
                    redacted_total += n
        quarantined_names = {x["name"] for x in scan["risk"]} | {x["name"] for x in scan["review"]}
        final_parts: list[Path] = []
        quarantined_files: list[Path] = []
        if quarantined_names:
            quarantine_dir.mkdir(parents=True, exist_ok=True)
        for p in parts:
            if p.name in quarantined_names:
                dest = quarantine_dir / p.name
                p.replace(dest)
                quarantined_files.append(dest)
                final_parts.append(dest)
            else:
                final_parts.append(p)
        safe_candidates = [p for p in final_parts if p.parent == target_dir]
        first = safe_candidates[0] if safe_candidates else final_parts[0]
        report_path = target_dir / "00-SECURITY-REPORT.md"
        _write_security_report(report_path, name, scan, redacted_count=redacted_total)
        total_kb = sum(p.stat().st_size for p in final_parts) / 1024
        total_chars = sum(len(p.read_text(encoding="utf-8", errors="replace")) for p in final_parts)
        approx_tokens = max(1, (total_chars + 3) // 4) if total_chars else 0
        try:
            _copy_file_to_clipboard(first, run=run)
            _create_open_shortcut(shortcut_path, target_dir, f"Open {name} Repomix parts folder", run=run)
        except (subprocess.SubprocessError, OSError) as e:
            return {"ok": False, "why": f"packed {len(final_parts)} parts, but clipboard/shortcut failed: {e}"}
        tag = " (compressed)" if compress else ""
        sec_summary = f"{len(scan['safe'])} safe, {len(scan['test'])} test, {len(quarantined_files)} quarantined"
        if redact:
            sec_summary += f" · redacted {redacted_total}"
        return {
            "ok": True,
            "why": f"Packed {len(final_parts)} part(s){tag} ({total_kb:.1f} KB, ~{approx_tokens:,} tokens) · Security: {sec_summary}",
            "files": [str(p) for p in final_parts],
            "quarantined": [str(p) for p in quarantined_files],
            "report": str(report_path),
            "security": {
                "safe": scan["safe"],
                "test": [x["name"] for x in scan["test"]],
                "review": [x["name"] for x in scan["review"]],
                "risk": [x["name"] for x in scan["risk"]],
                "redacted": redacted_total,
            },
            "shortcut": str(shortcut_path),
            "chars": total_chars,
            "tokens": approx_tokens,
        }
    redacted_total = 0
    if redact:
        text, redacted_total = _redact_markdown_content(text)
        out_file.write_text(text, encoding="utf-8")
    try:
        _copy_file_to_clipboard(out_file, run=run)
        _create_copy_shortcut(shortcut_path, out_file, f"Copy {name} Repomix Markdown to clipboard", run=run)
    except (subprocess.SubprocessError, OSError) as e:
        return {"ok": False, "why": f"packed {out_file.name}, but clipboard/shortcut failed: {e}"}

    size_kb = out_file.stat().st_size / 1024
    approx_tokens = max(1, (len(text) + 3) // 4) if text else 0
    redact_note = f", redacted {redacted_total}" if redact else ""
    return {
        "ok": True,
        "why": f"Packed {out_file.name}{' (compressed)' if compress else ''} ({size_kb:.1f} KB, ~{approx_tokens:,} tokens{redact_note}) & copied to clipboard",
        "file": str(out_file),
        "shortcut": str(shortcut_path),
        "chars": len(text),
        "tokens": approx_tokens,
        "redacted": redacted_total,
    }


# ---------------------------------------------------------------- media services
def start_media(reg: dict, name: str, tiles: list[dict], rows: list[dict] | None = None, popen=subprocess.Popen,
                opener=_open_path) -> dict:
    m = (reg.get("media") or {}).get(name)
    if not m:
        return {"ok": False, "why": f"no media service called {name!r}"}
    t = next((t for t in tiles if t["name"] == name), None)
    if t and t["state"] in ("up", "busy"):
        return {"ok": True, "why": f"{t['title']} is already running", "url": t["url"]}
    if t and t["state"] == "busy_port":
        return {"ok": False, "why": t["note"]}
    if m.get("start"):
        cwd = _folder(reg, m["project"]) if m.get("project") else None
        return _run_spec(reg, name, m["start"], cwd, popen, opener, port=m.get("port"))
    if m.get("project"):
        spec = project_start_spec(reg, m["project"])
        if spec:
            return _run_spec(reg, m["project"], spec, _folder(reg, m["project"]), popen, opener, port=m.get("port"))
    return {"ok": False, "why": f"{name} has no start command"}


def _http():
    import httpx
    return httpx


def _busy(jobs) -> int:
    items = jobs.get("jobs", jobs) if isinstance(jobs, dict) else jobs
    return sum(1 for j in items or [] if isinstance(j, dict) and str(j.get("status", "")).lower() in BUSY_STATUSES)


def stop_media(reg: dict, name: str, tiles: list[dict], rows: list[dict] | None = None, close=None,
               run=subprocess.run, http=None) -> dict:
    """Ask the service to shut down - only if it runs (a request to a sleeping socket would start it first) and
    never in the middle of a job. A WSL service's socket stays, so it starts again on first use."""
    m = (reg.get("media") or {}).get(name)
    if not m:
        return {"ok": False, "why": f"no media service called {name!r}"}
    t = _tile(tiles, name)
    if t["state"] not in ("up", "busy"):
        return {"ok": True, "why": f"{t['title']} isn't running"}
    if not m.get("shutdown") and m.get("project"):
        return stop_project(reg, m["project"], rows or [], tiles, close=close, run=run, http=http)
    if not m.get("shutdown"):
        return {"ok": False, "why": f"don't know how to stop {name}"}
    if m.get("jobs_db"):
        try:
            con = sqlite3.connect(f"file:{Path(m['jobs_db']).as_posix()}?mode=ro", uri=True, timeout=2)
            busy = con.execute("SELECT COUNT(*) FROM jobs WHERE status IN ('queued','processing')").fetchone()[0]
            con.close()
        except sqlite3.Error:
            busy = 0
        if busy:
            return {"ok": False, "why": f"{t['title']} has {busy} job(s) queued or running - not stopping it"}
    http = http or _http()
    base = f"http://127.0.0.1:{int(m['port'])}"
    try:
        if m.get("jobs") and not m.get("jobs_db") and not m.get("health"):
            busy = _busy(http.get(base + m["jobs"], timeout=HTTP_TIMEOUT).json())
            if busy:
                return {"ok": False, "why": f"{t['title']} has {busy} job(s) queued or running - not stopping it"}
        r = http.post(base + m["shutdown"], json={}, timeout=HTTP_TIMEOUT)
    except Exception as e:  # noqa: BLE001 - any network failure is a message on the card
        return {"ok": False, "why": f"{t['title']} didn't answer: {type(e).__name__}"}
    if r.status_code == 409:
        try:
            detail = r.json().get("detail")
        except ValueError:
            detail = None
        return {"ok": False, "why": detail or f"{t['title']} is busy"}
    if r.status_code >= 400:
        return {"ok": False, "why": f"{t['title']} answered HTTP {r.status_code}"}
    return {"ok": True, "why": f"stopping {t['title']}" + (" (it starts again on first use)" if m.get("unit") else "")}


def _job_row(j: dict) -> dict:
    from .data.collectors.media_apis import _short_source
    title = j.get("source") or j.get("song") or j.get("input_name") or j.get("filename") or j.get("input") or j.get("id") or ""
    return {"title": _short_source(str(title))[:80], "what": str(j.get("type") or j.get("preset") or j.get("mode") or ""),
            "status": str(j.get("status") or ""),
            "progress": j.get("progress_percent", j.get("progress")),
            "detail": str(j.get("stage") or j.get("eta") or j.get("message") or "")[:80],
            "error": (str(j.get("error"))[:160] if j.get("error") else None)}


def live_media(reg: dict, name: str, tiles: list[dict], http=None) -> dict:
    """What the running service says right now (its job list, and media-api's health). Only for a service that's
    already up: this is the one place the card talks to the APIs on purpose, and it counts as activity for them."""
    m = (reg.get("media") or {}).get(name)
    if not m:
        return {"ok": False, "why": f"no media service called {name!r}"}
    t = _tile(tiles, name)
    if t["state"] not in ("up", "busy"):
        return {"ok": False, "why": f"{t['title']} isn't running: start it first (looking would start it anyway)"}
    http = http or _http()
    base = f"http://127.0.0.1:{int(m['port'])}"
    out: dict = {"ok": True, "name": name, "at": time.time()}
    try:
        if m.get("health"):
            out["health"] = http.get(base + m["health"], timeout=HTTP_TIMEOUT).json()
        if m.get("jobs"):
            jobs = http.get(base + m["jobs"], timeout=HTTP_TIMEOUT).json()
            items = jobs.get("jobs", jobs) if isinstance(jobs, dict) else jobs
            out["jobs"] = [_job_row(j) for j in (items or [])[:5] if isinstance(j, dict)]
            out["busy"] = _busy(jobs)
    except Exception as e:  # noqa: BLE001
        return {"ok": False, "why": f"{t['title']} didn't answer: {type(e).__name__}"}
    return out


def open_media_folder(reg: dict, name: str, opener=_open_path) -> dict:
    m = (reg.get("media") or {}).get(name) or {}
    if not m.get("folder"):
        return {"ok": False, "why": f"{name} has no output folder"}
    folder = Path(m["folder"])
    if not folder.exists():
        return {"ok": False, "why": f"{folder} doesn't exist yet"}
    opener(folder)
    return {"ok": True, "why": f"opened {folder}"}


# ---------------------------------------------------------------- recording or URL -> transcript note
# The Media card's box runs the existing transcript-note workflow (media-api transcribes, the local model summarizes,
# the note lands in D:\AI\Vault\Transcripts) as its own detached process, the same as
# `python -m sol_control_hud.chains note <source>`. Its progress is read back from the run database.
NOTE_WORKFLOW = "transcript-note"
NOTE_MEDIA_EXTS = {".wav", ".mp3", ".m4a", ".flac", ".ogg", ".opus", ".aac", ".mp4", ".mkv", ".webm", ".mov", ".wma"}


def check_note_source(source: str) -> str:
    """A web address or an audio/video file that exists. Raises LaunchError with a plain reason otherwise."""
    src = (source or "").strip().strip('"')
    if not src:
        raise LaunchError("paste a link or a file path first")
    if src.startswith("-") or "\n" in src or len(src) > 2000:
        raise LaunchError("that doesn't look like a link or a file path")
    if src.startswith(("http://", "https://")):
        if any(c.isspace() for c in src):
            raise LaunchError("a link can't contain spaces")
        return src
    p = Path(src)
    if not p.is_absolute() or not p.is_file():
        raise LaunchError(f"no such file: {src}")
    if p.suffix.lower() not in NOTE_MEDIA_EXTS:
        raise LaunchError(f"{p.suffix or 'that file'} isn't an audio or video file")
    return str(p)


def _pythonw() -> str:
    import sys
    exe = Path(sys.executable)
    w = exe.with_name("pythonw.exe")
    return str(w if w.exists() else exe)


def start_transcript_note(source: str, title: str = "", popen=subprocess.Popen) -> dict:
    try:
        src = check_note_source(source)
    except LaunchError as e:
        return {"ok": False, "why": str(e)}
    title = " ".join((title or "").split())[:120]
    from .paths import ROOT
    cmd = [_pythonw(), "-m", "sol_control_hud.chains", "note", src] + (["--title", title] if title else [])
    try:
        pid = spawn(cmd, ROOT, NOTE_WORKFLOW, popen=popen)
    except OSError as e:
        return {"ok": False, "why": f"couldn't start it: {e}"}
    return {"ok": True, "pid": pid,
            "why": "transcribing: the note lands in AI\\Vault\\Transcripts (progress below; a long video takes a while)"}


def _runs_db() -> Path:
    from .paths import ROOT
    return Path(os.environ.get("SOL_RUNS_DB", ROOT / "data" / "runs.sqlite"))


def note_runs(limit: int = 4, db: Path | None = None) -> list[dict]:
    """The latest transcript-note runs: what, how far, and the note it wrote. Read-only."""
    import json as _json
    p = Path(db or _runs_db())
    if not p.exists():
        return []
    try:
        con = sqlite3.connect(f"file:{p.as_posix()}?mode=ro", uri=True, timeout=2)
        try:
            rows = con.execute("SELECT id, status, inputs, outputs, error, created_at, finished_at FROM runs "
                               "WHERE workflow = ? ORDER BY id DESC LIMIT ?", (NOTE_WORKFLOW, limit)).fetchall()
            steps = {rid: con.execute("SELECT step, data FROM events WHERE run_id = ? AND kind = 'step_started' ORDER BY id DESC LIMIT 1",
                                      (rid,)).fetchone() for rid, *_ in rows}
        finally:
            con.close()
    except sqlite3.Error:
        return []
    from .data.collectors.media_apis import _short_source
    out = []
    for rid, status, inputs, outputs, error, created, finished in rows:
        try:
            i = _json.loads(inputs or "{}")
        except ValueError:
            i = {}
        try:
            o = _json.loads(outputs or "{}") or {}
        except ValueError:
            o = {}
        note = (o.get("note") or {}).get("path") if isinstance(o.get("note"), dict) else None
        tr = o.get("transcribe")
        title = i.get("title") or (tr.get("title") if isinstance(tr, dict) else None)
        step, item = None, None
        if status in ("queued", "running", "waiting") and steps.get(rid):
            step = steps[rid][0]
            try:
                item = (_json.loads(steps[rid][1] or "{}") or {}).get("item")   # "3/5" while it takes notes on part 3
            except (ValueError, AttributeError):
                item = None
        out.append({"id": rid, "status": status, "title": title or _short_source(i.get("source", "")),
                    "step": step, "item": item,
                    "note": Path(note).stem if note else None, "has_note": bool(note and Path(note).exists()),
                    "error": (error or "")[:200] or None, "at": created, "finished_at": finished})
    return out


def _open_note(path: Path) -> None:
    """A transcript note: in Obsidian (it's in a vault) and brought to the front; .md has no default app here."""
    from .obsidian_open import open_path
    open_path(path)


def open_note_run(run_id, opener=_open_note, db: Path | None = None) -> dict:
    """Open the note a run wrote. The path comes from the run database, never from the page."""
    try:
        rid = int(run_id)
    except (TypeError, ValueError):
        return {"ok": False, "why": "which run?"}
    import json as _json
    p = Path(db or _runs_db())
    try:
        con = sqlite3.connect(f"file:{p.as_posix()}?mode=ro", uri=True, timeout=2)
        row = con.execute("SELECT outputs FROM runs WHERE id = ? AND workflow = ?", (rid, NOTE_WORKFLOW)).fetchone()
        con.close()
    except sqlite3.Error:
        row = None
    try:
        note = ((_json.loads(row[0] or "{}") or {}).get("note") or {}).get("path") if row else None
    except (ValueError, AttributeError):
        note = None
    if not note or not Path(note).exists():
        return {"ok": False, "why": "that run has no note (yet)"}
    opener(Path(note))
    return {"ok": True, "why": f"opened {Path(note).name}"}


def bulk_add_solang(links_text: str, popen=subprocess.Popen, http=None) -> dict:
    """Send YouTube links/playlist text to Solang's bulk-ingest endpoint (:3000).
    Auto-starts Solang if not currently active on port 3000.
    """
    clean_input = (links_text or "").strip()
    if not clean_input:
        return {"ok": False, "why": "please paste YouTube links or a playlist"}

    import urllib.request
    import urllib.error
    import json as _json

    # Check if Solang is running on 127.0.0.1:3000
    is_running = False
    try:
        req = urllib.request.Request("http://127.0.0.1:3000/api/health", headers={"User-Agent": "SOL-HUD"})
        with urllib.request.urlopen(req, timeout=1.5) as resp:
            is_running = (resp.status == 200)
    except Exception:
        is_running = False

    # Auto-start Solang if down
    if not is_running:
        solang_dir = Path(r"D:\Workspace\solang")
        if not (solang_dir / "server.ts").exists():
            return {"ok": False, "why": "Solang folder not found in D:\\Workspace\\solang"}
        spawn(["bun", "server.ts"], cwd=solang_dir, log_name="solang-hud", popen=popen)
        # Wait up to 6 seconds for port 3000
        for _ in range(12):
            time.sleep(0.5)
            try:
                req = urllib.request.Request("http://127.0.0.1:3000/api/health", headers={"User-Agent": "SOL-HUD"})
                with urllib.request.urlopen(req, timeout=1.0) as resp:
                    if resp.status == 200:
                        is_running = True
                        break
            except Exception:
                continue

    if not is_running:
        return {"ok": False, "why": "Could not start Solang on port 3000"}

    # Post to /api/youtube/bulk-ingest
    try:
        payload = _json.dumps({"input": clean_input, "autoSave": True}).encode("utf-8")
        req = urllib.request.Request(
            "http://127.0.0.1:3000/api/youtube/bulk-ingest",
            data=payload,
            headers={"Content-Type": "application/json", "User-Agent": "SOL-HUD"},
            method="POST"
        )
        with urllib.request.urlopen(req, timeout=45.0) as resp:
            res_data = _json.loads(resp.read().decode("utf-8"))
            count = res_data.get("count", 0)
            items = res_data.get("items", [])
            ingested_count = sum(1 for x in items if x.get("status") in ("ingested", "already_exists"))
            return {
                "ok": True,
                "why": f"Processed {count} track(s): {ingested_count} ready in Solang",
                "count": count,
                "items": items
            }
    except Exception as err:
        return {"ok": False, "why": f"Solang ingest failed: {err}"}
