import React from "react";
import { interpolate, random, useCurrentFrame, useVideoConfig } from "remotion";
import { chartCardDataSchema } from "../../types/manifest";
import { entrance } from "../../lib/motion";
import { COLORS, MARKER, MONTSERRAT } from "../../lib/fonts";
import { Backdrop, DrawnPath, drawProgress } from "./shared";

/**
 * 2D insert: a singles-chart page. Neighbouring rows are unlabeled grey bars (implied, not
 * fabricated, chart data), and only the highlighted row is sharp. It gets a hand-drawn red
 * circle around its rank, or an underline.
 */
export const CHART_TIMING = { rowsStart: 6, rowStagger: 2, accentDelay: 10, accentDuration: 10 } as const;

const ROW_H = 118;

export const ChartCard: React.FC<{ data: Record<string, unknown>; aspect?: "portrait" | "landscape" }> = ({ data, aspect = "portrait" }) => {
  const { title, highlight, accent, neighbors } = chartCardDataSchema.parse(data);
  const frame = useCurrentFrame();
  const { fps, durationInFrames } = useVideoConfig();
  const isLand = aspect === "landscape";

  const first = Math.max(1, highlight.rank - neighbors);
  const ranks = Array.from({ length: highlight.rank - first + 1 + neighbors }, (_, i) => first + i);
  const hiIndex = ranks.indexOf(highlight.rank);
  const rankDigits = String(ranks[ranks.length - 1]).length;
  const rankWidth = rankDigits > 2 ? 190 : 150;

  const drop = entrance(frame, fps, 0, 16);
  const rowsDone = CHART_TIMING.rowsStart + ranks.length * CHART_TIMING.rowStagger;
  const accentStart = rowsDone + CHART_TIMING.accentDelay;
  const accentP = drawProgress(frame, accentStart, CHART_TIMING.accentDuration);
  // slow push toward the highlighted row
  const zoom = interpolate(frame, [0, durationInFrames], [1, 1.1], { extrapolateRight: "clamp" });
  const focusY = (hiIndex - (ranks.length - 1) / 2) * ROW_H;

  return (
    <Backdrop>
      <div
        style={{
          width: isLand ? 960 : 860,
          padding: isLand ? "46px 56px 54px" : "70px 60px 80px",
          background: `linear-gradient(175deg, ${COLORS.paper}, #e6dfcd)`,
          boxShadow: "0 30px 60px rgba(0,0,0,0.6)",
          transform: `translateY(${interpolate(drop, [0, 1], [500, 0]) - focusY * (zoom - 1)}px) rotate(${interpolate(drop, [0, 1], [6, 1.5])}deg) scale(${zoom * (isLand ? 0.78 : 1)})`,
          color: COLORS.ink,
          fontFamily: MONTSERRAT,
        }}
      >
        <div style={{ fontWeight: 800, fontSize: 58, letterSpacing: 3, textAlign: "center" }}>{title}</div>
        <div style={{ height: 5, background: COLORS.ink, margin: "22px 0 30px" }} />

        {ranks.map((rank, i) => {
          const isHi = i === hiIndex;
          const p = entrance(frame, fps, CHART_TIMING.rowsStart + i * CHART_TIMING.rowStagger, 18);
          const w1 = 260 + random(`t${rank}`) * 220;
          const w2 = 140 + random(`a${rank}`) * 140;
          return (
            <div
              key={rank}
              style={{
                position: "relative",
                height: ROW_H,
                display: "flex",
                alignItems: "center",
                gap: 36,
                borderBottom: "2px solid rgba(0,0,0,0.12)",
                opacity: p * (isHi ? 1 : 0.45),
                transform: `translateX(${interpolate(p, [0, 1], [-30, 0])}px)`,
              }}
            >
              <div
                style={{
                  position: "relative",
                  flex: "0 0 auto",
                  width: rankWidth,
                  textAlign: "center",
                  fontWeight: 800,
                  fontSize: (isHi ? 70 : 52) * (rankDigits > 2 ? 0.8 : 1),
                }}
              >
                #{rank}
                {isHi && accent === "circle" ? (
                  <svg viewBox="0 0 140 100" preserveAspectRatio="none" style={{ position: "absolute", left: -18, top: -22, width: rankWidth + 36, height: 130, overflow: "visible" }}>
                    <DrawnPath d="M118 22 C 92 2, 26 4, 10 38 C -2 70, 40 96, 86 90 C 130 84, 142 46, 112 20 L 100 14" progress={accentP} width={9} />
                  </svg>
                ) : null}
              </div>
              {isHi ? (
                <div style={{ position: "relative", flex: 1 }}>
                  <div style={{ fontWeight: 800, fontSize: 64, lineHeight: 1 }}>{highlight.title}</div>
                  {highlight.artist ? (
                    <div style={{ fontFamily: MARKER, fontSize: 38, opacity: 0.7, marginTop: 8 }}>{highlight.artist}</div>
                  ) : null}
                  {accent === "underline" ? (
                    <svg viewBox="0 0 100 10" preserveAspectRatio="none" style={{ position: "absolute", left: -6, bottom: -18, width: "95%", height: 22, overflow: "visible" }}>
                      <DrawnPath d="M2 6 C 30 3, 60 8, 98 4" progress={accentP} width={10} />
                    </svg>
                  ) : null}
                </div>
              ) : (
                <div style={{ flex: 1 }}>
                  <div style={{ width: w1, height: 26, borderRadius: 6, background: "#9a948a" }} />
                  <div style={{ width: w2, height: 18, borderRadius: 6, background: "#b9b3a8", marginTop: 12 }} />
                </div>
              )}
            </div>
          );
        })}
      </div>
    </Backdrop>
  );
};
