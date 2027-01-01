import React from "react";
import { AbsoluteFill, interpolate, useCurrentFrame, useVideoConfig } from "remotion";
import { entrance } from "../lib/motion";
import { COLORS, MARKER, MONTSERRAT } from "../lib/fonts";

/**
 * Hook header (typography style 2): a thick white uppercase word at top-centre, with a gold
 * handwritten accent slapped on under it ("CREEP" + "explained").
 */
export const TitleOverlay: React.FC<{ text: string; accent?: string | null; aspect?: "portrait" | "landscape" }> = ({ text, accent, aspect = "portrait" }) => {
  const frame = useCurrentFrame();
  const { fps } = useVideoConfig();
  const isLand = aspect === "landscape";
  const main = entrance(frame, fps, 0, 11);
  const acc = entrance(frame, fps, 7, 10);

  return (
    <AbsoluteFill style={{ pointerEvents: "none" }}>
      <div style={{ position: "absolute", top: isLand ? 68 : 170, width: "100%", textAlign: "center" }}>
        <div
          style={{
            fontFamily: MONTSERRAT,
            fontWeight: 800,
            // fit to ~960px (portrait) or ~1400px (landscape): Montserrat 800 caps average ~0.8em per glyph
            fontSize: Math.min(isLand ? 120 : 170, Math.floor((isLand ? 1400 : 960) / (0.8 * Math.max(1, text.length)))),
            lineHeight: 1,
            letterSpacing: -2,
            color: COLORS.white,
            textTransform: "uppercase",
            transform: `scale(${interpolate(main, [0, 1], [1.35, 1])})`,
            opacity: main,
            WebkitTextStroke: "8px rgba(0,0,0,0.85)",
            paintOrder: "stroke fill",
            textShadow: "0 10px 30px rgba(0,0,0,0.6)",
          }}
        >
          {text}
        </div>
        {accent ? (
          <div
            style={{
              fontFamily: MARKER,
              fontSize: isLand ? 68 : 96,
              color: COLORS.gold,
              marginTop: -14,
              transform: `rotate(-6deg) translateX(90px) scale(${interpolate(acc, [0, 1], [0.6, 1])})`,
              opacity: acc,
              WebkitTextStroke: "6px rgba(0,0,0,0.8)",
              paintOrder: "stroke fill",
            }}
          >
            {accent}
          </div>
        ) : null}
      </div>
    </AbsoluteFill>
  );
};
