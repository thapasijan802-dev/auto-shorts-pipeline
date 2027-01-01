#!/usr/bin/env python3
"""
Auto-Shorts Studio dashboard: code sign-in + multi-channel control panel.

- One access code (default 8848, change it under Settings). The code is stored
  salted + hashed in state/dashboard_store.json and every /api call requires a
  signed session token, so the API is locked too, not just the page.
- Any number of YouTube channels, each with its own topic queue, engines,
  providers, YouTube credentials and run history.
- Jobs from all channels go through one sequential job queue (one render at a
  time on the VPS), so "Run next on all channels" is safe.

Runs on stdlib ThreadingHTTPServer (<25 MB RAM).

Usage:
  python orchestrator/dashboard.py --host 0.0.0.0 --port 8787
  python orchestrator/dashboard.py --export-html dashboard-vercel/index.html
"""
from __future__ import annotations

import argparse
import hashlib
import hmac
import json
import os
import re
import secrets
import shutil
import subprocess
import sys
import threading
import time
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlparse

HERE = Path(__file__).resolve().parent
ROOT = HERE.parent
REPO_ROOT = ROOT.parent if (ROOT.parent / ".env").exists() else ROOT
BUILD = ROOT / "build"
STORE_FILE = REPO_ROOT / "state" / "dashboard_store.json"
ENV_FILE = REPO_ROOT / ".env"
LOG_FILE = BUILD / "dashboard_run.log"

DEFAULT_CODE = "8848"
SESSION_TTL = 7 * 24 * 3600
CODE_RE = re.compile(r"^\d{4,8}$")
MAX_FAILS = 5
LOCKOUT_SECS = 60
HISTORY_KEEP = 30

ACCOUNT_SECRET_KEYS = ("youtube_client_id", "youtube_client_secret", "youtube_refresh_token")
ACCOUNT_EDITABLE = (
    "name", "handle", "status", "youtube_privacy_status", "youtube_playlist_id",
    "long_engine", "long_style", "shorts_engine", "shorts_style",
    "tts_provider", "chatterbox_ref_wav", "llm_provider",
) + ACCOUNT_SECRET_KEYS

_LOCK = threading.RLock()
_JOBS: list[dict] = []          # pending jobs, in order
_RUN: dict = {                  # currently running / last finished job
    "running": False,
    "job": None,
    "started_at": None,
    "exit_code": None,
    "last_job": None,
    "stopped": False,
}
_PROC: dict = {"proc": None}
_FAILS: dict[str, list[float]] = {}  # ip -> [fail_count, locked_until]


# --------------------------------------------------------------------------- #
# Store
# --------------------------------------------------------------------------- #
def _hash_code(code: str, salt: str) -> str:
    return hashlib.pbkdf2_hmac("sha256", code.encode(), salt.encode(), 120_000).hex()


def _new_auth(code: str) -> dict:
    salt = secrets.token_hex(16)
    return {"code_salt": salt, "code_hash": _hash_code(code, salt), "secret": secrets.token_hex(32)}


def _new_id(prefix: str) -> str:
    return f"{prefix}_{int(time.time() * 1000)}{secrets.token_hex(2)}"


def _new_account(name: str, handle: str) -> dict:
    return {
        "id": _new_id("acc"),
        "name": name or "New Channel",
        "handle": handle or "@channel",
        "status": "Needs OAuth",
        "youtube_client_id": "",
        "youtube_client_secret": "",
        "youtube_refresh_token": "",
        "youtube_privacy_status": "private",
        "youtube_playlist_id": "",
        "long_engine": "remotion",
        "long_style": "documentary",
        "shorts_engine": "remotion",
        "shorts_style": "stage",
        "tts_provider": "edge",
        "chatterbox_ref_wav": "",
        "llm_provider": "deepseek",
        "queue": [],
        "history": [],
        "autopost": _default_autopost(),
        "autopost_fired": [],
    }


def _topic_item(topic: str) -> dict:
    return {"id": _new_id("t"), "topic": topic, "status": "queued", "added_at": int(time.time())}


def _default_store() -> dict:
    main = _new_account("Music Lore Main", "@musiclore")
    main.update({"status": "Connected", "long_engine": "explainer"})
    main["queue"] = [_topic_item("Why Creep by Radiohead almost ruined them")]
    return {"auth": _new_auth(DEFAULT_CODE), "accounts": [main]}


def _migrate(data: dict) -> dict:
    """Bring older store files (per-user PINs, id-less queue items) up to date."""
    if not isinstance(data.get("auth"), dict) or "code_hash" not in data["auth"]:
        data["auth"] = _new_auth(DEFAULT_CODE)
    data.pop("users", None)
    accounts = data.setdefault("accounts", [])
    for acc in accounts:
        acc.setdefault("history", [])
        if not isinstance(acc.get("autopost"), dict):
            acc["autopost"] = _default_autopost()
        else:
            for k, v in _default_autopost().items():
                acc["autopost"].setdefault(k, v)
        acc.setdefault("autopost_fired", [])
        q = acc.setdefault("queue", [])
        for item in q:
            item.setdefault("id", _new_id("t"))
            item.setdefault("status", "queued")
            item.setdefault("added_at", int(time.time()))
            item.pop("step", None)
    return data


def _load_store() -> dict:
    with _LOCK:
        if not STORE_FILE.exists():
            data = _default_store()
            _save_store(data)
            return data
        try:
            raw = json.loads(STORE_FILE.read_text("utf-8"))
        except Exception:  # noqa: BLE001
            raw = {}
        before = json.dumps(raw, sort_keys=True)
        data = _migrate(raw)
        if json.dumps(data, sort_keys=True) != before:
            _save_store(data)
        return data


def _save_store(data: dict) -> None:
    with _LOCK:
        STORE_FILE.parent.mkdir(parents=True, exist_ok=True)
        tmp = STORE_FILE.with_suffix(".tmp")
        tmp.write_text(json.dumps(data, indent=2, ensure_ascii=False) + "\n", "utf-8")
        os.replace(tmp, STORE_FILE)


def _find_acc(store: dict, acc_id) -> dict | None:
    return next((a for a in store.get("accounts", []) if a["id"] == acc_id), None)


COMMON_TZS = ["Asia/Kathmandu", "Asia/Kolkata", "UTC", "Europe/London", "Europe/Berlin", "America/New_York",
              "America/Chicago", "America/Denver", "America/Los_Angeles", "Asia/Dubai", "Asia/Singapore",
              "Asia/Tokyo", "Australia/Sydney"]


def _with_upcoming(pub: dict) -> dict:
    import datetime as dt
    try:
        pub["autopost_next"] = _upcoming(pub.get("autopost") or {}, dt.datetime.now(dt.timezone.utc))
    except Exception:  # noqa: BLE001
        pub["autopost_next"] = []
    return pub


def _public_account(acc: dict) -> dict:
    out = {k: v for k, v in acc.items() if k not in ACCOUNT_SECRET_KEYS and k != "autopost_fired"}
    out["secrets_set"] = {k: bool(acc.get(k)) for k in ACCOUNT_SECRET_KEYS}
    return out


# --------------------------------------------------------------------------- #
# Auth
# --------------------------------------------------------------------------- #
def _sign(auth: dict, exp: int) -> str:
    msg = f"{exp}:{auth['code_hash']}".encode()
    return hmac.new(auth["secret"].encode(), msg, hashlib.sha256).hexdigest()


def _make_token(auth: dict) -> str:
    exp = int(time.time()) + SESSION_TTL
    return f"{exp}.{_sign(auth, exp)}"


def _token_ok(token: str) -> bool:
    if not token or "." not in token:
        return False
    exp_s, sig = token.split(".", 1)
    if not exp_s.isdigit() or int(exp_s) < time.time():
        return False
    auth = _load_store()["auth"]
    return hmac.compare_digest(sig, _sign(auth, int(exp_s)))


def _code_ok(auth: dict, code: str) -> bool:
    return hmac.compare_digest(_hash_code(code, auth["code_salt"]), auth["code_hash"])


# --------------------------------------------------------------------------- #
# Env helpers
# --------------------------------------------------------------------------- #
def _is_secret_key(k: str) -> bool:
    return any(s in k.upper() for s in ("KEY", "SECRET", "TOKEN", "PASSWORD"))


def _parse_env() -> dict[str, str]:
    out: dict[str, str] = {}
    if not ENV_FILE.exists():
        return out
    for line in ENV_FILE.read_text("utf-8").splitlines():
        s = line.strip()
        if not s or s.startswith("#") or "=" not in s:
            continue
        k, v = s.split("=", 1)
        out[k.strip()] = v.split("#", 1)[0].strip()
    return out


def _save_env(updates: dict[str, str]) -> None:
    existing_lines = ENV_FILE.read_text("utf-8").splitlines() if ENV_FILE.exists() else []
    seen: set[str] = set()
    new_lines: list[str] = []
    for line in existing_lines:
        s = line.strip()
        if s and not s.startswith("#") and "=" in s:
            k = s.split("=", 1)[0].strip()
            if k in updates:
                new_lines.append(f"{k}={updates[k]}")
                seen.add(k)
                continue
        new_lines.append(line)
    for k, v in updates.items():
        if k not in seen:
            new_lines.append(f"{k}={v}")
    ENV_FILE.write_text("\n".join(new_lines) + "\n", "utf-8")


def _read_json(path: Path, default):
    if not path.exists():
        return default
    try:
        return json.loads(path.read_text("utf-8"))
    except Exception:  # noqa: BLE001
        return default


def _system_stats() -> dict:
    disk = shutil.disk_usage(ROOT)
    stats = {
        "disk_free_gb": round(disk.free / (1024**3), 1),
        "disk_total_gb": round(disk.total / (1024**3), 1),
        "mem_used_mb": None,
        "mem_total_mb": None,
        "swap_used_mb": None,
    }
    meminfo = Path("/proc/meminfo")
    if meminfo.exists():
        vals = {}
        for line in meminfo.read_text("utf-8").splitlines():
            parts = line.split(":")
            if len(parts) == 2:
                num = parts[1].strip().split()[0]
                if num.isdigit():
                    vals[parts[0]] = int(num) // 1024
        if "MemTotal" in vals and "MemAvailable" in vals:
            stats["mem_total_mb"] = vals["MemTotal"]
            stats["mem_used_mb"] = vals["MemTotal"] - vals["MemAvailable"]
        if "SwapTotal" in vals and "SwapFree" in vals:
            stats["swap_used_mb"] = vals["SwapTotal"] - vals["SwapFree"]
    return stats


# --------------------------------------------------------------------------- #
# Job queue (one job at a time, across all channels)
# --------------------------------------------------------------------------- #
def _public_job(job: dict | None) -> dict | None:
    if not job:
        return None
    return {k: job.get(k) for k in ("id", "kind", "account_id", "account_name", "topic", "topic_id", "format", "queued_at", "post_at")}


def _set_item_status(store: dict, acc_id, topic_id, status: str | None) -> None:
    """status=None removes the item."""
    acc = _find_acc(store, acc_id)
    if not acc or not topic_id:
        return
    for i, item in enumerate(acc.get("queue", [])):
        if item["id"] == topic_id:
            if status is None:
                acc["queue"].pop(i)
            else:
                item["status"] = status
            return


def _account_env(acc: dict | None) -> dict[str, str]:
    acc = acc or {}
    # YouTube creds are always set from the channel (even blank) so a job can
    # never fall back to another channel's credentials from the global .env.
    env = {
        "YOUTUBE_CLIENT_ID": acc.get("youtube_client_id", ""),
        "YOUTUBE_CLIENT_SECRET": acc.get("youtube_client_secret", ""),
        "YOUTUBE_REFRESH_TOKEN": acc.get("youtube_refresh_token", ""),
        "YOUTUBE_PLAYLIST_ID": acc.get("youtube_playlist_id", ""),
        "YOUTUBE_PRIVACY_STATUS": acc.get("youtube_privacy_status", "private"),
    }
    for env_key, acc_key in (("LLM_PROVIDER", "llm_provider"), ("TTS_PROVIDER", "tts_provider"),
                             ("CHATTERBOX_REF_WAV", "chatterbox_ref_wav")):
        if acc.get(acc_key):
            env[env_key] = acc[acc_key]
    env["OLLAMA_KEEP_ALIVE"] = "0"
    return env


def _enqueue(job: dict) -> dict:
    with _LOCK:
        job.setdefault("id", _new_id("job"))
        job["queued_at"] = int(time.time())
        _JOBS.append(job)
        _pump()
        return job


def _pump() -> None:
    """Start the next pending job if nothing is running. Caller may hold _LOCK."""
    with _LOCK:
        if _RUN["running"] or not _JOBS:
            return
        job = _JOBS.pop(0)
        store = _load_store()
        _set_item_status(store, job.get("account_id"), job.get("topic_id"), "running")
        _save_store(store)

        BUILD.mkdir(parents=True, exist_ok=True)
        header = f"# {job.get('account_name') or '-'} | {job['kind']} | {job.get('topic') or ''}\n$ {' '.join(job['cmd'])}\n\n"
        LOG_FILE.write_text(header, "utf-8")
        env = os.environ.copy()
        env.update(_parse_env())
        env.update(job.get("env") or {})
        _RUN.update({"running": True, "job": _public_job(job), "started_at": int(time.time()),
                     "exit_code": None, "stopped": False})
        threading.Thread(target=_worker, args=(job, env), daemon=True).start()


def _worker(job: dict, env: dict) -> None:
    rc = 1
    try:
        with open(LOG_FILE, "a", encoding="utf-8") as lf:
            proc = subprocess.Popen(job["cmd"], cwd=ROOT, env=env, stdout=lf, stderr=subprocess.STDOUT, text=True)
            with _LOCK:
                _PROC["proc"] = proc
            rc = proc.wait()
    except Exception as e:  # noqa: BLE001
        with open(LOG_FILE, "a", encoding="utf-8") as lf:
            lf.write(f"\nProcess error: {e}\n")
        rc = 1
    finally:
        with _LOCK:
            _PROC["proc"] = None
            started = _RUN.get("started_at") or int(time.time())
            store = _load_store()
            acc = _find_acc(store, job.get("account_id"))
            if acc is not None:
                entry = {
                    "topic": job.get("topic") or "",
                    "kind": job["kind"],
                    "format": job.get("format"),
                    "started_at": started,
                    "finished_at": int(time.time()),
                    "exit_code": rc,
                    "stopped": _RUN.get("stopped", False),
                }
                if job["kind"] == "autopost":
                    entry["post_at"] = job.get("post_at")
                    entry["posts"] = (_read_json(BUILD / "autopost_result.json", {}) or {}).get("posts", [])
                acc.setdefault("history", []).insert(0, entry)
                del acc["history"][HISTORY_KEEP:]
            if job["kind"] in ("pipeline", "autopost"):
                _set_item_status(store, job.get("account_id"), job.get("topic_id"), None if rc == 0 else "failed")
            _save_store(store)
            _RUN.update({"running": False, "job": None, "exit_code": rc, "last_job": _public_job(job)})
            _pump()


def _engine_args(acc: dict, fmt: str) -> list[str]:
    """main.py/autopost.py engine flags for this channel: the Short uses the Shorts engine,
    long-form uses the long-form engine, dual passes both."""
    short = fmt == "short"
    engine = acc.get("shorts_engine" if short else "long_engine") or "remotion"
    style = acc.get("shorts_style" if short else "long_style") or "stage"
    args = ["--format", fmt, "--engine", engine, "--style", style]
    if fmt == "dual":
        args += ["--short-engine", acc.get("shorts_engine") or "remotion", "--short-style", acc.get("shorts_style") or "stage"]
    return args


def _pipeline_job(acc: dict, topic: str, topic_id: str | None, fmt: str) -> dict:
    cmd = [sys.executable, str(HERE / "main.py"), topic] + _engine_args(acc, fmt)
    return {"kind": "pipeline", "account_id": acc["id"], "account_name": acc["name"], "topic": topic,
            "topic_id": topic_id, "format": fmt, "cmd": cmd, "env": _account_env(acc)}


def _next_queued(acc: dict) -> dict | None:
    return next((q for q in acc.get("queue", []) if q.get("status") == "queued"), None)


# --------------------------------------------------------------------------- #
# Auto-post schedule (per channel): days per week x posts per day, per format
# --------------------------------------------------------------------------- #
AUTOPOST_FORMATS = ("short", "long")
TIME_RE = re.compile(r"^([01]\d|2[0-3]):([0-5]\d)$")
MAX_POSTS_PER_DAY = 6
AUTOPOST_GRACE_S = 30 * 60      # a slot missed by more than this (server down) is skipped, not posted late
FIRED_KEEP = 200
DAY_NAMES = ("Mon", "Tue", "Wed", "Thu", "Fri", "Sat", "Sun")


def _default_autopost() -> dict:
    return {
        "enabled": False,
        "timezone": os.environ.get("SCHEDULE_TZ", "Asia/Kathmandu"),
        "privacy": "public",
        "hold_flagged": True,
        "lead_minutes": 120,
        "short": {"enabled": True, "days": [0, 1, 2, 3, 4, 5, 6], "times": ["18:00"]},
        "long": {"enabled": False, "days": [5], "times": ["17:00"]},
    }


def _tz(name: str):
    from zoneinfo import ZoneInfo
    return ZoneInfo(name)


def _clean_autopost(raw: dict, current: dict | None = None) -> dict:
    """Validate a schedule from the browser. Raises ValueError with a readable message."""
    cur = current or _default_autopost()
    raw = raw if isinstance(raw, dict) else {}
    out = {
        "enabled": bool(raw.get("enabled", cur.get("enabled"))),
        "timezone": str(raw.get("timezone", cur.get("timezone")) or "UTC").strip(),
        "privacy": raw.get("privacy", cur.get("privacy")),
        "hold_flagged": bool(raw.get("hold_flagged", cur.get("hold_flagged", True))),
        "lead_minutes": raw.get("lead_minutes", cur.get("lead_minutes", 120)),
    }
    try:
        _tz(out["timezone"])
    except Exception as e:  # noqa: BLE001
        raise ValueError(f"Unknown timezone {out['timezone']!r} (use a name like Asia/Kathmandu)") from e
    if out["privacy"] not in ("public", "unlisted", "private"):
        raise ValueError("Privacy must be public, unlisted or private")
    try:
        out["lead_minutes"] = max(0, min(24 * 60, int(out["lead_minutes"])))
    except (TypeError, ValueError) as e:
        raise ValueError("'Start rendering before' must be a number of minutes") from e
    for fmt in AUTOPOST_FORMATS:
        r = raw.get(fmt) if isinstance(raw.get(fmt), dict) else cur.get(fmt, {})
        days = sorted({int(d) for d in (r.get("days") or []) if str(d).lstrip("-").isdigit() and 0 <= int(d) <= 6})
        times = sorted({str(t).strip() for t in (r.get("times") or []) if str(t).strip()})
        bad = [t for t in times if not TIME_RE.match(t)]
        if bad:
            raise ValueError(f"Bad time {bad[0]!r} — use 24-hour HH:MM")
        if len(times) > MAX_POSTS_PER_DAY:
            raise ValueError(f"At most {MAX_POSTS_PER_DAY} posts per day")
        enabled = bool(r.get("enabled"))
        if enabled and (not days or not times):
            raise ValueError(f"{'Shorts' if fmt == 'short' else 'Long-form'}: pick at least one day and one time")
        out[fmt] = {"enabled": enabled, "days": days, "times": times}
    return out


def _slots(ap: dict, start_utc, end_utc) -> list[tuple[str, str, object]]:
    """Every (format, key, post_at_utc) with post_at in [start_utc, end_utc), sorted by time."""
    import datetime as dt
    tz = _tz(ap.get("timezone") or "UTC")
    out = []
    day = start_utc.astimezone(tz).date() - dt.timedelta(days=1)
    last = end_utc.astimezone(tz).date() + dt.timedelta(days=1)
    while day <= last:
        for fmt in AUTOPOST_FORMATS:
            cfg = ap.get(fmt) or {}
            if not cfg.get("enabled") or day.weekday() not in cfg.get("days", []):
                continue
            for t in cfg.get("times", []):
                hh, mm = map(int, t.split(":"))
                local = dt.datetime(day.year, day.month, day.day, hh, mm, tzinfo=tz)
                post_at = local.astimezone(dt.timezone.utc)
                if start_utc <= post_at < end_utc:
                    out.append((fmt, f"{fmt}@{day.isoformat()}T{t}", post_at))
        day += dt.timedelta(days=1)
    return sorted(out, key=lambda s: s[2])


def _due_slots(ap: dict, now_utc, fired: list[str]) -> list[tuple[str, str, object]]:
    """Slots whose render should start now: post_at - lead <= now < post_at + grace, not fired yet."""
    import datetime as dt
    lead = dt.timedelta(minutes=int(ap.get("lead_minutes", 120)))
    grace = dt.timedelta(seconds=AUTOPOST_GRACE_S)
    done = set(fired)
    return [s for s in _slots(ap, now_utc - grace, now_utc + lead + dt.timedelta(seconds=1))
            if s[1] not in done and s[2] - lead <= now_utc < s[2] + grace]


def _upcoming(ap: dict, now_utc, n: int = 8) -> list[dict]:
    import datetime as dt
    if not ap.get("enabled"):
        return []
    tz = _tz(ap.get("timezone") or "UTC")
    return [{"format": f, "at": int(t.timestamp()), "local": t.astimezone(tz).strftime("%a %d %b, %H:%M")}
            for f, _, t in _slots(ap, now_utc, now_utc + dt.timedelta(days=8))[:n]]


def _autopost_job(acc: dict, item: dict, fmt: str, post_at) -> dict:
    ap = acc.get("autopost") or {}
    cmd = [sys.executable, str(HERE / "autopost.py"), "--topic", item["topic"],
           "--post-at", post_at.strftime("%Y-%m-%dT%H:%M:%SZ"), "--privacy", ap.get("privacy", "public")]
    cmd += _engine_args(acc, fmt)
    if ap.get("hold_flagged", True):
        cmd.append("--hold-flagged")
    return {"kind": "autopost", "account_id": acc["id"], "account_name": acc["name"], "topic": item["topic"],
            "topic_id": item["id"], "format": fmt, "post_at": int(post_at.timestamp()), "cmd": cmd, "env": _account_env(acc)}


def _scheduler_tick(now_utc=None) -> list[dict]:
    """Queue a render+post job for every slot that is due. Returns the jobs queued."""
    import datetime as dt
    now_utc = now_utc or dt.datetime.now(dt.timezone.utc)
    queued: list[dict] = []
    with _LOCK:
        store = _load_store()
        changed = False
        for acc in store.get("accounts", []):
            ap = acc.get("autopost") or {}
            if not ap.get("enabled") or acc.get("status") != "Connected":
                continue
            fired = acc.setdefault("autopost_fired", [])
            try:
                due = _due_slots(ap, now_utc, fired)
            except Exception:  # noqa: BLE001 - bad timezone in an old store file etc.
                continue
            for fmt, key, post_at in due:
                fired.append(key)
                changed = True
                problem = None
                if not acc.get("youtube_refresh_token"):
                    problem = "no YouTube refresh token (add it in Settings)"
                item = None if problem else _next_queued(acc)
                if not problem and not item:
                    problem = "topic queue is empty"
                if problem:
                    acc.setdefault("history", []).insert(0, {
                        "topic": f"Auto-post skipped: {problem}", "kind": "autopost", "format": fmt,
                        "started_at": int(time.time()), "finished_at": int(time.time()), "exit_code": 1, "skipped": True})
                    del acc["history"][HISTORY_KEEP:]
                    continue
                item["status"] = "scheduled"
                queued.append(_autopost_job(acc, item, fmt, post_at))
            del fired[:-FIRED_KEEP]
        if changed:
            _save_store(store)
        for j in queued:
            _enqueue(j)
    return queued


def _scheduler_loop(interval_s: float = 30.0) -> None:
    while True:
        try:
            _scheduler_tick()
        except Exception as e:  # noqa: BLE001 - never let the scheduler thread die
            print(f"[autopost] scheduler error: {type(e).__name__}: {e}", flush=True)
        time.sleep(interval_s)


# --------------------------------------------------------------------------- #
# HTML
# --------------------------------------------------------------------------- #
HTML = r"""<!doctype html>
<html lang="en">
<head>
<meta charset="utf-8" />
<meta name="viewport" content="width=device-width,initial-scale=1" />
<title>Auto-Shorts Studio</title>
<style>
  :root {
    --bg: #0b0d12; --panel: #12151c; --panel-2: #181c25; --hover: #1e2330; --border: #252b38;
    --text: #e8eaf0; --muted: #8a93a6; --faint: #5d6578;
    --accent: #6366f1; --accent-2: #4f46e5; --accent-soft: rgba(99,102,241,.14);
    --ok: #22c55e; --ok-soft: rgba(34,197,94,.13); --warn: #f59e0b; --warn-soft: rgba(245,158,11,.13);
    --err: #ef4444; --err-soft: rgba(239,68,68,.13); --info: #38bdf8; --info-soft: rgba(56,189,248,.13);
    --mono: ui-monospace, SFMono-Regular, Menlo, Consolas, monospace;
    --sans: Inter, -apple-system, BlinkMacSystemFont, "Segoe UI", Roboto, sans-serif;
    --r: 12px;
  }
  * { box-sizing: border-box; }
  html, body { margin: 0; background: var(--bg); color: var(--text); font: 14px/1.5 var(--sans); }
  .hidden { display: none !important; }
  button { font: inherit; cursor: pointer; border: 1px solid transparent; border-radius: 8px; padding: 8px 14px;
    background: var(--accent); color: #fff; font-weight: 550; transition: background .15s, border-color .15s; }
  button:hover { background: var(--accent-2); }
  button:disabled { opacity: .45; cursor: not-allowed; }
  button.ghost { background: transparent; border-color: var(--border); color: var(--text); }
  button.ghost:hover { background: var(--hover); }
  button.ok { background: #16a34a; } button.ok:hover { background: #15803d; }
  button.danger { background: transparent; color: #f87171; border-color: rgba(239,68,68,.4); }
  button.danger:hover { background: var(--err-soft); }
  button.sm { padding: 5px 10px; font-size: 12.5px; border-radius: 7px; }
  button.icon { padding: 4px 8px; background: transparent; color: var(--muted); border-color: transparent; }
  button.icon:hover { background: var(--hover); color: var(--text); }
  input, select, textarea { width: 100%; background: var(--bg); color: var(--text); border: 1px solid var(--border);
    border-radius: 8px; padding: 9px 11px; font: inherit; }
  textarea { resize: vertical; min-height: 70px; }
  input:focus, select:focus, textarea:focus { outline: none; border-color: var(--accent); box-shadow: 0 0 0 3px var(--accent-soft); }
  label { display: block; font-size: 12.5px; color: var(--muted); margin-bottom: 5px; font-weight: 500; }
  a { color: #a5b4fc; }

  /* Sign-in */
  .lock { min-height: 100vh; display: grid; place-items: center; padding: 24px;
    background: radial-gradient(800px 400px at 50% 0%, rgba(99,102,241,.18), transparent 70%); }
  .lock-card { width: 100%; max-width: 340px; text-align: center; background: var(--panel); border: 1px solid var(--border);
    border-radius: 18px; padding: 30px 26px; box-shadow: 0 20px 60px rgba(0,0,0,.45); }
  .logo { width: 48px; height: 48px; margin: 0 auto 14px; border-radius: 14px; display: grid; place-items: center;
    background: linear-gradient(135deg, #6366f1, #ec4899); font-size: 20px; color: #fff; }
  .lock-card h1 { font-size: 19px; margin: 0 0 4px; }
  .lock-card p { margin: 0 0 20px; color: var(--muted); font-size: 13px; }
  .code-input { text-align: center; font-size: 26px; letter-spacing: .5em; padding: 12px 0 12px .5em; font-family: var(--mono); }
  .keypad { display: grid; grid-template-columns: repeat(3, 1fr); gap: 8px; margin: 16px 0 14px; }
  .keypad button { background: var(--panel-2); border-color: var(--border); color: var(--text); font-size: 18px; padding: 12px 0; }
  .keypad button:hover { background: var(--hover); }
  .lock-err { min-height: 20px; color: #f87171; font-size: 13px; margin-bottom: 8px; }
  .shake { animation: shake .35s; }
  @keyframes shake { 20%,60% { transform: translateX(-7px); } 40%,80% { transform: translateX(7px); } }

  /* Shell */
  .app { display: grid; grid-template-columns: 250px 1fr; min-height: 100vh; }
  .side { background: var(--panel); border-right: 1px solid var(--border); padding: 16px 12px; display: flex; flex-direction: column;
    gap: 2px; position: sticky; top: 0; height: 100vh; overflow-y: auto; }
  .brand { display: flex; align-items: center; gap: 10px; padding: 2px 8px 16px; font-weight: 650; }
  .brand .logo { width: 30px; height: 30px; margin: 0; border-radius: 9px; font-size: 13px; }
  .nav { display: flex; align-items: center; gap: 10px; width: 100%; text-align: left; background: transparent; color: var(--muted);
    border: 0; padding: 8px 10px; font-weight: 500; border-radius: 8px; }
  .nav:hover { background: var(--hover); color: var(--text); }
  .nav.active { background: var(--accent-soft); color: #c7d2fe; }
  .nav .count { margin-left: auto; font-size: 11.5px; color: var(--faint); font-family: var(--mono); }
  .side-label { display: flex; align-items: center; justify-content: space-between; font-size: 11px; text-transform: uppercase;
    letter-spacing: .07em; color: var(--faint); padding: 16px 10px 6px; font-weight: 600; }
  .side-bottom { margin-top: auto; padding-top: 12px; border-top: 1px solid var(--border); display: flex; flex-direction: column; gap: 2px; }
  .avatar { width: 26px; height: 26px; border-radius: 8px; display: grid; place-items: center; font-weight: 700; font-size: 12px;
    color: #fff; flex: none; }
  .avatar.lg { width: 46px; height: 46px; border-radius: 13px; font-size: 19px; }
  .dot { width: 8px; height: 8px; border-radius: 50%; flex: none; }
  .dot.ok { background: var(--ok); } .dot.warn { background: var(--warn); } .dot.err { background: var(--err); }
  .dot.run { background: var(--info); box-shadow: 0 0 0 4px var(--info-soft); animation: pulse 1.4s infinite; }
  @keyframes pulse { 50% { opacity: .4; } }

  main { min-width: 0; }
  .top { display: flex; align-items: center; gap: 12px; padding: 12px 28px; border-bottom: 1px solid var(--border);
    position: sticky; top: 0; background: rgba(11,13,18,.88); backdrop-filter: blur(8px); z-index: 5; flex-wrap: wrap; }
  .top .crumb { font-weight: 600; }
  .top .spacer { flex: 1; }
  .stats { font-family: var(--mono); font-size: 11.5px; color: var(--faint); }
  .content { padding: 26px 28px 60px; max-width: 1200px; }
  .page-head { display: flex; align-items: center; gap: 14px; margin-bottom: 20px; flex-wrap: wrap; }
  .page-head h2 { margin: 0; font-size: 22px; }
  .page-head .sub { color: var(--muted); font-size: 13px; }
  .page-head .actions { margin-left: auto; display: flex; gap: 8px; flex-wrap: wrap; align-items: center; }

  .card { background: var(--panel); border: 1px solid var(--border); border-radius: var(--r); padding: 18px; margin-bottom: 16px; }
  .card h3 { margin: 0 0 4px; font-size: 15px; }
  .card .hint { color: var(--muted); font-size: 12.5px; margin: 0 0 14px; }
  .grid { display: grid; gap: 16px; }
  .g2 { grid-template-columns: repeat(2, minmax(0,1fr)); }
  .g3 { grid-template-columns: repeat(3, minmax(0,1fr)); }
  .g4 { grid-template-columns: repeat(4, minmax(0,1fr)); }
  .cards { grid-template-columns: repeat(auto-fill, minmax(280px, 1fr)); }
  .form { display: grid; gap: 14px; grid-template-columns: repeat(auto-fill, minmax(200px, 1fr)); margin-bottom: 16px; }

  .tile { background: var(--panel); border: 1px solid var(--border); border-radius: var(--r); padding: 14px 16px; }
  .tile .k { color: var(--muted); font-size: 12px; }
  .tile .v { font-size: 24px; font-weight: 650; margin-top: 2px; }

  .ch-card { cursor: pointer; transition: border-color .15s, transform .15s; margin: 0; display: flex; flex-direction: column; gap: 12px; }
  .ch-card:hover { border-color: #3a4258; transform: translateY(-1px); }
  .ch-head { display: flex; align-items: center; gap: 12px; }
  .ch-head .n { font-weight: 600; } .ch-head small { color: var(--muted); display: block; }
  .ch-head .pill { margin-left: auto; }
  .ch-next { background: var(--bg); border: 1px solid var(--border); border-radius: 8px; padding: 9px 11px; font-size: 13px;
    white-space: nowrap; overflow: hidden; text-overflow: ellipsis; }
  .ch-next span { color: var(--faint); margin-right: 6px; }
  .ch-meta { display: flex; gap: 14px; color: var(--muted); font-size: 12.5px; flex-wrap: wrap; }
  .ch-actions { display: flex; gap: 8px; }
  .add-card { border-style: dashed; display: grid; place-items: center; color: var(--muted); min-height: 180px; font-weight: 500; }
  .add-card:hover { color: var(--text); }

  .pill { display: inline-flex; align-items: center; gap: 6px; font-size: 11.5px; font-weight: 600; padding: 3px 9px;
    border-radius: 999px; background: var(--panel-2); color: var(--muted); white-space: nowrap; }
  .pill.ok { background: var(--ok-soft); color: #4ade80; } .pill.warn { background: var(--warn-soft); color: #fbbf24; }
  .pill.err { background: var(--err-soft); color: #f87171; } .pill.run { background: var(--info-soft); color: #7dd3fc; }
  .pill.accent { background: var(--accent-soft); color: #c7d2fe; }

  .tabs { display: flex; gap: 4px; border-bottom: 1px solid var(--border); margin-bottom: 18px; overflow-x: auto; }
  .tab { background: transparent; color: var(--muted); border: 0; border-bottom: 2px solid transparent; border-radius: 0;
    padding: 10px 14px; font-weight: 500; }
  .tab:hover { background: transparent; color: var(--text); }
  .tab.active { color: var(--text); border-bottom-color: var(--accent); }

  .list { display: flex; flex-direction: column; }
  .row { display: flex; align-items: center; gap: 12px; padding: 11px 4px; border-bottom: 1px solid var(--border); }
  .row:last-child { border-bottom: 0; }
  .row .num { width: 22px; color: var(--faint); font-family: var(--mono); font-size: 12px; text-align: right; flex: none; }
  .row .main { flex: 1; min-width: 0; }
  .row .main .t { overflow-wrap: anywhere; }
  .row .main small { color: var(--faint); }
  .row .acts { display: flex; gap: 2px; flex: none; }
  .empty { color: var(--muted); text-align: center; padding: 26px 10px; font-size: 13.5px; }

  .bar { height: 3px; background: var(--panel-2); border-radius: 3px; overflow: hidden; position: relative; }
  .bar::after { content: ""; position: absolute; inset: 0; width: 35%; background: var(--info); border-radius: 3px;
    animation: slide 1.3s ease-in-out infinite; }
  @keyframes slide { from { left: -35%; } to { left: 100%; } }

  pre.log { margin: 0; background: #07090d; border: 1px solid var(--border); border-radius: 10px; padding: 14px;
    font: 12px/1.55 var(--mono); max-height: 520px; overflow: auto; white-space: pre-wrap; word-break: break-word; color: #c8cfdc; }
  .kv { display: grid; grid-template-columns: minmax(150px, 230px) 1fr; gap: 10px 14px; align-items: center; margin-bottom: 14px; }
  .kv .k { font-family: var(--mono); font-size: 12px; color: var(--muted); overflow-wrap: anywhere; }
  .secret-wrap { position: relative; }
  .secret-wrap .set { position: absolute; right: 10px; top: 50%; transform: translateY(-50%); font-size: 11px; color: #4ade80; pointer-events: none; }
  .danger-zone { border-color: rgba(239,68,68,.35); }
  .btns { display: flex; gap: 8px; flex-wrap: wrap; align-items: center; }

  .toasts { position: fixed; bottom: 20px; right: 20px; display: flex; flex-direction: column; gap: 8px; z-index: 50; }
  .toast { background: var(--panel-2); border: 1px solid var(--border); border-left: 3px solid var(--ok); border-radius: 10px;
    padding: 11px 15px; box-shadow: 0 10px 30px rgba(0,0,0,.4); max-width: 360px; animation: up .2s ease-out; }
  .toast.err { border-left-color: var(--err); } .toast.info { border-left-color: var(--info); }
  @keyframes up { from { transform: translateY(10px); opacity: 0; } }
  .modal { position: fixed; inset: 0; background: rgba(0,0,0,.6); display: grid; place-items: center; z-index: 40; padding: 20px; }
  .modal-card { width: 100%; max-width: 420px; background: var(--panel); border: 1px solid var(--border); border-radius: 16px; padding: 22px; }
  .modal-card h3 { margin: 0 0 6px; } .modal-card p { color: var(--muted); margin: 0 0 16px; }
  .modal-card .fields { display: grid; gap: 12px; margin-bottom: 18px; }
  .modal-card .btns { justify-content: flex-end; }

  @media (max-width: 900px) {
    .app { grid-template-columns: 1fr; }
    .side { position: static; height: auto; border-right: 0; border-bottom: 1px solid var(--border); }
    .side #ch-list { display: flex; flex-wrap: wrap; gap: 4px; } .side #ch-list .nav { width: auto; }
    .side-bottom { flex-direction: row; flex-wrap: wrap; }
    .g2, .g3 { grid-template-columns: 1fr; } .g4 { grid-template-columns: repeat(2, 1fr); }
    .content, .top { padding-left: 16px; padding-right: 16px; }
    .kv { grid-template-columns: 1fr; }
  }
</style>
</head>
<body>

<!-- ============ SIGN IN ============ -->
<div id="lock" class="lock hidden">
  <form class="lock-card" id="lock-card" onsubmit="event.preventDefault(); signIn();">
    <div class="logo">&#9654;</div>
    <h1>Auto-Shorts Studio</h1>
    <p>Enter your access code to continue</p>
    <input id="code" class="code-input" type="password" inputmode="numeric" autocomplete="current-password"
           maxlength="8" placeholder="&bull;&bull;&bull;&bull;" aria-label="Access code" />
    <div class="keypad" id="keypad"></div>
    <div class="lock-err" id="lock-err"></div>
    <button type="submit" style="width:100%;padding:11px" id="signin-btn">Sign in</button>
  </form>
</div>

<!-- ============ APP ============ -->
<div id="app" class="app hidden">
  <aside class="side">
    <div class="brand"><div class="logo">&#9654;</div>Auto-Shorts Studio</div>
    <button class="nav" data-nav="home" onclick="go('home')">&#9638;&nbsp; All channels</button>
    <div class="side-label">Channels <button class="icon" title="Add channel" onclick="newChannel()">+ Add</button></div>
    <div id="ch-list"></div>
    <div class="side-bottom">
      <button class="nav" data-nav="activity" onclick="go('activity')">&#9881;&#xFE0E;&nbsp; Activity <span class="count" id="nav-jobs"></span></button>
      <button class="nav" data-nav="settings" onclick="go('settings')">&#9965;&nbsp; Settings</button>
      <button class="nav" onclick="signOut()">&#8618;&nbsp; Sign out</button>
    </div>
  </aside>

  <main>
    <div class="top">
      <span class="crumb" id="crumb">All channels</span>
      <span id="run-pill"></span>
      <span class="spacer"></span>
      <span class="stats" id="stats"></span>
    </div>
    <div class="content" id="view"></div>
  </main>
</div>

<div class="toasts" id="toasts"></div>
<div class="modal hidden" id="modal"><div class="modal-card" id="modal-card"></div></div>

<script>
/* ---------------- helpers ---------------- */
const $ = id => document.getElementById(id);
const esc = s => String(s ?? '').replace(/[&<>"']/g, c => ({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'}[c]));
const attr = esc;
let TOKEN = localStorage.getItem('as_token') || '';
let S = null;                 // last /api/state
let VIEW = 'home', CH = null, CHTAB = 'queue';
let FORM_FOR = null;          // channel whose settings form is on screen (don't clobber edits)
let ENV = null;

function toast(msg, kind) {
  const el = document.createElement('div');
  el.className = 'toast ' + (kind || '');
  el.textContent = msg;
  $('toasts').appendChild(el);
  setTimeout(() => el.remove(), kind === 'err' ? 5000 : 2800);
}

function hue(id) { let h = 0; for (const c of String(id)) h = (h * 31 + c.charCodeAt(0)) % 360; return h; }
function avatar(acc, lg) {
  const letter = esc((acc.name || '?').trim()[0] || '?').toUpperCase();
  return `<div class="avatar ${lg ? 'lg' : ''}" style="background:linear-gradient(135deg,hsl(${hue(acc.id)} 65% 52%),hsl(${(hue(acc.id)+40)%360} 65% 42%))">${letter}</div>`;
}
function ago(ts) {
  if (!ts) return '';
  const s = Math.max(0, Date.now() / 1000 - ts);
  if (s < 60) return 'just now';
  if (s < 3600) return Math.floor(s / 60) + 'm ago';
  if (s < 86400) return Math.floor(s / 3600) + 'h ago';
  return Math.floor(s / 86400) + 'd ago';
}
function dur(sec) { sec = Math.max(0, Math.floor(sec)); const m = Math.floor(sec / 60), s = sec % 60; return m ? `${m}m ${s}s` : `${s}s`; }
function statusCls(st) { return st === 'Connected' ? 'ok' : st === 'Paused' ? 'warn' : 'err'; }
function itemPill(st) {
  const m = { queued: ['', 'Queued'], scheduled: ['accent', 'Up next'], running: ['run', 'Running'], failed: ['err', 'Failed'] };
  const [c, t] = m[st] || ['', st];
  return `<span class="pill ${c}">${t}</span>`;
}
const KIND = { pipeline: 'Pipeline run', qa_dry: 'QA dry-run', publish_dry: 'Publish dry-run', publish: 'Publish', autopost: 'Auto-post' };

async function api(path, body) {
  const opts = { method: body === undefined ? 'GET' : 'POST', headers: { 'X-Auth-Token': TOKEN } };
  if (body !== undefined) { opts.headers['Content-Type'] = 'application/json'; opts.body = JSON.stringify(body); }
  let r;
  try { r = await fetch(path, opts); }
  catch (e) { toast('Cannot reach the dashboard server', 'err'); throw e; }
  let d = {};
  try { d = await r.json(); } catch (e) {}
  if (r.status === 401 && path !== '/api/auth/login') { showLock(); throw new Error('unauthorized'); }
  if (!('ok' in d)) d.ok = r.ok;
  return d;
}
async function post(path, body, okMsg) {
  const d = await api(path, body);
  if (!d.ok) toast(d.error || 'Something went wrong', 'err');
  else if (okMsg) toast(okMsg);
  await refresh();
  return d;
}

/* ---------------- modal ---------------- */
function ask({ title, text = '', fields = [], ok = 'OK', danger = false }) {
  return new Promise(resolve => {
    const card = $('modal-card');
    card.innerHTML = `<h3>${esc(title)}</h3>${text ? `<p>${esc(text)}</p>` : ''}
      <form id="modal-form"><div class="fields">${fields.map((f, i) => `
        <div><label for="mf${i}">${esc(f.label)}</label>
        <input id="mf${i}" type="${f.type || 'text'}" value="${attr(f.value || '')}" placeholder="${attr(f.placeholder || '')}"
          ${f.numeric ? 'inputmode="numeric" maxlength="8"' : ''} /></div>`).join('')}</div>
      <div class="btns"><button type="button" class="ghost" id="mcancel">Cancel</button>
      <button type="submit" class="${danger ? 'danger' : ''}">${esc(ok)}</button></div></form>`;
    $('modal').classList.remove('hidden');
    const close = v => { $('modal').classList.add('hidden'); resolve(v); };
    $('mcancel').onclick = () => close(null);
    $('modal').onclick = e => { if (e.target.id === 'modal') close(null); };
    $('modal-form').onsubmit = e => { e.preventDefault(); close(fields.map((_, i) => $('mf' + i).value.trim())); };
    const first = $('mf0'); (first || card.querySelector('button[type=submit]')).focus();
  });
}

/* ---------------- sign in ---------------- */
function buildKeypad() {
  const keys = ['1','2','3','4','5','6','7','8','9','clr','0','del'];
  $('keypad').innerHTML = keys.map(k => `<button type="button" data-k="${k}">${k === 'clr' ? 'C' : k === 'del' ? '&#9003;' : k}</button>`).join('');
  $('keypad').onclick = e => {
    const k = e.target.closest('button')?.dataset.k; if (!k) return;
    const inp = $('code');
    if (k === 'clr') inp.value = ''; else if (k === 'del') inp.value = inp.value.slice(0, -1);
    else if (inp.value.length < 8) inp.value += k;
    inp.focus();
  };
}
function showLock() {
  TOKEN = ''; localStorage.removeItem('as_token');
  $('app').classList.add('hidden'); $('lock').classList.remove('hidden');
  $('code').value = ''; setTimeout(() => $('code').focus(), 50);
}
async function signIn() {
  const code = $('code').value.replace(/\D/g, '');
  if (code.length < 4) { $('lock-err').textContent = 'Enter your 4–8 digit code'; return; }
  $('signin-btn').disabled = true;
  try {
    const d = await api('/api/auth/login', { code });
    if (!d.ok) {
      $('lock-err').textContent = d.error || 'Wrong code';
      $('lock-card').classList.remove('shake'); void $('lock-card').offsetWidth; $('lock-card').classList.add('shake');
      $('code').value = '';
      return;
    }
    TOKEN = d.token; localStorage.setItem('as_token', TOKEN);
    $('lock-err').textContent = '';
    enterApp();
  } finally { $('signin-btn').disabled = false; }
}
function signOut() { showLock(); }
async function enterApp() {
  $('lock').classList.add('hidden'); $('app').classList.remove('hidden');
  await refresh();
  if (S && S.default_code) toast('You are using the default code 8848 — change it in Settings.', 'info');
}

/* ---------------- navigation ---------------- */
function go(view, ch, tab) {
  VIEW = view;
  if (ch !== undefined) CH = ch;
  if (tab) CHTAB = tab;
  FORM_FOR = null; ENV = null; AP = null;
  render();
  window.scrollTo(0, 0);
}
function acc(id) { return (S?.accounts || []).find(a => a.id === id); }

/* ---------------- state ---------------- */
async function refresh(fromPoll) {
  if (!TOKEN) return;
  try { S = await api('/api/state'); } catch (e) { return; }
  if (!S.ok) return;
  if (VIEW === 'channel' && !acc(CH)) VIEW = 'home';
  render(fromPoll);
}

let LAST_KEY = '';
function render(fromPoll) {
  if (!S) return;
  renderChrome();
  const v = $('view');
  const key = VIEW + '|' + CH + '|' + CHTAB;
  const ae = document.activeElement;
  // Never yank the page out from under someone who is typing or picking.
  if (fromPoll && key === LAST_KEY && ae && v.contains(ae) && /^(INPUT|TEXTAREA|SELECT)$/.test(ae.tagName)) return;
  const keep = {};
  if (key === LAST_KEY) v.querySelectorAll('input[id],select[id],textarea[id]').forEach(e => {
    if (e.type !== 'file' && e.type !== 'password') keep[e.id] = e.value;
  });
  LAST_KEY = key;
  if (VIEW === 'home') renderHome(v);
  else if (VIEW === 'channel') renderChannel(v);
  else if (VIEW === 'activity') renderActivity(v);
  else if (VIEW === 'settings') renderSettings(v);
  for (const [id, val] of Object.entries(keep)) { const e = $(id); if (e && e.value !== val) e.value = val; }
}

function renderChrome() {
  const st = S.stats || {};
  $('stats').textContent = [
    st.mem_total_mb ? `RAM ${st.mem_used_mb}/${st.mem_total_mb} MB` : '',
    st.swap_used_mb ? `Swap ${st.swap_used_mb} MB` : '',
    st.disk_free_gb != null ? `Disk ${st.disk_free_gb} GB free` : '',
  ].filter(Boolean).join('  ·  ');

  const run = S.run || {};
  let pill = '';
  if (run.running && run.job) {
    pill = `<span class="pill run"><span class="dot run"></span>${esc(run.job.account_name || '')} · ${esc(KIND[run.job.kind] || run.job.kind)} · ${dur(Date.now()/1000 - run.started_at)}</span>`;
  } else if (run.exit_code === 0) pill = `<span class="pill ok">Idle · last run succeeded</span>`;
  else if (run.exit_code != null) pill = `<span class="pill err">Idle · last run failed (${run.exit_code})</span>`;
  else pill = `<span class="pill">Idle</span>`;
  $('run-pill').innerHTML = pill;

  const runningAcc = run.running && run.job ? run.job.account_id : null;
  $('ch-list').innerHTML = (S.accounts || []).map(a => {
    const q = (a.queue || []).length;
    const dot = a.id === runningAcc ? 'run' : statusCls(a.status);
    return `<button class="nav ${VIEW === 'channel' && CH === a.id ? 'active' : ''}" onclick="go('channel','${attr(a.id)}','queue')">
      ${avatar(a)}<span style="overflow:hidden;text-overflow:ellipsis;white-space:nowrap">${esc(a.name)}</span>
      <span class="count">${q || ''}</span><span class="dot ${dot}"></span></button>`;
  }).join('') || `<div class="empty" style="padding:8px">No channels yet</div>`;

  document.querySelectorAll('[data-nav]').forEach(b => b.classList.toggle('active', b.dataset.nav === VIEW));
  const n = (S.jobs || []).length + (run.running ? 1 : 0);
  $('nav-jobs').textContent = n ? n : '';
  $('crumb').textContent = VIEW === 'home' ? 'All channels' : VIEW === 'channel' ? (acc(CH)?.name || '') :
    VIEW === 'activity' ? 'Activity' : 'Settings';
}

/* ---------------- HOME ---------------- */
function renderHome(v) {
  const accs = S.accounts || [];
  const queued = accs.reduce((n, a) => n + (a.queue || []).filter(q => q.status === 'queued').length, 0);
  const connected = accs.filter(a => a.status === 'Connected').length;
  const run = S.run || {};
  const runningAcc = run.running && run.job ? run.job.account_id : null;

  const cards = accs.map(a => {
    const next = (a.queue || []).find(q => q.status === 'queued');
    const last = (a.history || [])[0];
    const lastTxt = last ? `${last.exit_code === 0 ? '&#10003;' : '&#10007;'} Last run ${ago(last.finished_at)}` : 'No runs yet';
    const isRun = a.id === runningAcc;
    return `<div class="card ch-card" onclick="go('channel','${attr(a.id)}','queue')">
      <div class="ch-head">${avatar(a, true)}<div><div class="n">${esc(a.name)}</div><small>${esc(a.handle)}</small></div>
        <span class="pill ${isRun ? 'run' : statusCls(a.status)}">${isRun ? 'Running' : esc(a.status)}</span></div>
      ${isRun ? `<div class="bar"></div>` : ''}
      <div class="ch-next">${next ? `<span>Next</span>${esc(next.topic)}` : `<span>Queue empty</span>add some topics`}</div>
      <div class="ch-meta"><span>${(a.queue || []).length} in queue</span><span>${lastTxt}</span></div>
      <div class="ch-actions">
        <button class="sm" ${next ? '' : 'disabled'} onclick="event.stopPropagation(); runNext('${attr(a.id)}')">&#9654; Run next</button>
        <button class="sm ghost" onclick="event.stopPropagation(); go('channel','${attr(a.id)}','queue')">Open</button>
      </div></div>`;
  }).join('');

  v.innerHTML = `
    <div class="page-head"><div><h2>All channels</h2><div class="sub">Manage every channel's queue from one place. Jobs run one at a time.</div></div>
      <div class="actions">
        <select id="home-fmt" style="width:auto">${fmtOptions()}</select>
        <button onclick="runAll()" ${queued ? '' : 'disabled'}>&#9654; Run next on all connected</button>
      </div></div>
    <div class="grid g4" style="margin-bottom:22px">
      <div class="tile"><div class="k">Channels</div><div class="v">${accs.length}</div></div>
      <div class="tile"><div class="k">Connected</div><div class="v">${connected}</div></div>
      <div class="tile"><div class="k">Topics queued</div><div class="v">${queued}</div></div>
      <div class="tile"><div class="k">Jobs waiting</div><div class="v">${(S.jobs || []).length}</div></div>
    </div>
    <div class="grid cards">${cards}
      <div class="card ch-card add-card" onclick="newChannel()">+ Add a channel</div></div>`;
}

function fmtOptions(sel) {
  return [['dual', 'Long + Short'], ['long', 'Long-form (16:9)'], ['short', 'Short (9:16)']]
    .map(([v, t]) => `<option value="${v}" ${sel === v ? 'selected' : ''}>${t}</option>`).join('');
}

async function runNext(id, fmt) {
  const d = await post('/api/run', { account_id: id, format: fmt || $('home-fmt')?.value || 'dual' });
  if (d.ok) toast(d.started ? 'Started' : 'Added to the job queue');
}
async function runAll() {
  const d = await post('/api/run_all', { format: $('home-fmt').value });
  if (d.ok) toast(`Queued ${d.count} job${d.count === 1 ? '' : 's'}`);
}
async function newChannel() {
  const r = await ask({ title: 'Add a channel', text: 'You can connect YouTube credentials afterwards in the channel settings.',
    fields: [{ label: 'Channel name', placeholder: 'e.g. History Shorts' }, { label: 'Handle', placeholder: '@historyshorts' }], ok: 'Add channel' });
  if (!r || !r[0]) return;
  const handle = r[1] ? (r[1].startsWith('@') ? r[1] : '@' + r[1]) : '';
  const d = await post('/api/accounts', { op: 'create', name: r[0], handle }, 'Channel added');
  if (d.account) go('channel', d.account.id, 'settings');
}

/* ---------------- CHANNEL ---------------- */
function renderChannel(v) {
  const a = acc(CH); if (!a) return go('home');
  const run = S.run || {};
  const isRun = run.running && run.job && run.job.account_id === a.id;
  const qn = (a.queue || []).length;

  // keep settings form intact while editing
  if ((CHTAB === 'settings' || CHTAB === 'autopost') && FORM_FOR === a.id && $('chan-body')) { renderChannelHead(a, isRun, qn); return; }

  v.innerHTML = `<div id="chan-head"></div>
    <div class="tabs">
      ${[['queue', `Queue (${qn})`], ['autopost', `Auto-post${a.autopost?.enabled ? ' &#9679;' : ''}`], ['history', 'History'], ['publish', 'QA & Publish'], ['settings', 'Settings']]
        .map(([k, t]) => `<button class="tab ${CHTAB === k ? 'active' : ''}" onclick="go('channel','${attr(a.id)}','${k}')">${t}</button>`).join('')}
    </div><div id="chan-body"></div>`;
  renderChannelHead(a, isRun, qn);
  const body = $('chan-body');
  if (CHTAB === 'queue') renderQueue(body, a);
  else if (CHTAB === 'history') renderHistory(body, a);
  else if (CHTAB === 'publish') renderPublish(body, a);
  else if (CHTAB === 'autopost') { renderAutopost(body, a); FORM_FOR = a.id; }
  else { renderChanSettings(body, a); FORM_FOR = a.id; }
}

function renderChannelHead(a, isRun, qn) {
  const prevFmt = $('ch-fmt')?.value;
  $('chan-head').innerHTML = `<div class="page-head">${avatar(a, true)}
    <div><h2>${esc(a.name)}</h2><div class="sub">${esc(a.handle)} &nbsp;<span class="pill ${isRun ? 'run' : statusCls(a.status)}">${isRun ? 'Running' : esc(a.status)}</span></div></div>
    <div class="actions"><select id="ch-fmt" style="width:auto">${fmtOptions(prevFmt)}</select>
      <button onclick="runNext('${attr(a.id)}', $('ch-fmt').value)" ${(a.queue || []).some(q => q.status === 'queued') ? '' : 'disabled'}>&#9654; Run next topic</button></div></div>`;
}

function renderQueue(body, a) {
  const q = a.queue || [];
  const prevDraft = $('new-topics')?.value || '';
  body.innerHTML = `
    <div class="card"><h3>Add topics</h3><p class="hint">One topic per line — paste as many as you like.</p>
      <textarea id="new-topics" placeholder="Why Creep by Radiohead almost ruined them&#10;The hidden studio trick behind Bohemian Rhapsody">${esc(prevDraft)}</textarea>
      <div class="btns" style="margin-top:10px"><button onclick="addTopics('${attr(a.id)}')">Add to queue</button>
        <span class="hint" style="margin:0">Tip: Ctrl+Enter to add</span></div></div>
    <div class="card"><div style="display:flex;align-items:center;margin-bottom:6px"><h3 style="margin:0">Queue</h3>
      <span class="spacer" style="flex:1"></span>
      ${q.some(i => i.status === 'failed') ? `<button class="sm ghost" onclick="qop('${attr(a.id)}','queue_retry_failed')">Retry failed</button>&nbsp;` : ''}
      ${q.length ? `<button class="sm danger" onclick="clearQueue('${attr(a.id)}')">Clear queue</button>` : ''}</div>
      <div class="list">${q.map((it, i) => `
        <div class="row"><span class="num">${i + 1}</span>
          <div class="main"><div class="t">${esc(it.topic)}</div><small>added ${ago(it.added_at)}</small></div>
          ${itemPill(it.status)}
          <div class="acts">
            ${it.status === 'queued' || it.status === 'failed' ? `<button class="icon" title="Run this now" onclick="runTopic('${attr(a.id)}','${attr(it.id)}')">&#9654;</button>` : ''}
            <button class="icon" title="Move up" ${i === 0 ? 'disabled' : ''} onclick="qop('${attr(a.id)}','queue_move',{topic_id:'${attr(it.id)}',dir:-1})">&#8593;</button>
            <button class="icon" title="Move down" ${i === q.length - 1 ? 'disabled' : ''} onclick="qop('${attr(a.id)}','queue_move',{topic_id:'${attr(it.id)}',dir:1})">&#8595;</button>
            <button class="icon" title="Remove" ${it.status === 'running' ? 'disabled' : ''} onclick="qop('${attr(a.id)}','queue_remove',{topic_id:'${attr(it.id)}'})">&#10005;</button>
          </div></div>`).join('') || `<div class="empty">The queue is empty. Add a few topics above.</div>`}</div></div>`;
  $('new-topics').onkeydown = e => { if (e.key === 'Enter' && (e.ctrlKey || e.metaKey)) addTopics(a.id); };
}

async function addTopics(id) {
  const topics = $('new-topics').value.split('\n').map(s => s.trim()).filter(Boolean);
  if (!topics.length) return toast('Type at least one topic', 'err');
  $('new-topics').value = '';
  await post('/api/accounts', { op: 'queue_add', account_id: id, topics }, `Added ${topics.length} topic${topics.length > 1 ? 's' : ''}`);
}
async function qop(id, op, extra) { await post('/api/accounts', Object.assign({ op, account_id: id }, extra || {})); }
async function clearQueue(id) {
  const r = await ask({ title: 'Clear the queue?', text: 'All topics that are not running will be removed.', ok: 'Clear queue', danger: true });
  if (r) qop(id, 'queue_clear');
}
async function runTopic(id, topicId) {
  const d = await post('/api/run', { account_id: id, topic_id: topicId, format: $('ch-fmt')?.value || 'dual' });
  if (d.ok) toast(d.started ? 'Started' : 'Added to the job queue');
}

function renderHistory(body, a) {
  const h = a.history || [];
  body.innerHTML = `<div class="card"><h3>Recent runs</h3><p class="hint">Last ${h.length} jobs for this channel.</p>
    <div class="list">${h.map(r => `<div class="row">
      <span class="pill ${r.exit_code === 0 ? 'ok' : r.skipped ? 'warn' : 'err'}">${r.exit_code === 0 ? 'Success' : r.skipped ? 'Skipped' : r.stopped ? 'Stopped' : 'Failed'}</span>
      <div class="main"><div class="t">${esc(r.topic || KIND[r.kind] || r.kind)}</div>
        <small>${esc(KIND[r.kind] || r.kind)}${r.format ? ' · ' + esc(r.format) : ''} · ${ago(r.finished_at)}${r.skipped ? '' : ' · took ' + dur(r.finished_at - r.started_at)}</small>
        ${(r.posts || []).map(pp => `<div><small>${esc(pp.format)}: ${pp.url ? `<a href="${attr(pp.url)}" target="_blank" rel="noopener">${esc(pp.url)}</a>` : 'dry run'}
          · ${pp.held ? 'held as private (needs review)' : pp.publish_at ? 'goes live ' + esc(new Date(pp.publish_at).toLocaleString()) : esc(pp.privacy)}</small></div>`).join('')}</div></div>`).join('')
      || `<div class="empty">No runs yet.</div>`}</div></div>`;
}

function renderPublish(body, a) {
  const qa = S.qa;
  let qaHtml = '<div class="empty">No QA report yet (build/qa_report.json).</div>';
  if (qa && qa.status) {
    qaHtml = `<div style="display:flex;gap:10px;align-items:center;margin-bottom:10px">
      <span class="pill ${qa.status === 'PASS' ? 'ok' : qa.status === 'RETRY' ? 'warn' : 'err'}">${esc(qa.status)}</span>
      <span>Score <b>${esc(qa.score ?? '–')}</b></span><span class="hint" style="margin:0">Action: ${esc(qa.recommended_action ?? '–')}</span>
      ${qa.manual_override ? '<span class="pill">manual</span>' : ''}</div>
      ${(qa.issues || []).length ? `<ul style="margin:0 0 6px;padding-left:18px;color:var(--muted)">${qa.issues.map(i => `<li>${esc(i)}</li>`).join('')}</ul>` : ''}`;
  }
  const vids = (S.videos || []).map(v => `<div class="row"><div class="main"><div class="t">${esc(v)}</div></div>
    <a href="/media/${encodeURIComponent(v)}?t=${encodeURIComponent(TOKEN)}" target="_blank" rel="noopener">Open</a></div>`).join('');
  body.innerHTML = `
    <p class="hint">QA and publishing use the latest build output on the server (shared by all channels). Publishing uploads with <b>${esc(a.name)}</b>'s YouTube credentials.</p>
    <div class="grid g2">
      <div class="card"><h3>QA review</h3><p class="hint">Automated QA result for the latest render. Override it if needed.</p>
        ${qaHtml}
        <div class="btns" style="margin-top:12px">
          <button class="ok sm" onclick="qaDecision('PASS')">Approve</button>
          <button class="ghost sm" onclick="qaDecision('RETRY')">Needs retry</button>
          <button class="danger sm" onclick="qaDecision('FAIL')">Reject</button>
          <button class="ghost sm" onclick="action('${attr(a.id)}','qa_dry')">Run QA dry-run</button></div></div>
      <div class="card"><h3>Publish to YouTube</h3><p class="hint">Resumable upload via YouTube Data API v3.</p>
        <label for="pub-privacy">Privacy</label>
        <select id="pub-privacy" style="margin-bottom:12px">
          ${['private', 'unlisted', 'public'].map(p => `<option ${a.youtube_privacy_status === p ? 'selected' : ''} value="${p}">${p[0].toUpperCase() + p.slice(1)}</option>`).join('')}
        </select>
        ${a.secrets_set.youtube_refresh_token ? '' : `<p class="hint" style="color:#fbbf24">This channel has no YouTube refresh token yet — add it in Settings.</p>`}
        <div class="btns"><button class="ghost sm" onclick="action('${attr(a.id)}','publish_dry')">Dry-run</button>
          <button class="ok sm" onclick="publishNow('${attr(a.id)}')">Publish long-form</button></div></div>
    </div>
    <div class="card"><h3>Rendered videos</h3><div class="list">${vids || '<div class="empty">No MP4s in build/ yet.</div>'}</div></div>`;
}
async function qaDecision(status) { await post('/api/qa/decision', { status }, 'QA marked ' + status); }
async function action(id, act, privacy) {
  const d = await post('/api/action', { action: act, account_id: id, privacy });
  if (d.ok) toast(d.started ? 'Started' : 'Added to the job queue');
}
async function publishNow(id) {
  const a = acc(id); const privacy = $('pub-privacy').value;
  const r = await ask({ title: 'Publish to YouTube?', text: `Uploads build/final_long.mp4 to ${a.name} (${a.handle}) as ${privacy}.`, ok: 'Publish' });
  if (r) action(id, 'publish', privacy);
}

const ENGINE_OPTS = {
  long_engine: ['remotion', 'explainer'], long_style: ['documentary', 'stage'],
  shorts_engine: ['remotion', 'lumreels'], shorts_style: ['stage', 'lumreels', 'documentary'],
  tts_provider: ['edge', 'kokoro', 'chatterbox'], llm_provider: ['deepseek', 'gemini', 'ollama'],
  status: ['Connected', 'Needs OAuth', 'Paused'], youtube_privacy_status: ['private', 'unlisted', 'public'],
};
function sel(key, val, label) {
  const opts = ENGINE_OPTS[key].slice(); if (val && !opts.includes(val)) opts.push(val);
  return `<div><label>${label}</label><select data-f="${key}">${opts.map(o => `<option ${o === val ? 'selected' : ''}>${esc(o)}</option>`).join('')}</select></div>`;
}
function txt(key, val, label, ph) {
  return `<div><label>${label}</label><input data-f="${key}" value="${attr(val || '')}" placeholder="${attr(ph || '')}" /></div>`;
}
function sec(key, isSet, label) {
  return `<div><label>${label}</label><div class="secret-wrap"><input data-f="${key}" type="password" autocomplete="off"
    placeholder="${isSet ? 'Saved — leave blank to keep' : 'Not set'}" />${isSet ? '<span class="set">&#10003; saved</span>' : ''}</div></div>`;
}
function renderChanSettings(body, a) {
  const s = a.secrets_set || {};
  body.innerHTML = `
    <div class="card"><h3>Channel</h3><p class="hint">Paused channels are skipped by "Run next on all".</p>
      <div class="form">${txt('name', a.name, 'Name')}${txt('handle', a.handle, 'Handle', '@channel')}${sel('status', a.status, 'Status')}</div></div>
    <div class="card"><h3>Video style</h3><p class="hint">Engines and providers used when this channel runs.</p>
      <div class="form">${sel('long_engine', a.long_engine, 'Long-form engine')}${sel('long_style', a.long_style, 'Long-form style')}
        ${sel('shorts_engine', a.shorts_engine, 'Shorts engine')}${sel('shorts_style', a.shorts_style, 'Shorts style')}
        ${sel('tts_provider', a.tts_provider, 'Voice (TTS)')}${sel('llm_provider', a.llm_provider, 'Script writer (LLM)')}
        ${txt('chatterbox_ref_wav', a.chatterbox_ref_wav, 'Chatterbox voice reference WAV', '/path/voice_ref.wav')}</div></div>
    <div class="card"><h3>YouTube connection</h3><p class="hint">Stored on the server only — never shown again after saving.</p>
      <div class="form">${sec('youtube_client_id', s.youtube_client_id, 'Client ID')}${sec('youtube_client_secret', s.youtube_client_secret, 'Client secret')}
        ${sec('youtube_refresh_token', s.youtube_refresh_token, 'Refresh token')}
        ${txt('youtube_playlist_id', a.youtube_playlist_id, 'Default playlist ID', 'PL…')}${sel('youtube_privacy_status', a.youtube_privacy_status || 'private', 'Default privacy')}</div></div>
    <div class="btns" style="margin-bottom:22px"><button onclick="saveChannel('${attr(a.id)}')">Save changes</button>
      <button class="ghost" onclick="FORM_FOR=null; render()">Discard</button></div>
    <div class="card danger-zone"><h3>Delete channel</h3><p class="hint">Removes the channel, its queue and history from the dashboard. Videos already on YouTube are not affected.</p>
      <button class="danger" onclick="deleteChannel('${attr(a.id)}')">Delete ${esc(a.name)}</button></div>`;
}
async function saveChannel(id) {
  const account = { id };
  document.querySelectorAll('#chan-body [data-f]').forEach(el => { account[el.dataset.f] = el.value.trim(); });
  if (!account.name) return toast('Name cannot be empty', 'err');
  FORM_FOR = null;
  await post('/api/accounts', { op: 'update', account }, 'Channel saved');
}
async function deleteChannel(id) {
  const a = acc(id);
  const r = await ask({ title: `Delete ${a.name}?`, text: 'Type the channel name to confirm.', fields: [{ label: 'Channel name', placeholder: a.name }], ok: 'Delete', danger: true });
  if (!r) return;
  if (r[0] !== a.name) return toast('Name did not match', 'err');
  const d = await post('/api/accounts', { op: 'delete', account_id: id }, 'Channel deleted');
  if (d.ok) go('home');
}

/* ---------------- AUTO-POST ---------------- */
const DAYS = ['Mon', 'Tue', 'Wed', 'Thu', 'Fri', 'Sat', 'Sun'];
let AP = null, AP_FOR = null;   // draft schedule being edited
function spreadDays(n) { const s = new Set(); for (let i = 0; i < n; i++) s.add(Math.round(i * 7 / n) % 7); return [...s].sort(); }
function spreadTimes(n, prev) {
  const out = (prev || []).slice(0, n);
  for (let i = out.length; i < n; i++) {
    const h = n === 1 ? 18 : Math.round(9 + i * 12 / (n - 1));
    let t = String(h).padStart(2, '0') + ':00';
    while (out.includes(t)) t = String((parseInt(t) + 1) % 24).padStart(2, '0') + ':00';
    out.push(t);
  }
  return out;
}
function renderAutopost(body, a) {
  if (AP_FOR !== a.id || !AP) { AP = JSON.parse(JSON.stringify(a.autopost || {})); AP_FOR = a.id; }
  const tzs = (S.timezones || []).map(t => `<option value="${attr(t)}">`).join('');
  const next = (a.autopost_next || []);
  const queued = (a.queue || []).filter(q => q.status === 'queued').length;
  const perWeek = f => AP[f]?.enabled ? AP[f].days.length * AP[f].times.length : 0;
  const weekTotal = perWeek('short') + perWeek('long');
  const daysLeft = weekTotal ? Math.floor(queued / (weekTotal / 7)) : null;
  const fmtCard = (f, title) => {
    const c = AP[f] || { enabled: false, days: [], times: [] };
    return `<div class="card"><div style="display:flex;align-items:center;gap:10px;margin-bottom:6px">
        <h3 style="margin:0">${title}</h3><span style="flex:1"></span>
        <label style="display:flex;gap:6px;align-items:center;margin:0;cursor:pointer"><input type="checkbox" style="width:auto" ${c.enabled ? 'checked' : ''}
          onchange="AP.${f}.enabled=this.checked; apRedraw()"> Post ${f === 'short' ? 'Shorts' : 'long videos'}</label></div>
      <div style="${c.enabled ? '' : 'opacity:.45;pointer-events:none'}">
      <div class="form" style="grid-template-columns:repeat(2,minmax(0,1fr))">
        <div><label>Days per week</label><select onchange="AP.${f}.days=spreadDays(+this.value); apRedraw()">
          ${[1,2,3,4,5,6,7].map(n => `<option value="${n}" ${c.days.length === n ? 'selected' : ''}>${n} day${n > 1 ? 's' : ''} a week${n === 7 ? ' (every day)' : ''}</option>`).join('')}
          ${c.days.length === 0 ? '<option selected value="0">Pick days…</option>' : ''}</select></div>
        <div><label>Posts per day</label><select onchange="AP.${f}.times=spreadTimes(+this.value, AP.${f}.times); apRedraw()">
          ${[1,2,3,4,5,6].map(n => `<option value="${n}" ${c.times.length === n ? 'selected' : ''}>${n} time${n > 1 ? 's' : ''} a day</option>`).join('')}</select></div>
      </div>
      <label>Which days</label>
      <div class="btns" style="margin-bottom:14px">${DAYS.map((d, i) => `<button type="button" class="sm ${c.days.includes(i) ? '' : 'ghost'}"
          onclick="apToggleDay('${f}', ${i})">${d}</button>`).join('')}</div>
      <label>Posting times (${esc(AP.timezone)})</label>
      <div class="btns">${c.times.map((t, i) => `<input type="time" value="${attr(t)}" style="width:auto"
          onchange="AP.${f}.times[${i}]=this.value; apRedraw()">`).join('')}</div>
      <p class="hint" style="margin:12px 0 0"><b>${c.days.length * c.times.length}</b> ${f === 'short' ? 'Shorts' : 'long videos'} a week
        (${c.days.length} day${c.days.length === 1 ? '' : 's'} × ${c.times.length} a day)</p></div></div>`;
  };
  body.innerHTML = `
    <div class="card"><div style="display:flex;align-items:center;gap:12px;flex-wrap:wrap">
      <div><h3 style="margin:0">Auto-post to YouTube</h3><p class="hint" style="margin:2px 0 0">When it's on, the bot takes the next topic from this channel's queue,
        renders it, and posts it on YouTube at the times you pick.</p></div><span style="flex:1"></span>
      <label style="display:flex;gap:8px;align-items:center;margin:0;font-size:14px;color:var(--text);cursor:pointer">
        <input type="checkbox" style="width:auto;transform:scale(1.3)" ${AP.enabled ? 'checked' : ''} onchange="AP.enabled=this.checked; apRedraw()">
        <b>${AP.enabled ? 'Auto-post ON' : 'Auto-post OFF'}</b></label></div>
      ${!a.secrets_set.youtube_refresh_token ? `<p class="hint" style="color:#fbbf24;margin:10px 0 0">Add this channel's YouTube client ID, secret and refresh token in Settings first, or every post will be skipped.</p>` : ''}
      ${a.status !== 'Connected' ? `<p class="hint" style="color:#fbbf24;margin:10px 0 0">Channel status is "${esc(a.status)}". Auto-post only runs for Connected channels.</p>` : ''}
    </div>
    <div class="grid g2">${fmtCard('short', 'Shorts (9:16)')}${fmtCard('long', 'Long videos (16:9)')}</div>
    <div class="card"><h3>Options</h3>
      <div class="form">
        <div><label>Timezone</label><input list="tz-list" value="${attr(AP.timezone)}" onchange="AP.timezone=this.value.trim(); apRedraw()"><datalist id="tz-list">${tzs}</datalist></div>
        <div><label>Visibility when it goes live</label><select onchange="AP.privacy=this.value">
          ${['public', 'unlisted', 'private'].map(p => `<option value="${p}" ${AP.privacy === p ? 'selected' : ''}>${p[0].toUpperCase() + p.slice(1)}</option>`).join('')}</select></div>
        <div><label>Start rendering before post time (min)</label><input type="number" min="0" max="1440" value="${attr(AP.lead_minutes)}" onchange="AP.lead_minutes=+this.value"></div>
      </div>
      <label style="display:flex;gap:8px;align-items:center;cursor:pointer"><input type="checkbox" style="width:auto" ${AP.hold_flagged ? 'checked' : ''} onchange="AP.hold_flagged=this.checked">
        Upload videos whose fact-check says NEEDS REVIEW as private, so I can check them first</label>
      <p class="hint" style="margin:8px 0 0">Rendering starts early, and YouTube makes the video public at the exact slot time. Long videos take much longer to render, so give them 2–3 hours.
        Jobs run one at a time across all channels.</p></div>
    <div class="btns" style="margin-bottom:18px"><button onclick="saveAutopost('${attr(a.id)}')">Save schedule</button>
      <button class="ghost" onclick="AP=null; FORM_FOR=null; render()">Discard changes</button>
      <span class="hint" style="margin:0"><b>${weekTotal}</b> posts a week in total</span></div>
    <div class="grid g2">
      <div class="card"><h3>Next posts</h3><p class="hint">From the saved schedule.</p><div class="list">
        ${next.map(n => `<div class="row"><span class="pill ${n.format === 'long' ? 'accent' : ''}">${n.format === 'long' ? 'Long' : 'Short'}</span>
          <div class="main"><div class="t">${esc(n.local)}</div><small>in ${until(n.at - Date.now() / 1000)}</small></div></div>`).join('')
          || `<div class="empty">${a.autopost?.enabled ? 'Nothing scheduled in the next week.' : 'Auto-post is off.'}</div>`}</div></div>
      <div class="card"><h3>Topic supply</h3><p class="hint">Each post uses one queued topic.</p>
        <div class="tile" style="margin-bottom:10px"><div class="k">Topics queued</div><div class="v">${queued}</div></div>
        ${daysLeft !== null ? `<p class="hint" style="${daysLeft < 3 ? 'color:#fbbf24' : ''}">Enough for about <b>${daysLeft}</b> day${daysLeft === 1 ? '' : 's'} at this schedule.
          When the queue is empty, posts are skipped.</p>` : ''}
        <button class="sm ghost" onclick="go('channel','${attr(a.id)}','queue')">Add topics</button></div>
    </div>`;
}
function until(sec) {
  sec = Math.max(0, sec); const d = Math.floor(sec / 86400), h = Math.floor(sec % 86400 / 3600), m = Math.floor(sec % 3600 / 60);
  return d ? `${d}d ${h}h` : h ? `${h}h ${m}m` : `${m}m`;
}
function apRedraw() { const a = acc(CH); if (a) renderAutopost($('chan-body'), a); }
function apToggleDay(f, i) {
  const d = AP[f].days; const k = d.indexOf(i);
  if (k >= 0) d.splice(k, 1); else d.push(i);
  d.sort(); apRedraw();
}
async function saveAutopost(id) {
  const times = f => (AP[f]?.times || []);
  for (const f of ['short', 'long']) {
    if (new Set(times(f)).size !== times(f).length) return toast('Two posting times are the same — change one', 'err');
  }
  const d = await api('/api/accounts', { op: 'autopost', account_id: id, autopost: AP });
  if (!d.ok) return toast(d.error || 'Could not save', 'err');
  toast(d.warning || (AP.enabled ? 'Schedule saved — auto-post is ON' : 'Schedule saved (auto-post is off)'), d.warning ? 'info' : '');
  AP = null; FORM_FOR = null;
  await refresh();
}

/* ---------------- ACTIVITY ---------------- */
function renderActivity(v) {
  const run = S.run || {};
  const pre = $('log'); const atBottom = !pre || pre.scrollHeight - pre.scrollTop - pre.clientHeight < 40;
  const prevScroll = pre ? pre.scrollTop : 0;
  const nowHtml = run.running && run.job ? `<div class="row"><span class="dot run"></span>
      <div class="main"><div class="t"><b>${esc(run.job.account_name || '')}</b> · ${esc(KIND[run.job.kind] || run.job.kind)}</div>
      <small>${esc(run.job.topic || '')} · running for ${dur(Date.now() / 1000 - run.started_at)}</small></div>
      <button class="sm danger" onclick="stopJob()">Stop</button></div>`
    : `<div class="empty">Nothing running right now.</div>`;
  const jobs = (S.jobs || []).map((j, i) => `<div class="row"><span class="num">${i + 1}</span>
      <div class="main"><div class="t"><b>${esc(j.account_name || '')}</b> · ${esc(KIND[j.kind] || j.kind)}${j.format ? ' · ' + esc(j.format) : ''}</div><small>${esc(j.topic || '')}${j.post_at ? ' · goes live ' + esc(new Date(j.post_at * 1000).toLocaleString()) : ''}</small></div>
      <button class="icon" title="Cancel" onclick="cancelJob('${attr(j.id)}')">&#10005;</button></div>`).join('');
  v.innerHTML = `<div class="page-head"><div><h2>Activity</h2><div class="sub">Jobs from all channels run one after another.</div></div></div>
    <div class="grid g2">
      <div class="card"><h3>Now running</h3>${run.running ? '<div class="bar" style="margin:8px 0"></div>' : ''}<div class="list">${nowHtml}</div></div>
      <div class="card"><h3>Up next</h3><div class="list">${jobs || '<div class="empty">No jobs waiting.</div>'}</div></div>
    </div>
    <div class="card"><h3>Live log</h3><p class="hint">Output of the current or last job.</p><pre class="log" id="log">${esc(S.log || 'No output yet.')}</pre></div>`;
  const np = $('log'); np.scrollTop = atBottom ? np.scrollHeight : prevScroll;
}
async function stopJob() {
  const r = await ask({ title: 'Stop the running job?', text: 'The current render will be terminated.', ok: 'Stop job', danger: true });
  if (r) post('/api/jobs/stop', {}, 'Stopping…');
}
async function cancelJob(id) { await post('/api/jobs/cancel', { job_id: id }, 'Job cancelled'); }

/* ---------------- SETTINGS ---------------- */
const CRED_KEYS = ['GEMINI_API_KEYS', 'DEEPSEEK_API_KEY', 'OLLAMA_BASE_URL', 'OLLAMA_MODEL', 'GEMINI_MODEL', 'DEEPSEEK_BASE_URL'];
const RUNTIME_KEYS = ['LLM_PROVIDER', 'LONG_FORM_ENGINE', 'SHORTS_ENGINE', 'TTS_PROVIDER', 'SFX_PROVIDER', 'OLLAMA_KEEP_ALIVE', 'REMOTION_CONCURRENCY', 'RENDER_3D_SCALE'];
function envRow(k) {
  const isSec = ENV.secret_keys.includes(k) || /KEY|SECRET|TOKEN|PASSWORD/i.test(k);
  if (isSec) {
    const set = ENV.set[k];
    return `<div class="k">${k}</div><div class="secret-wrap"><input data-env="${k}" type="password" autocomplete="off"
      placeholder="${set ? 'Saved — leave blank to keep' : 'Not set'}" />${set ? '<span class="set">&#10003; saved</span>' : ''}</div>`;
  }
  return `<div class="k">${k}</div><input data-env="${k}" value="${attr(ENV.values[k] || '')}" />`;
}
async function renderSettings(v) {
  if ($('settings-root')) return;   // don't clobber while typing
  if (!ENV) { ENV = await api('/api/env'); if (VIEW !== 'settings') return; }
  v.innerHTML = `<div id="settings-root">
    <div class="page-head"><div><h2>Settings</h2><div class="sub">Access code, API keys and server defaults.</div></div></div>
    <div class="grid g2">
      <div class="card"><h3>Access code</h3><p class="hint">The 4–8 digit code used to sign in. Changing it signs out every other device.
        ${S.default_code ? '<br><span style="color:#fbbf24">You are still using the default code 8848.</span>' : ''}</p>
        <div class="grid" style="gap:10px;margin-bottom:12px">
          <div><label>Current code</label><input id="c-cur" type="password" inputmode="numeric" maxlength="8" /></div>
          <div><label>New code</label><input id="c-new" type="password" inputmode="numeric" maxlength="8" /></div>
          <div><label>Repeat new code</label><input id="c-new2" type="password" inputmode="numeric" maxlength="8" /></div></div>
        <button onclick="changeCode()">Change code</button></div>
      <div class="card"><h3>Backup</h3><p class="hint">Export or import all channels and queues as JSON (the access code is not included).</p>
        <div class="btns"><button class="ghost" onclick="exportConfig()">Export JSON</button>
          <label class="ghost" style="margin:0"><input type="file" accept=".json" class="hidden" onchange="importConfig(this)" />
          <span class="pill accent" style="cursor:pointer;padding:8px 14px">Import JSON…</span></label></div></div>
    </div>
    <div class="card"><h3>API keys</h3><p class="hint">Shared by all channels. Saved to the server's .env — blank secret fields keep their current value.</p>
      <div class="kv">${CRED_KEYS.map(envRow).join('')}</div>
      <h3 style="margin-top:20px">Server defaults</h3><p class="hint">Used when a channel doesn't override them.</p>
      <div class="kv">${RUNTIME_KEYS.map(envRow).join('')}</div>
      <button onclick="saveEnv()">Save</button></div></div>`;
}
async function changeCode() {
  const cur = $('c-cur').value.trim(), n1 = $('c-new').value.trim(), n2 = $('c-new2').value.trim();
  if (!/^\d{4,8}$/.test(n1)) return toast('New code must be 4–8 digits', 'err');
  if (n1 !== n2) return toast('New codes do not match', 'err');
  const d = await api('/api/auth/change_code', { current: cur, new: n1 });
  if (!d.ok) return toast(d.error || 'Could not change code', 'err');
  TOKEN = d.token; localStorage.setItem('as_token', TOKEN);
  ['c-cur', 'c-new', 'c-new2'].forEach(id => $(id).value = '');
  toast('Access code changed');
  await refresh(); $('settings-root')?.remove(); render();
}
async function saveEnv() {
  const payload = {};
  document.querySelectorAll('[data-env]').forEach(el => { payload[el.dataset.env] = el.value.trim(); });
  const d = await api('/api/env', payload);
  if (!d.ok) return toast(d.error || 'Save failed', 'err');
  toast('Settings saved');
  ENV = null; $('settings-root')?.remove(); render();
}
async function exportConfig() {
  const r = await fetch('/api/store/export', { headers: { 'X-Auth-Token': TOKEN } });
  if (!r.ok) return toast('Export failed', 'err');
  const url = URL.createObjectURL(await r.blob());
  const a = document.createElement('a'); a.href = url; a.download = 'autoshorts_channels.json'; a.click();
  setTimeout(() => URL.revokeObjectURL(url), 1000);
}
async function importConfig(input) {
  const f = input.files[0]; if (!f) return;
  let data; try { data = JSON.parse(await f.text()); } catch (e) { return toast('Not a valid JSON file', 'err'); }
  const r = await ask({ title: 'Replace all channels?', text: 'Importing replaces every channel, queue and history with the file contents.', ok: 'Import', danger: true });
  input.value = '';
  if (r) post('/api/store/import', data, 'Imported');
}

/* ---------------- boot ---------------- */
buildKeypad();
if (TOKEN) enterApp(); else showLock();
setInterval(() => { if (TOKEN && !$('app').classList.contains('hidden') && $('modal').classList.contains('hidden')) refresh(true); }, 3000);
</script>
</body>
</html>
"""


# --------------------------------------------------------------------------- #
# HTTP handler
# --------------------------------------------------------------------------- #
class Handler(BaseHTTPRequestHandler):
    def log_message(self, fmt, *args):
        return

    def _send_json(self, obj, code=200):
        data = json.dumps(obj, ensure_ascii=False).encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(data)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(data)

    def _err(self, msg: str, code=400):
        self._send_json({"ok": False, "error": msg}, code)

    def _read_body(self):
        n = int(self.headers.get("Content-Length", "0") or 0)
        if n <= 0:
            return {}
        try:
            return json.loads(self.rfile.read(n).decode("utf-8"))
        except Exception:  # noqa: BLE001
            return {}

    def _client_ip(self) -> str:
        return self.client_address[0] if self.client_address else "?"

    def _authed(self, query: dict) -> bool:
        tok = self.headers.get("X-Auth-Token") or (query.get("t") or [""])[0]
        return _token_ok(tok)

    # ---------------- GET ----------------
    def do_GET(self):  # noqa: N802
        u = urlparse(self.path)
        p, query = u.path, parse_qs(u.query)
        if p in ("/", "/index.html"):
            data = HTML.encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)
            return
        if not (p.startswith("/api/") or p.startswith("/media/")):
            self.send_error(HTTPStatus.NOT_FOUND)
            return
        if not self._authed(query):
            self._err("Sign in required", 401)
            return

        if p == "/api/state":
            store = _load_store()
            log_text = LOG_FILE.read_text("utf-8", errors="replace")[-15000:] if LOG_FILE.exists() else ""
            videos = sorted(f.name for f in BUILD.glob("*.mp4")) if BUILD.exists() else []
            with _LOCK:
                run = {k: _RUN[k] for k in ("running", "job", "started_at", "exit_code", "last_job", "stopped")}
                jobs = [_public_job(j) for j in _JOBS]
            self._send_json({
                "ok": True,
                "stats": _system_stats(),
                "run": run,
                "jobs": jobs,
                "log": log_text,
                "qa": _read_json(BUILD / "qa_report.json", None),
                "videos": videos,
                "accounts": [_with_upcoming(_public_account(a)) for a in store.get("accounts", [])],
                "default_code": _code_ok(store["auth"], DEFAULT_CODE),
                "timezones": COMMON_TZS,
            })
            return
        if p == "/api/env":
            env = _parse_env()
            self._send_json({
                "ok": True,
                "values": {k: v for k, v in env.items() if not _is_secret_key(k)},
                "set": {k: bool(v) for k, v in env.items() if _is_secret_key(k)},
                "secret_keys": [k for k in env if _is_secret_key(k)],
            })
            return
        if p == "/api/store/export":
            store = _load_store()
            out = {"accounts": store.get("accounts", [])}
            data = json.dumps(out, indent=2, ensure_ascii=False).encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Disposition", "attachment; filename=autoshorts_channels.json")
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)
            return
        if p.startswith("/media/"):
            f = BUILD / Path(p).name
            if f.exists() and f.suffix == ".mp4":
                self.send_response(200)
                self.send_header("Content-Type", "video/mp4")
                self.send_header("Content-Length", str(f.stat().st_size))
                self.end_headers()
                with open(f, "rb") as fp:
                    shutil.copyfileobj(fp, self.wfile)
                return
        self.send_error(HTTPStatus.NOT_FOUND)

    # ---------------- POST ----------------
    def do_POST(self):  # noqa: N802
        u = urlparse(self.path)
        p, query = u.path, parse_qs(u.query)
        body = self._read_body()
        if not isinstance(body, dict):
            body = {}

        if p == "/api/auth/login":
            self._login(body)
            return
        if not self._authed(query):
            self._err("Sign in required", 401)
            return

        if p == "/api/auth/change_code":
            new = str(body.get("new", ""))
            with _LOCK:
                store = _load_store()
                if not _code_ok(store["auth"], str(body.get("current", ""))):
                    self._err("Current code is wrong")
                    return
                if not CODE_RE.match(new):
                    self._err("New code must be 4–8 digits")
                    return
                store["auth"] = _new_auth(new)   # new secret -> all old sessions end
                _save_store(store)
                self._send_json({"ok": True, "token": _make_token(store["auth"])})
            return

        if p == "/api/accounts":
            self._accounts(body)
            return

        if p == "/api/run":
            with _LOCK:
                store = _load_store()
                acc = _find_acc(store, body.get("account_id"))
                if not acc:
                    self._err("Channel not found", 404)
                    return
                fmt = body.get("format") if body.get("format") in ("dual", "long", "short") else "dual"
                item = None
                if body.get("topic_id"):
                    item = next((q for q in acc.get("queue", []) if q["id"] == body["topic_id"]), None)
                    if not item or item["status"] not in ("queued", "failed"):
                        self._err("That topic is already scheduled or running")
                        return
                elif (body.get("topic") or "").strip():
                    item = None
                else:
                    item = _next_queued(acc)
                    if not item:
                        self._err(f"{acc['name']} has no queued topics")
                        return
                topic = item["topic"] if item else body["topic"].strip()
                if item:
                    item["status"] = "scheduled"
                    _save_store(store)
                was_idle = not _RUN["running"] and not _JOBS
                _enqueue(_pipeline_job(acc, topic, item["id"] if item else None, fmt))
                self._send_json({"ok": True, "started": was_idle})
            return

        if p == "/api/run_all":
            fmt = body.get("format") if body.get("format") in ("dual", "long", "short") else "dual"
            with _LOCK:
                store = _load_store()
                jobs = []
                for acc in store.get("accounts", []):
                    if acc.get("status") != "Connected":
                        continue
                    item = _next_queued(acc)
                    if item:
                        item["status"] = "scheduled"
                        jobs.append(_pipeline_job(acc, item["topic"], item["id"], fmt))
                if not jobs:
                    self._err("No connected channel has a queued topic")
                    return
                _save_store(store)
                for j in jobs:
                    _enqueue(j)
                self._send_json({"ok": True, "count": len(jobs)})
            return

        if p == "/api/action":
            act = body.get("action")
            store = _load_store()
            acc = _find_acc(store, body.get("account_id"))
            if not acc:
                self._err("Channel not found", 404)
                return
            video, meta = str(BUILD / "final_long.mp4"), str(BUILD / "metadata.json")
            if act == "qa_dry":
                cmd = [sys.executable, str(HERE / "5_qa_agent.py"), "--video", video, "--format", "long", "--dry-run"]
            elif act == "publish_dry":
                cmd = [sys.executable, str(HERE / "7_youtube_publish.py"), "--video", video, "--metadata", meta, "--format", "long", "--dry-run"]
            elif act == "publish":
                priv = body.get("privacy") if body.get("privacy") in ("private", "unlisted", "public") else "private"
                cmd = [sys.executable, str(HERE / "7_youtube_publish.py"), "--video", video, "--metadata", meta, "--format", "long", "--privacy", priv]
            else:
                self._err("Unknown action")
                return
            with _LOCK:
                was_idle = not _RUN["running"] and not _JOBS
                _enqueue({"kind": act, "account_id": acc["id"], "account_name": acc["name"], "topic": "",
                          "topic_id": None, "format": "long", "cmd": cmd, "env": _account_env(acc)})
            self._send_json({"ok": True, "started": was_idle})
            return

        if p == "/api/jobs/cancel":
            with _LOCK:
                job = next((j for j in _JOBS if j["id"] == body.get("job_id")), None)
                if not job:
                    self._err("Job not found (it may have started already)")
                    return
                _JOBS.remove(job)
                store = _load_store()
                _set_item_status(store, job.get("account_id"), job.get("topic_id"), "queued")
                _save_store(store)
            self._send_json({"ok": True})
            return

        if p == "/api/jobs/stop":
            with _LOCK:
                proc = _PROC.get("proc")
                if not proc:
                    self._err("Nothing is running")
                    return
                _RUN["stopped"] = True
                try:
                    proc.terminate()
                except Exception:  # noqa: BLE001
                    pass
            self._send_json({"ok": True})
            return

        if p == "/api/qa/decision":
            status = body.get("status") if body.get("status") in ("PASS", "RETRY", "FAIL") else "PASS"
            qa_path = BUILD / "qa_report.json"
            qa = _read_json(qa_path, {"status": "FAIL", "issues": []})
            qa["status"] = status
            qa["manual_override"] = True
            qa_path.parent.mkdir(parents=True, exist_ok=True)
            qa_path.write_text(json.dumps(qa, indent=2) + "\n", "utf-8")
            self._send_json({"ok": True})
            return

        if p == "/api/store/import":
            accounts = body.get("accounts")
            if not isinstance(accounts, list) or not all(isinstance(a, dict) and a.get("id") and a.get("name") for a in accounts):
                self._err("Invalid file: expected {\"accounts\": [...]} with id and name on each channel")
                return
            with _LOCK:
                if _RUN["running"] or _JOBS:
                    self._err("Wait until the job queue is empty before importing")
                    return
                store = _load_store()
                store["accounts"] = accounts
                store = _migrate(store)
                for acc in store["accounts"]:
                    for q in acc["queue"]:
                        if q["status"] in ("running", "scheduled"):
                            q["status"] = "queued"
                _save_store(store)
            self._send_json({"ok": True})
            return

        if p == "/api/env":
            current = _parse_env()
            updates = {}
            for k, v in body.items():
                k, v = str(k).strip(), str(v).strip()
                if not re.match(r"^[A-Z][A-Z0-9_]*$", k) or "\n" in v:
                    continue
                if v == "" and (_is_secret_key(k) or k not in current):
                    continue      # blank secret = keep; blank new key = don't add
                updates[k] = v
            if updates:
                _save_env(updates)
            self._send_json({"ok": True})
            return

        self.send_error(HTTPStatus.NOT_FOUND)

    def _login(self, body: dict) -> None:
        ip = self._client_ip()
        now = time.time()
        with _LOCK:
            fails, until = _FAILS.get(ip, [0, 0.0])
            if until > now:
                self._err(f"Too many attempts. Try again in {int(until - now) + 1}s", 429)
                return
            auth = _load_store()["auth"]
            code = str(body.get("code", ""))
            if CODE_RE.match(code) and _code_ok(auth, code):
                _FAILS.pop(ip, None)
                self._send_json({"ok": True, "token": _make_token(auth)})
                return
            fails += 1
            if fails >= MAX_FAILS:
                _FAILS[ip] = [0, now + LOCKOUT_SECS]
                self._err(f"Too many attempts. Locked for {LOCKOUT_SECS}s", 429)
            else:
                _FAILS[ip] = [fails, 0.0]
                self._err(f"Wrong code ({MAX_FAILS - fails} tries left)", 401)

    def _accounts(self, body: dict) -> None:
        op = body.get("op")
        with _LOCK:
            store = _load_store()
            accounts = store.setdefault("accounts", [])
            if op == "create":
                name = str(body.get("name", "")).strip()[:80]
                if not name:
                    self._err("Name is required")
                    return
                new_acc = _new_account(name, str(body.get("handle", "")).strip()[:80])
                accounts.append(new_acc)
                _save_store(store)
                self._send_json({"ok": True, "account": _public_account(new_acc)})
                return

            acc_id = body.get("account_id") or (body.get("account") or {}).get("id")
            acc = _find_acc(store, acc_id)
            if not acc:
                self._err("Channel not found", 404)
                return
            q = acc.setdefault("queue", [])
            busy = any(j.get("account_id") == acc["id"] for j in _JOBS) or \
                (_RUN["running"] and (_RUN.get("job") or {}).get("account_id") == acc["id"])

            if op == "update":
                upd = body.get("account") or {}
                for k in ACCOUNT_EDITABLE:
                    if k not in upd:
                        continue
                    v = str(upd[k]).strip()
                    if k in ACCOUNT_SECRET_KEYS and not v:
                        continue          # blank secret = keep existing
                    acc[k] = v
                if not acc.get("name"):
                    acc["name"] = "Untitled channel"
            elif op == "delete":
                if busy:
                    self._err("This channel has running or waiting jobs — cancel them first")
                    return
                store["accounts"] = [a for a in accounts if a["id"] != acc["id"]]
            elif op == "queue_add":
                topics = body.get("topics") or ([body["topic"]] if body.get("topic") else [])
                topics = [str(t).strip()[:300] for t in topics if str(t).strip()]
                if not topics:
                    self._err("No topics given")
                    return
                q.extend(_topic_item(t) for t in topics)
            elif op == "queue_remove":
                item = next((i for i in q if i["id"] == body.get("topic_id")), None)
                if item and item["status"] == "running":
                    self._err("Can't remove a topic while it's running")
                    return
                if item and item["status"] == "scheduled":
                    _JOBS[:] = [j for j in _JOBS if j.get("topic_id") != item["id"]]
                acc["queue"] = [i for i in q if i["id"] != body.get("topic_id")]
            elif op == "queue_move":
                idx = next((n for n, i in enumerate(q) if i["id"] == body.get("topic_id")), -1)
                to = idx + (1 if body.get("dir", 1) > 0 else -1)
                if idx >= 0 and 0 <= to < len(q):
                    q[idx], q[to] = q[to], q[idx]
            elif op == "queue_clear":
                acc["queue"] = [i for i in q if i["status"] in ("running", "scheduled")]
            elif op == "autopost":
                try:
                    acc["autopost"] = _clean_autopost(body.get("autopost") or {}, acc.get("autopost"))
                except ValueError as e:
                    self._err(str(e))
                    return
                if acc["autopost"]["enabled"] and not acc.get("youtube_refresh_token"):
                    _save_store(store)
                    self._send_json({"ok": True, "warning": "Saved — but this channel has no YouTube refresh token yet, so posts will be skipped until you add it in Settings."})
                    return
                if acc["autopost"]["enabled"] and acc.get("status") != "Connected":
                    _save_store(store)
                    self._send_json({"ok": True, "warning": f"Saved — but the channel status is '{acc.get('status')}'. Auto-post only runs for Connected channels."})
                    return
            elif op == "queue_retry_failed":
                for i in q:
                    if i["status"] == "failed":
                        i["status"] = "queued"
            else:
                self._err("Unknown operation")
                return
            _save_store(store)
        self._send_json({"ok": True})


def _reset_stale_items() -> None:
    """After a restart nothing is running, so un-stick scheduled/running topics."""
    with _LOCK:
        store = _load_store()
        changed = False
        for acc in store.get("accounts", []):
            for q in acc.get("queue", []):
                if q.get("status") in ("running", "scheduled"):
                    q["status"] = "queued"
                    changed = True
        if changed:
            _save_store(store)


def main() -> int:
    ap = argparse.ArgumentParser(description="Auto-Shorts Studio Dashboard")
    ap.add_argument("--host", default="0.0.0.0")
    ap.add_argument("--port", type=int, default=8787)
    ap.add_argument("--export-html", metavar="PATH", help="write the dashboard page to PATH (for the Vercel front-end) and exit")
    a = ap.parse_args()
    if a.export_html:
        Path(a.export_html).write_text(HTML, "utf-8")
        print(f"Wrote {a.export_html}")
        return 0
    _reset_stale_items()
    if os.environ.get("AUTOPOST_SCHEDULER", "1") != "0":
        threading.Thread(target=_scheduler_loop, daemon=True, name="autopost").start()
        print("Auto-post scheduler running (checks every 30s)", flush=True)
    srv = ThreadingHTTPServer((a.host, a.port), Handler)
    print(f"Dashboard listening on http://{a.host}:{a.port}", flush=True)
    srv.serve_forever()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
