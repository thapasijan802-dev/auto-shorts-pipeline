#!/usr/bin/env python3
"""
Control plane -> render worker hand-off (runs on Pella; stdlib only, tiny RAM).

Transport: each job travels as a temporary GitHub *pre-release* named job-<id> with the
Stage 1/2/4 outputs attached as assets (storyboard.json, words.json, final_manifest.json,
voiceover.mp3). Then a `repository_dispatch` event (type "render-short") starts the workflow,
which downloads the assets, renders, delivers, and deletes the release + tag.
Why not the dispatch payload? The MP3 is too big. Why not commit to git? 60-90 MP3s a month would
bloat history forever. Release assets are free, private (in a private repo) and deletable.

Env:
  GITHUB_TOKEN   fine-grained PAT on the render repo with "Contents: Read and write"
                 (covers releases and repository_dispatch)
  GITHUB_REPO    owner/name of the private render repo
  GITHUB_BRANCH  branch the workflow runs from (default: main)

CLI:  python orchestrator/dispatch_ci.py [--dry-run]
"""
from __future__ import annotations

import argparse
import json
import os
import random
import string
import time
import urllib.error
import urllib.request
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
BUILD = ROOT / "build"
API = "https://api.github.com"
UPLOADS = "https://uploads.github.com"
JOB_FILES = {
    "storyboard.json": "application/json",
    "words.json": "application/json",
    "final_manifest.json": "application/json",
    "voiceover.mp3": "audio/mpeg",
}


class DispatchError(RuntimeError):
    pass


def _env(name: str, default: str | None = None) -> str:
    v = os.environ.get(name, default)
    if not v:
        raise DispatchError(f"set {name} (see orchestrator/dispatch_ci.py docstring)")
    return v


def _request(method: str, url: str, token: str, body: bytes | None = None, content_type: str = "application/json", retries: int = 4) -> dict:
    """Small GitHub API client with retries (the control plane's network can be flaky)."""
    last: Exception | None = None
    for attempt in range(retries):
        req = urllib.request.Request(url, data=body, method=method)
        req.add_header("Authorization", f"Bearer {token}")
        req.add_header("Accept", "application/vnd.github+json")
        req.add_header("X-GitHub-Api-Version", "2022-11-28")
        req.add_header("User-Agent", "auto-shorts-dispatch")
        if body is not None:
            req.add_header("Content-Type", content_type)
        try:
            with urllib.request.urlopen(req, timeout=120) as r:
                raw = r.read()
                return json.loads(raw) if raw else {}
        except urllib.error.HTTPError as e:
            detail = e.read().decode("utf-8", "replace")[:400]
            if e.code in (502, 503, 504) or (e.code == 403 and "rate limit" in detail.lower()):
                last = DispatchError(f"{method} {url} -> {e.code}: {detail}")
            else:
                raise DispatchError(f"{method} {url} -> {e.code}: {detail}") from None
        except (urllib.error.URLError, TimeoutError, ConnectionError) as e:
            last = e
        time.sleep(2 * (attempt + 1))
    raise DispatchError(f"{method} {url} failed after {retries} attempts: {last}")


def new_job_id() -> str:
    return time.strftime("%Y%m%d-%H%M%S") + "-" + "".join(random.choices(string.ascii_lowercase + string.digits, k=4))


def dispatch_job(build: Path = BUILD, log=print, dry_run: bool = False) -> dict:
    missing = [f for f in JOB_FILES if not (build / f).exists()]
    if missing:
        raise DispatchError(f"job incomplete, missing in {build}: {missing} (run stages 1, 2, 4 first)")
    sb = json.loads((build / "storyboard.json").read_text("utf-8"))
    files = dict(JOB_FILES)
    song = (json.loads((build / "final_manifest.json").read_text("utf-8")).get("audio") or {}).get("subject_song")
    if song and (build / Path(song["file"]).name).exists():  # optional 30 s song preview
        name = Path(song["file"]).name
        files[name] = "audio/mp4" if name.endswith(".m4a") else "audio/mpeg"
    job_id = new_job_id()
    tag = f"job-{job_id}"
    payload = {
        "job_id": job_id,
        "tag": tag,
        "topic": (sb.get("topic") or "")[:200],
        "needs_review": bool(sb.get("needs_review")),
        "review_issues": [f"scene {x['scene']}: {x['text']}"[:180] for x in sb.get("fact_check", {}).get("issues", [])][:5],
    }
    sizes = {f: (build / f).stat().st_size for f in files}
    if dry_run:
        log(f"  [dry-run] would create pre-release {tag} with {sizes} and dispatch render-short {payload}")
        return {"job_id": job_id, "tag": tag, "dry_run": True, "bytes": sum(sizes.values())}

    token, repo = _env("GITHUB_TOKEN"), _env("GITHUB_REPO")
    branch = os.environ.get("GITHUB_BRANCH", "main")
    rel = _request(
        "POST",
        f"{API}/repos/{repo}/releases",
        token,
        json.dumps({"tag_name": tag, "target_commitish": branch, "name": tag, "body": payload["topic"], "prerelease": True}).encode(),
    )
    try:
        for name, ctype in files.items():
            _request("POST", f"{UPLOADS}/repos/{repo}/releases/{rel['id']}/assets?name={name}", token, (build / name).read_bytes(), ctype)
        _request("POST", f"{API}/repos/{repo}/dispatches", token, json.dumps({"event_type": "render-short", "client_payload": payload}).encode())
    except Exception:
        # don't leave half-uploaded jobs lying around
        try:
            _request("DELETE", f"{API}/repos/{repo}/releases/{rel['id']}", token)
            _request("DELETE", f"{API}/repos/{repo}/git/refs/tags/{tag}", token)
        except DispatchError:
            pass
        raise
    log(f"  dispatched {tag} to {repo} ({sum(sizes.values()) / 1e6:.2f} MB)")
    return {"job_id": job_id, "tag": tag, "repo": repo}


def main() -> int:
    ap = argparse.ArgumentParser(description="Upload build/ job and trigger the GitHub Actions render worker")
    ap.add_argument("--dry-run", action="store_true")
    ap.add_argument("--build", default=str(BUILD))
    a = ap.parse_args()
    try:
        from dotenv import load_dotenv

        load_dotenv(ROOT / ".env")
    except ImportError:
        pass
    print(json.dumps(dispatch_job(Path(a.build), dry_run=a.dry_run), indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
