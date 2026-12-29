"""Network diagnostics & root-cause lag recorder controller.

Manages headless LaPie James PowerShell recorders (monitor_root_cause.ps1,
monitor_flight_recorder.ps1) and an optional remote SSH `ping -D` comparison
watcher, tails their logs, computes drop-correlation verdicts, and generates
Markdown session reports right beside the raw logs.

Machine-specific targets and paths live in gitignored data/net-diag.json so no
private IPs or usernames are committed to this public repository.
"""
from __future__ import annotations

import csv
import ipaddress
import json
import math
import os
import re
import subprocess
import tempfile
import threading
import time
from collections import Counter
from datetime import datetime
from pathlib import Path

from ...paths import DATA_DIR
from ...swallow import note as _swallowed

CONFIG_FILE = DATA_DIR / "net-diag.json"
_CREATE_NO_WINDOW = 0x08000000
_REMOTE_PING_RE = re.compile(r"^\[(\d+(?:\.\d+)?)\]\s*(.+)$")
_REMOTE_LOOP_RE = re.compile(
    r"^(\d{4}-\d{2}-\d{2})\s+(\d{2}:\d{2}:\d{2})(?:\.(\d{1,3}))?\s+gw=(ok|FAIL)\s+8\.8\.8\.8=(ok|FAIL)(?:\s+rx_dropped=(\d+))?(?:\s+nic=([A-Za-z0-9._-]+))?",
    re.IGNORECASE,
)
_TIME_PREFIX_RE = re.compile(r"^(\d{2}:\d{2}:\d{2})(?:\.(\d{1,3}))?$")
_FLIGHT_LINE_RE = re.compile(r"^\[(\d{2}:\d{2}:\d{2})\]\s+([A-Z_]+)\s*(.*)$")
_CSV_DATE_RE = re.compile(r"root_cause_log_(\d{8})_\d{6}\.csv$", re.IGNORECASE)
_SSH_TARGET_RE = re.compile(r"^[A-Za-z0-9._@:\[\]-]+$")
_NIC_NAME_RE = re.compile(r"^[A-Za-z0-9._-]+$")
_REMOTE_LOG_RE = re.compile(r"^~?/?[A-Za-z0-9._/-]+$")
_REMOTE_PID_FILE = "$HOME/.sol_droptest.pid"

_lock = threading.Lock()
_cache_lock = threading.Lock()
_clock_check_lock = threading.Lock()
_procs: dict[str, dict] = {}
_last_errors: dict[str, str] = {}
_csv_cache: dict[str, tuple[int, int, dict]] = {}
_remote_rx_baseline_cache: dict[str, int] = {}
_mark_count_session = 0
_last_mark_at = ""
_clock_skew: dict | None = None


def load_config() -> dict:
    """Read gitignored data/net-diag.json; return {} when absent or invalid."""
    try:
        raw = json.loads(CONFIG_FILE.read_text(encoding="utf-8"))
        return raw if isinstance(raw, dict) else {}
    except (OSError, ValueError):
        return {}


def _scripts_dir(cfg: dict) -> Path | None:
    raw = str(cfg.get("scripts_dir") or "").strip()
    return Path(raw) if raw else None


def _log_dir(cfg: dict) -> Path:
    raw = str(cfg.get("log_dir") or "").strip()
    if raw:
        return Path(raw)
    sd = _scripts_dir(cfg)
    return sd / "logs" if sd is not None else DATA_DIR / "net-diag-logs"


def _control_path(cfg: dict, name: str) -> Path:
    return _log_dir(cfg) / name


def _valid_ssh_target(target: str) -> bool:
    return bool(target) and not target.startswith("-") and bool(_SSH_TARGET_RE.fullmatch(target))


def _remote_log_path(cfg: dict) -> str:
    raw = str(cfg.get("remote_log") or "~/droptest.log").strip()
    if raw and raw != "~" and ".." not in raw and _REMOTE_LOG_RE.fullmatch(raw) and (raw.startswith("~/") or raw.startswith("/")):
        return raw
    return "~/droptest.log"


def _remote_nic_name(cfg: dict) -> str:
    raw = str(cfg.get("remote_nic") or "").strip()
    if raw and _NIC_NAME_RE.fullmatch(raw):
        return raw
    return ""


def _valid_router_ip(cfg: dict) -> str:
    raw = str(cfg.get("router_ip") or "192.168.0.1").strip()
    try:
        return str(ipaddress.ip_address(raw))
    except ValueError:
        return "192.168.0.1"


def _file_age_s(path: Path | None) -> float | None:
    if not path or not path.is_file():
        return None
    try:
        return round(max(0.0, time.time() - path.stat().st_mtime), 1)
    except OSError:
        return None


def _build_remote_start_cmd(router_ip: str, remote_log: str, remote_nic: str = "") -> str:
    """Build a strictly read-only remote probe loop that persists to remote_log and streams live."""
    # Expand leading ~/ safely inside single/double quotes using $HOME
    if remote_log.startswith("~/"):
        log_expr = f'"$HOME/{remote_log[2:]}"'
    else:
        log_expr = f'"{remote_log}"'
    if remote_nic:
        nic_init = f'NIC="{remote_nic}"'
    else:
        # Avoid single quotes here: loop_body is wrapped in sh -c '...'
        nic_init = 'NIC=$(ip -4 route show default 2>/dev/null | awk \x27$1=="default"{print $5; exit}\x27)'
    loop_body = (
        f'{nic_init}; '
        f'while true; do '
        f't=$(date "+%F %T.%3N"); '
        f'ping -c1 -W1 {router_ip} >/dev/null 2>&1 && gw=ok || gw=FAIL; '
        f'ping -c1 -W1 8.8.8.8 >/dev/null 2>&1 && w=ok || w=FAIL; '
        f'if [ -n "$NIC" ] && [ -r "/sys/class/net/$NIC/statistics/rx_dropped" ]; then '
        f'd=$(cat "/sys/class/net/$NIC/statistics/rx_dropped"); '
        f'else d=0; fi; '
        f'echo "$t gw=$gw 8.8.8.8=$w rx_dropped=$d nic=${{NIC:-auto}}"; '
        f'sleep 0.5; '
        f'done'
    )
    # Stop any prior instance tracked by pidfile, start detached so SSH blips don't drop samples,
    # then tail live so the HUD sees every line in real time.
    # Escape any single quotes inside loop_body so sh -c '...' parses cleanly on POSIX sh/bash.
    safe_loop_body = loop_body.replace("'", "'\"'\"'")
    return (
        f'LOG={log_expr}; '
        f'if [ -f "{_REMOTE_PID_FILE}" ]; then '
        f'old=$(cat "{_REMOTE_PID_FILE}" 2>/dev/null); '
        f'[ -n "$old" ] && pkill -P "$old" 2>/dev/null || true; '
        f'[ -n "$old" ] && kill "$old" 2>/dev/null || true; '
        f'rm -f "{_REMOTE_PID_FILE}"; fi; '
        f'touch "$LOG"; '
        f'echo "# droptest started $(date "+%F %T") log=$LOG router={router_ip}" >> "$LOG"; '
        f'nohup sh -c \'{safe_loop_body}\' >> "$LOG" 2>&1 </dev/null & '
        f'echo $! > "{_REMOTE_PID_FILE}"; '
        f'echo "# droptest started $(date "+%F %T") log=$LOG router={router_ip}"; '
        f'exec tail -n 0 -F "$LOG"'
    )


def _stop_remote_loop(ssh_target: str) -> None:
    if not _valid_ssh_target(ssh_target):
        return
    cmd = [
        "ssh", "-o", "BatchMode=yes", "-o", "ConnectTimeout=3",
        ssh_target,
        f'if [ -f "{_REMOTE_PID_FILE}" ]; then '
        f'pid=$(cat "{_REMOTE_PID_FILE}" 2>/dev/null); '
        f'[ -n "$pid" ] && pkill -P "$pid" 2>/dev/null || true; '
        f'[ -n "$pid" ] && kill "$pid" 2>/dev/null || true; '
        f'rm -f "{_REMOTE_PID_FILE}"; fi',
    ]
    try:
        subprocess.run(
            cmd,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            timeout=5,
            creationflags=_CREATE_NO_WINDOW,
        )
    except Exception:
        _swallowed("net_diag._stop_remote_loop")


def check_clock_skew() -> dict:
    """Compare SOL local clock against the remote host epoch (accounting for half-RTT)."""
    global _clock_skew
    if not _clock_check_lock.acquire(blocking=False):
        return {"ok": True, "in_progress": True, "why": "clock check already running"}
    try:
        cfg = load_config()
        ssh_target = str(cfg.get("ssh_target") or "").strip()
        checked_at = datetime.now().strftime("%H:%M:%S")
        if not ssh_target or not _valid_ssh_target(ssh_target):
            res = {"ok": False, "error": "ssh_target not configured", "checked_at": checked_at, "tone": "dim"}
            with _lock:
                _clock_skew = res
            return {**res, "why": res["error"]}

        cmd = [
            "ssh", "-o", "BatchMode=yes", "-o", "ConnectTimeout=4",
            ssh_target,
            "date +%s.%3N",
        ]
        t0 = time.time()
        try:
            proc = subprocess.run(
                cmd,
                stdin=subprocess.DEVNULL,
                capture_output=True,
                text=True,
                timeout=6,
                creationflags=_CREATE_NO_WINDOW,
            )
            t1 = time.time()
        except (OSError, subprocess.TimeoutExpired) as exc:
            res = {"ok": False, "error": f"clock check failed: {exc}", "checked_at": checked_at, "tone": "bad"}
            with _lock:
                _clock_skew = res
            return {**res, "why": res["error"]}

        if proc.returncode != 0:
            err_lines = (proc.stderr or proc.stdout or "").strip().splitlines()
            err = (err_lines[0] if err_lines else f"exit {proc.returncode}")[:120]
            res = {"ok": False, "error": err, "checked_at": checked_at, "tone": "bad"}
            with _lock:
                _clock_skew = res
            return {**res, "why": f"clock check failed: {err}"}

        raw = (proc.stdout or "").strip().splitlines()
        try:
            remote_epoch = float(raw[-1].strip())
            if not math.isfinite(remote_epoch):
                raise ValueError("non-finite")
        except (IndexError, ValueError):
            res = {"ok": False, "error": "unexpected date output", "checked_at": checked_at, "tone": "bad"}
            with _lock:
                _clock_skew = res
            return {**res, "why": res["error"]}

        rtt_ms = (t1 - t0) * 1000.0
        sol_mid = (t0 + t1) / 2.0
        offset_s = remote_epoch - sol_mid
        abs_off = abs(offset_s)
        tone = "ok" if abs_off <= 1.0 else ("warn" if abs_off <= 2.5 else "bad")
        res = {
            "ok": True,
            "offset_s": round(offset_s, 3),
            "rtt_ms": round(rtt_ms, 1),
            "checked_at": checked_at,
            "tone": tone,
        }
        with _lock:
            _clock_skew = res
        sign = "+" if offset_s >= 0 else ""
        why = f"clock Δ {sign}{offset_s:.2f}s (RTT {rtt_ms:.0f} ms)"
        if tone != "ok":
            why += " — consider syncing clocks before gaming"
        return {**res, "why": why}
    finally:
        _clock_check_lock.release()


def _fetch_pihole_context(cfg: dict, timestamps: list[str], max_lines: int = 24) -> list[str]:
    """Best-effort read-only slice of Pi-hole's log around drop/bookmark HH:MM minutes."""
    ssh_target = str(cfg.get("ssh_target") or "").strip()
    if not ssh_target or not _valid_ssh_target(ssh_target) or not timestamps:
        return []
    minutes: list[str] = []
    for ts in timestamps:
        m = _TIME_PREFIX_RE.match(str(ts or "").strip())
        if not m:
            continue
        hhmm = m.group(1)[:5]
        if hhmm not in minutes:
            minutes.append(hhmm)
    minutes = minutes[-3:]
    if not minutes:
        return []
    pattern = "|".join(re.escape(mm) + ":" for mm in minutes)
    cmd = [
        "ssh", "-o", "BatchMode=yes", "-o", "ConnectTimeout=3",
        ssh_target,
        f"grep -E '({pattern})' /var/log/pihole/pihole.log 2>/dev/null | tail -n {int(max_lines)}",
    ]
    try:
        proc = subprocess.run(
            cmd,
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            timeout=5,
            creationflags=_CREATE_NO_WINDOW,
        )
        if proc.returncode == 0 and proc.stdout:
            return [ln.strip() for ln in proc.stdout.splitlines() if ln.strip()][-max_lines:]
    except Exception:
        _swallowed("net_diag._fetch_pihole_context")
    return []


def _write_text_atomic(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(prefix=f".{path.name}.", suffix=".tmp", dir=str(path.parent))
    tmp_path = Path(tmp_name)
    try:
        with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as f:
            f.write(text)
        os.replace(tmp_path, path)
    except Exception:
        tmp_path.unlink(missing_ok=True)
        raise


def _close_entry_fh(entry: dict) -> None:
    fh = entry.pop("file_handle", None)
    if fh is not None:
        try:
            fh.close()
        except OSError:
            pass


def _is_alive(key: str) -> bool:
    entry = _procs.get(key)
    if not entry:
        return False
    proc = entry.get("proc")
    if proc is None:
        _close_entry_fh(entry)
        _procs.pop(key, None)
        return False
    rc = proc.poll()
    if rc is not None:
        _close_entry_fh(entry)
        if rc != 0 and not entry.get("stopping"):
            err_msg = f"exited (code {rc})"
            log_file = entry.get("log_path")
            if isinstance(log_file, Path) and log_file.is_file():
                tail = _read_tail_lines(log_file, max_bytes=4096, max_lines=3)
                non_empty = [ln.strip() for ln in tail if ln.strip() and not ln.startswith("#")]
                if non_empty:
                    err_msg = non_empty[-1][:140]
            _last_errors[key] = err_msg
        _procs.pop(key, None)
        return False
    return True


def _safe_int(val: str | None) -> int | None:
    if val is None:
        return None
    s = str(val).strip()
    if not s:
        return None
    try:
        f = float(s)
        return int(f) if math.isfinite(f) else None
    except (ValueError, OverflowError):
        return None


def _safe_float(val: str | None) -> float | None:
    if val is None:
        return None
    s = str(val).strip()
    if not s:
        return None
    try:
        f = float(s)
        return f if math.isfinite(f) else None
    except ValueError:
        return None


def _latest_file(log_dir: Path, pattern: str) -> Path | None:
    try:
        files = [p for p in log_dir.glob(pattern) if p.is_file()]
        if not files:
            return None
        return max(files, key=lambda p: p.stat().st_mtime)
    except OSError:
        return None


def _list_recent_logs(log_dir: Path, limit: int = 12) -> list[dict]:
    if not log_dir.exists():
        return []
    items: list[dict] = []
    try:
        entries: list[tuple[Path, os.stat_result]] = []
        for p in log_dir.iterdir():
            if p.suffix.lower() not in (".csv", ".log", ".md") or p.name.startswith(".hud_"):
                continue
            try:
                if not p.is_file():
                    continue
                entries.append((p, p.stat()))
            except OSError:
                continue
        entries.sort(key=lambda pair: pair[1].st_mtime, reverse=True)
        for p, st in entries[:limit]:
            suf = p.suffix.lower()
            kind = "root_cause" if p.name.startswith("root_cause_log_") and suf == ".csv" else (
                "flight" if p.name.startswith("flight_recorder_") and suf == ".log" else (
                    "remote" if p.name.startswith("remote_wan_drops_") and suf == ".log" else (
                        "report" if suf == ".md" else "other"
                    )
                )
            )
            items.append({
                "name": p.name,
                "kind": kind,
                "size_kb": round(st.st_size / 1024.0, 1),
                "mtime": datetime.fromtimestamp(st.st_mtime).strftime("%Y-%m-%d %H:%M:%S"),
                "has_md": (p.with_suffix(".md")).is_file() if suf != ".md" else True,
            })
    except OSError:
        _swallowed("net_diag._list_recent_logs")
    return items


def _read_tail_lines(path: Path | None, max_bytes: int = 96_000, max_lines: int = 400) -> list[str]:
    if not path or not path.is_file():
        return []
    try:
        size = path.stat().st_size
        with path.open("rb") as f:
            if size > max_bytes:
                f.seek(size - max_bytes)
                raw = f.read()
                lines = raw.decode("utf-8", errors="replace").splitlines()
                return lines[1:][-max_lines:] if len(lines) > 1 else lines[-max_lines:]
            return f.read().decode("utf-8", errors="replace").splitlines()[-max_lines:]
    except OSError:
        _swallowed("net_diag._read_tail_lines")
        return []


def _parse_hhmmss_to_day_s(ts_str: str) -> float | None:
    m = _TIME_PREFIX_RE.match(ts_str.strip())
    if not m:
        return None
    parts = m.group(1).split(":")
    h, mi, s = int(parts[0]), int(parts[1]), int(parts[2])
    ms = int((m.group(2) or "0").ljust(3, "0")[:3])
    return h * 3600 + mi * 60 + s + ms / 1000.0


def parse_root_cause_csv(path: Path | None, max_events: int = 20) -> dict:
    """Parse latest metrics, cause counts, bookmarks, and anomaly rows from a root_cause CSV."""
    if not path or not path.is_file():
        return {"file": None, "date": None, "samples": 0, "latest": None, "causes": {}, "bookmarks": [], "anomalies": [], "drop_rows": [], "history": []}

    cache_key = f"{path}|{max_events}"
    try:
        st = path.stat()
        with _cache_lock:
            cached = _csv_cache.get(cache_key)
        if cached and cached[0] == st.st_mtime_ns and cached[1] == st.st_size:
            return cached[2]
    except OSError:
        st = None

    m_date = _CSV_DATE_RE.search(path.name)
    session_date = m_date.group(1) if m_date else None

    latest: dict | None = None
    causes: Counter[str] = Counter()
    bookmarks: list[dict] = []
    anomalies: list[dict] = []
    samples = 0
    drop_rows: list[dict] = []
    history: list[dict] = []

    try:
        with path.open("r", encoding="utf-8-sig", errors="replace", newline="") as f:
            reader = csv.DictReader(f)
            for row in reader:
                ts = str(row.get("Timestamp") or "").strip()
                cause = str(row.get("Cause") or "").strip()
                if not ts:
                    continue
                if cause.startswith("SNAPSHOT:"):
                    if bookmarks:
                        bookmarks[-1]["snapshot"] = cause.removeprefix("SNAPSHOT:").strip()
                    else:
                        bookmarks.append({"ts": ts, "snapshot": cause.removeprefix("SNAPSHOT:").strip()})
                    continue
                samples += 1
                rec = {
                    "ts": ts,
                    "router_ms": _safe_int(row.get("Router_ms")),
                    "pihole_ms": _safe_int(row.get("Pihole_ms")),
                    "dns_ms": _safe_int(row.get("Dns_ms")),
                    "cf_ms": _safe_int(row.get("Cloudflare_ms")),
                    "google_ms": _safe_int(row.get("Google_ms")),
                    "rx_mbps": _safe_float(row.get("Rx_Mbps")),
                    "tx_mbps": _safe_float(row.get("Tx_Mbps")),
                    "cause": cause or "OK",
                }
                latest = rec
                history.append({
                    "ts": ts,
                    "router_ms": rec["router_ms"],
                    "pihole_ms": rec["pihole_ms"],
                    "cf_ms": rec["cf_ms"],
                    "google_ms": rec["google_ms"],
                    "cause": rec["cause"],
                })
                if len(history) > 60:
                    del history[:-60]
                if cause and cause != "OK":
                    tags = [t.strip() for t in cause.split("|") if t.strip()]
                    for t in tags:
                        causes[t] += 1
                    if "USER_MARK" in tags:
                        bookmarks.append({"ts": ts, "cause": cause, "snapshot": ""})
                    is_drop = any(k in cause for k in ("DROP", "LOSS", "TIMEOUT", "REFUSED", "DNS_STALL"))
                    if is_drop or "USER_MARK" in tags or "SPIKE" in cause:
                        anomalies.append(rec)
                    if is_drop:
                        drop_rows.append(rec)
    except OSError:
        _swallowed("net_diag.parse_root_cause_csv")

    result = {
        "file": path.name,
        "date": session_date,
        "samples": samples,
        "latest": latest,
        "causes": dict(causes.most_common(12)),
        "bookmarks": bookmarks[-15:],
        "anomalies": anomalies[-max_events:],
        "drop_rows": drop_rows[-40:],
        "history": history[-40:],
    }
    if st is not None:
        with _cache_lock:
            if len(_csv_cache) > 16:
                _csv_cache.clear()
            _csv_cache[cache_key] = (st.st_mtime_ns, st.st_size, result)
    return result


def parse_flight_log(path: Path | None, max_events: int = 20) -> dict:
    """Parse anomalies, port spikes, and Windows Event Log lines from a flight recorder log."""
    if not path or not path.is_file():
        return {"file": None, "events": []}
    events: list[dict] = []
    for line in _read_tail_lines(path, max_lines=300):
        m = _FLIGHT_LINE_RE.match(line.strip())
        if not m:
            continue
        events.append({"ts": m.group(1), "kind": m.group(2), "detail": m.group(3).strip()})
    return {"file": path.name, "events": events[-max_events:]}


def _read_first_rx_dropped(path: Path, max_lines: int = 200) -> int | None:
    """Read and cache the first `rx_dropped=` value from the start of a remote drop log."""
    key = str(path)
    with _cache_lock:
        if key in _remote_rx_baseline_cache:
            return _remote_rx_baseline_cache[key]
    try:
        with path.open("r", encoding="utf-8", errors="replace") as f:
            for idx, line in enumerate(f):
                if idx >= max_lines:
                    break
                s = line.strip()
                if not s or s.startswith("#"):
                    continue
                ml = _REMOTE_LOOP_RE.match(s)
                if ml:
                    val = _safe_int(ml.group(6))
                    if val is not None:
                        with _cache_lock:
                            if len(_remote_rx_baseline_cache) > 32:
                                _remote_rx_baseline_cache.clear()
                            _remote_rx_baseline_cache[key] = val
                        return val
    except OSError:
        _swallowed("net_diag._read_first_rx_dropped")
    return None


def parse_remote_drops(path: Path | None, max_events: int = 20) -> dict:
    """Parse both structured `droptest` lines (gw/8.8.8.8/rx_dropped) and legacy `ping -D` lines."""
    empty = {
        "file": None, "events": [], "total": 0, "samples": 0,
        "latest": None, "rx_dropped_first": None, "rx_dropped_last": None,
        "rx_dropped_delta": 0, "nic": "",
    }
    if not path or not path.is_file():
        return empty
    events: list[dict] = []
    samples = 0
    latest: dict | None = None
    rx_first: int | None = None
    rx_last: int | None = None
    nic = ""
    for line in _read_tail_lines(path, max_bytes=256_000, max_lines=2400):
        s = line.strip()
        if not s or s.startswith("#") or s.startswith("PING ") or "bytes from" in s:
            continue
        ml = _REMOTE_LOOP_RE.match(s)
        if ml:
            samples += 1
            date_compact = ml.group(1).replace("-", "")
            hms = ml.group(2)
            ms_str = (ml.group(3) or "0").ljust(3, "0")[:3]
            gw = ml.group(4).lower()
            wan = ml.group(5).lower()
            rx_d = _safe_int(ml.group(6))
            if ml.group(7):
                nic = ml.group(7)
            if rx_d is not None:
                if rx_first is None:
                    rx_first = rx_d
                rx_last = rx_d
            parts = hms.split(":")
            day_s = int(parts[0]) * 3600 + int(parts[1]) * 60 + int(parts[2]) + int(ms_str) / 1000.0
            ts_fmt = f"{hms}.{ms_str}" if ml.group(3) is not None else hms
            latest = {
                "date": date_compact,
                "ts": ts_fmt,
                "day_s": day_s,
                "gw": "FAIL" if gw == "fail" else "ok",
                "wan": "FAIL" if wan == "fail" else "ok",
                "rx_dropped": rx_d,
                "nic": nic,
            }
            if latest["gw"] == "FAIL" or latest["wan"] == "FAIL":
                events.append({
                    **latest,
                    "detail": f"gw={latest['gw']} 8.8.8.8={latest['wan']}" + (f" rx_dropped={rx_d}" if rx_d is not None else ""),
                })
            continue
        m = _REMOTE_PING_RE.match(s)
        if not m:
            continue
        try:
            epoch = float(m.group(1))
            dt = datetime.fromtimestamp(epoch)
            events.append({
                "epoch": epoch,
                "date": dt.strftime("%Y%m%d"),
                "ts": dt.strftime("%H:%M:%S.%f")[:-3],
                "day_s": dt.hour * 3600 + dt.minute * 60 + dt.second + dt.microsecond / 1_000_000.0,
                "detail": m.group(2).strip(),
            })
        except (ValueError, OSError):
            continue
    if rx_last is not None:
        session_first = _read_first_rx_dropped(path)
        if session_first is not None:
            rx_first = session_first
    rx_delta = max(0, rx_last - rx_first) if (rx_first is not None and rx_last is not None) else 0
    return {
        "file": path.name,
        "events": events[-max_events:],
        "total": len(events),
        "samples": samples,
        "latest": latest,
        "rx_dropped_first": rx_first,
        "rx_dropped_last": rx_last,
        "rx_dropped_delta": rx_delta,
        "nic": nic,
    }


def compute_verdict(rc_data: dict, remote_data: dict, window_s: float = 2.5) -> dict:
    """Correlate SOL drop rows with remote gw/WAN/rx_dropped data to assign a 4-way verdict."""
    drops = rc_data.get("drop_rows") or []
    rem_events = remote_data.get("events") or []
    sol_date = rc_data.get("date")
    if sol_date:
        rem_events = [e for e in rem_events if not e.get("date") or e.get("date") == sol_date]
    rem_file = remote_data.get("file") or ""
    rem_same_session = bool(rem_file) and (not sol_date or sol_date in rem_file)
    rx_delta = int(remote_data.get("rx_dropped_delta") or 0)

    if not drops:
        if rem_same_session and rx_delta > 0:
            return {
                "code": "remote_nic",
                "tone": "warn",
                "label": "Remote host / NIC drops",
                "detail": f"Remote rx_dropped climbed by +{rx_delta} while SOL stayed clean.",
            }
        if rem_events:
            return {
                "code": "remote_only",
                "tone": "warn",
                "label": "Remote dropped WAN",
                "detail": f"Remote saw {len(rem_events)} drop/anomaly line(s) while SOL stayed clean.",
            }
        return {
            "code": "clean",
            "tone": "ok",
            "label": "No drops recorded",
            "detail": "Waiting for a disconnect or clean session so far.",
        }

    # Check router-up-but-LAN+WAN-down switch hiccup pattern
    switch_hits = [
        r for r in drops
        if r.get("router_ms") is not None and 0 <= r["router_ms"] <= 5
        and (r.get("pihole_ms") == -1)
        and (r.get("cf_ms") == -1 or r.get("google_ms") == -1)
    ]

    # Compare drop timestamps against remote events (same session date + day-second window)
    both_hits = 0
    both_gw_hits = 0
    isp_hits = 0
    for r in drops:
        t_sol = _parse_hhmmss_to_day_s(r.get("ts") or "")
        if t_sol is None:
            continue
        matched = [e for e in rem_events if abs(t_sol - e["day_s"]) <= window_s]
        if not matched:
            continue
        both_hits += 1
        if any(e.get("gw") == "FAIL" for e in matched):
            both_gw_hits += 1
        elif any(e.get("gw") == "ok" and e.get("wan") == "FAIL" for e in matched):
            isp_hits += 1

    if both_gw_hits > 0:
        return {
            "code": "both_gw_drop",
            "tone": "bad",
            "label": "Router / switch / modem",
            "detail": f"{both_gw_hits} SOL drop(s) matched remote gw=FAIL within ±{window_s:.1f}s.",
        }
    if isp_hits > 0:
        return {
            "code": "isp_drop",
            "tone": "bad",
            "label": "ISP / modem (upstream)",
            "detail": f"{isp_hits} SOL drop(s) matched remote gw=ok & 8.8.8.8=FAIL within ±{window_s:.1f}s.",
        }
    if both_hits > 0:
        return {
            "code": "both_drop",
            "tone": "bad",
            "label": "Router / modem / ISP",
            "detail": f"{both_hits} SOL drop(s) matched remote 8.8.8.8 drop(s) within ±{window_s:.1f}s.",
        }
    if switch_hits:
        last_ts = switch_hits[-1]["ts"]
        return {
            "code": "switch_hiccup",
            "tone": "bad",
            "label": "Router / switch port hiccup",
            "detail": f"At {last_ts} SOL reached router (≤5 ms) while dropping Pi-hole and WAN.",
        }
    if rem_same_session and rx_delta > 0:
        return {
            "code": "both_nic_drop",
            "tone": "bad",
            "label": "Shared LAN / remote NIC drops",
            "detail": f"SOL logged {len(drops)} drop row(s) while remote rx_dropped climbed by +{rx_delta}.",
        }
    if rem_same_session:
        return {
            "code": "sol_only",
            "tone": "warn",
            "label": "Likely SOL (NIC / cable / Windows)",
            "detail": f"SOL logged {len(drops)} drop row(s) with no matching remote drop (±{window_s:.1f}s).",
        }
    return {
        "code": "sol_unverified",
        "tone": "warn",
        "label": "SOL saw drops (start remote watcher to compare)",
        "detail": f"{len(drops)} drop row(s) recorded locally. Run remote ping to separate SOL vs router/ISP.",
    }


def _build_markdown_report(path: Path, cfg: dict, log_dir: Path) -> str:
    """Build a readable Markdown report from a root_cause CSV, flight log, or remote drop log."""
    now_str = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    lines: list[str] = [f"# Network Diagnostics Report — `{path.name}`", "", f"- **Generated:** {now_str}"]

    if path.name.startswith("root_cause_log_") and path.suffix.lower() == ".csv":
        rc = parse_root_cause_csv(path, max_events=50)
        rem_path = (_latest_file(log_dir, f"remote_wan_drops_{rc['date']}_*.log") if rc.get("date") else None) or _latest_file(log_dir, "remote_wan_drops_*.log")
        rem = parse_remote_drops(rem_path, max_events=50) if rem_path else {"file": None, "events": [], "rx_dropped_delta": 0, "rx_dropped_last": None}
        verdict = compute_verdict(rc, rem)
        with _lock:
            clk = dict(_clock_skew) if _clock_skew else None
        clk_line = "not checked"
        if clk and clk.get("ok"):
            off = float(clk.get("offset_s") or 0.0)
            clk_line = f"{'+' if off >= 0 else ''}{off:.2f}s (RTT {clk.get('rtt_ms', 0):.0f} ms)"
        elif clk and clk.get("error"):
            clk_line = f"error ({clk['error']})"
        has_ssh = bool(str(cfg.get("ssh_target") or "").strip())
        lines += [
            f"- **Source CSV:** `{path}`",
            f"- **Remote Mirror:** `{rem_path}`" if rem_path else "- **Remote Mirror:** none",
            *([f"- **Remote Host Log:** `{_remote_log_path(cfg)}`"] if has_ssh else []),
            f"- **Clock Offset (remote - SOL):** {clk_line}",
            f"- **Samples:** {rc['samples']}",
            f"- **Remote `rx_dropped` delta:** +{int(rem.get('rx_dropped_delta') or 0)}" + (f" (last={rem['rx_dropped_last']})" if rem.get("rx_dropped_last") is not None else ""),
            f"- **Router / Pi-hole:** `{cfg.get('router_ip', '–')}` / `{cfg.get('pihole_ip', '–')}`",
            f"- **Verdict:** **{verdict['label']}** — {verdict['detail']}",
            "",
            "## Cause Counts",
            "",
        ]
        if rc["causes"]:
            lines += ["| Cause | Count |", "|---|---:|"]
            for k, v in rc["causes"].items():
                lines.append(f"| `{k}` | {v} |")
        else:
            lines.append("Clean session — no anomalies tagged.")

        lines += ["", "## Bookmarks & Socket Snapshots", ""]
        if rc["bookmarks"]:
            for bm in rc["bookmarks"]:
                snap = bm.get("snapshot") or "no snapshot"
                lines.append(f"- **{bm.get('ts')}** (`{bm.get('cause', 'USER_MARK')}`): `{snap}`")
        else:
            lines.append("No bookmarks recorded.")

        lines += ["", "## Recent Anomalies (last 50)", ""]
        if rc["anomalies"]:
            lines += [
                "| Time | GW (ms) | Pi-hole (ms) | DNS (ms) | 1.1.1.1 | 8.8.8.8 | Rx/Tx Mbps | Cause |",
                "|---|---:|---:|---:|---:|---:|---:|---|",
            ]
            esc_md = lambda s: str(s).replace("|", "\\|").replace("\r", " ").replace("\n", " ")
            for a in rc["anomalies"]:
                fmt = lambda v: "DROP" if v == -1 else ("REFUSED" if v == -2 else ("skip" if v == -99 else ("–" if v is None else str(v))))
                rx = f"{a['rx_mbps']:.1f}" if a.get("rx_mbps") is not None else "0.0"
                tx = f"{a['tx_mbps']:.1f}" if a.get("tx_mbps") is not None else "0.0"
                lines.append(
                    f"| `{a['ts']}` | {fmt(a['router_ms'])} | {fmt(a['pihole_ms'])} | {fmt(a['dns_ms'])} "
                    f"| {fmt(a['cf_ms'])} | {fmt(a['google_ms'])} | {rx}/{tx} | `{esc_md(a['cause'])}` |"
                )
        else:
            lines.append("No drops or spikes logged.")

        ctx_ts = [str(r.get("ts") or "") for r in rc.get("drop_rows", [])[-3:]] + [str(bm.get("ts") or "") for bm in rc.get("bookmarks", [])[-3:]]
        if ctx_ts and cfg.get("ssh_target"):
            ph_lines = _fetch_pihole_context(cfg, ctx_ts, max_lines=24)
            if ph_lines:
                lines += ["", "## Pi-hole Log Context (around drops/bookmarks)", "", "```text", *ph_lines, "```"]
    elif path.name.startswith("flight_recorder_"):
        fl = parse_flight_log(path, max_events=120)
        lines += [f"- **Source Log:** `{path}`", f"- **Events Shown:** {len(fl['events'])}", "", "## Events", ""]
        if fl["events"]:
            esc_md = lambda s: str(s).replace("|", "\\|").replace("\r", " ").replace("\n", " ")
            lines += ["| Time | Kind | Detail |", "|---|---|---|"]
            for e in fl["events"]:
                lines.append(f"| `{e['ts']}` | `{e['kind']}` | {esc_md(e['detail'])} |")
        else:
            lines.append("No flight-recorder anomalies logged.")
    elif path.name.startswith("remote_wan_drops_"):
        rem = parse_remote_drops(path, max_events=120)
        lines += [f"- **Source Log:** `{path}`", f"- **Events Shown:** {len(rem['events'])}", "", "## Remote WAN Drops", ""]
        if rem["events"]:
            esc_md = lambda s: str(s).replace("|", "\\|").replace("\r", " ").replace("\n", " ")
            lines += ["| Time | Detail |", "|---|---|"]
            for e in rem["events"]:
                lines.append(f"| `{e['ts']}` | {esc_md(e['detail'])} |")
        else:
            lines.append("No remote drops logged.")
    else:
        tail = _read_tail_lines(path, max_lines=200)
        lines += [f"- **Source File:** `{path}`", "", "```text", *tail, "```"]

    lines.append("")
    return "\n".join(lines)


# --------------------------------------------------------------------------------------------- public status API
def get_status() -> dict:
    """Return cached status snapshot for the Network Diagnostics card."""
    cfg = load_config()
    if not cfg:
        return {"configured": False, "running": {}, "verdict": None, "files": []}

    log_dir = _log_dir(cfg)
    with _lock:
        running = {
            "root_cause": _is_alive("root_cause"),
            "flight": _is_alive("flight"),
            "remote": _is_alive("remote"),
        }
        proc_meta = {
            k: {
                "started_at": v.get("started_at"),
                "interval_ms": v.get("interval_ms"),
                "skip_pihole": v.get("skip_pihole"),
                "file": v.get("file"),
            }
            for k, v in _procs.items()
        }
        errors = dict(_last_errors)
        last_mark_at = _last_mark_at
        clock_skew = dict(_clock_skew) if _clock_skew else None

    rc_file = _latest_file(log_dir, "root_cause_log_*.csv")
    fl_file = _latest_file(log_dir, "flight_recorder_*.log")
    rem_file = _latest_file(log_dir, "remote_wan_drops_*.log")

    rc_data = parse_root_cause_csv(rc_file, max_events=14)
    fl_data = parse_flight_log(fl_file, max_events=14)
    rem_data = parse_remote_drops(rem_file, max_events=100)
    verdict = compute_verdict(rc_data, rem_data)
    has_ssh = bool(cfg.get("ssh_target"))
    rem_host_log = _remote_log_path(cfg) if has_ssh else ""

    return {
        "configured": True,
        "router_ip": str(cfg.get("router_ip") or ""),
        "pihole_ip": str(cfg.get("pihole_ip") or ""),
        "remote_label": str(cfg.get("remote_label") or cfg.get("ssh_target") or ""),
        "remote_log": rem_host_log,
        "has_ssh": has_ssh,
        "log_dir": str(log_dir),
        "clock_skew": clock_skew,
        "running": running,
        "any_running": any(running.values()),
        "meta": proc_meta,
        "errors": errors,
        "root_cause": {
            "file": rc_data["file"],
            "path": str(rc_file) if rc_file else "",
            "age_s": _file_age_s(rc_file),
            "samples": rc_data["samples"],
            "latest": rc_data["latest"],
            "causes": rc_data["causes"],
            "bookmarks": rc_data["bookmarks"][-5:],
            "anomalies": rc_data["anomalies"][-10:],
            "history": rc_data.get("history", [])[-40:],
        },
        "flight": {
            **fl_data,
            "path": str(fl_file) if fl_file else "",
            "age_s": _file_age_s(fl_file),
        },
        "remote": {
            "file": rem_data["file"],
            "path": str(rem_file) if rem_file else "",
            "remote_log": rem_host_log,
            "age_s": _file_age_s(rem_file),
            "samples": rem_data.get("samples", 0),
            "latest": rem_data.get("latest"),
            "rx_dropped_last": rem_data.get("rx_dropped_last"),
            "rx_dropped_delta": rem_data.get("rx_dropped_delta", 0),
            "nic": rem_data.get("nic", ""),
            "events": rem_data["events"][-10:],
            "count": rem_data.get("total", len(rem_data["events"])),
        },
        "verdict": verdict,
        "files": _list_recent_logs(log_dir, limit=12),
        "last_mark_at": last_mark_at,
    }


# --------------------------------------------------------------------------------------------- process controls
def start_root_cause(interval_ms: int = 1000, skip_pihole: bool = False) -> dict:
    cfg = load_config()
    if not cfg:
        return {"ok": False, "why": "data/net-diag.json is not configured"}
    sd = _scripts_dir(cfg)
    if sd is None:
        return {"ok": False, "why": "scripts_dir is not configured in data/net-diag.json"}
    script = sd / "monitor_root_cause.ps1"
    if not script.is_file():
        return {"ok": False, "why": f"missing {script}"}

    log_dir = _log_dir(cfg)
    try:
        log_dir.mkdir(parents=True, exist_ok=True)
    except OSError as exc:
        return {"ok": False, "why": f"failed to create log dir: {exc}"}
    try:
        interval_ms = max(250, min(5000, int(interval_ms or 1000)))
    except (TypeError, ValueError):
        interval_ms = 1000
    stop_file = _control_path(cfg, ".hud_rc.stop")
    mark_file = _control_path(cfg, ".hud_rc.mark")

    cmd = [
        "powershell.exe",
        "-NoProfile",
        "-ExecutionPolicy", "Bypass",
        "-File", str(script),
        "-IntervalMs", str(interval_ms),
        "-LogDir", str(log_dir),
        "-Headless",
        "-StopFile", str(stop_file),
        "-MarkFile", str(mark_file),
    ]
    if skip_pihole:
        cmd.append("-SkipPihole")

    with _lock:
        if _is_alive("root_cause"):
            return {"ok": True, "why": "root-cause recorder already running"}
        for ctl in (stop_file, mark_file):
            try:
                ctl.unlink(missing_ok=True)
            except OSError:
                _swallowed("net_diag.start_root_cause.unlink")
        _last_errors.pop("root_cause", None)
        try:
            proc = subprocess.Popen(
                cmd,
                stdin=subprocess.DEVNULL,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                creationflags=_CREATE_NO_WINDOW,
            )
            _procs["root_cause"] = {
                "proc": proc,
                "started_at": datetime.now().strftime("%H:%M:%S"),
                "interval_ms": interval_ms,
                "skip_pihole": bool(skip_pihole),
            }
            return {"ok": True, "why": f"started root-cause recorder ({interval_ms} ms, headless)"}
        except OSError as exc:
            return {"ok": False, "why": f"failed to start root-cause recorder: {exc}"}


def start_flight() -> dict:
    cfg = load_config()
    if not cfg:
        return {"ok": False, "why": "data/net-diag.json is not configured"}
    sd = _scripts_dir(cfg)
    if sd is None:
        return {"ok": False, "why": "scripts_dir is not configured in data/net-diag.json"}
    script = sd / "monitor_flight_recorder.ps1"
    if not script.is_file():
        return {"ok": False, "why": f"missing {script}"}

    log_dir = _log_dir(cfg)
    try:
        log_dir.mkdir(parents=True, exist_ok=True)
    except OSError as exc:
        return {"ok": False, "why": f"failed to create log dir: {exc}"}
    stop_file = _control_path(cfg, ".hud_fr.stop")

    cmd = [
        "powershell.exe",
        "-NoProfile",
        "-ExecutionPolicy", "Bypass",
        "-File", str(script),
        "-LogDir", str(log_dir),
        "-Headless",
        "-StopFile", str(stop_file),
    ]
    with _lock:
        if _is_alive("flight"):
            return {"ok": True, "why": "flight recorder already running"}
        try:
            stop_file.unlink(missing_ok=True)
        except OSError:
            _swallowed("net_diag.start_flight.unlink")
        _last_errors.pop("flight", None)
        try:
            proc = subprocess.Popen(
                cmd,
                stdin=subprocess.DEVNULL,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                creationflags=_CREATE_NO_WINDOW,
            )
            _procs["flight"] = {
                "proc": proc,
                "started_at": datetime.now().strftime("%H:%M:%S"),
            }
            return {"ok": True, "why": "started flight recorder (headless)"}
        except OSError as exc:
            return {"ok": False, "why": f"failed to start flight recorder: {exc}"}


def start_remote() -> dict:
    cfg = load_config()
    ssh_target = str(cfg.get("ssh_target") or "").strip()
    if not ssh_target:
        return {"ok": False, "why": "ssh_target not configured in data/net-diag.json"}
    if not _valid_ssh_target(ssh_target):
        return {"ok": False, "why": "invalid ssh_target in data/net-diag.json"}

    log_dir = _log_dir(cfg)
    try:
        log_dir.mkdir(parents=True, exist_ok=True)
    except OSError as exc:
        return {"ok": False, "why": f"failed to create log dir: {exc}"}
    ts = datetime.now().strftime("%Y%m%d_%H%M%S")
    out_file = log_dir / f"remote_wan_drops_{ts}.log"

    with _lock:
        if _is_alive("remote"):
            return {"ok": True, "why": "remote WAN watcher already running"}
        _last_errors.pop("remote", None)
        f = None
        try:
            f = out_file.open("a", encoding="utf-8", buffering=1)
            f.write(f"# remote_wan_drops started {datetime.now().strftime('%Y-%m-%d %H:%M:%S')}\n")
            remote_cmd = _build_remote_start_cmd(
                router_ip=_valid_router_ip(cfg),
                remote_log=_remote_log_path(cfg),
                remote_nic=_remote_nic_name(cfg),
            )
            cmd = [
                "ssh", "-tt", "-o", "BatchMode=yes", "-o", "ConnectTimeout=4",
                "-o", "ServerAliveInterval=15", "-o", "ServerAliveCountMax=3",
                ssh_target,
                remote_cmd,
            ]
            proc = subprocess.Popen(
                cmd,
                stdin=subprocess.DEVNULL,
                stdout=f,
                stderr=subprocess.STDOUT,
                creationflags=_CREATE_NO_WINDOW,
            )
            _procs["remote"] = {
                "proc": proc,
                "file_handle": f,
                "log_path": out_file,
                "file": out_file.name,
                "started_at": datetime.now().strftime("%H:%M:%S"),
            }
            return {"ok": True, "why": f"started remote droptest ({cfg.get('remote_label') or ssh_target} → {_remote_log_path(cfg)})"}
        except OSError as exc:
            if f is not None:
                try:
                    f.close()
                except OSError:
                    pass
            _last_errors["remote"] = str(exc)
            return {"ok": False, "why": f"failed to start remote watcher: {exc}"}


def _kill_proc_tree(proc) -> None:
    pid = getattr(proc, "pid", None)
    if os.name == "nt" and isinstance(pid, int) and pid > 0:
        try:
            subprocess.run(
                ["taskkill", "/T", "/F", "/PID", str(pid)],
                stdin=subprocess.DEVNULL,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                timeout=3,
                creationflags=_CREATE_NO_WINDOW,
            )
            return
        except Exception:
            _swallowed("net_diag._kill_proc_tree")
    try:
        proc.kill()
    except Exception:
        _swallowed("net_diag._kill_proc_tree.kill")


def _stop_one(key: str, stop_file: Path | None = None, wait_s: float = 3.0) -> bool:
    with _lock:
        entry = _procs.get(key)
        if not entry:
            return False
        entry["stopping"] = True
        proc = entry.get("proc")
    if stop_file:
        try:
            stop_file.write_text("stop", encoding="utf-8")
        except OSError:
            _swallowed("net_diag._stop_one.write_stop")
    if proc is not None and proc.poll() is None:
        graceful_done = False
        if stop_file and wait_s > 0:
            try:
                proc.wait(timeout=wait_s)
                graceful_done = True
            except subprocess.TimeoutExpired:
                graceful_done = False
        if not graceful_done and proc.poll() is None:
            try:
                proc.terminate()
                proc.wait(timeout=1.5)
            except Exception:
                _kill_proc_tree(proc)
            if proc.poll() is None:
                _kill_proc_tree(proc)
    if stop_file:
        try:
            stop_file.unlink(missing_ok=True)
        except OSError:
            pass
    with _lock:
        popped = _procs.pop(key, None)
        if popped:
            _close_entry_fh(popped)
    return True


def shutdown() -> None:
    """Stop any active headless recorders during HUD shutdown so no child processes are orphaned."""
    with _lock:
        if not _procs:
            return
        active_keys = list(_procs.keys())
    cfg = load_config()
    for key in active_keys:
        stop_file = None
        if cfg and key == "root_cause":
            stop_file = _control_path(cfg, ".hud_rc.stop")
        elif cfg and key == "flight":
            stop_file = _control_path(cfg, ".hud_fr.stop")
        _stop_one(key, stop_file, wait_s=1.0 if stop_file else 0.0)
        if key == "remote" and cfg:
            ssh_target = str(cfg.get("ssh_target") or "").strip()
            if ssh_target:
                _stop_remote_loop(ssh_target)


def stop_target(target: str) -> dict:
    cfg = load_config()
    if not cfg:
        return {"ok": False, "why": "data/net-diag.json is not configured"}
    t = (target or "all").strip().lower()
    stopped: list[str] = []
    if t in ("root_cause", "all"):
        if _stop_one("root_cause", _control_path(cfg, ".hud_rc.stop")):
            stopped.append("root-cause")
    if t in ("flight", "all"):
        if _stop_one("flight", _control_path(cfg, ".hud_fr.stop")):
            stopped.append("flight")
    if t in ("remote", "all"):
        if _stop_one("remote", None, wait_s=0.0):
            stopped.append("remote")
            ssh_target = str(cfg.get("ssh_target") or "").strip()
            if ssh_target:
                _stop_remote_loop(ssh_target)
    if not stopped:
        return {"ok": True, "why": f"{t} was not running"}
    msg = f"stopped {', '.join(stopped)}"
    # Auto-generate Markdown report when stopping root-cause or flight recorders
    if t in ("root_cause", "flight", "all"):
        log_dir = _log_dir(cfg)
        auto_target = None
        if t in ("root_cause", "all"):
            auto_target = _latest_file(log_dir, "root_cause_log_*.csv")
        if auto_target is None and t in ("flight", "all"):
            auto_target = _latest_file(log_dir, "flight_recorder_*.log")
        if auto_target is not None:
            try:
                text = _build_markdown_report(auto_target, cfg, log_dir)
                md_path = auto_target.with_suffix(".md")
                _write_text_atomic(md_path, text)
                msg += f" · saved {md_path.name}"
            except OSError:
                _swallowed("net_diag.stop_target.auto_md")
    return {"ok": True, "why": msg}


def start_all(interval_ms: int = 1000, skip_pihole: bool = False) -> dict:
    msgs = []
    ok = True
    cfg = load_config()
    r1 = start_root_cause(interval_ms=interval_ms, skip_pihole=skip_pihole)
    msgs.append(r1.get("why", ""))
    ok = ok and bool(r1.get("ok"))
    r2 = start_flight()
    msgs.append(r2.get("why", ""))
    ok = ok and bool(r2.get("ok"))
    if cfg.get("ssh_target"):
        r3 = start_remote()
        msgs.append(r3.get("why", ""))
        ok = ok and bool(r3.get("ok"))
        if not _clock_check_lock.locked():
            threading.Thread(target=check_clock_skew, name="netdiag-clock", daemon=True).start()
            msgs.append("clock check queued")
        else:
            msgs.append("clock check already running")
    return {"ok": ok, "why": " · ".join(m for m in msgs if m)}


def bookmark() -> dict:
    global _mark_count_session, _last_mark_at
    cfg = load_config()
    if not cfg:
        return {"ok": False, "why": "data/net-diag.json is not configured"}
    with _lock:
        if not _is_alive("root_cause"):
            return {"ok": False, "why": "root-cause recorder is not running"}
    now_str = datetime.now().strftime("%H:%M:%S.%f")[:-3]
    try:
        _control_path(cfg, ".hud_rc.mark").write_text(now_str, encoding="utf-8")
    except OSError as exc:
        return {"ok": False, "why": f"could not write bookmark trigger: {exc}"}
    with _lock:
        _last_mark_at = now_str
        _mark_count_session += 1
    return {"ok": True, "why": f"bookmarked {now_str} (socket snapshot queued)"}


def open_md_report(filename: str = "") -> dict:
    cfg = load_config()
    if not cfg:
        return {"ok": False, "why": "data/net-diag.json is not configured"}
    log_dir = _log_dir(cfg)
    if not log_dir.exists():
        return {"ok": False, "why": f"log directory not found: {log_dir}"}

    target: Path | None = None
    if filename:
        safe_name = Path(filename).name
        cand = log_dir / safe_name
        try:
            if cand.is_file() and cand.resolve().parent == log_dir.resolve():
                target = cand
        except OSError:
            target = None
        if target is None:
            return {"ok": False, "why": f"log file not found: {safe_name}"}
    if target is None:
        target = _latest_file(log_dir, "root_cause_log_*.csv") or _latest_file(log_dir, "flight_recorder_*.log")
    if target is None:
        return {"ok": False, "why": "no logs found yet"}

    if target.suffix.lower() == ".md":
        md_path = target
        try:
            text = target.read_text(encoding="utf-8", errors="replace")
        except OSError as exc:
            return {"ok": False, "why": f"failed to read report: {exc}"}
    else:
        text = _build_markdown_report(target, cfg, log_dir)
        md_path = target.with_suffix(".md")
        try:
            _write_text_atomic(md_path, text)
        except OSError as exc:
            return {"ok": False, "why": f"failed to save report: {exc}"}

    return {
        "ok": True,
        "why": f"opened {md_path.name}",
        "title": md_path.name,
        "path": str(md_path),
        "markdown": text,
    }


def open_logs_folder() -> dict:
    cfg = load_config()
    if not cfg:
        return {"ok": False, "why": "data/net-diag.json is not configured"}
    log_dir = _log_dir(cfg)
    try:
        log_dir.mkdir(parents=True, exist_ok=True)
        os.startfile(str(log_dir))  # type: ignore[attr-defined]
        return {"ok": True, "why": f"opened {log_dir}"}
    except OSError as exc:
        return {"ok": False, "why": f"could not open folder: {exc}"}


def open_remote_terminal(mode: str = "ssh") -> dict:
    cfg = load_config()
    ssh_target = str(cfg.get("ssh_target") or "").strip()
    if not ssh_target:
        return {"ok": False, "why": "ssh_target not configured in data/net-diag.json"}
    if not _valid_ssh_target(ssh_target):
        return {"ok": False, "why": "invalid ssh_target in data/net-diag.json"}
    remote_cmds = {
        "ssh": "echo Connected to $(hostname); exec bash",
        "pihole_t": "sudo pihole -t",
        "ftl_log": "sudo tail -f /var/log/pihole/FTL.log",
        "wan_ping": "ping -D -i 0.5 8.8.8.8 | grep --line-buffered -v 'bytes from'",
    }
    rcmd = remote_cmds.get(mode)
    if not rcmd:
        return {"ok": False, "why": f"unknown terminal mode: {mode}"}
    label = {"ssh": "SSH", "pihole_t": "pihole -t", "ftl_log": "FTL.log", "wan_ping": "WAN ping"}.get(mode, mode)
    try:
        subprocess.Popen(
            ["cmd.exe", "/c", "start", f"NetDiag · {label}", "ssh", "-t", ssh_target, rcmd],
            creationflags=0,
        )
        return {"ok": True, "why": f"opened {label} terminal"}
    except OSError as exc:
        return {"ok": False, "why": f"failed to launch terminal: {exc}"}
