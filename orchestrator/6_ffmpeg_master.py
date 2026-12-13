#!/usr/bin/env python3
"""
Stage 6 - Audio mastering + mux (runs on the CI runner right after Remotion).

  voiceover                               0 dB reference
+ BGM, looped, ducked by a timestamp-driven envelope:
      exactly DUCK_LU below the voice while the narrator speaks,
      BED_LU below it in pauses, with RAMP_S linear ramps
+ SFX cues from final_manifest.json (each at its frame, at its gain)
-> two-pass loudnorm to -14 LUFS / -1.5 dBTP / LRA 11
-> muxed with build/raw_video.mp4 (video stream copied, no re-encode) -> build/final_short.mp4

Why an envelope instead of sidechaincompress: we already know exactly when speech happens
(the caption timestamps), so the duck depth is exact (measured, not a compressor estimate).
It also runs on Remotion's bundled FFmpeg (which lacks sidechaincompress/ebur128), so CI
needs no apt install.
"""
from __future__ import annotations

import argparse
import json
import re
import subprocess
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))  # works standalone, under `python -I`, and from main.py
from audio_assets import ensure_placeholder_audio, ffmpeg_bin  # noqa: E402

ROOT = Path(__file__).resolve().parent.parent
BUILD = ROOT / "build"

TARGET = {"I": -14.0, "TP": -1.5, "LRA": 11.0}
LOUDNORM_TP = -2.0  # 0.5 dB below the -1.5 dBTP spec: AAC encoding adds ~0.1-0.3 dB inter-sample overshoot
DUCK_LU = -18.0  # BGM loudness relative to the voice while speaking
BED_LU = -10.0  # ...and in pauses / the outro
RAMP_S = 0.15
MERGE_GAP_S = 0.45  # pauses shorter than this stay ducked (no pumping between words)


def _ff(args: list[str]) -> subprocess.CompletedProcess:
    p = subprocess.run([ffmpeg_bin(), "-hide_banner", "-nostats", *args], capture_output=True, text=True, encoding="utf-8", errors="replace")
    if p.returncode != 0:
        raise RuntimeError(f"ffmpeg failed:\n{p.stderr[-2500:]}")
    return p


def loudness(path: Path, extra: list[str] | None = None) -> dict:
    """Integrated loudness + true peak via loudnorm's measurement pass (works on minimal ffmpeg builds)."""
    p = _ff([*(extra or []), "-i", str(path), "-map", "0:a:0", "-af",
             f"loudnorm=I={TARGET['I']}:TP={LOUDNORM_TP}:LRA={TARGET['LRA']}:print_format=json", "-f", "null", "-"])
    blob = re.findall(r"\{[^{}]*\"input_i\"[^{}]*\}", p.stderr)
    if not blob:
        raise RuntimeError("could not parse loudnorm measurement")
    return json.loads(blob[-1])


def speech_segments(manifest: dict) -> list[tuple[float, float]]:
    fps = manifest["fps"]
    segs: list[list[float]] = []
    for c in manifest.get("captions", []):
        a, b = c["start_frame"] / fps, c["end_frame"] / fps
        if segs and a - segs[-1][1] <= MERGE_GAP_S:
            segs[-1][1] = max(segs[-1][1], b)
        else:
            segs.append([a, b])
    return [(a, b) for a, b in segs]


def duck_expression(segs: list[tuple[float, float]], speech_gain_db: float, pause_gain_db: float) -> str:
    """ffmpeg volume expression: pause gain, ramping to speech gain inside each speech segment."""
    if not segs:
        return f"{10 ** (pause_gain_db / 20):.6f}"
    r = RAMP_S
    # w_i(t) = 1 inside [a, b], linear ramps of length r outside, 0 elsewhere; duck = max_i w_i
    ws = [f"clip(min((t-{a - r:.3f})/{r},({b + r:.3f}-t)/{r}),0,1)" for a, b in segs]
    duck = ws[0]
    for w in ws[1:]:
        duck = f"max({duck},{w})"
    return f"pow(10,({pause_gain_db:.2f}+({speech_gain_db - pause_gain_db:.2f})*{duck})/20)"


def build_premix(manifest: dict, out_wav: Path) -> dict:
    fps = manifest["fps"]
    total_frames = manifest.get("duration_frames") or max(s["start_frame"] + s["duration_frames"] for s in manifest["scenes"])
    T = total_frames / fps
    vo = ROOT / manifest["audio"]["voiceover"]
    bgm = ROOT / (manifest["audio"].get("bgm") or "assets/bgm/ambient_pad.mp3")
    cues = [c for c in manifest.get("sfx_cues", []) if (ROOT / c["file"]).exists()]

    # relative levels from measured loudness, so "-18 dB under the voice" is exact for any BGM file
    vo_lufs = float(loudness(vo)["input_i"])
    bgm_lufs = float(loudness(bgm)["input_i"])
    speech_gain = (vo_lufs + DUCK_LU) - bgm_lufs
    pause_gain = (vo_lufs + BED_LU) - bgm_lufs
    segs = speech_segments(manifest)

    inputs = ["-i", str(vo), "-stream_loop", "-1", "-i", str(bgm)]
    for c in cues:
        inputs += ["-i", str(ROOT / c["file"])]

    fmt = "aresample=48000,aformat=sample_fmts=fltp:channel_layouts=stereo"
    g = [
        f"[0:a]{fmt},apad,atrim=0:{T:.3f}[vo]",
        f"[1:a]{fmt},atrim=0:{T:.3f},volume='{duck_expression(segs, speech_gain, pause_gain)}':eval=frame[bgm]",
    ]
    labels = ["[vo]", "[bgm]"]
    for i, c in enumerate(cues):
        ms = round(c["frame"] / fps * 1000)
        g.append(f"[{i + 2}:a]{fmt},adelay={ms}:all=1,volume={c['gain_db']}dB[s{i}]")
        labels.append(f"[s{i}]")
    g.append(f"{''.join(labels)}amix=inputs={len(labels)}:normalize=0:duration=first,atrim=0:{T:.3f}[mix]")

    _ff([*inputs, "-filter_complex", ";".join(g), "-map", "[mix]", "-ar", "48000", "-c:a", "pcm_s24le", "-y", str(out_wav)])
    return {"T": T, "voice_lufs": round(vo_lufs, 1), "bgm_speech_lu": DUCK_LU, "bgm_pause_lu": BED_LU, "speech_segments": len(segs)}


def master(manifest_path: Path = BUILD / "final_manifest.json", video: Path = BUILD / "raw_video.mp4", out: Path = BUILD / "final_short.mp4") -> dict:
    ensure_placeholder_audio()
    manifest = json.loads(manifest_path.read_text("utf-8"))
    premix = BUILD / "mix_premaster.wav"
    info = build_premix(manifest, premix)
    T = info.pop("T")
    m = loudness(premix)
    ln = (
        f"loudnorm=I={TARGET['I']}:TP={LOUDNORM_TP}:LRA={TARGET['LRA']}"
        f":measured_I={m['input_i']}:measured_TP={m['input_tp']}:measured_LRA={m['input_lra']}"
        f":measured_thresh={m['input_thresh']}:offset={m['target_offset']}:linear=true"
    )
    _ff([
        "-i", str(video), "-i", str(premix),
        "-map", "0:v:0", "-map", "1:a:0",
        "-af", f"{ln},aresample=48000",
        "-c:v", "copy", "-c:a", "aac", "-b:a", "192k",
        "-t", f"{T:.3f}", "-movflags", "+faststart", "-y", str(out),
    ])
    premix.unlink(missing_ok=True)
    f = loudness(out)
    final = {"I": float(f["input_i"]), "TP": float(f["input_tp"]), "LRA": float(f["input_lra"])}
    ok = abs(final["I"] - TARGET["I"]) <= 1.0 and final["TP"] <= TARGET["TP"]
    return {"out": str(out), "duration_s": round(T, 2), "sfx_cues": len(manifest.get("sfx_cues", [])),
            "premix_lufs": float(m["input_i"]), **info, "final": final, "spec_ok": ok}


def main() -> int:
    ap = argparse.ArgumentParser(description="Stage 6: mix + master + mux")
    ap.add_argument("--manifest", default=str(BUILD / "final_manifest.json"))
    ap.add_argument("--video", default=str(BUILD / "raw_video.mp4"))
    ap.add_argument("--out", default=str(BUILD / "final_short.mp4"))
    a = ap.parse_args()
    print(json.dumps(master(Path(a.manifest), Path(a.video), Path(a.out)), indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
