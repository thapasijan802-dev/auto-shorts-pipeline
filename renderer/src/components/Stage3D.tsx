import React, { useLayoutEffect, useMemo } from "react";
import * as THREE from "three";
import { useThree } from "@react-three/fiber";
import { ThreeCanvas } from "@remotion/three";
import { AbsoluteFill, useCurrentFrame, useVideoConfig } from "remotion";
import type { Scene3D } from "../types/manifest";
import { cameraFor } from "../lib/motion";
import { PegDoll } from "./PegDoll";
import { Nameplate } from "./Nameplate";

/**
 * 3D layer. Performance guardrails for CPU WebGL (SwiftShader on CI):
 *  - exactly 1 ambient + 1 directional light, no shadows, no post-processing
 *  - Lambert/basic materials only
 *  - the "spotlight pool" and back glow are unlit gradient sprites, not real lights
 */

const ENV: Record<Scene3D["environment"], { bg: string; floor: string; glow: string; key: string }> = {
  dim_studio: { bg: "#0c0907", floor: "#17110c", glow: "#ffb35c", key: "#ffd49a" },
  dark_stage: { bg: "#060505", floor: "#100d0b", glow: "#ffcf86", key: "#ffe2b8" },
  doorway: { bg: "#07080b", floor: "#0f1013", glow: "#ffc98a", key: "#ffd9a8" },
};

/** Radial gradient baked into a small CanvasTexture once (cheap, synchronous). */
function useRadialTexture(color: string) {
  return useMemo(() => {
    const c = document.createElement("canvas");
    c.width = c.height = 256;
    const g = c.getContext("2d")!;
    const grad = g.createRadialGradient(128, 128, 0, 128, 128, 128);
    grad.addColorStop(0, color);
    grad.addColorStop(0.35, color + "88");
    grad.addColorStop(1, color + "00");
    g.fillStyle = grad;
    g.fillRect(0, 0, 256, 256);
    const t = new THREE.CanvasTexture(c);
    t.colorSpace = THREE.SRGBColorSpace;
    return t;
  }, [color]);
}

const CameraRig: React.FC<{ preset: Scene3D["camera"]["preset"]; duration: number }> = ({ preset, duration }) => {
  const frame = useCurrentFrame();
  const { camera } = useThree();
  // Layout effect runs before ThreeCanvas' frame-advance effect, so the draw uses this pose.
  useLayoutEffect(() => {
    const { pos, look } = cameraFor(preset, frame, duration);
    camera.position.set(...pos);
    camera.lookAt(...look);
    camera.updateProjectionMatrix();
  }, [camera, frame, preset, duration]);
  return null;
};

const Environment: React.FC<{ env: Scene3D["environment"] }> = ({ env }) => {
  const e = ENV[env];
  const pool = useRadialTexture(e.glow);
  return (
    <>
      <color attach="background" args={[e.bg]} />
      <fog attach="fog" args={[e.bg, 7, 15]} />
      <ambientLight intensity={0.35} color="#ffe6cc" />
      <directionalLight position={[1.2, 6, 4]} intensity={2.4} color={e.key} />
      {/* back rim light: lights the silhouette edges so dark clothes separate from the backdrop.
          The one deliberate extra light beyond the 1 key + 1 ambient budget (no shadows). */}
      <directionalLight position={[-1.5, 3.5, -5]} intensity={3.2} color={e.glow} />
      {/* floor */}
      <mesh rotation={[-Math.PI / 2, 0, 0]} position={[0, 0, 0]}>
        <planeGeometry args={[30, 30]} />
        <meshLambertMaterial color={e.floor} />
      </mesh>
      {/* fake spotlight pool on the floor */}
      <mesh rotation={[-Math.PI / 2, 0, 0]} position={[0, 0.005, 0.2]}>
        <planeGeometry args={[4.2, 4.2]} />
        <meshBasicMaterial map={pool} transparent opacity={0.28} depthWrite={false} blending={THREE.AdditiveBlending} />
      </mesh>
      {/* soft warm haze behind the character for separation (rim-light feel) */}
      <mesh position={[0, 2.0, -2.2]}>
        <planeGeometry args={[5.5, 6.5]} />
        <meshBasicMaterial map={pool} transparent opacity={0.3} depthWrite={false} blending={THREE.AdditiveBlending} fog={false} />
      </mesh>
    </>
  );
};

export const Stage3D: React.FC<{
  scene: Scene3D;
  /** custom canvas size (e.g. inside a Polaroid). Defaults to the full video frame. */
  width?: number;
  height?: number;
  /** nameplates + vignette; off when embedded */
  overlays?: boolean;
  /** WebGL drawing-buffer scale (0.5 renders 540x960 and the browser upscales); overlays stay full-res */
  threeScale?: number;
}> = ({ scene, width: w, height: h, overlays = true, threeScale = 1 }) => {
  const video = useVideoConfig();
  const width = w ?? video.width;
  const height = h ?? video.height;
  const glW = Math.round(width * threeScale);
  const glH = Math.round(height * threeScale);
  const n = scene.characters.length;
  const spacing = 1.35;

  return (
    <AbsoluteFill style={{ width, height }}>
      {/* Render at glW x glH, then upscale with a CSS transform (R3F may rewrite the canvas'
          inline size, but it can't undo a transform on the wrapper). */}
      <div style={{ width: glW, height: glH, transform: `scale(${width / glW})`, transformOrigin: "0 0" }}>
      <ThreeCanvas
        width={glW}
        height={glH}
        dpr={1}
        camera={{ fov: 34, near: 0.1, far: 60, position: [0, 1.7, 6.5] }}
        gl={{ antialias: true, powerPreference: "high-performance" }}
      >
        <Environment env={scene.environment} />
        <CameraRig preset={scene.camera.preset} duration={scene.duration_frames} />
        {scene.characters.map((c, i) => (
          <PegDoll
            key={c.id}
            character={c}
            position={c.position ?? [(i - (n - 1) / 2) * spacing, 0, 0]}
          />
        ))}
      </ThreeCanvas>
      </div>

      {/* cinematic vignette (CSS, free) */}
      <AbsoluteFill
        style={{ background: "radial-gradient(ellipse at 50% 42%, rgba(0,0,0,0) 38%, rgba(0,0,0,0.78) 100%)" }}
      />

      {/* nameplates sit beside the head, clear of the caption zone (~y 1250-1450) */}
      {overlays
        ? scene.characters.map((c, i) => {
            if (!c.nameplate) return null;
            const top = scene.title_overlay ? 980 : 330;
            if (n === 1) return <Nameplate key={c.id} text={c.nameplate} kind="person" delay={8} top={top} />;
            // several characters: centre the label over its character (~450 px per metre at these camera distances)
            const x3d = c.position?.[0] ?? (i - (n - 1) / 2) * spacing;
            // keep the whole label on screen: ~39px per 54px Montserrat-800 cap + 68px padding
            const half = (c.nameplate.length * 39 + 68) / 2;
            const cx = Math.min(width - half - 30, Math.max(half + 30, width / 2 + x3d * 450));
            return <Nameplate key={c.id} text={c.nameplate} kind="person" delay={8 + i * 6} top={top} centerX={cx} />;
          })
        : null}
      {/* yellow place/date tag, bottom-left above the caption zone */}
      {overlays && scene.location_tag ? (
        <Nameplate text={scene.location_tag} kind="place" delay={4} top={1100} left={90} />
      ) : null}
    </AbsoluteFill>
  );
};
