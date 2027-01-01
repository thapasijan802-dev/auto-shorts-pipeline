#!/usr/bin/env python3
"""
Stage 4 - Manifest compiler: storyboard.json + words.json -> final_manifest.json.

Scene boundaries come ONLY from audio timestamps (nothing hardcoded), so A/V can't drift:
  1. Tokenize each scene's narration (keeping punctuation for captions).
  2. Expand Edge-TTS WordBoundary events into single words. Edge strips punctuation and sometimes
     merges tokens ("in 1992"); merged events are split, with time divided by character length.
  3. Align script tokens to spoken words with difflib (robust to small TTS normalizations).
     Unmatched tokens get interpolated times.
  4. Scene i starts LEAD_FRAMES before its first word (the visual cut leads the voice slightly).
     It ends where scene i+1 starts; the last scene holds OUTRO_TAIL_MS after the final word.
  5. Inject SFX cues per template, timed to the renderer's animation constants.
"""
from __future__ import annotations

import argparse
import difflib
import json
import re
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
BUILD = ROOT / "build"

FPS = 24
WIDTH, HEIGHT = 1080, 1920
LEAD_FRAMES = 2
MIN_SCENE_FRAMES = 14
OUTRO_TAIL_MS = 1800
BGM_PATH = "assets/bgm/ambient_pad.mp3"

# SFX library (Stage 6 synthesizes placeholders if missing). Gains are relative to the voiceover.
SFX = {
    "paper": ("assets/sfx/paper_slide.wav", -14),
    "marker": ("assets/sfx/marker_scribble.wav", -12),
    "pop": ("assets/sfx/pop.wav", -14),
    "chalk": ("assets/sfx/chalk_ticks.wav", -15),
    "counter": ("assets/sfx/counter_ticks.wav", -15),
    "ding": ("assets/sfx/ding.wav", -13),
    "shutter": ("assets/sfx/shutter.wav", -10),
}


def norm(tok: str) -> str:
    return re.sub(r"[^a-z0-9]", "", tok.lower())


def ms_to_frame(ms: float) -> int:
    return int(round(ms * FPS / 1000))


# ---------------------------------------------------------------- alignment
def expand_boundaries(words: list[dict]) -> list[dict]:
    out = []
    for w in words:
        parts = w["word"].split()
        if len(parts) <= 1:
            out.append({"n": norm(w["word"]), "start": w["start_ms"], "end": w["end_ms"]})
            continue
        total = sum(len(p) for p in parts) or 1
        t = w["start_ms"]
        span = w["end_ms"] - w["start_ms"]
        for p in parts:
            d = span * len(p) / total
            out.append({"n": norm(p), "start": t, "end": t + d})
            t += d
    return [o for o in out if o["n"]]


def align(tokens: list[str], spoken: list[dict]) -> list[tuple[float, float]]:
    """Return (start_ms, end_ms) per script token."""
    a = [norm(t) for t in tokens]
    b = [s["n"] for s in spoken]
    times: list[tuple[float, float] | None] = [None] * len(tokens)
    sm = difflib.SequenceMatcher(None, a, b, autojunk=False)
    for blk in sm.get_matching_blocks():
        for k in range(blk.size):
            s = spoken[blk.b + k]
            times[blk.a + k] = (s["start"], s["end"])
    # tokens with no letters/digits (e.g. "—") or TTS-normalized words: interpolate
    known = [i for i, t in enumerate(times) if t is not None]
    if not known:
        raise ValueError("could not align any script word to the audio")
    for i in range(len(times)):
        if times[i] is not None:
            continue
        prev = max((k for k in known if k < i), default=None)
        nxt = min((k for k in known if k > i), default=None)
        if prev is None:
            times[i] = (times[nxt][0], times[nxt][0])
        elif nxt is None:
            times[i] = (times[prev][1], times[prev][1])
        else:
            lo, hi = times[prev][1], times[nxt][0]
            frac = (i - prev) / (nxt - prev)
            t = lo + (hi - lo) * frac
            times[i] = (t, t)
    return times  # type: ignore[return-value]


# ---------------------------------------------------------------- SFX timing (mirror renderer constants)
def chart_accent_frame(rank: int, neighbors: int = 3) -> int:
    # ChartCard.tsx: rows = rank-first+1+neighbors; accentStart = 6 + rows*2 + 10
    first = max(1, rank - neighbors)
    rows = rank - first + 1 + neighbors
    return 6 + rows * 2 + 10


def setlist_cross_frame(n_items: int) -> int:
    # TapedSetlist.tsx: crossOutStart = itemsStart(8) + n*itemStagger(4) + crossOutGap(5)
    return 8 + n_items * 4 + 5


def sfx_for(scene: dict) -> list[tuple[str, int]]:
    """(sfx key, frame offset within the scene)."""
    if scene["type"] != "2d_insert":
        return []
    t, d, dur = scene["template"], scene["data"], scene["duration_frames"]
    if t == "taped_setlist":
        cues = [("paper", 0)]
        if d.get("cross_out_index") is not None:
            cues.append(("marker", setlist_cross_frame(len(d.get("items", [])))))
        return cues
    if t == "chart_card":
        return [("paper", 0), ("marker", chart_accent_frame(d["highlight"]["rank"]))]
    if t == "tally_counter":
        if d.get("style") == "rolling":
            return [("counter", 0), ("ding", round(dur * 0.6))]
        return [("pop", 0), ("chalk", 8)]
    if t == "polaroid_outro":
        return [("shutter", 0)]
    return []


# ---------------------------------------------------------------- compile
def format_config(fmt: str) -> tuple[int, int, int, str]:
    """Return (width, height, fps, aspect) for the requested output format."""
    if fmt == "long":
        return 1920, 1080, 30, "landscape"
    if fmt == "short":
        return 1080, 1920, 30, "portrait"
    return WIDTH, HEIGHT, FPS, "portrait"


def compile_manifest(storyboard_path: Path, words_path: Path, out_path: Path = BUILD / "final_manifest.json",
                     song: dict | None = None, fmt: str | None = None) -> Path:
    sb = json.loads(storyboard_path.read_text("utf-8"))
    wj = json.loads(words_path.read_text("utf-8"))
    spoken = expand_boundaries(wj["words"])
    width, height, fps, aspect = format_config(fmt or sb.get("format") or "legacy")
    to_frame = lambda ms: int(round(ms * fps / 1000))  # noqa: E731

    tokens: list[str] = []
    owner: list[int] = []
    for si, s in enumerate(sb["scenes"]):
        for t in s["narration"].split():
            tokens.append(t)
            owner.append(si)
    times = align(tokens, spoken)

    first_ms = {}
    for ti, si in enumerate(owner):
        first_ms.setdefault(si, times[ti][0])
    audio_end_ms = max(wj.get("duration_ms", 0), times[-1][1])

    n = len(sb["scenes"])
    starts = [0] + [max(0, to_frame(first_ms[i]) - LEAD_FRAMES) for i in range(1, n)]
    end_frame = to_frame(audio_end_ms + OUTRO_TAIL_MS)
    # enforce monotonic, minimum-length scenes (push later cuts if two narrations are very short)
    for i in range(1, n):
        starts[i] = max(starts[i], starts[i - 1] + MIN_SCENE_FRAMES)
    end_frame = max(end_frame, starts[-1] + MIN_SCENE_FRAMES)

    scenes, cues = [], []
    for i, s in enumerate(sb["scenes"]):
        start = starts[i]
        dur = (starts[i + 1] if i + 1 < n else end_frame) - start
        scene = {k: v for k, v in s.items() if k not in ("beat", "narration", "speech", "sfx_cues")}
        scene.update(start_frame=start, duration_frames=dur)
        scene_cues = sfx_for(scene)
        for key, off in scene_cues:
            path, gain = SFX[key]
            if off < dur:
                cues.append({"file": path, "frame": start + off, "gain_db": gain, "scene": s["id"]})
        # Merge LLM-directed contextual SFX cues (offset_sec -> frame)
        for sc in s.get("sfx_cues") or []:
            name = (sc.get("name") or "").strip().replace(".wav", "")
            sfx_path = f"assets/sfx/{name}.wav"
            off_frame = int(round(float(sc.get("offset_sec", 0.0)) * fps))
            vol = max(0.1, min(1.0, float(sc.get("volume", 0.6))))
            gain_db = round(20 * __import__("math").log10(vol) - 10, 1)
            if off_frame < dur and (ROOT / sfx_path).exists():
                cues.append({
                    "file": sfx_path,
                    "frame": start + off_frame,
                    "gain_db": gain_db,
                    "volume": vol,
                    "trigger": sc.get("trigger", ""),
                    "scene": s["id"],
                })
        scene["sfx"] = SFX[scene_cues[0][0]][0] if scene_cues else (cues[-1]["file"] if cues and cues[-1]["scene"] == s["id"] else None)
        scenes.append(scene)

    captions = []
    for tok, (a, b) in zip(tokens, times):
        f0 = to_frame(a)
        captions.append({"word": tok, "start_frame": f0, "end_frame": max(f0 + 1, to_frame(b))})

    chapters = []
    for ch in sb.get("chapters") or []:
        idx = max(0, min(len(scenes) - 1, int(ch.get("start_scene_index", 1)) - 1))
        chapters.append({
            "title": ch.get("title", ""),
            "start_frame": scenes[idx]["start_frame"],
            "start_s": round(scenes[idx]["start_frame"] / fps, 2),
        })

    manifest = {
        "fps": fps,
        "width": width,
        "height": height,
        "aspect": aspect,
        "format": fmt if fmt in ("short", "long") else sb.get("format", "short"),
        "duration_frames": end_frame,
        "topic": sb.get("topic"),
        # where the story turns: Stage 6 lands the song's strongest section here
        "climax_frame": next((s["start_frame"] for s, src in zip(scenes, sb["scenes"]) if src.get("beat") == "breakout"), None),
        # bgm is always set: Stage 6 falls back to it if the song preview is missing or unreadable
        "audio": {"voiceover": "build/voiceover.mp3", "bgm": BGM_PATH, "subject_song": song},
        "scenes": scenes,
        "captions": captions,
        "sfx_cues": cues,
    }
    if chapters:
        manifest["chapters"] = chapters
    out_path.write_text(json.dumps(manifest, indent=2, ensure_ascii=False) + "\n", "utf-8")
    return out_path


def main() -> int:
    ap = argparse.ArgumentParser(description="Stage 4: compile final_manifest.json")
    ap.add_argument("--storyboard", default=str(BUILD / "storyboard.json"))
    ap.add_argument("--words", default=str(BUILD / "words.json"))
    ap.add_argument("--out", default=None)
    ap.add_argument("--format", choices=["short", "long"], default=None, help="output manifest_short.json (1080x1920@30) or manifest_long.json (1920x1080@30)")
    a = ap.parse_args()
    out = Path(a.out) if a.out else (BUILD / f"manifest_{a.format}.json" if a.format else BUILD / "final_manifest.json")
    p = compile_manifest(Path(a.storyboard), Path(a.words), out, fmt=a.format)
    m = json.loads(p.read_text("utf-8"))
    print(f"{p}: {len(m['scenes'])} scenes, {m['duration_frames']} frames ({m['duration_frames'] / m['fps']:.1f}s), {m['width']}x{m['height']}@{m['fps']}fps, {len(m['sfx_cues'])} sfx cues")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
