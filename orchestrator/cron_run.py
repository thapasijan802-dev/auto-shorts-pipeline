#!/usr/bin/env python3
"""
One scheduled control-plane run (used by .github/workflows/schedule.yml).

  1. restore the topic queue from the `pipeline-state` branch (topic_queue.load)
  2. optional: queue a manual topic at the front (workflow_dispatch input)
  3. refill the queue with fresh, de-duplicated Gemini topics if it is low
  4. take the next topic, mark it running, save state
  5. run Stages 1 -> 2 -> 4 + dispatch (`main.py <topic> --mode control --dispatch`)
  6. mark it dispatched (or requeue on a Gemini quota error / fail after MAX_ATTEMPTS), save state

The process exits non-zero on failure so the workflow's Telegram failure alert fires. The render
workflow delivers the finished video, so a successful run sends nothing here.

Writes build/cron_result.json for the workflow summary.
"""
from __future__ import annotations

import argparse
import json
import os
import subprocess
import sys
import time
from pathlib import Path

HERE = Path(__file__).resolve().parent
ROOT = HERE.parent
sys.path.insert(0, str(HERE))
import topic_queue as tq  # noqa: E402

MIN_QUEUE = int(os.environ.get("MIN_QUEUE", "3"))
MAX_ATTEMPTS = 3
STAGES_TIMEOUT_S = int(os.environ.get("STAGES_TIMEOUT_S", "480"))


def _is_quota_failure(out: str) -> bool:
    """True only if the job's FINAL error is Gemini quota exhaustion (earlier, handled 429s don't count)."""
    lines = [ln for ln in out.strip().splitlines() if ln.strip()]
    tail = next((ln for ln in reversed(lines) if "Error" in ln or "Exception" in ln or "Exhausted" in ln), "")
    return "AllKeysExhausted" in tail or "RESOURCE_EXHAUSTED" in tail


def log(msg: str) -> None:
    print(msg, flush=True)


def finish(result: dict, code: int) -> int:
    (ROOT / "build").mkdir(exist_ok=True)
    (ROOT / "build" / "cron_result.json").write_text(json.dumps(result, indent=2, ensure_ascii=False) + "\n", "utf-8")
    log(json.dumps(result, indent=2, ensure_ascii=False))
    return code


def main() -> int:
    ap = argparse.ArgumentParser(description="One scheduled pipeline run")
    ap.add_argument("--topic", default="", help="manual topic to put at the front of the queue")
    a = ap.parse_args()

    state = tq.load()
    log(f"[state] {len(tq.queued(state))} queued / {len(state['topics'])} known topics")

    if a.topic.strip():
        ok, why = tq.add(a.topic, front=True, source="manual", state=state)
        log(f"[queue] manual topic {'queued at front' if ok else 'NOT added: ' + why}")
        if not ok:
            return finish({"status": "rejected", "topic": a.topic, "reason": why}, 3)
        tq.save(state)

    if os.environ.get("AUTO_TOPICS", "1") == "1" and len(tq.queued(state)) < MIN_QUEUE:
        try:
            n = tq.add_suggestions(state, tq.suggest(state, log=log), log=log)
            log(f"[queue] refilled with {n} new topics")
            if n:
                tq.save(state)
        except Exception as e:  # noqa: BLE001 - quota etc.: continue with what is queued
            log(f"[queue] refill failed: {type(e).__name__}: {str(e)[:200]}")

    q = tq.queued(state)
    if not q:
        return finish({"status": "empty", "reason": "queue empty and refill added nothing"}, 4)
    item = q[0]
    tq.update(state, item["id"], status="running", started=int(time.time()), attempts=item.get("attempts", 0) + 1)
    tq.save(state)
    log(f"[job] {item['topic']}")

    t0 = time.time()
    try:
        p = subprocess.run(
            [sys.executable, str(HERE / "main.py"), item["topic"], "--mode", "control", "--dispatch"],
            cwd=ROOT, capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=STAGES_TIMEOUT_S,
            env={**os.environ, "TOPIC_SUBJECT": item.get("subject", "")},
        )
        out, code = p.stdout + p.stderr, p.returncode
    except subprocess.TimeoutExpired as e:
        out, code = f"stages timed out after {STAGES_TIMEOUT_S}s\n{(e.stdout or '')[-1500:]}", -1
    print(out[-6000:], flush=True)
    dt = round(time.time() - t0, 1)

    state = tq.load()
    if code == 0:
        rep = json.loads((ROOT / "build" / "run_report.json").read_text("utf-8"))
        tag = rep.get("dispatch", {}).get("tag")
        tq.update(state, item["id"], status="dispatched", finished=int(time.time()), job=tag,
                  needs_review=rep.get("needs_review", False), voice_s=rep["stages"].get("2_tts", {}).get("voice_s"))
        tq.save(state)
        return finish({"status": "dispatched", "topic": item["topic"], "tag": tag, "seconds": dt,
                       "needs_review": rep.get("needs_review", False), "stages": rep.get("stages")}, 0)

    quota = _is_quota_failure(out)
    attempts = next(t for t in state["topics"] if t["id"] == item["id"])["attempts"]
    requeue = quota or attempts < MAX_ATTEMPTS
    tq.update(state, item["id"], status="queued" if requeue else "failed", error=out[-600:])
    tq.save(state)
    return finish({"status": "failed", "topic": item["topic"], "seconds": dt, "exit": code, "requeued": requeue,
                   "reason": "Gemini quota exhausted" if quota else out.strip().splitlines()[-1][:300] if out.strip() else "no output"}, 1)


if __name__ == "__main__":
    raise SystemExit(main())
