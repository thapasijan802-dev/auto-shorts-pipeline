#!/usr/bin/env python3
"""
Telegram trigger bot for the Pella control plane (stdlib only; long-polling, ~20 MB RAM).

Commands (accepted ONLY from TELEGRAM_CHAT_ID):
  /short <topic>   run stages 1, 2, 4 (script + fact-check, TTS, manifest) and dispatch the render
  /status          last run report
  /help

The finished video is sent back to the same chat by the GitHub Actions workflow.
Jobs run one at a time in a subprocess, so a crash in a stage can't take the bot down.

Env: TELEGRAM_BOT_TOKEN, TELEGRAM_CHAT_ID (+ everything main.py/dispatch_ci.py need)
Run: python orchestrator/telegram_bot.py   (e.g. under systemd or a Pella process manager)

Cron alternative (no bot), 3 videos a day:
  0 9,14,19 * * *  cd /app && python orchestrator/main.py "$(head -n1 topics.txt)" --mode control --dispatch && sed -i 1d topics.txt
"""
from __future__ import annotations

import json
import os
import subprocess
import sys
import time
import urllib.parse
import urllib.request
from pathlib import Path

HERE = Path(__file__).resolve().parent
ROOT = HERE.parent
try:
    from dotenv import load_dotenv

    load_dotenv(ROOT / ".env")
except ImportError:
    pass

TOKEN = os.environ.get("TELEGRAM_BOT_TOKEN", "")
CHAT_ID = os.environ.get("TELEGRAM_CHAT_ID", "")
API = f"https://api.telegram.org/bot{TOKEN}"


def tg(method: str, **params) -> dict:
    data = urllib.parse.urlencode(params).encode()
    with urllib.request.urlopen(urllib.request.Request(f"{API}/{method}", data=data), timeout=70) as r:
        return json.loads(r.read())


def say(text: str) -> None:
    try:
        tg("sendMessage", chat_id=CHAT_ID, text=text[:4000], disable_web_page_preview="true")
    except Exception as e:  # noqa: BLE001 - never crash the bot on a send failure
        print(f"send failed: {e}", file=sys.stderr)


def run_job(topic: str) -> None:
    say(f"🎬 Starting: {topic}\n(script + fact-check, voiceover, manifest; then dispatching the render)")
    t = time.time()
    p = subprocess.run(
        [sys.executable, str(HERE / "main.py"), topic, "--mode", "control", "--dispatch"],
        cwd=ROOT, capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=1800,
    )
    if p.returncode != 0:
        say(f"❌ Failed after {time.time() - t:.0f}s:\n{(p.stdout + p.stderr)[-1500:]}")
        return
    rep = json.loads((ROOT / "build" / "run_report.json").read_text("utf-8"))
    review = rep.get("needs_review")
    lines = [
        f"✅ Dispatched {rep.get('dispatch', {}).get('tag')} in {time.time() - t:.0f}s",
        f"Voiceover {rep['stages'].get('2_tts', {}).get('voice_s')}s, {rep['stages'].get('4_manifest', {}).get('scenes')} scenes",
    ]
    if review:
        lines.append("⚠️ NEEDS REVIEW (fact-check could not verify):\n- " + "\n- ".join(rep.get("review_issues", [])[:5]))
    lines.append("The video will arrive here when the render finishes (~10-20 min).")
    say("\n".join(lines))


def main() -> int:
    if not TOKEN or not CHAT_ID:
        print("Set TELEGRAM_BOT_TOKEN and TELEGRAM_CHAT_ID", file=sys.stderr)
        return 2
    offset = 0
    print("bot running")
    while True:
        try:
            upd = tg("getUpdates", offset=offset, timeout=50)
        except Exception as e:  # noqa: BLE001 - network blips: back off and keep polling
            print(f"poll error: {e}", file=sys.stderr)
            time.sleep(10)
            continue
        for u in upd.get("result", []):
            offset = u["update_id"] + 1
            msg = u.get("message") or {}
            if str(msg.get("chat", {}).get("id")) != str(CHAT_ID):
                continue  # allowlist: ignore everyone else
            text = (msg.get("text") or "").strip()
            if text.startswith("/short"):
                topic = text[len("/short"):].strip()
                if not topic:
                    say("Usage: /short <topic>")
                else:
                    run_job(topic)
            elif text.startswith("/status"):
                rp = ROOT / "build" / "run_report.json"
                say(rp.read_text("utf-8")[:3500] if rp.exists() else "No runs yet.")
            elif text.startswith("/help") or text.startswith("/start"):
                say("/short <topic> - make a video\n/status - last run report")


if __name__ == "__main__":
    raise SystemExit(main())
