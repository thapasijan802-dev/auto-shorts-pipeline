import React from "react";
import { AbsoluteFill, Freeze, Img, interpolate, staticFile, useCurrentFrame, useVideoConfig } from "remotion";
import { useRenderSettings } from "../../lib/RenderContext";
import { polaroidOutroDataSchema } from "../../types/manifest";
import { entrance } from "../../lib/motion";
import { COLORS, MARKER, MONTSERRAT } from "../../lib/fonts";
import { useScenes } from "../../lib/ScenesContext";
import { Stage3D } from "../Stage3D";
import { Accented, Backdrop } from "./shared";

/**
 * 2D/3D outro: a tilted Polaroid drops in with a shutter flash. The photo is either a live
 * re-render of an earlier 3D scene (`photo_scene_id`, the reference's callback to its opening
 * shot) or a still image. The handwritten caption sits on the bottom border, with the CTA below.
 */
const PHOTO = 740;

export const PolaroidOutro: React.FC<{ data: Record<string, unknown>; aspect?: "portrait" | "landscape" }> = ({ data, aspect = "portrait" }) => {
  const { caption, cta, photo_scene_id, image } = polaroidOutroDataSchema.parse(data);
  const frame = useCurrentFrame();
  const { fps } = useVideoConfig();
  const isLand = aspect === "landscape";
  const scenes = useScenes();
  const photoScene = scenes.find((s) => s.id === photo_scene_id && s.type === "3d_scene");
  const { polaroidStill, threeScale } = useRenderSettings();
  const photoSize = isLand ? 520 : PHOTO;

  const drop = entrance(frame, fps, 0, 13);
  const flash = interpolate(frame, [0, 2, 7], [0.9, 0.6, 0], { extrapolateRight: "clamp" });
  // the photo "develops": starts washed out, then settles
  const develop = interpolate(frame, [4, 24], [0, 1], { extrapolateLeft: "clamp", extrapolateRight: "clamp" });
  const captionP = entrance(frame, fps, 14, 18);
  const ctaP = entrance(frame, fps, 24, 14);
  const pulse = 1 + 0.03 * Math.sin((frame / fps) * Math.PI * 2 * 1.2) * ctaP;

  return (
    <Backdrop>
      <div
        style={{
          position: "relative",
          background: "#f7f5ef",
          padding: isLand ? "28px 28px 0" : "40px 40px 0",
          width: photoSize + (isLand ? 56 : 80),
          boxShadow: "0 40px 80px rgba(0,0,0,0.65), 0 8px 18px rgba(0,0,0,0.4)",
          transform: `translateY(${interpolate(drop, [0, 1], [-900, isLand ? -50 : -110])}px) rotate(${interpolate(drop, [0, 1], [-14, -4])}deg)`,
        }}
      >
        <div style={{ position: "relative", width: photoSize, height: photoSize, overflow: "hidden", background: "#111" }}>
          {photoScene && photoScene.type === "3d_scene" ? (
            // polaroidStill: freeze the photo on one frame. A frozen frame never changes, so
            // <ThreeCanvas> never re-draws: the second WebGL canvas costs ~nothing after frame 1.
            polaroidStill ? (
              <Freeze frame={24}>
                <Stage3D scene={photoScene} width={photoSize} height={photoSize} overlays={false} threeScale={threeScale} aspect={aspect} />
              </Freeze>
            ) : (
              <Stage3D scene={photoScene} width={photoSize} height={photoSize} overlays={false} threeScale={threeScale} aspect={aspect} />
            )
          ) : image ? (
            <Img src={staticFile(image.replace(/^assets\//, ""))} style={{ width: "100%", height: "100%", objectFit: "cover" }} />
          ) : null}
          {/* developing wash + warm film tint */}
          <AbsoluteFill style={{ background: "#f3ecdc", opacity: 0.85 * (1 - develop) }} />
          <AbsoluteFill style={{ background: "linear-gradient(160deg, rgba(255,200,120,0.12), rgba(0,0,0,0.18))" }} />
        </div>
        <div
          style={{
            height: isLand ? 160 : 230,
            display: "flex",
            alignItems: "center",
            justifyContent: "center",
            padding: "0 26px",
            fontFamily: MARKER,
            fontSize: isLand ? 38 : (caption.length > 40 ? 50 : 60),
            lineHeight: 1.15,
            color: "#1d1d1d",
            textAlign: "center",
            opacity: captionP,
            transform: `rotate(-1deg) translateY(${interpolate(captionP, [0, 1], [12, 0])}px)`,
          }}
        >
          {/* *starred* words in a dark gold that stays readable on white */}
          <span>
            <Accented text={caption} accent="#b07a00" />
          </span>
        </div>
      </div>

      <div
        style={{
          position: "absolute",
          top: isLand ? 900 : 1560,
          width: "100%",
          textAlign: "center",
          fontFamily: MONTSERRAT,
          fontWeight: 800,
          fontSize: isLand ? 44 : 58,
          letterSpacing: 3,
          color: COLORS.white,
          opacity: ctaP,
          transform: `scale(${pulse}) translateY(${interpolate(ctaP, [0, 1], [30, 0])}px)`,
          textShadow: "0 4px 16px rgba(0,0,0,0.8)",
        }}
      >
        {cta}
      </div>

      <AbsoluteFill style={{ background: "#fff", opacity: flash, pointerEvents: "none" }} />
    </Backdrop>
  );
};
