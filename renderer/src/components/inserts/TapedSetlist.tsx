import React from "react";
import { AbsoluteFill, interpolate, useCurrentFrame, useVideoConfig, Easing } from "remotion";
import { tapedSetlistDataSchema } from "../../types/manifest";
import { entrance } from "../../lib/motion";
import { COLORS, MARKER } from "../../lib/fonts";

/**
 * 2D insert: off-white setlist card taped to a dark background.
 * Items write in one by one, then a red marker stroke crosses out `cross_out_index`.
 *
 * Timing (frames, relative to the insert's start). Stage 4 uses CROSS_OUT_START to place the
 * marker-scribble SFX cue so audio and stroke line up.
 */
export const SETLIST_TIMING = {
  itemsStart: 8,
  itemStagger: 4,
  crossOutGap: 5,
  crossOutDuration: 9,
} as const;

export const crossOutStart = (itemCount: number) =>
  SETLIST_TIMING.itemsStart + itemCount * SETLIST_TIMING.itemStagger + SETLIST_TIMING.crossOutGap;

const TAPE_CLIP = "polygon(3% 0%, 97% 4%, 100% 30%, 97% 55%, 100% 100%, 0% 96%, 3% 70%, 0% 40%)";

const Tape: React.FC<{ style: React.CSSProperties }> = ({ style }) => (
  <div
    style={{
      position: "absolute",
      width: 210,
      height: 64,
      background: "linear-gradient(180deg, rgba(236,226,196,0.92), rgba(220,208,172,0.88))",
      clipPath: TAPE_CLIP,
      boxShadow: "0 2px 6px rgba(0,0,0,0.25)",
      ...style,
    }}
  />
);

/** Hand-drawn strike: a slightly wavy stroke with a second, offset return pass. */
const StrikeThrough: React.FC<{ progress: number }> = ({ progress }) => {
  const first = Math.min(1, progress * 1.6);
  const second = Math.max(0, progress * 1.6 - 0.6);
  return (
    <svg
      viewBox="0 0 100 20"
      preserveAspectRatio="none"
      style={{ position: "absolute", left: "-6%", top: "8%", width: "112%", height: "84%", overflow: "visible" }}
    >
      <path
        d="M1 11 C 20 8, 40 13, 60 9 S 90 10, 99 8"
        pathLength={1}
        stroke={COLORS.markerRed}
        strokeWidth={3.2}
        strokeLinecap="round"
        fill="none"
        strokeDasharray={1}
        strokeDashoffset={1 - first}
        vectorEffect="non-scaling-stroke"
        style={{ strokeWidth: 13 }}
      />
      <path
        d="M98 13 C 80 11, 55 15, 30 12 S 8 13, 3 12"
        pathLength={1}
        stroke={COLORS.markerRed}
        strokeLinecap="round"
        fill="none"
        strokeDasharray={1}
        strokeDashoffset={1 - second}
        vectorEffect="non-scaling-stroke"
        style={{ strokeWidth: 10, opacity: 0.9 }}
      />
    </svg>
  );
};

export const TapedSetlist: React.FC<{ data: Record<string, unknown>; aspect?: "portrait" | "landscape" }> = ({ data, aspect = "portrait" }) => {
  const { title, items, cross_out_index } = tapedSetlistDataSchema.parse(data);
  const frame = useCurrentFrame();
  const { fps } = useVideoConfig();
  const isLand = aspect === "landscape";

  const drop = entrance(frame, fps, 0, 15);
  const cardY = interpolate(drop, [0, 1], [-420, 0]);
  const cardRot = interpolate(drop, [0, 1], [-9, -2.5]);

  const strikeStart = crossOutStart(items.length);
  const strike = interpolate(frame, [strikeStart, strikeStart + SETLIST_TIMING.crossOutDuration], [0, 1], {
    extrapolateLeft: "clamp",
    extrapolateRight: "clamp",
    easing: Easing.out(Easing.quad),
  });
  // tiny "impact" nudge when the strike lands
  const nudge = strike > 0 && strike < 1 ? Math.sin(strike * Math.PI) * 4 : 0;

  // slow drift so the insert never feels static
  const drift = interpolate(frame, [0, 120], [1, 1.04], { extrapolateRight: "clamp" });

  return (
    <AbsoluteFill
      style={{
        background:
          "radial-gradient(ellipse at 50% 45%, #2a2420 0%, #141110 60%, #080707 100%), repeating-linear-gradient(45deg, rgba(255,255,255,0.015) 0 2px, transparent 2px 6px)",
        backgroundBlendMode: "overlay",
        justifyContent: "center",
        alignItems: "center",
      }}
    >
      <div
        style={{
          position: "relative",
          width: isLand ? 860 : 780,
          padding: isLand ? "72px 72px 64px" : "110px 80px 100px",
          background: `linear-gradient(170deg, ${COLORS.paper} 0%, #e9e2d1 100%)`,
          boxShadow: "0 30px 60px rgba(0,0,0,0.6), 0 6px 14px rgba(0,0,0,0.4)",
          transform: `translateY(${cardY}px) translateX(${nudge}px) rotate(${cardRot}deg) scale(${drift * (isLand ? 0.8 : 1)})`,
          fontFamily: MARKER,
          color: COLORS.ink,
        }}
      >
        <Tape style={{ top: -26, left: -60, transform: "rotate(-32deg)" }} />
        <Tape style={{ top: -26, right: -60, transform: "rotate(30deg)" }} />

        <div style={{ fontSize: 78, letterSpacing: 2, borderBottom: `5px solid ${COLORS.ink}`, paddingBottom: 14, marginBottom: 40 }}>
          {title}
        </div>

        {items.map((item, i) => {
          const p = entrance(frame, fps, SETLIST_TIMING.itemsStart + i * SETLIST_TIMING.itemStagger, 18);
          return (
            <div
              key={i}
              style={{
                display: "flex",
                alignItems: "baseline",
                fontSize: items.some((it) => it.length > 14) ? 58 : 70,
                lineHeight: 1.25,
                marginBottom: 14,
                opacity: p,
                transform: `translateX(${interpolate(p, [0, 1], [-24, 0])}px)`,
              }}
            >
              <span style={{ flex: "0 0 auto", width: "1.4em", opacity: 0.55 }}>{i + 1}.</span>
              <span style={{ position: "relative" }}>
                {item}
                {i === cross_out_index ? <StrikeThrough progress={strike} /> : null}
              </span>
            </div>
          );
        })}
      </div>
    </AbsoluteFill>
  );
};
