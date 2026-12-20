"""VirusTotal v3 lookup, upload, and quota/cache manager for SOL Control HUD."""

from __future__ import annotations

import base64
import binascii
import datetime
import hashlib
import json
import os
import re
import threading
import urllib.error
import urllib.request
import uuid
from pathlib import Path

from .paths import DATA_DIR

SHA256_RE = re.compile(r"^[0-9a-fA-F]{64}$")
MAX_DIRECT_BYTES = 32 * 1024 * 1024

RATE_PER_MIN = 4
DAILY_LIMIT = 500
MONTHLY_LIMIT = 15500
CACHE_TTL_SEC = 86400

_VT_DIR = Path.home() / ".config/virustotal"
_QUOTA_LOCK = threading.RLock()  # re-entrant: _consume_quota() calls quota_status() while holding it


def _quota_file() -> Path:
    return _VT_DIR / "quota.json"


def _cache_file() -> Path:
    return _VT_DIR / "cache.json"


def _load_json(path: Path, default):
    try:
        if path.exists():
            return json.loads(path.read_text(encoding="utf-8"))
    except Exception:
        from .swallow import note
        note("vt_scanner._load_json")
    return default


def _save_json(path: Path, data) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(data, indent=2), encoding="utf-8")


def _normalize_quota(q: dict, now: datetime.datetime) -> dict:
    ts = now.timestamp()
    day = now.strftime("%Y-%m-%d")
    month = now.strftime("%Y-%m")
    minute_ts = [float(t) for t in (q.get("minute_ts") or []) if ts - float(t) < 60.0]
    day_count = int(q.get("day_count", 0)) if q.get("day") == day else 0
    month_count = int(q.get("month_count", 0)) if q.get("month") == month else 0
    return {
        "minute_ts": minute_ts,
        "day": day,
        "day_count": day_count,
        "month": month,
        "month_count": month_count,
    }


def quota_status(now: datetime.datetime | None = None) -> dict:
    """Return remaining VT quota counts."""
    now = now or datetime.datetime.now(datetime.timezone.utc)
    with _QUOTA_LOCK:
        q = _normalize_quota(_load_json(_quota_file(), {}), now)
    return {
        "min_used": len(q["minute_ts"]),
        "min_limit": RATE_PER_MIN,
        "day_used": q["day_count"],
        "day_limit": DAILY_LIMIT,
        "month_used": q["month_count"],
        "month_limit": MONTHLY_LIMIT,
    }


def _consume_quota(now: datetime.datetime | None = None) -> tuple[bool, str, dict]:
    """Check and consume 1 VT API request slot; returns (allowed, reason, quota_status)."""
    now = now or datetime.datetime.now(datetime.timezone.utc)
    ts = now.timestamp()
    with _QUOTA_LOCK:
        q = _normalize_quota(_load_json(_quota_file(), {}), now)
        if q["month_count"] >= MONTHLY_LIMIT:
            return False, f"Monthly VT quota reached ({MONTHLY_LIMIT:,}/month)", quota_status(now)
        if q["day_count"] >= DAILY_LIMIT:
            return False, f"Daily VT quota reached ({DAILY_LIMIT}/day)", quota_status(now)
        if len(q["minute_ts"]) >= RATE_PER_MIN:
            oldest = min(q["minute_ts"])
            wait_s = max(1, int(60 - (ts - oldest)) + 1)
            return False, f"VT rate limit (4/min) — retry in {wait_s}s", quota_status(now)
        q["minute_ts"].append(ts)
        q["day_count"] += 1
        q["month_count"] += 1
        _save_json(_quota_file(), q)
        return True, "", {
            "min_used": len(q["minute_ts"]),
            "min_limit": RATE_PER_MIN,
            "day_used": q["day_count"],
            "day_limit": DAILY_LIMIT,
            "month_used": q["month_count"],
            "month_limit": MONTHLY_LIMIT,
        }


def load_api_key() -> str:
    """Return the VirusTotal API key from env, ~/.config/virustotal/api_key, or data/vt.key."""
    k = os.environ.get("VT_API_KEY", "").strip()
    if k:
        return k
    for p in (_VT_DIR / "api_key", DATA_DIR / "vt.key"):
        if p.exists():
            val = p.read_text(encoding="utf-8", errors="replace").strip()
            if val:
                return val
    return ""


def sha256_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest().lower()


def sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as f:
        for chunk in iter(lambda: f.read(1024 * 1024), b""):
            h.update(chunk)
    return h.hexdigest().lower()


def _vt_request(url: str, api_key: str, *, method: str = "GET", body: bytes | None = None,
                headers: dict[str, str] | None = None, timeout: float = 20.0) -> dict:
    hdrs = {"x-apikey": api_key, "Accept": "application/json"}
    if headers:
        hdrs.update(headers)
    req = urllib.request.Request(url, data=body, headers=hdrs, method=method)
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        return json.loads(resp.read().decode("utf-8"))


def _stats_summary(stats: dict, sha256: str, *, name: str = "", uploaded: bool = False,
                   cached: bool = False, quota: dict | None = None) -> dict:
    mal = int(stats.get("malicious", 0))
    susp = int(stats.get("suspicious", 0))
    undet = int(stats.get("undetected", 0))
    harm = int(stats.get("harmless", 0))
    total = mal + susp + undet + harm
    verdict = "FLAGGED" if mal > 0 else ("SUSPICIOUS" if susp > 0 else "CLEAN")
    why = f"{verdict}: {mal} malicious, {susp} suspicious / {total} engines"
    if cached:
        why += " (cached)"
    return {
        "ok": True,
        "found": True,
        "uploaded": uploaded,
        "cached": cached,
        "verdict": verdict,
        "sha256": sha256,
        "malicious": mal,
        "suspicious": susp,
        "undetected": undet,
        "harmless": harm,
        "total": total,
        "name": name,
        "url": f"https://www.virustotal.com/gui/file/{sha256}",
        "why": why,
        "quota": quota or quota_status(),
    }


def check_target(target: str = "", *, sha256: str = "", filename: str = "", request=_vt_request) -> dict:
    """Check a SHA-256 hash or local file path against VirusTotal (cached, quota-enforced)."""
    api_key = load_api_key()
    if not api_key:
        return {"ok": False, "why": "VirusTotal API key not configured (~/.config/virustotal/api_key)"}

    digest = sha256.strip().lower()
    disp_name = filename.strip()
    raw = target.strip().strip('"')
    if not digest:
        if SHA256_RE.match(raw):
            digest = raw.lower()
        elif raw:
            p = Path(raw)
            if not p.is_file():
                return {"ok": False, "why": f"File not found: {raw}"}
            digest = sha256_file(p)
            disp_name = disp_name or p.name
        else:
            return {"ok": False, "why": "Drop a file or enter a file path / SHA-256 hash"}

    if not SHA256_RE.match(digest):
        return {"ok": False, "why": "Invalid SHA-256 hash"}

    now_ts = datetime.datetime.now(datetime.timezone.utc).timestamp()
    cache = _load_json(_cache_file(), {})
    hit = cache.get(digest)
    if isinstance(hit, dict) and (now_ts - float(hit.get("ts", 0))) < CACHE_TTL_SEC and hit.get("found"):
        return _stats_summary(
            hit.get("stats", {}),
            digest,
            name=disp_name or hit.get("name", ""),
            cached=True,
        )

    allowed, reason, q = _consume_quota()
    if not allowed:
        return {"ok": False, "why": reason, "quota": q}

    try:
        data = request(f"https://www.virustotal.com/api/v3/files/{digest}", api_key)
    except urllib.error.HTTPError as exc:
        if exc.code == 404:
            return {
                "ok": True,
                "found": False,
                "sha256": digest,
                "name": disp_name,
                "url": f"https://www.virustotal.com/gui/file/{digest}",
                "why": "Not in VirusTotal yet — click Upload to scan (<= 32 MB)",
                "quota": q,
            }
        return {"ok": False, "why": f"VirusTotal HTTP {exc.code}", "quota": q}
    except Exception as exc:
        return {"ok": False, "why": f"VirusTotal error: {exc}", "quota": q}

    attrs = data.get("data", {}).get("attributes", {})
    stats = attrs.get("last_analysis_stats", {})
    mname = disp_name or attrs.get("meaningful_name") or ""
    cache[digest] = {"ts": now_ts, "found": True, "stats": stats, "name": mname}
    _save_json(_cache_file(), cache)
    return _stats_summary(stats, digest, name=mname, quota=q)


def upload_payload(filename: str = "", file_b64: str = "", target_path: str = "", *, request=_vt_request) -> dict:
    """Upload a file (<= 32 MB) to VirusTotal and return its analysis_id."""
    api_key = load_api_key()
    if not api_key:
        return {"ok": False, "why": "VirusTotal API key not configured (~/.config/virustotal/api_key)"}

    if file_b64:
        raw_b64 = file_b64.split(",", 1)[1] if (file_b64.startswith("data:") and "," in file_b64) else file_b64
        try:
            data = base64.b64decode(raw_b64, validate=True)
        except (binascii.Error, ValueError):
            return {"ok": False, "why": "Invalid base64 file payload"}
        disp_name = Path(filename or "upload.bin").name
    elif target_path:
        p = Path(target_path.strip().strip('"'))
        if not p.is_file():
            return {"ok": False, "why": f"File not found: {p}"}
        if p.stat().st_size > MAX_DIRECT_BYTES:
            return {"ok": False, "why": "File exceeds 32 MB HUD upload limit (use the CLI skill for up to 650 MB)"}
        data = p.read_bytes()
        disp_name = p.name
    else:
        return {"ok": False, "why": "No file provided for upload"}

    if not data:
        return {"ok": False, "why": "Empty file"}
    if len(data) > MAX_DIRECT_BYTES:
        return {"ok": False, "why": "File exceeds 32 MB HUD upload limit (use the CLI skill for up to 650 MB)"}

    allowed, reason, q = _consume_quota()
    if not allowed:
        return {"ok": False, "why": reason, "quota": q}

    digest = sha256_bytes(data)
    boundary = f"----vt{uuid.uuid4().hex}"
    safe_name = disp_name.replace('"', "_")
    body = (
        f"--{boundary}\r\n"
        f'Content-Disposition: form-data; name="file"; filename="{safe_name}"\r\n'
        "Content-Type: application/octet-stream\r\n\r\n"
    ).encode("utf-8") + data + f"\r\n--{boundary}--\r\n".encode("utf-8")

    try:
        res = request(
            "https://www.virustotal.com/api/v3/files",
            api_key,
            method="POST",
            body=body,
            headers={"Content-Type": f"multipart/form-data; boundary={boundary}"},
            timeout=60.0,
        )
    except urllib.error.HTTPError as exc:
        return {"ok": False, "why": f"VirusTotal upload HTTP {exc.code}", "quota": q}
    except Exception as exc:
        return {"ok": False, "why": f"VirusTotal upload error: {exc}", "quota": q}

    analysis_id = res.get("data", {}).get("id", "")
    return {
        "ok": True,
        "uploaded": True,
        "pending": True,
        "analysis_id": analysis_id,
        "sha256": digest,
        "name": disp_name,
        "url": f"https://www.virustotal.com/gui/file/{digest}",
        "why": f"Uploaded {disp_name} to VirusTotal — scanning…",
        "quota": q,
    }


def poll_analysis(analysis_id: str, sha256: str = "", filename: str = "", *, request=_vt_request) -> dict:
    """Check the status of an in-flight VirusTotal analysis."""
    api_key = load_api_key()
    if not api_key:
        return {"ok": False, "why": "VirusTotal API key not configured"}
    aid = analysis_id.strip()
    if not aid:
        return {"ok": False, "why": "Missing analysis_id"}

    allowed, reason, q = _consume_quota()
    if not allowed:
        return {"ok": True, "pending": True, "status": "rate-limited", "analysis_id": aid,
                "sha256": sha256, "why": reason, "quota": q}

    try:
        res = request(f"https://www.virustotal.com/api/v3/analyses/{aid}", api_key)
    except urllib.error.HTTPError as exc:
        return {"ok": False, "why": f"VirusTotal poll HTTP {exc.code}", "quota": q}
    except Exception as exc:
        return {"ok": False, "why": f"VirusTotal poll error: {exc}", "quota": q}

    attrs = res.get("data", {}).get("attributes", {})
    status = str(attrs.get("status") or "queued")
    if status != "completed":
        return {"ok": True, "pending": True, "status": status, "analysis_id": aid, "sha256": sha256,
                "why": f"VirusTotal analysis {status}…", "quota": q}

    stats = attrs.get("stats", {})
    if sha256:
        now_ts = datetime.datetime.now(datetime.timezone.utc).timestamp()
        cache = _load_json(_cache_file(), {})
        cache[sha256] = {"ts": now_ts, "found": True, "stats": stats, "name": filename}
        _save_json(_cache_file(), cache)
    return _stats_summary(stats, sha256, name=filename, uploaded=True, quota=q)
