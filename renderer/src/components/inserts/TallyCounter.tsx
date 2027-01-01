import React from "react";
import { interpolate, random, useCurrentFrame, useVideoConfig, Easing } from "remotion";
import { tallyCounterDataSchema } from "../../types/manifest";
import { entrance } from "../../lib/motion";
import { COLORS, MARKER, MONTSERRAT } from "../../lib/fonts";
import { Accented, Backdrop, DrawnPath, drawProgress } from "./shared";
import { Nameplate } from "../Nameplate";

/**
 * 2D insert, two styles:
 *  - "tally":   chalk tally marks counting up (groups of five, with the 5th mark as the diagonal)
 *  - "rolling": fast-rolling digits that snap to the final number in gold (e.g. "1,000,000,000")
 */
const MAX_MARKS = 30; // more than this reads as noise, so we cap the drawing (the label carries the meaning)

const TallyMarks: React.FC<{ count: number }> = ({ count }) => {
  const frame = useCurrentFrame();
  const { durationInFrames } = useVideoConfig();
  const marks = Math.min(count, MAX_MARKS);
  const groups = Math.ceil(marks / 5);
  const perRow = 3;
  const start = 8;
  const span = Math.max(8, durationInFrames * 0.65 - start);
  const per = span / Math.max(1, marks);

  return (
    <svg viewBox={`0 0 ${perRow * 230} ${Math.ceil(groups / perRow) * 230}`} style={{ width: 820, overflow: "visible" }}>
      {Array.from({ length: marks }, (_, i) => {
        const g = Math.floor(i / 5);
        const k = i % 5;
        const gx = (g % perRow) * 230 + 30;
        const gy = Math.floor(g / perRow) * 230 + 20;
        const j = (s: string) => (random(`${s}${i}`) - 0.5) * 10; // deterministic hand wobble
        const d =
          k < 4
            ? `M${gx + k * 38 + j("a")} ${gy + j("b")} L${gx + k * 38 + j("c")} ${gy + 170 + j("d")}`
            : `M${gx - 18 + j("a")} ${gy + 140 + j("b")} L${gx + 150 + j("c")} ${gy + 30 + j("d")}`;
        return <DrawnPath key={i} d={d} progress={drawProgress(frame, start + i * per, Math.max(3, per * 0.8))} color="#f2efe6" width={11} opacity={0.92} />;
      })}
    </svg>
  );
};

const RollingNumber: React.FC<{ count: number }> = ({ count }) => {
  const frame = useCurrentFrame();
  const { fps, durationInFrames } = useVideoConfig();
  const snapAt = Math.round(durationInFrames * 0.6);
  const settled = frame >= snapAt;
  const digits = count.toLocaleString("en-US");
  const shown = settled
    ? digits
    : digits.replace(/\d/g, (_d, idx: number) => String(Math.floor(random(`r${frame}-${idx}`) * 10)));
  // ramp the climbing magnitude so it feels like it's counting up, then snap
  const growth = interpolate(frame, [0, snapAt], [0.35, 1], { extrapolateRight: "clamp", easing: Easing.in(Easing.quad) });
  const visible = settled ? shown : shown.slice(Math.max(0, Math.floor(shown.length * (1 - growth))));
  const pop = settled ? entrance(frame, fps, snapAt, 10) : 0;

  return (
    <div
      style={{
        fontFamily: MONTSERRAT,
        fontWeight: 800,
        fontSize: digits.length > 9 ? 128 : 170,
        fontVariantNumeric: "tabular-nums",
        letterSpacing: 2,
        color: settled ? COLORS.gold : COLORS.white,
        transform: `scale(${1 + 0.08 * Math.sin(pop * Math.PI)})`,
        textShadow: settled ? "0 0 40px rgba(245,197,66,0.35)" : "none",
      }}
    >
      {visible}
    </div>
  );
};

export const TallyCounter: React.FC<{ data: Record<string, unknown>; aspect?: "portrait" | "landscape" }> = ({ data, aspect = "portrait" }) => {
  const { style, label, count, tag, suffix } = tallyCounterDataSchema.parse(data);
  const frame = useCurrentFrame();
  const { fps } = useVideoConfig();
  const isLand = aspect === "landscape";
  const inP = entrance(frame, fps, 0, 15);

  return (
    <Backdrop tone={style === "rolling" ? "black" : "warm"}>
      <div style={{ display: "flex", flexDirection: "column", alignItems: "center", gap: isLand ? 36 : 60, opacity: inP, transform: `translateY(${interpolate(inP, [0, 1], [40, 0])}px) scale(${isLand ? 0.85 : 1})` }}>
        <div style={{ fontFamily: MARKER, fontSize: isLand ? 76 : 92, color: COLORS.white, textAlign: "center", maxWidth: isLand ? 1280 : 900, lineHeight: 1.15 }}>
          <Accented text={label} />
        </div>
        {style === "tally" ? <TallyMarks count={count} /> : <RollingNumber count={count} />}
        {suffix ? <div style={{ fontFamily: MARKER, fontSize: isLand ? 58 : 70, color: COLORS.white, opacity: 0.9 }}>{suffix}</div> : null}
      </div>
      {tag ? <Nameplate text={tag} kind="place" delay={10} top={isLand ? 820 : 1420} left={isLand ? 120 : 140} /> : null}
    </Backdrop>
  );
};
