#!/usr/bin/env python3
"""
Pipeline entry point.

  python orchestrator/main.py "topic"                          # local: stages 1-6 on this machine
  python orchestrator/main.py "topic" --mode control --dispatch   # Pella: 1, 2, 4 then hand off to GitHub Actions
  python orchestrator/main.py --mode worker                    # GitHub Actions: 3, 5, 6 on a downloaded job
  python orchestrator/main.py --from-stage 2                   # resume a local run from build/

Stages: 1 script + fact-check (Gemini) -> 2 TTS + timestamps -> 3 Sculta assets -> 4 manifest
        -> 5 Remotion render -> 6 FFmpeg master.

HARD RULE: control mode never imports or launches Remotion, Chromium, Three.js or FFmpeg (1 GB Pella box).
Each stage module is imported lazily, so the worker doesn't need google-genai/edge-tts and
the control plane doesn't need node.
Writes build/run_report.json.
"""
from __future__ import annotations

import argparse
import importlib
import json
import os
import re
import shutil
import subprocess
import sys
import time
from pathlib import Path

HERE = Path(__file__).resolve().parent
ROOT = HERE.parent
BUILD = ROOT / "build"
RENDERER = ROOT / "renderer"
sys.path.insert(0, str(HERE))

try:
    from dotenv import load_dotenv

    load_dotenv(ROOT / ".env")
except ImportError:  # CI injects env vars directly
    pass

MODES = {"local": {1, 2, 3, 4, 5, 6}, "control": {1, 2, 4}, "worker": {3, 5, 6}}

SB, WORDS, MANIFEST = BUILD / "storyboard.json", BUILD / "words.json", BUILD / "final_manifest.json"
RAW, FINAL = BUILD / "raw_video.mp4", BUILD / "final_short.mp4"


def log(msg: str) -> None:
    print(msg, flush=True)


def stage(n: int):
    return importlib.import_module({1: "1_script_gen", 2: "2_audio_align", 3: "3_sculta_assets", 4: "4_compile_manifest", 6: "6_ffmpeg_master"}[n])


# ---------------------------------------------------------------- stage wrappers
def run_script(topic: str) -> dict:
    sb = json.loads(stage(1).generate_storyboard(topic, SB, log).read_text("utf-8"))
    fc = sb.get("fact_check", {})
    return {"model": sb["model"], "words": sb["word_count"], "fact_checked": fc.get("checked"), "needs_review": sb["needs_review"]}


def run_tts() -> dict:
    sb = json.loads(SB.read_text("utf-8"))
    stage(2).generate_audio(" ".join((s.get("speech") or s["narration"]).strip() for s in sb["scenes"]))
    d = json.loads(WORDS.read_text("utf-8"))
    return {"words": len(d["words"]), "voice_s": round(d["duration_ms"] / 1000, 1)}


def run_assets() -> dict:
    """Build/cached props. An LLM-invented prop that fails to build is dropped, not fatal."""
    s3 = stage(3)
    try:
        report = s3.ensure_assets([SB])
    except s3.ScultaError as e:
        log(f"  WARNING: {e}")
        report = {"built": [], "cached": [], "failed": [{"name": "?", "error": str(e)}]}
    bad = {f["name"] for f in report["failed"]}
    base = set(s3.BASE_PARTS)
    dropped: set[str] = set()

    def fix(doc: dict) -> bool:
        changed = False
        for s in doc["scenes"]:
            for c in s.get("characters") or []:
                for key in ("prop_glb", "hair_glb"):
                    ref = c.get(key)
                    if not ref:
                        continue
                    name = s3.part_name(ref)
                    if name in bad or (name not in base and not (s3.GLB_DIR / f"{name}.glb").exists()):
                        c[key] = None if key == "prop_glb" else "assets/glb/hair_cap.glb"
                        dropped.add(name)
                        changed = True
        return changed

    # patch both the storyboard and (in worker mode) the already-compiled manifest
    for path in (SB, MANIFEST):
        if path.exists():
            doc = json.loads(path.read_text("utf-8"))
            if fix(doc):
                path.write_text(json.dumps(doc, indent=2, ensure_ascii=False) + "\n", "utf-8")
    if dropped:
        log(f"  dropped unbuildable parts: {sorted(dropped)}")
    return {"built": [b["name"] for b in report["built"]], "cached": len(report["cached"]), "dropped": sorted(dropped)}


def run_manifest() -> dict:
    song = importlib.import_module("subject_song").fetch_for(json.loads(SB.read_text("utf-8")), BUILD, log)
    m = json.loads(stage(4).compile_manifest(SB, WORDS, MANIFEST, song).read_text("utf-8"))
    return {"scenes": len(m["scenes"]), "frames": m["duration_frames"], "sfx_cues": len(m["sfx_cues"]),
            "song": f"{song['title']} - {song['artist']} ({song['source']})" if song else None}


def run_render() -> dict:
    node = shutil.which("node")
    cli = RENDERER / "node_modules" / "@remotion" / "cli" / "remotion-cli.js"
    if not node or not cli.exists():
        raise RuntimeError("Remotion not installed: run `npm ci` in renderer/")
    gl = os.environ.get("REMOTION_GL", "angle")  # CI sets swangle
    # Render-time knobs (CI sets them; see the benchmark notes in .github/workflows/render.yml)
    knobs = {}
    if os.environ.get("RENDER_3D_SCALE"):
        knobs["three_scale"] = float(os.environ["RENDER_3D_SCALE"])
    if os.environ.get("RENDER_LITE_FX"):
        knobs["lite_fx"] = os.environ["RENDER_LITE_FX"] == "1"
    if os.environ.get("RENDER_POLAROID_STILL"):
        knobs["polaroid_still"] = os.environ["RENDER_POLAROID_STILL"] == "1"
    if knobs:
        m = json.loads(MANIFEST.read_text("utf-8"))
        m["render"] = {**m.get("render", {}), **knobs}
        MANIFEST.write_text(json.dumps(m, indent=2, ensure_ascii=False) + "\n", "utf-8")
    cmd = [node, str(cli), "render", "src/index.ts", "Short", str(RAW), f"--props={MANIFEST}", f"--gl={gl}", "--timeout=120000", "--log=verbose"]
    if os.environ.get("REMOTION_CONCURRENCY"):
        cmd.append(f"--concurrency={os.environ['REMOTION_CONCURRENCY']}")
    p = subprocess.run(cmd, cwd=RENDERER, env=os.environ.copy(), capture_output=True, text=True, encoding="utf-8", errors="replace")
    out = re.sub(r"\x1b\[[0-9;]*m", "", p.stdout + p.stderr)
    (BUILD / "render.log").write_text(out, "utf-8")
    if p.returncode != 0:
        raise RuntimeError(f"Remotion render failed (see build/render.log):\n{out[-3000:]}")
    frames_ms = re.search(r"Rendering frames done in (\d+)ms", out)
    bundle_ms = re.search(r"Bundling done in (\d+)ms", out)
    frames = json.loads(MANIFEST.read_text("utf-8")).get("duration_frames")
    res = {"gl": gl, "frames": frames}
    if frames_ms:
        res["frames_s"] = round(int(frames_ms.group(1)) / 1000, 1)
        if frames:
            res["ms_per_frame"] = round(int(frames_ms.group(1)) / frames)
    if bundle_ms:
        res["bundle_s"] = round(int(bundle_ms.group(1)) / 1000, 1)
    return res


def run_master() -> dict:
    return stage(6).master(MANIFEST, RAW, FINAL)


# ---------------------------------------------------------------- main
def main() -> int:
    ap = argparse.ArgumentParser(description="Auto-shorts pipeline")
    ap.add_argument("topic", nargs="?")
    ap.add_argument("--mode", choices=list(MODES), default="local")
    ap.add_argument("--from-stage", type=int, default=1, choices=range(1, 7))
    ap.add_argument("--dispatch", action="store_true", help="control mode: upload the job and trigger GitHub Actions")
    ap.add_argument("--serve", action="store_true", help="control mode: run the persistent scheduler + Telegram service (Pella)")
    a = ap.parse_args()
    if a.serve:
        if a.mode != "control":
            ap.error("--serve requires --mode control (it must never render on the control plane)")
        return importlib.import_module("service").run()
    stages = {n for n in MODES[a.mode] if n >= a.from_stage}
    if 1 in stages and not a.topic:
        ap.error("topic is required when stage 1 runs")

    BUILD.mkdir(exist_ok=True)
    report: dict = {"topic": a.topic, "mode": a.mode, "stages": {}}
    t_all = time.perf_counter()
    steps = [
        (1, "script", lambda: run_script(a.topic)),
        (2, "tts", run_tts),
        (3, "assets", run_assets),
        (4, "manifest", run_manifest),
        (5, "render", run_render),
        (6, "master", run_master),
    ]
    for n, name, fn in steps:
        if n not in stages:
            continue
        log(f"[{n}] {name} ...")
        t = time.perf_counter()
        result = fn()
        dt = time.perf_counter() - t
        report["stages"][f"{n}_{name}"] = {"seconds": round(dt, 1), **(result or {})}
        log(f"[{n}] {name} done in {dt:.1f}s")

    if a.dispatch:
        if a.mode != "control":
            ap.error("--dispatch only makes sense in control mode")
        job = importlib.import_module("dispatch_ci").dispatch_job(BUILD, log=log, dry_run=os.environ.get("DISPATCH_DRY_RUN") == "1")
        report["dispatch"] = job

    report["total_seconds"] = round(time.perf_counter() - t_all, 1)
    if FINAL.exists() and 6 in stages:
        report["final_mb"] = round(FINAL.stat().st_size / 1e6, 2)
    if SB.exists():
        sb = json.loads(SB.read_text("utf-8"))
        report["needs_review"] = sb.get("needs_review", False)
        report["review_issues"] = [f"scene {x['scene']}: {x['text']} ({x['verdict']})" for x in sb.get("fact_check", {}).get("issues", [])]
    (BUILD / "run_report.json").write_text(json.dumps(report, indent=2) + "\n", "utf-8")
    log(json.dumps(report, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
