"""
Control-plane service for Pella: one persistent process (stdlib + the control requirements).

    python orchestrator/main.py --mode control --serve

Two threads:
  scheduler   fires one video at each time in SCHEDULE_TIMES (in SCHEDULE_TZ). A slot fires only
              inside its window (default 45 min), so a restart never replays a missed slot,
              and each slot fires at most once per day (persisted in state).
  telegram    long-polls @your_bot for commands from TELEGRAM_CHAT_ID only.

Each job runs `main.py <topic> --mode control --dispatch` in a child process (isolates memory and
crashes), strictly one at a time. Stages 1, 2, 4 only, so no Remotion/Chromium/FFmpeg ever runs here.

Env (Pella dashboard):
  GEMINI_API_KEYS, GEMINI_MODEL            Stage 1
  GITHUB_TOKEN, GITHUB_REPO                dispatch + state mirror (fine-grained PAT, Contents: R/W)
  TELEGRAM_BOT_TOKEN, TELEGRAM_CHAT_ID     commands + notifications
  SCHEDULE_TIMES=09:00,14:00,19:00         2-3 slots, hours apart (Gemini free-tier friendly)
  SCHEDULE_TZ=Asia/Kathmandu               any IANA zone (default UTC)
  AUTO_TOPICS=1  MIN_QUEUE=3  TOPIC_NICHE  auto-refill the queue with fresh, de-duplicated topics
"""
from __future__ import annotations

import json
import os
import subprocess
import sys
import threading
import time
import urllib.parse
import urllib.request
from datetime import datetime, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

HERE = Path(__file__).resolve().parent
ROOT = HERE.parent
sys.path.insert(0, str(HERE))
import topic_queue as tq  # noqa: E402

TOKEN = os.environ.get("TELEGRAM_BOT_TOKEN", "")
CHAT_ID = os.environ.get("TELEGRAM_CHAT_ID", "")
TZ = ZoneInfo(os.environ.get("SCHEDULE_TZ", "UTC"))
SLOTS = [s.strip() for s in os.environ.get("SCHEDULE_TIMES", "09:00,14:00,19:00").split(",") if s.strip()]
WINDOW_MIN = int(os.environ.get("SCHEDULE_WINDOW_MIN", "45"))
AUTO_TOPICS = os.environ.get("AUTO_TOPICS", "1") == "1"
MIN_QUEUE = int(os.environ.get("MIN_QUEUE", "3"))
MAX_ATTEMPTS = 3
JOB_TIMEOUT_S = 30 * 60

job_lock = threading.Lock()
state_lock = threading.RLock()
_last_job: dict = {}


def _is_quota_failure(out: str) -> bool:
    """True only if the job's FINAL error is Gemini quota exhaustion (earlier, handled 429s don't count)."""
    lines = [ln for ln in out.strip().splitlines() if ln.strip()]
    tail = next((ln for ln in reversed(lines) if "Error" in ln or "Exception" in ln or "Exhausted" in ln), "")
    return "AllKeysExhausted" in tail or "RESOURCE_EXHAUSTED" in tail


def log(msg: str) -> None:
    line = f"{datetime.now(TZ):%Y-%m-%d %H:%M:%S} {msg}"
    enc = getattr(sys.stdout, "encoding", None) or "utf-8"
    print(line.encode(enc, "replace").decode(enc), flush=True)  # never crash on emoji in odd consoles


# ---------------------------------------------------------------- telegram
def tg(method: str, timeout: int = 70, **params) -> dict:
    data = urllib.parse.urlencode(params).encode()
    req = urllib.request.Request(f"https://api.telegram.org/bot{TOKEN}/{method}", data=data)
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return json.loads(r.read())


def say(text: str) -> None:
    if not (TOKEN and CHAT_ID):
        log(f"[tg disabled] {text[:200]}")
        return
    try:
        tg("sendMessage", chat_id=CHAT_ID, text=text[:4000], disable_web_page_preview="true")
    except Exception as e:  # noqa: BLE001 - never crash the service on a send failure
        log(f"telegram send failed: {type(e).__name__}")


# ---------------------------------------------------------------- jobs
def run_next(reason: str) -> None:
    """Take the next queued topic and run stages 1, 2, 4 + dispatch. Serialised by job_lock."""
    if not job_lock.acquire(blocking=False):
        say("⏳ A video is already being prepared; this one will wait for the next slot.")
        return
    try:
        with state_lock:
            snapshot = tq.load()
        if AUTO_TOPICS and len(tq.queued(snapshot)) < MIN_QUEUE:
            try:  # slow Gemini call outside the lock, so Telegram commands stay responsive
                ideas = tq.suggest(snapshot, log=lambda m: log(m))
                with state_lock:
                    state = tq.load()
                    n = tq.add_suggestions(state, ideas, log=lambda m: log(m))
                    if n:
                        log(f"queue refilled with {n} new topics")
                        tq.save(state)
            except Exception as e:  # noqa: BLE001 - quota etc.: carry on with what's queued
                log(f"queue refill failed: {type(e).__name__}: {str(e)[:160]}")
        with state_lock:
            state = tq.load()
            q = tq.queued(state)
            if not q:
                say("📭 Queue is empty and auto-refill didn't add anything. Add topics with /add <topic>.")
                return
            item = q[0]
            tq.update(state, item["id"], status="running", started=int(time.time()), attempts=item.get("attempts", 0) + 1)
            tq.save(state)

        log(f"job start ({reason}): {item['topic']}")
        say(f"🎬 Starting ({reason}): {item['topic']}")
        t0 = time.time()
        try:
            p = subprocess.run(
                [sys.executable, str(HERE / "main.py"), item["topic"], "--mode", "control", "--dispatch"],
                cwd=ROOT, capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=JOB_TIMEOUT_S,
                env={**os.environ, "TOPIC_SUBJECT": item.get("subject", "")},
            )
            out, code = p.stdout + p.stderr, p.returncode
        except subprocess.TimeoutExpired:
            out, code = "timed out", -1
        dt = time.time() - t0

        with state_lock:
            state = tq.load()
            if code == 0:
                rep = json.loads((ROOT / "build" / "run_report.json").read_text("utf-8"))
                tag = rep.get("dispatch", {}).get("tag")
                tq.update(state, item["id"], status="dispatched", finished=int(time.time()), job=tag,
                          needs_review=rep.get("needs_review", False), voice_s=rep["stages"].get("2_tts", {}).get("voice_s"))
                tq.save(state)
                _last_job.update(topic=item["topic"], tag=tag, at=int(time.time()), ok=True)
                msg = [f"✅ Dispatched {tag} in {dt:.0f}s",
                       f"Voiceover {rep['stages'].get('2_tts', {}).get('voice_s')}s · {rep['stages'].get('4_manifest', {}).get('scenes')} scenes"]
                if rep.get("needs_review"):
                    msg.append("⚠️ NEEDS REVIEW:\n- " + "\n- ".join(rep.get("review_issues", [])[:5] or ["fact-check unavailable"]))
                if rep.get("dispatch", {}).get("dry_run"):
                    msg.append("🧪 Dry run (DISPATCH_DRY_RUN=1): nothing was sent to GitHub, so no video will follow.")
                else:
                    msg.append("The video arrives here when the cloud render finishes (~5-8 min).")
                say("\n".join(msg))
            else:
                quota = _is_quota_failure(out)
                attempts = next(t for t in state["topics"] if t["id"] == item["id"])["attempts"]
                retry = quota or attempts < MAX_ATTEMPTS
                tq.update(state, item["id"], status="queued" if retry else "failed", error=out[-600:])
                tq.save(state)
                _last_job.update(topic=item["topic"], at=int(time.time()), ok=False)
                why = "Gemini quota exhausted (topic kept in queue for the next slot)" if quota else f"exit {code}"
                say(f"❌ Job failed after {dt:.0f}s: {why}\n{item['topic']}\n\n{out[-700:] if not quota else ''}".strip())
            log(f"job end code={code} in {dt:.0f}s")
    finally:
        job_lock.release()


# ---------------------------------------------------------------- scheduler
def _slot_dt(day: datetime, hhmm: str) -> datetime:
    h, m = (int(x) for x in hhmm.split(":"))
    return day.replace(hour=h, minute=m, second=0, microsecond=0)


def next_slot(now: datetime) -> datetime:
    cands = [_slot_dt(now + timedelta(days=d), s) for d in (0, 1) for s in SLOTS]
    return min(c for c in cands if c > now)


def scheduler_loop(stop: threading.Event) -> None:
    log(f"scheduler: slots {SLOTS} {TZ.key}, window {WINDOW_MIN} min; next {next_slot(datetime.now(TZ)):%a %H:%M}")
    last_beat = 0.0
    while not stop.is_set():
        now = datetime.now(TZ)
        with state_lock:
            state = tq.load()
            paused = state.get("paused")
            due = None
            for s in SLOTS:
                start = _slot_dt(now, s)
                key = f"{now:%Y-%m-%d} {s}"
                if start <= now < start + timedelta(minutes=WINDOW_MIN) and key not in state["fired"]:
                    due = key
                    state["fired"][key] = int(time.time())
                    # keep only the last ~week of fired markers
                    state["fired"] = dict(sorted(state["fired"].items())[-30:])
                    tq.save(state, mirror=False)
                    break
        if due and not paused:
            threading.Thread(target=run_next, args=(f"slot {due[-5:]}",), daemon=True).start()
        elif due and paused:
            log(f"slot {due} skipped (paused)")
        if time.time() - last_beat > 3600:
            last_beat = time.time()
            log(f"heartbeat: {len(tq.queued(state))} queued, paused={paused}, next slot {next_slot(now):%a %H:%M}")
        stop.wait(30)


# ---------------------------------------------------------------- telegram commands
HELP = (
    "/status - schedule, queue, last job\n/queue - next 5 topics\n/add <topic> - queue a topic (de-duplicated)\n"
    "/short <topic> - queue at the front and make it now\n/now - make the next queued video now\n"
    "/skip - drop the next queued topic\n/history - last 5 videos\n/pause, /resume - stop/start scheduled runs"
)


def handle(text: str) -> str | None:
    """Return a reply for a command (also used by tests)."""
    cmd, _, arg = text.strip().partition(" ")
    cmd = cmd.split("@")[0].lower()
    arg = arg.strip()
    with state_lock:
        state = tq.load()
        q = tq.queued(state)
        if cmd in ("/start", "/help"):
            return HELP
        if cmd == "/status":
            last = _last_job.get("topic")
            return (f"{'⏸ PAUSED' if state.get('paused') else '▶️ running'} · slots {', '.join(SLOTS)} ({TZ.key})\n"
                    f"next slot: {next_slot(datetime.now(TZ)):%a %H:%M} · queued: {len(q)} · busy: {job_lock.locked()}\n"
                    f"last job: {last or 'none since restart'}")
        if cmd == "/queue":
            return "Next up:\n" + ("\n".join(f"{i + 1}. {t['topic']}" for i, t in enumerate(q[:5])) or "(empty)")
        if cmd == "/history":
            done = [t for t in state["topics"] if t["status"] in ("dispatched", "failed")][-5:]
            return "\n".join(f"{'✅' if t['status'] == 'dispatched' else '❌'} {t['topic']}" + (" ⚠️review" if t.get("needs_review") else "")
                             for t in reversed(done)) or "No videos yet."
        if cmd in ("/add", "/short"):
            if not arg:
                return f"Usage: {cmd} <topic>"
            ok, why = tq.add(arg, front=(cmd == "/short"), state=state)
            if not ok:
                return f"Not added: {why}"
            tq.save(state)
            if cmd == "/short":
                threading.Thread(target=run_next, args=("on request",), daemon=True).start()
                return f"Queued at the front and starting now: {arg}"
            return f"Queued (#{len(tq.queued(state))}): {arg}"
        if cmd == "/now":
            if not q and not AUTO_TOPICS:
                return "Queue is empty."
            threading.Thread(target=run_next, args=("on request",), daemon=True).start()
            return "Starting the next video now."
        if cmd == "/skip":
            if not q:
                return "Queue is empty."
            tq.update(state, q[0]["id"], status="skipped")
            tq.save(state)
            return f"Skipped: {q[0]['topic']}"
        if cmd in ("/pause", "/resume"):
            state["paused"] = cmd == "/pause"
            tq.save(state)
            return "⏸ Scheduled runs paused." if state["paused"] else "▶️ Scheduled runs resumed."
    return None


def telegram_loop(stop: threading.Event) -> None:
    if not (TOKEN and CHAT_ID):
        log("telegram disabled (TELEGRAM_BOT_TOKEN / TELEGRAM_CHAT_ID not set)")
        return
    log("telegram: listening for commands")
    while not stop.is_set():
        try:
            with state_lock:
                offset = tq.load().get("tg_offset", 0)
            upd = tg("getUpdates", offset=offset, timeout=50)
        except Exception as e:  # noqa: BLE001 - network blips: back off, keep polling
            log(f"telegram poll error: {type(e).__name__}")
            stop.wait(10)
            continue
        for u in upd.get("result", []):
            with state_lock:
                st = tq.load()
                st["tg_offset"] = u["update_id"] + 1
                tq.save(st, mirror=False)
            msg = u.get("message") or {}
            if str(msg.get("chat", {}).get("id")) != str(CHAT_ID):
                continue  # allowlist: ignore everyone else
            text = (msg.get("text") or "").strip()
            if text.startswith("/"):
                reply = handle(text)
                if reply:
                    say(reply)


# ---------------------------------------------------------------- entry
def run() -> int:
    missing = [k for k in ("GEMINI_API_KEYS", "GITHUB_TOKEN", "GITHUB_REPO") if not os.environ.get(k)]
    if missing:
        log(f"missing env: {missing}")
        return 2
    state = tq.load()
    log(f"service up: {len(tq.queued(state))} queued / {len(state['topics'])} known topics; state at {tq.STATE_FILE}")
    stop = threading.Event()
    threads = [threading.Thread(target=f, args=(stop,), daemon=True, name=f.__name__) for f in (scheduler_loop, telegram_loop)]
    for t in threads:
        t.start()
    say(f"🟢 Pipeline service started · slots {', '.join(SLOTS)} ({TZ.key}) · {len(tq.queued(state))} topics queued")
    try:
        while all(t.is_alive() or t.name == "telegram_loop" for t in threads):
            time.sleep(5)
    except KeyboardInterrupt:
        log("shutting down")
    stop.set()
    return 0
