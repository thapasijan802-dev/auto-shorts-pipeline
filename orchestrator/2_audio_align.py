#!/usr/bin/env python3
"""
Stage 2 - Voiceover + word timestamps.

Edge-TTS streams the audio and WordBoundary events in one pass (no Whisper needed), using
almost no RAM, so it is safe on the 1 GB Pella control plane.

Swappable interface (e.g. for a local Kokoro-82M + whisper-rs stack later):
    generate_audio(script_text, out_dir=BUILD) -> (voiceover_path, words_path)

words.json format:
    {"voice": "...", "duration_ms": 41234,
     "words": [{"word": "Radiohead", "start_ms": 100, "end_ms": 690}, ...]}
"""
from __future__ import annotations

import argparse
import asyncio
import concurrent.futures
import json
import math
import os
import re
import time
from pathlib import Path

import edge_tts

ROOT = Path(__file__).resolve().parent.parent
BUILD = ROOT / "build"

DEFAULT_VOICE = "en-US-AndrewMultilingualNeural"  # warm, confident; picked by ear from three candidates
DEFAULT_RATE = "+6%"  # short-form energy; the [beat]/[pause] cues do the breathing
FRAME_MS = 24.0  # one MP3 frame
TICKS_PER_MS = 10_000  # edge-tts offsets are in 100-ns units


# ---------------------------------------------------------------- phrases and pauses
# Edge-TTS has no SSML breaks, so each phrase is voiced on its own and joined with exact silences.
CUES = {"beat": 300, "pause": 450}  # ms; written in the script as [beat] and [pause]
LEAD_IN_MS = 650  # music alone before the first word
PUNCH_WORDS = 4  # a phrase this short after a cue is a punch line: spoken slower
PUNCH_SLOWDOWN = 10  # percentage points
TAIL_MS = 90  # kept after the last word of a phrase
LEAD_MS = 100  # silence Edge puts before the first word of every phrase
_CUE = re.compile(r"\[(beat|pause)\]", re.I)


def split_cues(text: str) -> list[tuple[str, int]]:
    """'He hated it. [pause] Hated it.' -> [('He hated it.', 450), ('Hated it.', 0)]"""
    parts = _CUE.split(text)
    out: list[tuple[str, int]] = []
    for i in range(0, len(parts), 2):
        phrase = " ".join(parts[i].split())
        gap = CUES[parts[i + 1].lower()] if i + 1 < len(parts) else 0
        if re.search(r"[A-Za-z0-9]", phrase):
            out.append((phrase, gap))
        elif out:
            out[-1] = (out[-1][0], max(out[-1][1], gap))
    return out


def phrase_rates(phrases: list[tuple[str, int]], rate: str) -> list[str]:
    base = int(rate.rstrip("%"))
    return [f"{base - PUNCH_SLOWDOWN if i and phrases[i - 1][1] and len(p.split()) <= PUNCH_WORDS else base:+d}%" for i, (p, _) in enumerate(phrases)]


def mp3_frames(data: bytes) -> list[bytes]:
    """Split Edge's MP3 (24 kHz mono, MPEG-2 layer III: constant 24 ms frames) into frames."""
    kbps = [0, 8, 16, 24, 32, 40, 48, 56, 64, 80, 96, 112, 128, 144, 160, 0]
    out, i = [], 0
    while i + 4 <= len(data):
        if data[i] == 0xFF and data[i + 1] & 0xFE == 0xF2 and (data[i + 2] >> 2) & 3 == 1 and kbps[data[i + 2] >> 4]:
            n = 72 * kbps[data[i + 2] >> 4] * 1000 // 24000 + ((data[i + 2] >> 1) & 1)
            out.append(data[i : i + n])
            i += n
        else:
            i += 1
    return out


async def _synthesize(text: str, voice: str, rate: str) -> tuple[bytes, list[dict]]:
    comm = edge_tts.Communicate(text, voice, rate=rate, boundary="WordBoundary")
    audio, words = bytearray(), []
    async for chunk in comm.stream():
        if chunk["type"] == "audio":
            audio += chunk["data"]
        elif chunk["type"] == "WordBoundary":
            start, dur = chunk["offset"] / TICKS_PER_MS, chunk["duration"] / TICKS_PER_MS
            words.append({"word": chunk["text"], "start_ms": start, "end_ms": start + dur})
    return bytes(audio), words


def _phrase(text: str, voice: str, rate: str) -> tuple[bytes, list[dict]]:
    last_err: Exception | None = None
    for attempt in range(3):  # the Edge endpoint occasionally drops connections
        try:
            audio, words = asyncio.run(asyncio.wait_for(_synthesize(text, voice, rate), 45))
            if not words:
                raise RuntimeError("edge-tts returned no WordBoundary events")
            return audio, words
        except Exception as e:  # noqa: BLE001 - network flakiness, retry
            last_err = e
            time.sleep(1 + attempt)
    raise RuntimeError(f"edge-tts failed after 3 attempts: {type(last_err).__name__}: {last_err}")


def generate_audio(script_text: str, out_dir: Path = BUILD, voice: str | None = None, rate: str | None = None) -> tuple[Path, Path]:
    """Synthesize `script_text` (may contain [beat]/[pause] cues); return (voiceover.mp3, words.json)."""
    out_dir.mkdir(parents=True, exist_ok=True)
    voice = voice or os.environ.get("TTS_VOICE", DEFAULT_VOICE)
    rate = rate or os.environ.get("TTS_RATE", DEFAULT_RATE)
    mp3, words_path = out_dir / "voiceover.mp3", out_dir / "words.json"
    phrases = split_cues(script_text)
    rates = phrase_rates(phrases, rate)
    with concurrent.futures.ThreadPoolExecutor(4) as ex:
        voiced = list(ex.map(lambda pr: _phrase(pr[0][0], voice, pr[1]), zip(phrases, rates)))

    frames: list[bytes] = []
    words: list[dict] = []
    silent = b""
    for (_, gap), (audio, ws) in zip(phrases, voiced):
        fr = mp3_frames(audio)
        if not fr:
            raise RuntimeError("edge-tts returned unreadable audio")
        if not silent:
            silent = fr[0][:4] + bytes(len(fr[0]) - 4)  # same header, empty side info = digital silence
            frames += [silent] * round(LEAD_IN_MS / FRAME_MS)
        # keep the phrase's own start (later MP3 frames may depend on it), drop Edge's long trailing silence
        keep = min(len(fr), math.ceil((ws[-1]["end_ms"] + TAIL_MS) / FRAME_MS))
        at = len(frames) * FRAME_MS
        words += [{"word": w["word"], "start_ms": round(at + w["start_ms"]), "end_ms": round(at + w["end_ms"])} for w in ws]
        frames += fr[:keep] + [silent] * max(0, round((gap - TAIL_MS - LEAD_MS) / FRAME_MS) if gap else 0)
    mp3.write_bytes(b"".join(frames))
    words_path.write_text(
        json.dumps({"voice": voice, "rate": rate, "duration_ms": words[-1]["end_ms"], "phrases": len(phrases), "words": words}, indent=1), "utf-8")
    return mp3, words_path


def main() -> int:
    ap = argparse.ArgumentParser(description="Stage 2: Edge-TTS voiceover + word timestamps")
    ap.add_argument("source", help="storyboard.json (narration is concatenated) or a .txt script")
    args = ap.parse_args()
    src = Path(args.source)
    if src.suffix == ".json":
        sb = json.loads(src.read_text("utf-8"))
        text = " ".join((s.get("speech") or s["narration"]).strip() for s in sb["scenes"])
    else:
        text = src.read_text("utf-8")
    mp3, words = generate_audio(text)
    data = json.loads(words.read_text("utf-8"))
    print(f"{mp3}  {len(data['words'])} words  {data['duration_ms'] / 1000:.1f}s")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
