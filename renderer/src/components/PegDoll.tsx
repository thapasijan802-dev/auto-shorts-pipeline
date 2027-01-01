import React from "react";
import * as THREE from "three";
import { useCurrentFrame, useVideoConfig } from "remotion";
import type { Character } from "../types/manifest";
import { entrance, poseFor } from "../lib/motion";
import { FaceDecal } from "./FaceDecal";
import { GlbPart, glbName, MaterialSlots } from "./GlbPart";

/**
 * Modular peg-doll: a parent THREE.Group of cached Sculta parts (assets/glb/*.glb), animated
 * procedurally from the frame number. There is no skeleton: each part rotates about its own
 * pivot (see assets/sculta/README.md).
 * Coordinate frame: feet at y=0, facing +Z (toward the camera). The character's left is +X.
 */

export const RIG = {
  hipY: 0.82, // torso.glb origin and leg.glb hip joints
  legX: 0.16,
  shoulderY: 1.62,
  shoulderX: 0.34, // tucked into the torso (radius ~0.30 here) so no gap shows at the shoulder
  neckY: 1.9, // top of torso.glb neck stub
  headOffset: 0.3, // neck -> head centre
  headRadius: 0.4,
} as const;

const DEFAULTS = { skin: "#dcb48e", hair: "#241a14", pants: "#26262e", shoes: "#141212" };

/** Lift near-black clothing to a minimum lightness (default #353535) so it never melts into the dark set. */
const MIN_CLOTH = new THREE.Color("#353535").getHSL({ h: 0, s: 0, l: 0 }).l;
export function withBrightnessFloor(hex: string, minL = MIN_CLOTH): string {
  const c = new THREE.Color(hex);
  const hsl = c.getHSL({ h: 0, s: 0, l: 0 });
  if (hsl.l >= minL) return hex;
  c.setHSL(hsl.h, hsl.s, minL);
  return `#${c.getHexString()}`;
}

/**
 * Where each prop attaches. "body" props move with the torso; "floor" props stand in the scene.
 * Props not listed here (new LLM-requested ones) stand on the floor beside the character.
 */
const PROP_MOUNTS: Record<string, { attach: "body" | "floor"; position: [number, number, number]; rotation?: [number, number, number]; scale?: number }> = {
  acoustic_guitar: { attach: "body", position: [-0.02, 1.1, 0.4], rotation: [0, 0, 0.38], scale: 0.95 },
  mic_stand: { attach: "floor", position: [0, 0, 0.85] },
};
const DEFAULT_MOUNT = { attach: "floor" as const, position: [0.95, 0, 0.3] as [number, number, number] };

export const PegDoll: React.FC<{
  character: Character;
  position?: [number, number, number];
  energy?: number;
  actionOverride?: string | null;
  emotionOverride?: Character["emotion"] | null;
}> = ({
  character,
  position = [0, 0, 0],
  energy = 0.5,
  actionOverride,
  emotionOverride,
}) => {
  const frame = useCurrentFrame();
  const { fps } = useVideoConfig();
  const activeAction = (actionOverride ?? character.action) as Parameters<typeof poseFor>[0];
  const activeEmotion = emotionOverride ?? character.emotion;
  const pose = poseFor(activeAction, frame, fps, energy);
  const pop = entrance(frame, fps, 0, 16);
  const scale = 0.9 + 0.1 * pop;

  const slots: MaterialSlots = {
    shirt: withBrightnessFloor(character.shirt_color ?? "#2b2b2b"),
    skin: character.skin_color ?? DEFAULTS.skin,
    hair: character.hair_color ?? DEFAULTS.hair,
    pants: DEFAULTS.pants,
    shoes: DEFAULTS.shoes,
  };
  const hair = character.hair_glb ? glbName(character.hair_glb) : "hair_cap";
  const prop = character.prop_glb ? glbName(character.prop_glb) : null;
  const mount = prop ? PROP_MOUNTS[prop] ?? DEFAULT_MOUNT : null;
  const propNode =
    prop && mount ? (
      <GlbPart name={prop} position={mount.position} rotation={mount.rotation ?? [0, 0, 0]} scale={mount.scale ?? 1} />
    ) : null;

  return (
    <group position={position} scale={scale}>
      {mount?.attach === "floor" ? propNode : null}
      <group position={[0, pose.bodyY, 0]} rotation={[0, pose.bodyRotY, pose.bodyRotZ]}>
        {([1, -1] as const).map((s) => (
          <GlbPart key={`leg${s}`} name="leg" slots={slots} position={[s * RIG.legX, RIG.hipY, 0]} />
        ))}
        <GlbPart name="torso" slots={slots} position={[0, RIG.hipY, 0]} />
        <GlbPart name="arm" slots={slots} position={[RIG.shoulderX, RIG.shoulderY, 0]} rotation={[pose.leftArmX, 0, pose.leftArmZ]} />
        <GlbPart name="arm" slots={slots} position={[-RIG.shoulderX, RIG.shoulderY, 0]} rotation={[pose.rightArmX, 0, pose.rightArmZ]} />
        {mount?.attach === "body" ? propNode : null}

        {/* head group: pivot at the neck so nods look natural */}
        <group position={[0, RIG.neckY, 0]} rotation={[pose.headRotX, 0, pose.headRotZ]}>
          <group position={[0, RIG.headOffset, 0]}>
            <GlbPart name="head" slots={slots} />
            <GlbPart name={hair} slots={slots} />
            <FaceDecal emotion={activeEmotion} headRadius={RIG.headRadius} />
          </group>
        </group>
      </group>
    </group>
  );
};
