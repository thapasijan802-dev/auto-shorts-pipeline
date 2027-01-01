import React, { useMemo } from "react";
import { AbsoluteFill, interpolate, spring, useCurrentFrame, useVideoConfig } from "remotion";
import type { Caption } from "../types/manifest";
import { COLORS, MONTSERRAT } from "../lib/fonts";

/**
 * Primary spoken captions: bold white, bottom-centre, 1–3 words per chunk, synced to the
 * word-level timestamps in manifest.captions (from Edge-TTS WordBoundary via Stage 4).
 *
 * Chunking rules:
 *  - at most MAX_WORDS words per chunk
 *  - punctuation (. , ! ? ; : —) ends a chunk, so beats like "Too depressing. It flopped." land separately
 *  - a pause longer than GAP_BREAK frames ends a chunk
 * A chunk stays on screen until the next one starts, as long as the gap is short (no flicker),
 * and otherwise until HOLD frames after its last word.
 */
const MAX_WORDS = 3;
const GAP_BREAK = 6;
const HOLD = 8;

type Chunk = { text: string; start: number; end: number };

export function chunkCaptions(words: Caption[]): Chunk[] {
  const chunks: { words: Caption[] }[] = [];
  let cur: Caption[] = [];
  const flush = () => {
    if (cur.length) chunks.push({ words: cur });
    cur = [];
  };
  for (const w of words) {
    const prev = cur[cur.length - 1];
    if (prev && w.start_frame - prev.end_frame > GAP_BREAK) flush();
    cur.push(w);
    if (cur.length >= MAX_WORDS || /[.,!?;:—]$/.test(w.word)) flush();
  }
  flush();
  return chunks.map((c, i) => {
    const start = c.words[0].start_frame;
    const lastEnd = c.words[c.words.length - 1].end_frame;
    const next = chunks[i + 1]?.words[0].start_frame;
    const end = next !== undefined && next - lastEnd <= GAP_BREAK * 2 ? next : lastEnd + HOLD;
    return { text: c.words.map((w) => w.word).join(" "), start, end };
  });
}

export const Captions: React.FC<{
  captions: Caption[];
  /** [start, end) frame ranges where spoken captions are suppressed (e.g. the Polaroid already shows the line) */
  hidden?: Array<[number, number]>;
  aspect?: "portrait" | "landscape";
}> = ({ captions, hidden = [], aspect = "portrait" }) => {
  const frame = useCurrentFrame();
  const { fps } = useVideoConfig();
  const isLand = aspect === "landscape";
  const chunks = useMemo(() => chunkCaptions(captions), [captions]);
  const active = chunks.find((c) => frame >= c.start && frame < c.end);
  if (!active || hidden.some(([a, b]) => frame >= a && frame < b)) return null;

  const local = frame - active.start;
  const pop = spring({ frame: local, fps, config: { damping: 12, mass: 0.5, stiffness: 220 } });
  const scale = interpolate(pop, [0, 1], [0.82, 1]);

  return (
    <AbsoluteFill style={{ pointerEvents: "none" }}>
      <div
        style={{
          position: "absolute",
          ...(isLand ? { bottom: 88, left: 160, right: 160 } : { top: 1290, left: 70, right: 70 }),
          textAlign: "center",
          fontFamily: MONTSERRAT,
          fontWeight: 800,
          fontSize: isLand ? (active.text.length > 22 ? 50 : 60) : (active.text.length > 18 ? 76 : 88),
          lineHeight: 1.1,
          color: COLORS.white,
          transform: `scale(${scale})`,
          opacity: interpolate(pop, [0, 0.4], [0, 1], { extrapolateRight: "clamp" }),
          // Black outline painted *behind* the fill (paint-order), so the glyphs keep their weight,
          // plus a drop shadow. Stays readable over the cream setlist/chart cards.
          WebkitTextStroke: isLand ? "8px #000" : "10px #000",
          paintOrder: "stroke fill",
          textShadow: "0 6px 0 rgba(0,0,0,0.9), 0 10px 28px rgba(0,0,0,0.55)",
        }}
      >
        {active.text}
      </div>
    </AbsoluteFill>
  );
};
