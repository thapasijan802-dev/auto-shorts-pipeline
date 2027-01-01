"""Tests for the auto-post scheduler, the upload timing decision and the LumReels wrapper."""
from __future__ import annotations

import datetime as dt
import importlib
import json
import shutil
import sys
from pathlib import Path

import pytest

ORCH = Path(__file__).resolve().parent.parent / "orchestrator"
sys.path.insert(0, str(ORCH))

UTC = dt.timezone.utc


@pytest.fixture()
def dash(tmp_path, monkeypatch):
    d = importlib.import_module("dashboard")
    monkeypatch.setattr(d, "STORE_FILE", tmp_path / "store.json")
    monkeypatch.setattr(d, "_enqueue", lambda job: job)   # don't start real jobs
    return d


def sched(**kw):
    ap = {"enabled": True, "timezone": "Asia/Kathmandu", "privacy": "public", "hold_flagged": True, "lead_minutes": 120,
          "short": {"enabled": True, "days": [0, 1, 2, 3, 4, 5, 6], "times": ["18:00"]},
          "long": {"enabled": False, "days": [], "times": []}}
    ap.update(kw)
    return ap


# ------------------------------------------------------------------ validation
def test_clean_autopost_rejects_bad_input(dash):
    with pytest.raises(ValueError, match="timezone"):
        dash._clean_autopost(sched(timezone="Mars/Olympus"))
    with pytest.raises(ValueError, match="HH:MM"):
        dash._clean_autopost(sched(short={"enabled": True, "days": [0], "times": ["25:00"]}))
    with pytest.raises(ValueError, match="at least one day"):
        dash._clean_autopost(sched(short={"enabled": True, "days": [], "times": ["10:00"]}))
    with pytest.raises(ValueError, match="per day"):
        dash._clean_autopost(sched(short={"enabled": True, "days": [0], "times": [f"{h:02d}:00" for h in range(7)]}))


def test_clean_autopost_normalises(dash):
    ap = dash._clean_autopost(sched(short={"enabled": True, "days": [6, 0, 0, 9], "times": ["21:00", "09:00"]}, lead_minutes="45"))
    assert ap["short"] == {"enabled": True, "days": [0, 6], "times": ["09:00", "21:00"]}
    assert ap["lead_minutes"] == 45


# ------------------------------------------------------------------ slot maths
def test_slots_respect_days_per_week_and_posts_per_day(dash):
    ap = sched(short={"enabled": True, "days": [0, 2, 4], "times": ["09:00", "18:00"]},
               long={"enabled": True, "days": [5], "times": ["17:00"]})
    start = dt.datetime(2027, 1, 4, 0, 0, tzinfo=UTC)          # a Monday
    slots = dash._slots(ap, start, start + dt.timedelta(days=7))
    shorts = [s for s in slots if s[0] == "short"]
    longs = [s for s in slots if s[0] == "long"]
    assert len(shorts) == 3 * 2 and len(longs) == 1           # 3 days x 2 a day, 1 long a week
    # Nepal is UTC+5:45 -> 18:00 local is 12:15 UTC
    assert any(s[2] == dt.datetime(2027, 1, 4, 12, 15, tzinfo=UTC) for s in shorts)


def test_due_window_lead_and_grace(dash):
    ap = sched()                                              # daily 18:00 NPT = 12:15 UTC, lead 120 min
    post = dt.datetime(2027, 1, 4, 12, 15, tzinfo=UTC)
    assert dash._due_slots(ap, post - dt.timedelta(minutes=121), []) == []
    due = dash._due_slots(ap, post - dt.timedelta(minutes=119), [])
    assert [(f, t) for f, _, t in due] == [("short", post)]
    assert dash._due_slots(ap, post - dt.timedelta(minutes=10), [due[0][1]]) == []      # fires once
    assert dash._due_slots(ap, post + dt.timedelta(minutes=31), []) == []                # too late: skipped


def test_scheduler_tick_queues_job_and_uses_topic(dash):
    store = dash._default_store()
    acc = store["accounts"][0]
    acc.update(status="Connected", youtube_refresh_token="x", autopost=sched())
    dash._save_store(store)
    now = dt.datetime(2027, 1, 4, 11, 0, tzinfo=UTC)
    jobs = dash._scheduler_tick(now)
    assert len(jobs) == 1 and jobs[0]["kind"] == "autopost" and jobs[0]["format"] == "short"
    cmd = jobs[0]["cmd"]
    assert "--post-at" in cmd and cmd[cmd.index("--post-at") + 1] == "2027-01-04T12:15:00Z"
    assert "--hold-flagged" in cmd and cmd[cmd.index("--privacy") + 1] == "public"
    saved = dash._load_store()["accounts"][0]
    assert saved["queue"][0]["status"] == "scheduled"
    assert dash._scheduler_tick(now + dt.timedelta(minutes=1)) == []   # no double post


def test_scheduler_skips_without_topics_or_credentials(dash):
    store = dash._default_store()
    acc = store["accounts"][0]
    acc.update(status="Connected", youtube_refresh_token="", autopost=sched())
    dash._save_store(store)
    assert dash._scheduler_tick(dt.datetime(2027, 1, 4, 11, 0, tzinfo=UTC)) == []
    h = dash._load_store()["accounts"][0]["history"][0]
    assert h["skipped"] and "refresh token" in h["topic"]


def test_scheduler_ignores_disabled_and_paused(dash):
    store = dash._default_store()
    store["accounts"][0].update(status="Paused", youtube_refresh_token="x", autopost=sched())
    dash._save_store(store)
    assert dash._scheduler_tick(dt.datetime(2027, 1, 4, 11, 0, tzinfo=UTC)) == []


def test_dual_jobs_pass_both_engines(dash):
    acc = dash._new_account("A", "@a")
    acc.update(long_engine="remotion", long_style="stage", shorts_engine="lumreels", shorts_style="lumreels")
    args = dash._engine_args(acc, "dual")
    assert args[:2] == ["--format", "dual"] and "--short-engine" in args and "lumreels" in args


# ------------------------------------------------------------------ upload timing
def test_decide_status():
    ap = importlib.import_module("autopost")
    now = dt.datetime(2027, 1, 4, 10, 0, tzinfo=UTC)
    slot = now + dt.timedelta(hours=1)
    assert ap.decide_status("public", slot, False, now) == ("private", "2027-01-04T11:00:00Z")   # scheduled go-live
    assert ap.decide_status("public", now + dt.timedelta(minutes=5), False, now) == ("public", None)  # late: post now
    assert ap.decide_status("public", slot, True, now) == ("private", None)                      # held for review
    assert ap.decide_status("unlisted", slot, False, now) == ("unlisted", None)


def test_short_metadata_gets_shorts_tag():
    ap = importlib.import_module("autopost")
    m = ap.youtube_meta({"shorts": [{"youtube": {"title": "T", "description": "D", "tags": ["a"]}}]}, "short", "topic")
    assert "#Shorts" in m["description"] and m["title"] == "T"
    assert ap.youtube_meta({}, "long", "My topic")["title"] == "My topic"


# ------------------------------------------------------------------ lumreels wrapper
FAKE_CLI = r"""
import fs from 'node:fs';
const args = process.argv.slice(2);
if (args[0] !== 'make') { console.error('unknown command'); process.exit(1); }
const i = args.indexOf('--template');
fs.mkdirSync('jobs/abc123', { recursive: true });
fs.writeFileSync('jobs/abc123/out.mp4', 'fake-mp4-' + args[i + 1]);
console.log(JSON.stringify({ id: 'abc123', status: 'done' }));
"""


@pytest.mark.skipif(shutil.which("node") is None, reason="node not installed")
def test_lumreels_uses_cli_mjs(tmp_path, monkeypatch):
    eng = importlib.import_module("engines")
    lum = tmp_path / "lumreels"
    lum.mkdir()
    (lum / "cli.mjs").write_text(FAKE_CLI, "utf-8")
    monkeypatch.setenv("LUMREELS_DIR", str(lum))
    monkeypatch.setattr(eng, "BUILD", tmp_path / "build")
    out = tmp_path / "build" / "final_short.mp4"
    res = eng.render_lumreels_short("topic", out, style="lumreels", content="narration", log=lambda *_: None)
    assert res["job"] == "abc123" and res["template"] == "009"
    assert out.read_text() == "fake-mp4-009"


def test_lumreels_missing_raises_engine_error(tmp_path, monkeypatch):
    eng = importlib.import_module("engines")
    monkeypatch.setenv("LUMREELS_DIR", str(tmp_path / "nope"))
    real_which = shutil.which
    monkeypatch.setattr(eng.shutil, "which", lambda name: None if name == "lumreels" else real_which(name))
    with pytest.raises(eng.EngineError):
        eng.render_lumreels_short("t", tmp_path / "o.mp4", log=lambda *_: None)


def test_template_picking(monkeypatch):
    eng = importlib.import_module("engines")
    monkeypatch.delenv("LUMREELS_TEMPLATE", raising=False)
    assert eng.pick_lumreels_template("lumreels") == "009"
    assert eng.pick_lumreels_template("045") == "045"
    monkeypatch.setenv("LUMREELS_TEMPLATE", "062")
    assert eng.pick_lumreels_template("retro-paper") == "062"


def test_main_falls_back_when_engine_fails(monkeypatch):
    main = importlib.import_module("main")
    monkeypatch.delenv("ENGINE_STRICT", raising=False)

    def boom():
        raise FileNotFoundError("Cannot find module '/opt/lumreels/bin/lumreels.js'")
    assert main.try_engine("lumreels", boom, strict=False) is None
    with pytest.raises(FileNotFoundError):
        main.try_engine("lumreels", boom, strict=True)
