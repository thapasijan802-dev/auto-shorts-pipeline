"""
External rendering engine routers:
  - explainer-video (doorlessai/explainer-video): 16:9 documentary templates + readcheck.mjs QA
  - lumreels (lumtekvn/lumreels): 160+ template vertical Shorts + long-video-to-reels clipper

Both engines are optional. Every function raises EngineError when the engine is missing or fails,
so main.py can fall back to the built-in Remotion pipeline instead of killing the job.

LumReels has no `bin/lumreels.js`: its CLI is `node cli.mjs <command>` in the repo folder
(or the `lumreels` wrapper the one-line installer puts on PATH). A Short is made with
  node cli.mjs make --template 009 --content script.txt --ratio 9:16 [--duration 45] [--mode api] --json
and the render lands in jobs/<id>/out.mp4.

Env:
  LUMREELS_DIR        repo folder (default /opt/lumreels)
  LUMREELS_TEMPLATE   template id(s) to use, e.g. "009" or "009,045,062" (one is picked per run)
  LUMREELS_MODE       optional --mode (auto|api|claude|manual|agent)
  LUMREELS_TIMEOUT_S  max seconds for one make/render (default 1800)
"""
from __future__ import annotations

import json
import os
import random
import re
import shutil
import subprocess
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
BUILD = ROOT / "build"

DEFAULT_LUMREELS_TEMPLATE = "009"
_TEMPLATE_RE = re.compile(r"^\d{2,4}(\s*,\s*\d{2,4})*$")


class EngineError(RuntimeError):
    """An optional external engine is missing or failed; the caller may fall back."""


def list_explainer_templates(explainer_dir: Path) -> list[str]:
    """Read template slugs from explainer-video/styles/INDEX.md if available."""
    index = explainer_dir / "styles" / "INDEX.md"
    if not index.exists():
        return ["vox-timeline", "fern-map", "kurzgesagt-diagram", "3b1b-graph"]
    templates: list[str] = []
    for line in index.read_text("utf-8", errors="replace").splitlines():
        if line.strip().startswith("- ") or line.strip().startswith("|"):
            parts = [p.strip(" `|") for p in line.split() if "`" in p]
            templates.extend(parts)
    return templates or ["vox-timeline", "fern-map", "kurzgesagt-diagram"]


def render_explainer_video(
    script_path: Path,
    out_mp4: Path,
    aspect: str = "landscape",
    template: str | None = None,
) -> dict:
    """Invoke doorlessai/explainer-video render-video.mjs + readcheck.mjs QA."""
    explainer_dir = Path(os.environ.get("EXPLAINER_VIDEO_DIR", "/opt/explainer-video"))
    render_js = explainer_dir / "core" / "render" / "render-video.mjs"
    readcheck_js = explainer_dir / "core" / "render" / "readcheck.mjs"
    if not render_js.exists():
        raise EngineError(f"explainer-video not found at {render_js}")
    if not script_path.exists():
        raise EngineError(f"explainer-video needs a script file, {script_path} does not exist")

    cmd = ["node", str(render_js), "--input", str(script_path), "--out", str(out_mp4), "--aspect", aspect]
    if template:
        cmd += ["--template", template]
    p = subprocess.run(cmd, cwd=explainer_dir, capture_output=True, text=True, encoding="utf-8", errors="replace")
    if p.returncode != 0 or not out_mp4.exists():
        raise EngineError(f"explainer-video failed (exit {p.returncode}): {(p.stdout + p.stderr)[-1500:]}")

    qa_passed = True
    if readcheck_js.exists():
        q = subprocess.run(["node", str(readcheck_js), "--aspect", "both"], cwd=explainer_dir, capture_output=True, text=True)
        qa_passed = q.returncode == 0
    return {"engine": "explainer", "out": str(out_mp4), "template": template, "readcheck_ok": qa_passed}


# --------------------------------------------------------------------------- lumreels
def lumreels_dir() -> Path:
    return Path(os.environ.get("LUMREELS_DIR", "/opt/lumreels"))


def lumreels_cli(lum_dir: Path | None = None) -> list[str]:
    """The command that runs the LumReels CLI, or EngineError if it isn't installed."""
    lum_dir = lum_dir or lumreels_dir()
    node = shutil.which("node")
    if node and (lum_dir / "cli.mjs").exists():
        return [node, "cli.mjs"]
    if node and (lum_dir / "bin" / "lumreels.js").exists():  # older layouts
        return [node, "bin/lumreels.js"]
    wrapper = shutil.which("lumreels")
    if wrapper:
        return [wrapper]
    if not lum_dir.exists():
        raise EngineError(f"LumReels is not installed: {lum_dir} does not exist (set LUMREELS_DIR)")
    raise EngineError(f"LumReels CLI not found in {lum_dir} (expected cli.mjs; run `git pull && npm install` there)")


def pick_lumreels_template(style: str | None, seed: int | None = None) -> str:
    """A template id for `make --template`. Dashboard style names ("lumreels", "stage") aren't
    LumReels templates, so only digit ids are passed through; otherwise use LUMREELS_TEMPLATE."""
    raw = style if style and _TEMPLATE_RE.match(style.strip()) else os.environ.get("LUMREELS_TEMPLATE", DEFAULT_LUMREELS_TEMPLATE)
    ids = [t.strip() for t in raw.split(",") if t.strip()] or [DEFAULT_LUMREELS_TEMPLATE]
    return random.Random(seed).choice(ids)


def _json_objects(text: str) -> list[dict]:
    """Every JSON object printed on its own line or as the whole output (for `--json`)."""
    found: list[dict] = []
    for chunk in [text.strip()] + text.splitlines():
        chunk = chunk.strip()
        if chunk.startswith("{") and chunk.endswith("}"):
            try:
                obj = json.loads(chunk)
            except ValueError:
                continue
            if isinstance(obj, dict):
                found.append(obj)
    return found


def _find_key(obj, keys: tuple[str, ...]):
    if isinstance(obj, dict):
        for k in keys:
            if isinstance(obj.get(k), (str, int)) and str(obj[k]).strip():
                return str(obj[k])
        for v in obj.values():
            r = _find_key(v, keys)
            if r:
                return r
    elif isinstance(obj, list):
        for v in obj:
            r = _find_key(v, keys)
            if r:
                return r
    return None


def _lumreels_output(lum_dir: Path, out_text: str, since: float) -> tuple[str | None, Path | None]:
    """(job id, finished mp4) from the CLI output, else the newest jobs/*/out.mp4 written since `since`."""
    objs = _json_objects(out_text)
    job_id = _find_key(objs, ("jobId", "job_id", "id"))
    path = _find_key(objs, ("out", "output", "video", "mp4", "file", "path"))
    if path:
        p = Path(path) if Path(path).is_absolute() else lum_dir / path
        if p.suffix == ".mp4" and p.exists():
            return job_id, p
    if not job_id:
        m = re.search(r"jobs[/\\]([\w.-]+)[/\\]", out_text) or re.search(r"\bjob\s*(?:id)?[:#\s]+([\w-]{4,})", out_text, re.I)
        job_id = m.group(1) if m else None
    if job_id and (lum_dir / "jobs" / job_id / "out.mp4").exists():
        return job_id, lum_dir / "jobs" / job_id / "out.mp4"
    fresh = [p for p in (lum_dir / "jobs").glob("*/out.mp4") if p.stat().st_mtime >= since - 1] if (lum_dir / "jobs").exists() else []
    if fresh:
        newest = max(fresh, key=lambda p: p.stat().st_mtime)
        return job_id or newest.parent.name, newest
    return job_id, None


def _run_cli(cmd: list[str], cwd: Path, log) -> str:
    timeout = int(os.environ.get("LUMREELS_TIMEOUT_S", "1800"))
    log(f"  $ {' '.join(cmd)}")
    try:
        p = subprocess.run(cmd, cwd=cwd, capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=timeout)
    except subprocess.TimeoutExpired as e:
        raise EngineError(f"LumReels timed out after {timeout}s") from e
    out = (p.stdout or "") + (p.stderr or "")
    for line in out.strip().splitlines()[-25:]:
        log(f"  | {line}")
    if p.returncode != 0:
        raise EngineError(f"LumReels exited with {p.returncode}: {out.strip()[-800:]}")
    return out


def render_lumreels_short(
    topic: str,
    out_mp4: Path,
    style: str | None = None,
    seed: int | None = None,
    content: str | None = None,
    duration_s: int | None = None,
    ratio: str = "9:16",
    log=print,
) -> dict:
    """Render a vertical Short with LumReels from `content` (the narration; defaults to the topic).
    Raises EngineError on any problem so the caller can fall back."""
    lum_dir = lumreels_dir()
    cli = lumreels_cli(lum_dir)
    template = pick_lumreels_template(style, seed)

    BUILD.mkdir(parents=True, exist_ok=True)
    content_file = (BUILD / "lumreels_content.txt").resolve()
    content_file.write_text((content or topic).strip() + "\n", "utf-8")

    cmd = cli + ["make", "--template", template, "--content", str(content_file), "--ratio", ratio, "--json"]
    if duration_s:
        cmd += ["--duration", str(int(duration_s))]
    if os.environ.get("LUMREELS_MODE"):
        cmd += ["--mode", os.environ["LUMREELS_MODE"]]

    t0 = time.time()
    out = _run_cli(cmd, lum_dir, log)
    job_id, mp4 = _lumreels_output(lum_dir, out, t0)
    if mp4 is None and job_id:
        # `make` may only prepare the job; render it explicitly.
        out += _run_cli(cli + ["render", job_id, "--quality", "delivery"], lum_dir, log)
        job_id, mp4 = _lumreels_output(lum_dir, out, t0)
    if mp4 is None:
        raise EngineError("LumReels finished but produced no out.mp4 "
                          "(it needs an AI mode to write scenes: set ANTHROPIC_API_KEY for LumReels or LUMREELS_MODE)")

    out_mp4.parent.mkdir(parents=True, exist_ok=True)
    shutil.copyfile(mp4, out_mp4)
    return {"engine": "lumreels", "template": template, "job": job_id, "out": str(out_mp4)}


def clip_long_to_reels(long_mp4: Path, out_dir: Path, count: int = 3, log=print) -> list[Path]:
    """Use LumReels' long-video clipper (`cli.mjs long <video> --count N --auto N`) to cut Shorts
    from the 16:9 long-form video; copies the new clips into out_dir."""
    lum_dir = lumreels_dir()
    cli = lumreels_cli(lum_dir)
    out_dir.mkdir(parents=True, exist_ok=True)
    t0 = time.time()
    _run_cli(cli + ["long", str(long_mp4.resolve()), "--count", str(count), "--auto", str(count), "--ratio", "9:16"], lum_dir, log)
    clips = sorted(p for p in lum_dir.rglob("*.mp4") if p.stat().st_mtime >= t0 - 1 and "node_modules" not in p.parts)
    if not clips:
        raise EngineError("LumReels clipper produced no clips")
    copied = []
    for i, c in enumerate(clips[:count], 1):
        dst = out_dir / f"reel_{i}.mp4"
        shutil.copyfile(c, dst)
        copied.append(dst)
    return copied
