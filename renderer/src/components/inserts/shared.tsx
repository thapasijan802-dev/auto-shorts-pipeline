import React from "react";
import { AbsoluteFill, Easing, interpolate } from "remotion";
import { COLORS } from "../../lib/fonts";

/** Dark, faintly textured backdrop shared by all 2D inserts (pure CSS: no blur or filters, cheap on CPU). */
export const Backdrop: React.FC<{ children: React.ReactNode; tone?: "warm" | "black" }> = ({ children, tone = "warm" }) => (
  <AbsoluteFill
    style={{
      background:
        tone === "warm"
          ? "radial-gradient(ellipse at 50% 45%, #2a2420 0%, #141110 60%, #080707 100%), repeating-linear-gradient(45deg, rgba(255,255,255,0.015) 0 2px, transparent 2px 6px)"
          : "radial-gradient(ellipse at 50% 45%, #111 0%, #000 75%)",
      backgroundBlendMode: "overlay",
      justifyContent: "center",
      alignItems: "center",
    }}
  >
    {children}
  </AbsoluteFill>
);

/** 0→1 progress for a stroke drawn between two frames (ease-out, clamped). */
export const drawProgress = (frame: number, start: number, duration: number) =>
  interpolate(frame, [start, start + duration], [0, 1], {
    extrapolateLeft: "clamp",
    extrapolateRight: "clamp",
    easing: Easing.out(Easing.quad),
  });

/**
 * An SVG path that "draws itself" (marker, chalk). Uses pathLength=1 so any path animates the same way.
 * Put it inside an <svg>.
 */
export const DrawnPath: React.FC<{
  d: string;
  progress: number;
  color?: string;
  width?: number;
  opacity?: number;
}> = ({ d, progress, color = COLORS.markerRed, width = 10, opacity = 1 }) =>
  progress <= 0 ? null : (
    <path
      d={d}
      pathLength={1}
      fill="none"
      stroke={color}
      strokeLinecap="round"
      strokeLinejoin="round"
      strokeDasharray={1}
      strokeDashoffset={1 - progress}
      vectorEffect="non-scaling-stroke"
      style={{ strokeWidth: width, opacity }}
    />
  );

/** Render "requests *Creep*" with the starred words in gold. */
export const Accented: React.FC<{ text: string; accent?: string }> = ({ text, accent = COLORS.gold }) => (
  <>
    {text.split(/(\*[^*]+\*)/g).map((part, i) =>
      part.startsWith("*") && part.endsWith("*") ? (
        <span key={i} style={{ color: accent }}>
          {part.slice(1, -1)}
        </span>
      ) : (
        // an unpaired asterisk is a typo, never something to show
        <React.Fragment key={i}>{part.replace(/\*/g, "")}</React.Fragment>
      ),
    )}
  </>
);
