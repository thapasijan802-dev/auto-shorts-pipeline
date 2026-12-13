import React from "react";
import { interpolate, useCurrentFrame, useVideoConfig } from "remotion";
import { entrance } from "../lib/motion";
import { COLORS, MONTSERRAT } from "../lib/fonts";

/** Torn-tape edge on both short ends. */
const TAPE_CLIP =
  "polygon(0% 6%, 2% 0%, 98% 0%, 100% 10%, 98.5% 28%, 100% 46%, 98% 64%, 100% 82%, 98.5% 100%, 1.5% 100%, 0% 88%, 1.5% 70%, 0% 52%, 2% 34%, 0.5% 18%)";

/**
 * Documentary tape label. Off-white for people, warm yellow for places/dates.
 */
export const Nameplate: React.FC<{
  text: string;
  kind?: "person" | "place";
  delay?: number;
  top?: number;
  left?: number;
  /** if set, the label is centred on this x (px) instead of starting at `left` */
  centerX?: number;
}> = ({ text, kind = "person", delay = 6, top = 1180, left = 70, centerX }) => {
  const frame = useCurrentFrame();
  const { fps } = useVideoConfig();
  const p = entrance(frame, fps, delay, 13);
  const x = interpolate(p, [0, 1], [-60, 0]);

  return (
    <div
      style={{
        position: "absolute",
        top,
        left: centerX ?? left,
        transform: `${centerX !== undefined ? "translateX(-50%) " : ""}translateX(${x}px) rotate(-2.5deg)`,
        opacity: p,
        backgroundColor: kind === "person" ? COLORS.tapePerson : COLORS.tapePlace,
        clipPath: TAPE_CLIP,
        padding: "14px 34px 12px",
        boxShadow: "0 6px 18px rgba(0,0,0,0.35)",
        fontFamily: MONTSERRAT,
        fontWeight: 800,
        fontSize: 54,
        letterSpacing: 2,
        color: COLORS.ink,
        textTransform: "uppercase",
        whiteSpace: "nowrap",
      }}
    >
      {text}
    </div>
  );
};
