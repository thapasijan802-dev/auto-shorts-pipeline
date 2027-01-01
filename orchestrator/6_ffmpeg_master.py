#!/usr/bin/env python3
"""
Stage 6 - Audio mastering + mux (runs on the CI runner right after Remotion).

  voiceover                               0 dB reference
+ background music, ducked by a timestamp-driven envelope (levels relative to the voice, see LEVELS):
      a bed built from the subject song's preview if the job has one (music_bed.py), else the generic BGM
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
import math
import re
import subprocess
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))  # works standalone, under `python -I`, and from main.py
from audio_assets import ensure_placeholder_audio, ffmpeg_bin, resolve_sfx_cues  # noqa: E402

ROOT = Path(__file__).resolve().parent.parent
BUILD = ROOT / "build"

TARGET = {"I": -14.0, "TP": -1.5, "LRA": 11.0}
LOUDNORM_TP = -2.0  # 0.5 dB below the -1.5 dBTP spec: AAC encoding adds ~0.1-0.3 dB inter-sample overshoot
# Music loudness relative to the voice (LU): under speech, in pauses, and before/after the narration.
# `merge`: pauses shorter than this stay ducked. A real song is busier than the ambient pad, so it
# sits lower under speech and only swells a little between sentences.
LEVELS = {
    "bgm": {"speech": -18.0, "pause": -10.0, "outer": -10.0, "merge": 0.45},
    "song": {"speech": -16.0, "pause": -9.0, "outer": -6.0, "merge": 0.22},
}
RAMP_S = 0.12
SONG_FADE_OUT_S = 0.6  # the tail after the last word is only ~1.8 s, and the swell should be heard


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


def speech_segments(manifest: dict, merge_gap: float) -> list[tuple[float, float]]:
    fps = manifest["fps"]
    segs: list[list[float]] = []
    for c in manifest.get("captions", []):
        a, b = c["start_frame"] / fps, c["end_frame"] / fps
        if segs and a - segs[-1][1] <= merge_gap:
            segs[-1][1] = max(segs[-1][1], b)
        else:
            segs.append([a, b])
    return [(a, b) for a, b in segs]


def _window(a: float, b: float) -> str:
    """1 inside [a, b], linear RAMP_S ramps outside, 0 elsewhere."""
    return f"clip(min((t-{a - RAMP_S:.3f})/{RAMP_S},({b + RAMP_S:.3f}-t)/{RAMP_S}),0,1)"


def duck_expression(segs: list[tuple[float, float]], speech_db: float, pause_db: float, outer_db: float) -> str:
    """ffmpeg volume expression: outer gain -> pause gain across the narration -> speech gain in each segment."""
    if not segs:
        return f"{10 ** (outer_db / 20):.6f}"
    duck = _window(*segs[0])
    for s in segs[1:]:
        duck = f"max({duck},{_window(*s)})"
    whole = _window(segs[0][0], segs[-1][1])
    return f"pow(10,({outer_db:.2f}+({pause_db - outer_db:.2f})*{whole}+({speech_db - pause_db:.2f})*{duck})/20)"


def duration_s(path: Path) -> float:
    """Decoded length (also proves the file is readable audio)."""
    p = _ff(["-i", str(path), "-map", "0:a:0", "-f", "null", "-"])
    h, m, s = re.search(r"Duration: (\d+):(\d+):([\d.]+)", p.stderr).groups()
    return int(h) * 3600 + int(m) * 60 + float(s)


def song_bed(manifest: dict, total_s: float) -> tuple[Path, dict]:
    """Decode the preview and build a bed of the video's length (EQ, strongest section on the climax)."""
    import music_bed

    src, raw, bed = ROOT / manifest["audio"]["subject_song"]["file"], BUILD / "song_raw.wav", BUILD / "song_bed.wav"
    if duration_s(src) < 10:
        raise ValueError("preview too short")
    _ff(["-i", str(src), "-map", "0:a:0", "-ar", "48000", "-ac", "2", "-c:a", "pcm_s16le", "-y", str(raw)])
    climax = manifest.get("climax_frame")
    info = music_bed.build(raw, bed, total_s, climax / manifest["fps"] if climax is not None else 0.62 * total_s)
    raw.unlink(missing_ok=True)
    return bed, info


def pick_music(manifest: dict, total_s: float) -> tuple[str, Path, float, dict]:
    """(kind, file, LUFS, details). Falls back to the generic bed if the song is unusable."""
    from subject_song import enabled

    if manifest["audio"].get("subject_song") and enabled():
        try:
            path, info = song_bed(manifest, total_s)
            lufs = float(loudness(path)["input_i"])
            if not math.isfinite(lufs) or lufs < -45:
                raise ValueError(f"unusable preview ({lufs} LUFS)")
            return "song", path, lufs, info
        except Exception as e:  # noqa: BLE001 - a bad preview must never cost us the video
            print(f"  [song] falling back to generic music: {type(e).__name__}: {str(e)[-160:]}", flush=True)
    bgm = ROOT / (manifest["audio"].get("bgm") or "assets/bgm/ambient_pad.mp3")
    return "bgm", bgm, float(loudness(bgm)["input_i"]), {}


def build_premix(manifest: dict, out_wav: Path, stems: bool = False) -> dict:
    """`stems=True` writes only the ducked music (used to measure the real duck depth)."""
    fps = manifest["fps"]
    total_frames = manifest.get("duration_frames") or max(s["start_frame"] + s["duration_frames"] for s in manifest["scenes"])
    T = total_frames / fps
    vo = ROOT / manifest["audio"]["voiceover"]
    cues = resolve_sfx_cues(manifest.get("sfx_cues", []))

    # relative levels from measured loudness, so the duck depth is exact for any music file
    kind, music, music_lufs, bed_info = pick_music(manifest, T)
    song = manifest["audio"]["subject_song"] if kind == "song" else None
    lv = LEVELS[kind]
    vo_lufs = float(loudness(vo)["input_i"])
    gain = {k: (vo_lufs + lv[k]) - music_lufs for k in ("speech", "pause", "outer")}
    segs = speech_segments(manifest, lv["merge"])
    envelope = duck_expression(segs, gain["speech"], gain["pause"], gain["outer"])

    fmt = "aresample=48000,aformat=sample_fmts=fltp:channel_layouts=stereo"
    g = [f"[0:a]{fmt},apad,atrim=0:{T:.3f}[vo]"]
    inputs = ["-i", str(vo)]
    if kind == "song":
        inputs += ["-i", str(music)]
        envelope += f"*clip(({T:.3f}-t)/{SONG_FADE_OUT_S},0,1)"
        g.append(f"[1:a]{fmt},atrim=0:{T:.3f},volume='{envelope}':eval=frame[bgm]")
    else:
        inputs += ["-stream_loop", "-1", "-i", str(music)]
        g.append(f"[1:a]{fmt},atrim=0:{T:.3f},volume='{envelope}':eval=frame[bgm]")
    labels = ["[vo]", "[bgm]"]
    for i, c in enumerate(cues):
        inputs += ["-i", str(ROOT / c["file"])]
        ms = round(c["frame"] / fps * 1000)
        pitch = float(c.get("pitch", 1.0))
        pitch_f = f"asetrate={int(48000 * pitch)},aresample=48000," if abs(pitch - 1.0) > 0.005 else ""
        g.append(f"[{i + 2}:a]{fmt},{pitch_f}adelay={ms}:all=1,volume={c['gain_db']}dB[s{i}]")
        labels.append(f"[s{i}]")
    if stems:
        g, labels = [x for x in g if not re.search(r"\[(vo|s\d+)\]$", x)], ["[bgm]"]
    g.append(f"{''.join(labels)}amix=inputs={len(labels)}:normalize=0:duration=first,atrim=0:{T:.3f}[mix]")

    _ff([*inputs, "-filter_complex", ";".join(g), "-map", "[mix]", "-ar", "48000", "-c:a", "pcm_s24le", "-y", str(out_wav)])
    return {"T": T, "voice_lufs": round(vo_lufs, 1), "music": kind,
            "song": f"{song['title']} - {song['artist']}" if song else None,
            "music_speech_lu": lv["speech"], "music_pause_lu": lv["pause"], "music_outer_lu": lv["outer"],
            "bed": bed_info, "speech_segments": len(segs)}


def master(manifest_path: Path = BUILD / "final_manifest.json", video: Path = BUILD / "raw_video.mp4", out: Path = BUILD / "final_short.mp4") -> dict:
    ensure_placeholder_audio()
    manifest = json.loads(manifest_path.read_text("utf-8"))
    premix = BUILD / "mix_premaster.wav"
    info = build_premix(manifest, premix)
    T = info.pop("T")
    m = loudness(premix)
    # AAC adds inter-sample overshoot that depends on the music, so re-master with more headroom if needed
    for tp in (LOUDNORM_TP, LOUDNORM_TP - 0.8, LOUDNORM_TP - 1.6):
        ln = (
            f"loudnorm=I={TARGET['I']}:TP={tp}:LRA={TARGET['LRA']}"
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
        f = loudness(out)
        final = {"I": float(f["input_i"]), "TP": float(f["input_tp"]), "LRA": float(f["input_lra"])}
        ok = abs(final["I"] - TARGET["I"]) <= 1.0 and final["TP"] <= TARGET["TP"]
        if final["TP"] <= TARGET["TP"]:
            break
    premix.unlink(missing_ok=True)
    (BUILD / "song_bed.wav").unlink(missing_ok=True)
    return {"out": str(out), "duration_s": round(T, 2), "sfx_cues": len(manifest.get("sfx_cues", [])),
            "premix_lufs": float(m["input_i"]), **info, "final": final, "spec_ok": ok}


def concat_chunks(chunks: list[Path], out_video: Path) -> Path:
    """Concatenate ordered chunked .mp4 segments (stream copy, no re-encode)."""
    if not chunks:
        raise ValueError("no video chunks provided")
    list_file = BUILD / "concat_chunks.txt"
    lines = [f"file '{c.resolve().as_posix()}'" for c in chunks]
    list_file.write_text("\n".join(lines) + "\n", "utf-8")
    try:
        _ff(["-f", "concat", "-safe", "0", "-i", str(list_file), "-c", "copy", "-y", str(out_video)])
    finally:
        list_file.unlink(missing_ok=True)
    return out_video


def extract_keyframes(video: Path, out_dir: Path, interval_s: float = 2.5) -> list[Path]:
    """Extract 1 JPEG keyframe every `interval_s` seconds for QA inspection."""
    out_dir.mkdir(parents=True, exist_ok=True)
    pattern = out_dir / "kf_%04d.jpg"
    _ff(["-i", str(video), "-vf", f"fps=1/{interval_s:.2f}", "-q:v", "4", "-y", str(pattern)])
    return sorted(out_dir.glob("kf_*.jpg"))


def main() -> int:
    ap = argparse.ArgumentParser(description="Stage 6: mix + master + mux")
    ap.add_argument("--manifest", default=str(BUILD / "final_manifest.json"))
    ap.add_argument("--video", default=str(BUILD / "raw_video.mp4"))
    ap.add_argument("--out", default=str(BUILD / "final_short.mp4"))
    ap.add_argument("--chunks", nargs="*", help="ordered chunk .mp4 files to concatenate before mastering")
    ap.add_argument("--keyframes-dir", default=None, help="optional directory to extract QA keyframes (1 frame / 2.5s)")
    ap.add_argument("--keyframe-interval", type=float, default=2.5)
    a = ap.parse_args()
    video = Path(a.video)
    if a.chunks:
        concat_chunks([Path(c) for c in a.chunks], video)
    result = master(Path(a.manifest), video, Path(a.out))
    if a.keyframes_dir:
        kfs = extract_keyframes(Path(a.out), Path(a.keyframes_dir), a.keyframe_interval)
        result["keyframes"] = len(kfs)
        result["keyframes_dir"] = a.keyframes_dir
    print(json.dumps(result, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
