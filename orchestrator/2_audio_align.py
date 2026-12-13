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
import json
import os
from pathlib import Path

import edge_tts

ROOT = Path(__file__).resolve().parent.parent
BUILD = ROOT / "build"

DEFAULT_VOICE = "en-US-AndrewNeural"  # male, calm, intimate storytelling tone
DEFAULT_RATE = "-4%"  # slightly slower than default: about 2.4 words/sec, matching the reference pacing
TICKS_PER_MS = 10_000  # edge-tts offsets are in 100-ns units


async def _synthesize(text: str, voice: str, rate: str, mp3_path: Path) -> list[dict]:
    comm = edge_tts.Communicate(text, voice, rate=rate, boundary="WordBoundary")
    words: list[dict] = []
    with mp3_path.open("wb") as f:
        async for chunk in comm.stream():
            if chunk["type"] == "audio":
                f.write(chunk["data"])
            elif chunk["type"] == "WordBoundary":
                start = chunk["offset"] / TICKS_PER_MS
                dur = chunk["duration"] / TICKS_PER_MS
                words.append({"word": chunk["text"], "start_ms": round(start), "end_ms": round(start + dur)})
    return words


def generate_audio(script_text: str, out_dir: Path = BUILD, voice: str | None = None, rate: str | None = None) -> tuple[Path, Path]:
    """Synthesize `script_text`; return (voiceover.mp3, words.json)."""
    out_dir.mkdir(parents=True, exist_ok=True)
    voice = voice or os.environ.get("TTS_VOICE", DEFAULT_VOICE)
    rate = rate or os.environ.get("TTS_RATE", DEFAULT_RATE)
    mp3 = out_dir / "voiceover.mp3"
    words_path = out_dir / "words.json"

    last_err: Exception | None = None
    for attempt in range(3):  # the Edge endpoint occasionally drops connections
        try:
            words = asyncio.run(_synthesize(script_text, voice, rate, mp3))
            if not words:
                raise RuntimeError("edge-tts returned no WordBoundary events")
            break
        except Exception as e:  # noqa: BLE001 - network flakiness, retry
            last_err = e
    else:
        raise RuntimeError(f"edge-tts failed after 3 attempts: {last_err}")

    words_path.write_text(
        json.dumps({"voice": voice, "rate": rate, "duration_ms": words[-1]["end_ms"], "words": words}, indent=1),
        "utf-8",
    )
    return mp3, words_path


def main() -> int:
    ap = argparse.ArgumentParser(description="Stage 2: Edge-TTS voiceover + word timestamps")
    ap.add_argument("source", help="storyboard.json (narration is concatenated) or a .txt script")
    args = ap.parse_args()
    src = Path(args.source)
    if src.suffix == ".json":
        sb = json.loads(src.read_text("utf-8"))
        text = " ".join(s["narration"].strip() for s in sb["scenes"])
    else:
        text = src.read_text("utf-8")
    mp3, words = generate_audio(text)
    data = json.loads(words.read_text("utf-8"))
    print(f"{mp3}  {len(data['words'])} words  {data['duration_ms'] / 1000:.1f}s")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
