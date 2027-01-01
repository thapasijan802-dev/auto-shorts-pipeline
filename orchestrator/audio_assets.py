"""
Placeholder audio library, synthesized with FFmpeg (100% original, so there are no Content ID risks).
Replace any file in assets/bgm or assets/sfx with a real royalty-free one with the same name;
an existing file is never overwritten.
"""
from __future__ import annotations

import os
import shutil
import subprocess
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent


def ffmpeg_bin() -> str:
    b = os.environ.get("FFMPEG_BIN") or shutil.which("ffmpeg")
    if not b:
        raise RuntimeError("ffmpeg not found (install it, or set FFMPEG_BIN)")
    return b


def _run(args: list[str]) -> None:
    p = subprocess.run([ffmpeg_bin(), "-hide_banner", "-loglevel", "error", "-y", *args], capture_output=True, text=True)
    if p.returncode != 0:
        raise RuntimeError(f"ffmpeg failed: {' '.join(args[:6])}...\n{p.stderr[-1500:]}")


def _eval(expr: str, dur: float) -> list[str]:
    return ["-f", "lavfi", "-i", f"aevalsrc=exprs='{expr}':s=48000:d={dur}"]


# name -> (ffmpeg input args, output filter)
SFX_RECIPES: dict[str, tuple[list[str], str]] = {
    "paper_slide.wav": (["-f", "lavfi", "-i", "anoisesrc=d=0.5:c=white:a=0.6:r=48000"],
                        "highpass=f=1800,lowpass=f=7500,afade=t=in:d=0.06,afade=t=out:st=0.12:d=0.38"),
    "marker_scribble.wav": (["-f", "lavfi", "-i", "anoisesrc=d=0.65:c=pink:a=0.8:r=48000"],
                            "highpass=f=900,lowpass=f=5200,tremolo=f=13:d=0.9,afade=t=in:d=0.03,afade=t=out:st=0.45:d=0.2"),
    "pop.wav": (_eval("sin(2*PI*(500+2600*exp(-t*45))*t)*exp(-t*28)", 0.18), "volume=0.9"),
    "chalk_ticks.wav": (_eval("(random(0)*2-1)*exp(-mod(t,0.13)*70)", 1.6),
                        "highpass=f=1400,lowpass=f=6000,afade=t=out:st=1.3:d=0.3,volume=0.8"),
    "counter_ticks.wav": (_eval("(random(0)*2-1)*exp(-mod(t,0.045)*260)", 1.3),
                          "highpass=f=2500,afade=t=out:st=1.0:d=0.3,volume=0.9"),
    "ding.wav": (_eval("0.5*sin(2*PI*1318.5*t)*exp(-3*t)+0.3*sin(2*PI*1975.5*t)*exp(-4.5*t)+0.15*sin(2*PI*2637*t)*exp(-6*t)", 1.4),
                 "volume=0.9"),
    "shutter.wav": (_eval("(random(0)*2-1)*(exp(-t*140)+gte(t,0.085)*exp(-(t-0.085)*110))", 0.35),
                    "bandpass=f=2600:w=2200,volume=1.4"),
}


def make_bgm(out: Path, seconds: int = 64) -> None:
    """Slow A-minor ambient pad (A2 E3 A3 C4) + soft pink-noise air, with gentle tremolo and echo."""
    # (Hz, level, tremolo LFO Hz; ffmpeg's tremolo minimum is 0.1)
    notes = [(110.0, 0.5, 0.13), (164.81, 0.35, 0.17), (220.0, 0.28, 0.11), (261.63, 0.18, 0.1)]
    args: list[str] = []
    chains = []
    for i, (f, vol, trem) in enumerate(notes):
        args += ["-f", "lavfi", "-i", f"sine=f={f}:d={seconds}:r=48000"]
        chains.append(f"[{i}]volume={vol},tremolo=f={trem}:d=0.6[n{i}]")
    k = len(notes)
    args += ["-f", "lavfi", "-i", f"anoisesrc=d={seconds}:c=pink:a=0.03:r=48000"]
    chains.append(f"[{k}]lowpass=f=700[air]")
    mix = "".join(f"[n{i}]" for i in range(k)) + "[air]"
    graph = (
        ";".join(chains)
        + f";{mix}amix=inputs={k + 1}:normalize=0,lowpass=f=1100,aecho=0.8:0.85:140|310:0.32|0.22,"
        f"afade=t=in:d=3,afade=t=out:st={seconds - 3}:d=3,volume=0.55,pan=stereo|c0=c0|c1=c0"
    )
    _run([*args, "-filter_complex", graph, "-ar", "48000", "-b:a", "160k", str(out)])


def resolve_sfx_cues(cues: list[dict], max_simultaneous: int = 2, seed: int = 42) -> list[dict]:
    """
    Contextual SFX resolver:
      - maps cue names/files to assets/sfx/*.wav
      - applies deterministic slight pitch/volume randomization (±5-10%) so repeats don't sound robotic
      - caps simultaneous SFX within a 150ms window so they never muddy the voiceover
    """
    import random

    rng = random.Random(seed)
    resolved: list[dict] = []
    # sort by frame/timestamp
    ordered = sorted(cues, key=lambda c: c.get("frame", 0))
    for cue in ordered:
        f = cue.get("file") or f"assets/sfx/{cue.get('name', 'pop')}.wav"
        if not (ROOT / f).exists():
            continue
        frame = int(cue.get("frame", 0))
        # cap simultaneous cues within ~5 frames (~160ms at 30fps)
        nearby = sum(1 for r in resolved if abs(r["frame"] - frame) <= 5)
        if nearby >= max_simultaneous:
            continue
        vol_jitter = rng.uniform(0.9, 1.1)
        pitch_jitter = rng.uniform(0.95, 1.05)
        base_gain = float(cue.get("gain_db", -12.0))
        # convert ±10% linear jitter to dB (~±0.9 dB)
        gain_db = round(base_gain + (vol_jitter - 1.0) * 9.0, 2)
        resolved.append({**cue, "file": f, "frame": frame, "gain_db": gain_db, "pitch": round(pitch_jitter, 3)})
    return resolved


def ensure_placeholder_audio(bgm_rel: str = "assets/bgm/ambient_pad.mp3") -> list[str]:
    """Create any missing BGM/SFX placeholders. Returns the files created."""
    created = []
    bgm = ROOT / bgm_rel
    bgm.parent.mkdir(parents=True, exist_ok=True)
    if not bgm.exists():
        make_bgm(bgm)
        created.append(bgm_rel)
    sfx_dir = ROOT / "assets" / "sfx"
    sfx_dir.mkdir(parents=True, exist_ok=True)
    for name, (inputs, filt) in SFX_RECIPES.items():
        out = sfx_dir / name
        if not out.exists():
            _run([*inputs, "-af", filt, "-ac", "1", "-ar", "48000", str(out)])
            created.append(f"assets/sfx/{name}")
    return created
