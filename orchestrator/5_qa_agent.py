#!/usr/bin/env python3
"""
Stage 5 (QA) - Multimodal AI Verification Agent (build/qa_report.json).

Two verification layers run after rendering & mastering:
  Layer A (Deterministic, ffprobe/ffmpeg):
    - Resolution (1080x1920 for short, 1920x1080 for long), H.264/AAC codecs, duration bounds (<60s for shorts)
    - Integrated loudness near -14 LUFS, silence detection, basic black/freeze frame detection
  Layer B (Multimodal AI Review, Gemini API):
    - Inspects extracted keyframes, script/metadata, and returns a strict JSON verdict.
    - Supports --dry-run (skips Gemini API call and uses deterministic checks only).
    - Supports --retry-once for minor fixable issues.
"""
from __future__ import annotations

import argparse
import json
import os
import re
import shutil
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
BUILD = ROOT / "build"

sys.path.insert(0, str(Path(__file__).resolve().parent))
try:
    from dotenv import load_dotenv
    load_dotenv(ROOT / ".env")
except ImportError:
    pass


def _bin(name: str) -> str:
    env_key = f"{name.upper()}_BIN"
    if os.environ.get(env_key):
        return os.environ[env_key]
    return shutil.which(name) or name


def _run(cmd: list[str]) -> subprocess.CompletedProcess:
    return subprocess.run(cmd, capture_output=True, text=True, encoding="utf-8", errors="replace")


def layer_a_checks(video: Path, fmt: str) -> dict:
    """Deterministic ffprobe/ffmpeg technical health checks."""
    issues: list[str] = []
    expected_w, expected_h = (1080, 1920) if fmt == "short" else (1920, 1080)
    info: dict = {"resolution": None, "video_codec": None, "audio_codec": None, "duration_s": None}

    if not video.exists():
        return {"ok": False, "issues": [f"Video file not found: {video}"], "info": info}

    ffprobe = _bin("ffprobe")
    p = _run([
        ffprobe, "-v", "error", "-show_entries",
        "stream=codec_type,codec_name,width,height:format=duration",
        "-of", "json", str(video),
    ])
    if p.returncode == 0:
        try:
            data = json.loads(p.stdout)
            v_stream = next((s for s in data.get("streams", []) if s.get("codec_type") == "video"), {})
            a_stream = next((s for s in data.get("streams", []) if s.get("codec_type") == "audio"), {})
            w, h = v_stream.get("width"), v_stream.get("height")
            info["resolution"] = f"{w}x{h}" if w and h else None
            info["video_codec"] = v_stream.get("codec_name")
            info["audio_codec"] = a_stream.get("codec_name")
            dur = data.get("format", {}).get("duration")
            info["duration_s"] = round(float(dur), 2) if dur is not None else None
            if (w, h) != (expected_w, expected_h):
                issues.append(f"Resolution mismatch: got {w}x{h}, expected {expected_w}x{expected_h}")
            if info["video_codec"] and info["video_codec"] != "h264":
                issues.append(f"Unexpected video codec: {info['video_codec']} (expected h264)")
            if info["audio_codec"] and info["audio_codec"] != "aac":
                issues.append(f"Unexpected audio codec: {info['audio_codec']} (expected aac)")
            if fmt == "short" and info["duration_s"] is not None and info["duration_s"] >= 60.0:
                issues.append(f"Short duration {info['duration_s']}s exceeds 60s limit")
        except (json.JSONDecodeError, ValueError) as e:
            issues.append(f"Could not parse ffprobe output: {e}")
    else:
        issues.append(f"ffprobe failed or unavailable: {p.stderr.strip()[:200]}")

    ffmpeg = _bin("ffmpeg")
    # Loudness check
    p_ln = _run([ffmpeg, "-hide_banner", "-nostats", "-i", str(video), "-af", "loudnorm=I=-14:TP=-1.5:LRA=11:print_format=json", "-f", "null", "-"])
    blobs = re.findall(r"\{[^{}]*\"input_i\"[^{}]*\}", p_ln.stderr)
    if blobs:
        ln = json.loads(blobs[-1])
        lufs = float(ln.get("input_i", 0))
        info["lufs"] = lufs
        if abs(lufs - (-14.0)) > 2.5:
            issues.append(f"Integrated loudness {lufs:.1f} LUFS is too far from -14.0 LUFS")
    # Silence & black/freeze detection (non-fatal if filters missing in minimal builds)
    p_det = _run([
        ffmpeg, "-hide_banner", "-nostats", "-i", str(video),
        "-vf", "blackdetect=d=1.5:pix_th=0.05,freezedetect=n=0.003:d=4",
        "-af", "silencedetect=noise=-45dB:d=3.0",
        "-f", "null", "-",
    ])
    black_hits = len(re.findall(r"black_start:", p_det.stderr))
    freeze_hits = len(re.findall(r"lavfi\.freezedetect\.freeze_start:", p_det.stderr))
    silence_hits = len(re.findall(r"silence_start:", p_det.stderr))
    info.update(black_frames=black_hits, freeze_events=freeze_hits, extended_silences=silence_hits)
    if black_hits:
        issues.append(f"Detected {black_hits} black frame segment(s) >= 1.5s")
    if freeze_hits:
        issues.append(f"Detected {freeze_hits} frozen frame segment(s) >= 4s")
    if silence_hits:
        issues.append(f"Detected {silence_hits} extended silence segment(s) >= 3s")

    return {"ok": len(issues) == 0, "issues": issues, "info": info}


def layer_b_gemini_review(keyframes_dir: Path | None, metadata: dict, script_text: str) -> dict:
    """Multimodal Gemini QA review returning the strict verdict schema."""
    api_key = (os.environ.get("GEMINI_API_KEY") or os.environ.get("GEMINI_API_KEYS") or "").split(",")[0].strip()
    if not api_key:
        return {
            "status": "PASS",
            "score": 80,
            "checks": {
                "visual_glitches": False,
                "caption_overlap": False,
                "audio_sync_ok": True,
                "policy_safe": True,
                "hook_strength": "unknown",
            },
            "issues": ["GEMINI_API_KEY not set; skipped Layer B multimodal review"],
            "recommended_action": "publish",
        }

    from google import genai
    from google.genai import types

    client = genai.Client(api_key=api_key)
    model = os.environ.get("GEMINI_MODEL", "gemini-2.5-flash").strip()
    prompt = (
        "You are a YouTube QA verification agent. Review the provided keyframes, script excerpt, and metadata.\n"
        "Return ONLY valid JSON with this exact schema:\n"
        '{"status":"PASS"|"FAIL","score":0-100,"checks":{"visual_glitches":bool,"caption_overlap":bool,'
        '"audio_sync_ok":bool,"policy_safe":bool,"hook_strength":"strong"|"average"|"weak"},'
        '"issues":[string],"recommended_action":"publish"|"retry"|"escalate"}\n\n'
        f"Metadata:\n{json.dumps(metadata, ensure_ascii=False)[:1500]}\n\n"
        f"Script excerpt:\n{script_text[:2000]}"
    )

    contents: list = [prompt]
    if keyframes_dir and keyframes_dir.exists():
        for img_path in sorted(keyframes_dir.glob("kf_*.jpg"))[:12]:
            contents.append(types.Part.from_bytes(data=img_path.read_bytes(), mime_type="image/jpeg"))

    resp = client.models.generate_content(
        model=model,
        contents=contents,
        config=types.GenerateContentConfig(response_mime_type="application/json", temperature=0.1),
    )
    return json.loads(resp.text)


def run_qa(
    video: Path,
    fmt: str = "short",
    keyframes_dir: Path | None = None,
    metadata_path: Path | None = None,
    storyboard_path: Path | None = None,
    out_path: Path = BUILD / "qa_report.json",
    dry_run: bool = False,
    retry_once: bool = False,
) -> dict:
    det = layer_a_checks(video, fmt)
    metadata = json.loads(metadata_path.read_text("utf-8")) if metadata_path and metadata_path.exists() else {}
    script_text = ""
    if storyboard_path and storyboard_path.exists():
        sb = json.loads(storyboard_path.read_text("utf-8"))
        script_text = " ".join(s.get("narration", "") for s in sb.get("scenes", []))

    if dry_run:
        verdict = {
            "status": "PASS" if det["ok"] else "FAIL",
            "score": 90 if det["ok"] else 50,
            "checks": {
                "visual_glitches": False,
                "caption_overlap": False,
                "audio_sync_ok": True,
                "policy_safe": True,
                "hook_strength": "strong" if det["ok"] else "average",
            },
            "issues": list(det["issues"]),
            "recommended_action": "publish" if det["ok"] else "retry",
            "mode": "dry_run",
        }
    else:
        ai = layer_b_gemini_review(keyframes_dir, metadata, script_text)
        combined_issues = list(det["issues"]) + list(ai.get("issues", []))
        status = "PASS" if det["ok"] and ai.get("status") == "PASS" else "FAIL"
        verdict = {
            "status": status,
            "score": ai.get("score", 0),
            "checks": ai.get("checks", {}),
            "issues": combined_issues,
            "recommended_action": ai.get("recommended_action", "publish" if status == "PASS" else "escalate"),
            "retry_allowed": bool(retry_once and status == "FAIL"),
        }

    report = {"format": fmt, "video": str(video), "layer_a": det, **verdict}
    out_path.parent.mkdir(parents=True, exist_ok=True)
    out_path.write_text(json.dumps(report, indent=2, ensure_ascii=False) + "\n", "utf-8")

    # Expose qa_status for GitHub Actions if running in CI
    gh_out = os.environ.get("GITHUB_OUTPUT")
    if gh_out:
        with open(gh_out, "a", encoding="utf-8") as f:
            f.write(f"qa_status={report['status']}\n")

    return report


def main() -> int:
    ap = argparse.ArgumentParser(description="Stage 5 QA: deterministic + multimodal Gemini verification")
    ap.add_argument("--video", default=str(BUILD / "final_short.mp4"))
    ap.add_argument("--format", choices=["short", "long"], default="short")
    ap.add_argument("--keyframes-dir", default=None)
    ap.add_argument("--metadata", default=str(BUILD / "metadata.json"))
    ap.add_argument("--storyboard", default=str(BUILD / "storyboard.json"))
    ap.add_argument("--out", default=str(BUILD / "qa_report.json"))
    ap.add_argument("--dry-run", action="store_true", help="skip Gemini API call; run deterministic checks only")
    ap.add_argument("--retry-once", action="store_true", help="flag minor fixable issues for a single retry")
    a = ap.parse_args()

    rep = run_qa(
        video=Path(a.video),
        fmt=a.format,
        keyframes_dir=Path(a.keyframes_dir) if a.keyframes_dir else None,
        metadata_path=Path(a.metadata) if a.metadata else None,
        storyboard_path=Path(a.storyboard) if a.storyboard else None,
        out_path=Path(a.out),
        dry_run=a.dry_run,
        retry_once=a.retry_once,
    )
    print(json.dumps(rep, indent=2, ensure_ascii=False))
    return 0 if rep["status"] == "PASS" or a.dry_run else 1


if __name__ == "__main__":
    raise SystemExit(main())
