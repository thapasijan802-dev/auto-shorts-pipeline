"""
Topic queue + story de-duplication for the control plane (stdlib only).

State lives in STATE_DIR/topics.json (default: <repo>/state). Pella's Git deploy can wipe the
working folder on redeploy, so the file is also mirrored to the `pipeline-state` branch of the
render repo (GitHub Contents API, same token as dispatch) and restored from there when the
local file is missing. That branch never triggers renders (render.yml only listens to dispatch events).

A topic is a duplicate if, against every topic ever queued or made:
  - its `subject` (song/artist/event, when known) matches after normalisation, or
  - its content words overlap heavily (Jaccard >= 0.6), or
  - the normalised strings are near-identical (difflib ratio >= 0.85).

When the queue runs low, refill() asks Gemini for fresh topics in the channel's niche, passing the
full history as an exclusion list, and every suggestion still goes through the de-dup check.
"""
from __future__ import annotations

import base64
import difflib
import json
import os
import re
import threading
import time
import uuid
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
STATE_DIR = Path(os.environ.get("STATE_DIR") or ROOT / "state")
STATE_FILE = STATE_DIR / "topics.json"
STATE_BRANCH = os.environ.get("STATE_BRANCH", "pipeline-state")
STATE_PATH = "state/topics.json"
DEFAULT_NICHE = "the surprising true stories behind famous songs, albums and moments in music history"

STOP = set(
    "a an the and or but of to in on at for with by from as is was were be been how why what when who "
    "this that it its into their his her they them became become becomes almost nearly really".split()
)
_lock = threading.RLock()


# ---------------------------------------------------------------- normalisation + similarity
def norm(text: str) -> str:
    return " ".join(re.findall(r"[a-z0-9]+", (text or "").lower()))


def content_words(text: str) -> set[str]:
    return {w for w in norm(text).split() if w not in STOP and len(w) > 1}


def similar(a: dict, b: dict) -> str | None:
    """Return a reason string if topics a and b tell the same story, else None."""
    sa, sb = norm(a.get("subject", "")), norm(b.get("subject", ""))
    if sa and sb and sa == sb:
        return f"same subject ({a.get('subject')})"
    wa, wb = content_words(a["topic"]), content_words(b["topic"])
    # a topic that names an already-covered subject is the same story from another angle
    for subj, other in ((b.get("subject"), wa), (a.get("subject"), wb)):
        sw = content_words(subj or "")
        if sw and other and sw <= other:
            return f"already covers {subj}"
    if wa and wb and len(wa & wb) / len(wa | wb) >= 0.6:
        return "same key words"
    if difflib.SequenceMatcher(None, norm(a["topic"]), norm(b["topic"])).ratio() >= 0.85:
        return "near-identical wording"
    return None


# ---------------------------------------------------------------- GitHub mirror (best effort)
def _gh():
    token, repo = os.environ.get("GITHUB_TOKEN"), os.environ.get("GITHUB_REPO")
    if not (token and repo):
        return None
    import dispatch_ci  # stdlib-only GitHub client with retries

    return token, repo, dispatch_ci


def _remote_get() -> tuple[dict | None, str | None]:
    g = _gh()
    if not g:
        return None, None
    token, repo, d = g
    try:
        r = d._request("GET", f"{d.API}/repos/{repo}/contents/{STATE_PATH}?ref={STATE_BRANCH}", token, retries=2)
        return json.loads(base64.b64decode(r["content"])), r["sha"]
    except d.DispatchError as e:
        if "404" in str(e):
            return None, None
        raise


def _ensure_branch(token: str, repo: str, d) -> None:
    try:
        d._request("GET", f"{d.API}/repos/{repo}/git/ref/heads/{STATE_BRANCH}", token, retries=2)
    except d.DispatchError as e:
        if "404" not in str(e):
            raise
        base = os.environ.get("GITHUB_BRANCH", "main")
        sha = d._request("GET", f"{d.API}/repos/{repo}/git/ref/heads/{base}", token)["object"]["sha"]
        d._request("POST", f"{d.API}/repos/{repo}/git/refs", token, json.dumps({"ref": f"refs/heads/{STATE_BRANCH}", "sha": sha}).encode())


def _remote_put(state: dict) -> bool:
    g = _gh()
    if not g:
        return False
    token, repo, d = g
    try:
        _ensure_branch(token, repo, d)
        _, sha = _remote_get()
        body = {
            "message": f"state: {sum(t['status'] == 'queued' for t in state['topics'])} queued, {len(state['topics'])} total [skip ci]",
            "content": base64.b64encode(json.dumps(state, indent=1, ensure_ascii=False).encode()).decode(),
            "branch": STATE_BRANCH,
        }
        if sha:
            body["sha"] = sha
        d._request("PUT", f"{d.API}/repos/{repo}/contents/{STATE_PATH}", token, json.dumps(body).encode())
        return True
    except Exception as e:  # noqa: BLE001 - the local file is authoritative; mirror retries on next save
        print(f"[state] GitHub mirror failed (will retry on next save): {str(e)[:160]}", flush=True)
        return False


# ---------------------------------------------------------------- load / save
def _empty() -> dict:
    return {"version": 1, "paused": False, "topics": [], "fired": {}, "tg_offset": 0}


def load() -> dict:
    with _lock:
        if STATE_FILE.exists():
            return {**_empty(), **json.loads(STATE_FILE.read_text("utf-8"))}
        remote, _ = (None, None)
        try:
            remote, _ = _remote_get()
        except Exception as e:  # noqa: BLE001
            print(f"[state] could not read GitHub mirror: {str(e)[:160]}", flush=True)
        state = {**_empty(), **(remote or {})}
        if remote:
            print(f"[state] restored {len(state['topics'])} topics from {STATE_BRANCH}", flush=True)
        save(state, mirror=False)
        return state


def save(state: dict, mirror: bool = True) -> None:
    with _lock:
        STATE_DIR.mkdir(parents=True, exist_ok=True)
        tmp = STATE_FILE.with_suffix(".tmp")
        tmp.write_text(json.dumps(state, indent=1, ensure_ascii=False), "utf-8")
        os.replace(tmp, STATE_FILE)  # atomic
    if mirror:
        _remote_put(state)


# ---------------------------------------------------------------- queue operations
def add(topic: str, subject: str = "", source: str = "manual", front: bool = False, state: dict | None = None) -> tuple[bool, str]:
    """Add a topic unless it duplicates any topic ever seen. Returns (added, reason)."""
    topic = re.sub(r"\s+", " ", topic or "").strip()
    if len(content_words(topic)) < 2:
        return False, "too short to be a story"
    with _lock:
        own = state is None
        state = state or load()
        cand = {"topic": topic, "subject": subject}
        for t in state["topics"]:
            if t["status"] == "skipped" and t.get("source") == "manual":
                continue  # a manually skipped idea may come back later
            why = similar(cand, t)
            if why:
                return False, f"duplicate of “{t['topic']}” ({why}, status {t['status']})"
        item = {"id": uuid.uuid4().hex[:8], "topic": topic, "subject": subject, "source": source, "status": "queued",
                "added": int(time.time()), "attempts": 0}
        queued = [t for t in state["topics"] if t["status"] == "queued"]
        if front and queued:
            state["topics"].insert(state["topics"].index(queued[0]), item)
        else:
            state["topics"].append(item)
        if own:
            save(state)
        return True, item["id"]


def queued(state: dict) -> list[dict]:
    return [t for t in state["topics"] if t["status"] == "queued"]


def update(state: dict, topic_id: str, **fields) -> None:
    for t in state["topics"]:
        if t["id"] == topic_id:
            t.update(fields)
            return


def suggest(state: dict, batch: int = 6, log=print) -> list[dict]:
    """Ask Gemini for fresh topics (slow; call WITHOUT holding the state lock). Not yet de-duplicated."""
    import importlib

    s1 = importlib.import_module("1_script_gen")
    from google.genai import types
    from pydantic import BaseModel

    class Idea(BaseModel):
        topic: str
        subject: str

    niche = os.environ.get("TOPIC_NICHE", DEFAULT_NICHE)
    history = [t.get("subject") or t["topic"] for t in state["topics"]][-300:]
    prompt = (
        f"Suggest {batch} fresh, specific topics for 55-second storytelling shorts about {niche}.\n"
        "Each must be a well-documented true story with a clear twist (flop -> success, rejection -> hit, irony).\n"
        "`topic` is a one-line hook-style working title; `subject` is the song/album/artist/event it is about.\n"
        "Do NOT suggest anything about these already-covered subjects:\n- " + "\n- ".join(history or ["(none yet)"])
    )
    cfg = types.GenerateContentConfig(response_mime_type="application/json", response_schema=list[Idea], temperature=1.0)
    text, _model = s1.call_gemini(prompt, log, config=cfg)
    return json.loads(text)


def add_suggestions(state: dict, ideas: list[dict], log=print) -> int:
    """De-duplicate and queue LLM suggestions (fast; call under the state lock)."""
    added = 0
    for idea in ideas:
        ok, why = add(idea.get("topic", ""), idea.get("subject", ""), source="auto", state=state)
        added += ok
        if not ok:
            log(f"  [queue] skipped suggestion: {why}")
    return added
