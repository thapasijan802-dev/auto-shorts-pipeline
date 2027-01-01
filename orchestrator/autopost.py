#!/usr/bin/env python3
"""
One auto-post job (started by the dashboard's posting scheduler).

  1. render the topic with main.py (short, long or dual) -> build/final_short.mp4 / final_long.mp4
  2. upload each finished video to YouTube with the channel's credentials (env, set per channel)
  3. go live at the slot time: if the render finished early, the upload is private with
     publishAt=<slot> and YouTube makes it public at that minute; if it finished late, it is
     posted right away with the chosen privacy.

Safety:
  - stale videos are deleted before rendering, so an old video can never be uploaded by mistake
  - --hold-flagged: a script the fact-checker marked NEEDS REVIEW is uploaded as private only
  - AUTOPOST_DRY_RUN=1 (or --dry-run) renders but only prints the upload payload

Writes build/autopost_result.json (the dashboard shows the links in the channel history).

  python orchestrator/autopost.py --topic "..." --format short --post-at 2027-01-02T03:15:00Z --privacy public
"""
from __future__ import annotations

import argparse
import datetime as dt
import importlib
import json
import os
import subprocess
import sys
import time
from pathlib import Path

HERE = Path(__file__).resolve().parent
ROOT = HERE.parent
BUILD = ROOT / "build"
sys.path.insert(0, str(HERE))

FINAL_SHORT, FINAL_LONG, METADATA = BUILD / "final_short.mp4", BUILD / "final_long.mp4", BUILD / "metadata.json"
RESULT = BUILD / "autopost_result.json"
MIN_SCHEDULE_LEAD_S = 15 * 60   # YouTube wants publishAt comfortably in the future


def log(msg: str) -> None:
    print(msg, flush=True)


def parse_time(s: str | None) -> dt.datetime | None:
    if not s:
        return None
    t = dt.datetime.fromisoformat(s.replace("Z", "+00:00"))
    return t if t.tzinfo else t.replace(tzinfo=dt.timezone.utc)


def youtube_meta(meta: dict, fmt: str, topic: str) -> dict:
    if fmt == "long":
        m = dict(meta.get("long") or {})
    else:
        shorts = meta.get("shorts") or []
        m = dict((shorts[0].get("youtube") or shorts[0]) if shorts else {})
    m["title"] = (m.get("title") or topic or "Untitled video").strip()
    m["description"] = (m.get("description") or topic or "").strip()
    m["tags"] = [t for t in (m.get("tags") or []) if isinstance(t, str)]
    if fmt == "short" and "#shorts" not in (m["title"] + " " + m["description"]).lower():
        m["description"] = (m["description"] + "\n\n#Shorts").strip()
    return m


def decide_status(privacy: str, post_at: dt.datetime | None, held: bool, now: dt.datetime) -> tuple[str, str | None]:
    """(privacyStatus, publishAt) for the upload."""
    if held:
        return "private", None
    if privacy == "public" and post_at and (post_at - now).total_seconds() >= MIN_SCHEDULE_LEAD_S:
        return "private", post_at.astimezone(dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    return privacy, None


def main() -> int:
    ap = argparse.ArgumentParser(description="Render one topic and post it to YouTube")
    ap.add_argument("--topic", required=True)
    ap.add_argument("--format", choices=["short", "long", "dual"], default="short")
    ap.add_argument("--engine", default="remotion")
    ap.add_argument("--style", default="stage")
    ap.add_argument("--short-engine", default=None)
    ap.add_argument("--short-style", default=None)
    ap.add_argument("--post-at", default=None, help="slot time (ISO 8601); the video goes live then")
    ap.add_argument("--privacy", choices=["public", "unlisted", "private"], default="public")
    ap.add_argument("--hold-flagged", action="store_true", help="upload NEEDS REVIEW scripts as private")
    ap.add_argument("--dry-run", action="store_true")
    a = ap.parse_args()
    dry = a.dry_run or os.environ.get("AUTOPOST_DRY_RUN") == "1"
    post_at = parse_time(a.post_at)
    BUILD.mkdir(parents=True, exist_ok=True)
    RESULT.unlink(missing_ok=True)

    wanted = {"short": [("short", FINAL_SHORT)], "long": [("long", FINAL_LONG)],
              "dual": [("long", FINAL_LONG), ("short", FINAL_SHORT)]}[a.format]
    for _, f in wanted:
        f.unlink(missing_ok=True)

    log(f"[autopost] {a.format} · {a.topic}" + (f" · goes live {post_at.isoformat()}" if post_at else ""))
    t0 = time.time()
    cmd = [sys.executable, str(HERE / "main.py"), a.topic, "--format", a.format, "--engine", a.engine, "--style", a.style]
    if a.short_engine:
        cmd += ["--short-engine", a.short_engine]
    if a.short_style:
        cmd += ["--short-style", a.short_style]
    rc = subprocess.run(cmd, cwd=ROOT, env={**os.environ, "PYTHONUNBUFFERED": "1"}).returncode
    if rc != 0:
        log(f"[autopost] render failed (exit {rc}); nothing was posted")
        RESULT.write_text(json.dumps({"ok": False, "stage": "render", "exit": rc, "posts": []}, indent=2) + "\n", "utf-8")
        return rc

    report = json.loads((BUILD / "run_report.json").read_text("utf-8")) if (BUILD / "run_report.json").exists() else {}
    meta = json.loads(METADATA.read_text("utf-8")) if METADATA.exists() else {}
    held = bool(a.hold_flagged and report.get("needs_review"))
    if held:
        log("[autopost] fact-check flagged this script (NEEDS REVIEW): uploading as PRIVATE for you to check")

    publish = importlib.import_module("7_youtube_publish")
    posts, failed = [], False
    for fmt, path in wanted:
        if not path.exists() or path.stat().st_mtime < t0:
            log(f"[autopost] no fresh {fmt} video at {path.name}; skipping its upload")
            failed = True
            continue
        m = youtube_meta(meta, fmt, a.topic)
        privacy, publish_at = decide_status(a.privacy, post_at, held, dt.datetime.now(dt.timezone.utc))
        log(f"[autopost] uploading {fmt}: \"{m['title']}\" as {privacy}" + (f", public at {publish_at}" if publish_at else ""))
        try:
            res = publish.publish_video(
                video_path=path, title=m["title"], description=m["description"], tags=m["tags"],
                privacy_status=privacy, publish_at=publish_at,
                playlist_id=os.environ.get("YOUTUBE_PLAYLIST_ID") or None, dry_run=dry,
            )
        except Exception as e:  # noqa: BLE001 - report and keep going with the other format
            log(f"[autopost] upload of {fmt} failed: {type(e).__name__}: {e}")
            failed = True
            continue
        posts.append({"format": fmt, "title": m["title"], "url": res.get("url"), "video_id": res.get("video_id"),
                      "privacy": privacy, "publish_at": publish_at, "held": held, "dry_run": dry})
        log(f"[autopost] {fmt} -> {res.get('url') or 'dry run, not uploaded'}")

    ok = bool(posts) and not failed
    RESULT.write_text(json.dumps({"ok": ok, "needs_review": report.get("needs_review", False), "posts": posts},
                                 indent=2, ensure_ascii=False) + "\n", "utf-8")
    return 0 if ok else 2


if __name__ == "__main__":
    raise SystemExit(main())
