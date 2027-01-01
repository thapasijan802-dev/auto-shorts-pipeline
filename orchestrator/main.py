#!/usr/bin/env python3
"""
Pipeline entry point.

  python orchestrator/main.py "topic"                          # local: stages 1-6 on this machine
  python orchestrator/main.py "topic" --mode control --dispatch   # Pella: 1, 2, 4 then hand off to GitHub Actions
  python orchestrator/main.py --mode worker                    # GitHub Actions: 3, 5, 6 on a downloaded job
  python orchestrator/main.py --from-stage 2                   # resume a local run from build/
  python orchestrator/main.py "topic" --format long            # local: 16:9 long-form -> build/final_long.mp4
  python orchestrator/main.py "topic" --format dual            # local: long-form + a Short cut from its script
  python orchestrator/main.py "topic" --engine lumreels        # local: Short via LumReels (falls back to Remotion)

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


# Long-form / dual-format outputs (local mode only)
SB_LONG, SB_SHORT1, METADATA = BUILD / "storyboard_long.json", BUILD / "storyboard_short_1.json", BUILD / "metadata.json"
MANIFEST_LONG, RAW_LONG, FINAL_LONG = BUILD / "manifest_long.json", BUILD / "raw_long.mp4", BUILD / "final_long.mp4"


# ---------------------------------------------------------------- stage wrappers
def run_script(topic: str) -> dict:
    sb = json.loads(stage(1).generate_storyboard(topic, SB, log).read_text("utf-8"))
    fc = sb.get("fact_check", {})
    return {"model": sb["model"], "words": sb["word_count"], "fact_checked": fc.get("checked"), "needs_review": sb["needs_review"]}


def run_script_long(topic: str) -> dict:
    paths = stage(1).generate_long_storyboard(topic, BUILD, log)
    lb = json.loads(Path(paths["long"]).read_text("utf-8"))
    meta = json.loads(METADATA.read_text("utf-8")) if METADATA.exists() else {}
    return {"model": lb.get("model"), "words": lb.get("word_count"), "scenes": len(lb.get("scenes", [])),
            "shorts": len(meta.get("shorts", [])), "needs_review": lb.get("needs_review", False)}


def narration(sb: dict) -> str:
    return " ".join((s.get("speech") or s["narration"]).strip() for s in sb["scenes"])


def run_tts(sb_path: Path = SB, fmt: str = "short") -> dict:
    sb = json.loads(sb_path.read_text("utf-8"))
    stage(2).generate_audio(narration(sb), fmt=fmt)
    d = json.loads(WORDS.read_text("utf-8"))
    return {"words": len(d["words"]), "voice_s": round(d["duration_ms"] / 1000, 1)}


def run_assets(sb_paths: tuple[Path, ...] = (SB,), manifests: tuple[Path, ...] = (MANIFEST,)) -> dict:
    """Build/cached props. An LLM-invented prop that fails to build is dropped, not fatal."""
    s3 = stage(3)
    sb_paths = tuple(p for p in sb_paths if p.exists())
    try:
        report = s3.ensure_assets(list(sb_paths))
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

    # patch the storyboards and (in worker mode) the already-compiled manifests
    for path in (*sb_paths, *manifests):
        if path.exists():
            doc = json.loads(path.read_text("utf-8"))
            if fix(doc):
                path.write_text(json.dumps(doc, indent=2, ensure_ascii=False) + "\n", "utf-8")
    if dropped:
        log(f"  dropped unbuildable parts: {sorted(dropped)}")
    return {"built": [b["name"] for b in report["built"]], "cached": len(report["cached"]), "dropped": sorted(dropped)}


def run_manifest(sb_path: Path = SB, out: Path = MANIFEST, fmt: str | None = None) -> dict:
    song = importlib.import_module("subject_song").fetch_for(json.loads(sb_path.read_text("utf-8")), BUILD, log)
    m = json.loads(stage(4).compile_manifest(sb_path, WORDS, out, song, fmt=fmt).read_text("utf-8"))
    return {"scenes": len(m["scenes"]), "frames": m["duration_frames"], "sfx_cues": len(m["sfx_cues"]),
            "song": f"{song['title']} - {song['artist']} ({song['source']})" if song else None}


def run_render(manifest: Path = MANIFEST, raw: Path = RAW, composition: str = "Short") -> dict:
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
        m = json.loads(manifest.read_text("utf-8"))
        m["render"] = {**m.get("render", {}), **knobs}
        manifest.write_text(json.dumps(m, indent=2, ensure_ascii=False) + "\n", "utf-8")
    timeout_ms = "120000" if composition == "Short" else "300000"
    cmd = [node, str(cli), "render", "src/index.ts", composition, str(raw), f"--props={manifest}", f"--gl={gl}",
           f"--timeout={timeout_ms}", "--log=verbose"]
    if os.environ.get("REMOTION_CONCURRENCY"):
        cmd.append(f"--concurrency={os.environ['REMOTION_CONCURRENCY']}")
    p = subprocess.run(cmd, cwd=RENDERER, env=os.environ.copy(), capture_output=True, text=True, encoding="utf-8", errors="replace")
    out = re.sub(r"\x1b\[[0-9;]*m", "", p.stdout + p.stderr)
    (BUILD / f"render_{composition.lower()}.log").write_text(out, "utf-8")
    (BUILD / "render.log").write_text(out, "utf-8")
    if p.returncode != 0:
        raise RuntimeError(f"Remotion render failed (see build/render.log):\n{out[-3000:]}")
    frames_ms = re.search(r"Rendering frames done in (\d+)ms", out)
    bundle_ms = re.search(r"Bundling done in (\d+)ms", out)
    frames = json.loads(manifest.read_text("utf-8")).get("duration_frames")
    res = {"composition": composition, "gl": gl, "frames": frames}
    if frames_ms:
        res["frames_s"] = round(int(frames_ms.group(1)) / 1000, 1)
        if frames:
            res["ms_per_frame"] = round(int(frames_ms.group(1)) / frames)
    if bundle_ms:
        res["bundle_s"] = round(int(bundle_ms.group(1)) / 1000, 1)
    return res


def run_master(manifest: Path = MANIFEST, raw: Path = RAW, out: Path = FINAL) -> dict:
    return stage(6).master(manifest, raw, out)


def try_engine(name: str, fn, strict: bool) -> dict | None:
    """Run an optional external engine. On failure log why and return None so the caller falls back
    to the built-in Remotion pipeline (ENGINE_STRICT=1 makes engine failures fatal instead)."""
    try:
        return fn()
    except Exception as e:  # noqa: BLE001 - engines are optional by design
        if strict:
            raise
        log(f"  WARNING: {name} engine failed ({type(e).__name__}: {str(e).strip()[:400]})")
        log(f"  falling back to the built-in Remotion renderer")
        return None


def wants_lumreels(engine: str | None, style: str | None) -> bool:
    return engine == "lumreels" or style == "lumreels"


def wants_explainer(engine: str | None, style: str | None) -> bool:
    return engine == "explainer" or style == "documentary"


def write_short_metadata(sb_path: Path) -> None:
    """Publishing metadata for a short-only run (the dual path gets metadata.json from Stage 1)."""
    sb = json.loads(sb_path.read_text("utf-8"))
    yt = dict(sb.get("youtube") or {})
    title = yt.get("title") or f"{sb.get('title', '')} {sb.get('title_accent', '')}".strip() or sb.get("topic") or "Untitled"
    yt["title"] = title[:100]
    yt.setdefault("description", sb.get("topic") or "")
    yt.setdefault("tags", [])
    METADATA.write_text(json.dumps({"topic": sb.get("topic"), "shorts": [{"index": 1, "path": str(sb_path), "youtube": yt}]},
                                   indent=2, ensure_ascii=False) + "\n", "utf-8")


def timed(report: dict, key: str, fn):
    log(f"[{key}] ...")
    t = time.perf_counter()
    result = fn()
    dt = time.perf_counter() - t
    report["stages"][key] = {"seconds": round(dt, 1), **(result or {})}
    log(f"[{key}] done in {dt:.1f}s")
    return result


def make_short(report: dict, topic: str, engine: str, style: str, strict: bool, prefix: str = "short") -> None:
    """Storyboard at SB must exist. Renders build/final_short.mp4 with LumReels or Remotion."""
    if wants_lumreels(engine, style):
        sb = json.loads(SB.read_text("utf-8"))
        eng = importlib.import_module("engines")
        words = len(narration(sb).split())
        res = try_engine("lumreels", lambda: eng.render_lumreels_short(
            topic, FINAL, style=style, content=re.sub(r"\[[a-z]+\]", " ", narration(sb)),
            duration_s=max(15, min(60, round(words / 2.5))), log=log), strict)
        if res:
            report["stages"][f"{prefix}_lumreels"] = res
            return
        report["fallback"] = "remotion"
    timed(report, f"{prefix}_tts", lambda: run_tts(SB, "short"))
    timed(report, f"{prefix}_assets", lambda: run_assets((SB,), ()))
    timed(report, f"{prefix}_manifest", lambda: run_manifest(SB, MANIFEST))
    timed(report, f"{prefix}_render", lambda: run_render(MANIFEST, RAW, "Short"))
    timed(report, f"{prefix}_master", lambda: run_master(MANIFEST, RAW, FINAL))


def make_long(report: dict, engine: str, style: str, strict: bool) -> None:
    """Storyboard at SB_LONG must exist. Renders build/final_long.mp4 with explainer-video or Remotion."""
    timed(report, "long_tts", lambda: run_tts(SB_LONG, "long"))
    if wants_explainer(engine, style):
        eng = importlib.import_module("engines")
        res = try_engine("explainer", lambda: eng.render_explainer_video(SB_LONG, FINAL_LONG, aspect="landscape"), strict)
        if res:
            report["stages"]["long_explainer"] = res
            return
        report["fallback"] = "remotion"
    timed(report, "long_assets", lambda: run_assets((SB_LONG,), ()))
    timed(report, "long_manifest", lambda: run_manifest(SB_LONG, MANIFEST_LONG, fmt="long"))
    timed(report, "long_render", lambda: run_render(MANIFEST_LONG, RAW_LONG, "LongForm"))
    timed(report, "long_master", lambda: run_master(MANIFEST_LONG, RAW_LONG, FINAL_LONG))


def run_local_formats(a, report: dict) -> None:
    """Local mode, --format long/dual, or any external engine: full script -> finished MP4(s)."""
    strict = os.environ.get("ENGINE_STRICT") == "1"
    short_engine, short_style = a.short_engine or a.engine, a.short_style or a.style
    # Never leave an older video lying around where a publisher could pick it up.
    for f in (FINAL, FINAL_LONG) if a.format == "dual" else ((FINAL_LONG,) if a.format == "long" else (FINAL,)):
        f.unlink(missing_ok=True)

    if a.format == "short":
        timed(report, "short_script", lambda: run_script(a.topic))
        write_short_metadata(SB)
        make_short(report, a.topic, short_engine, short_style, strict)
        return

    timed(report, "long_script", lambda: run_script_long(a.topic))
    make_long(report, a.engine, a.style, strict)
    if a.format == "dual":
        if not SB_SHORT1.exists():
            log("  WARNING: the long-form script came back without a Short slice; skipping the Short")
            return
        shutil.copyfile(SB_SHORT1, SB)   # the Short gets its own voiceover + manifest
        make_short(report, a.topic, short_engine, short_style, strict)


# ---------------------------------------------------------------- main
def main() -> int:
    ap = argparse.ArgumentParser(description="Auto-shorts pipeline")
    ap.add_argument("topic", nargs="?")
    ap.add_argument("--mode", choices=list(MODES), default="local")
    ap.add_argument("--from-stage", type=int, default=1, choices=range(1, 7))
    ap.add_argument("--dispatch", action="store_true", help="control mode: upload the job and trigger GitHub Actions")
    ap.add_argument("--serve", action="store_true", help="control mode: run the persistent scheduler + Telegram service (Pella)")
    ap.add_argument("--format", choices=["short", "long", "dual"], default=os.environ.get("VIDEO_FORMAT", "short"),
                    help="local mode: short (9:16), long (16:9) or dual (long + a Short cut from it)")
    ap.add_argument("--engine", choices=["remotion", "explainer", "lumreels"], default=os.environ.get("LONG_FORM_ENGINE", "remotion"),
                    help="engine for the main video (long-form in long/dual mode)")
    ap.add_argument("--style", default="stage", help="stage | documentary | lumreels | a LumReels template id such as 009")
    ap.add_argument("--short-engine", default=None, help="dual mode: engine for the Short (default: --engine)")
    ap.add_argument("--short-style", default=None, help="dual mode: style for the Short (default: --style)")
    a = ap.parse_args()
    if a.serve:
        if a.mode != "control":
            ap.error("--serve requires --mode control (it must never render on the control plane)")
        return importlib.import_module("service").run()

    BUILD.mkdir(exist_ok=True)
    t_all = time.perf_counter()
    external = wants_lumreels(a.short_engine or a.engine, a.short_style or a.style) or wants_explainer(a.engine, a.style)
    if a.mode == "local" and a.from_stage == 1 and (a.format != "short" or external):
        if not a.topic:
            ap.error("topic is required")
        report: dict = {"topic": a.topic, "mode": a.mode, "format": a.format, "stages": {}}
        run_local_formats(a, report)
        outputs = {k: str(p) for k, p in (("short", FINAL), ("long", FINAL_LONG)) if p.exists()}
        report["outputs"] = outputs
        return finish_report(report, t_all, 0 if outputs else 1)

    stages = {n for n in MODES[a.mode] if n >= a.from_stage}
    if 1 in stages and not a.topic:
        ap.error("topic is required when stage 1 runs")

    report = {"topic": a.topic, "mode": a.mode, "format": "short", "stages": {}}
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
        timed(report, f"{n}_{name}", fn)
    if 1 in stages and a.mode == "local":
        write_short_metadata(SB)

    if a.dispatch:
        if a.mode != "control":
            ap.error("--dispatch only makes sense in control mode")
        job = importlib.import_module("dispatch_ci").dispatch_job(BUILD, log=log, dry_run=os.environ.get("DISPATCH_DRY_RUN") == "1")
        report["dispatch"] = job
    if 6 in stages and FINAL.exists():
        report["outputs"] = {"short": str(FINAL)}
    return finish_report(report, t_all, 0)


def finish_report(report: dict, t_all: float, code: int) -> int:
    report["total_seconds"] = round(time.perf_counter() - t_all, 1)
    for key, path in (("final_mb", FINAL), ("final_long_mb", FINAL_LONG)):
        if path.exists() and str(path) in report.get("outputs", {}).values():
            report[key] = round(path.stat().st_size / 1e6, 2)
    sb_path = SB_LONG if report.get("format") in ("long", "dual") and SB_LONG.exists() else SB
    if sb_path.exists():
        sb = json.loads(sb_path.read_text("utf-8"))
        report["needs_review"] = sb.get("needs_review", False)
        report["review_issues"] = [f"scene {x['scene']}: {x['text']} ({x['verdict']})" for x in sb.get("fact_check", {}).get("issues", [])]
    (BUILD / "run_report.json").write_text(json.dumps(report, indent=2) + "\n", "utf-8")
    log(json.dumps(report, indent=2))
    if code:
        log("ERROR: no video was produced")
    return code


if __name__ == "__main__":
    raise SystemExit(main())
