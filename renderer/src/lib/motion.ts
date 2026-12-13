/**
 * Procedural motion library. Every function is a PURE function of (frame, fps, ...).
 * No clocks, no accumulated state, no R3F useFrame — Remotion renders frames out of
 * order and in parallel, so anything stateful would jitter.
 */
import { interpolate, spring } from "remotion";
import type { Action } from "../types/manifest";

const TAU = Math.PI * 2;

/** Seconds-based sine so motion speed is fps-independent. */
const osc = (frame: number, fps: number, hz: number, phase = 0) => Math.sin(TAU * hz * (frame / fps) + phase);

export type Pose = {
  /** whole-body */
  bodyY: number;
  bodyRotZ: number;
  bodyRotY: number;
  /** head group (relative to neck) */
  headRotX: number;
  headRotZ: number;
  /** shoulder pivots, radians around X (forward/back) and Z (in/out) */
  leftArmX: number;
  leftArmZ: number;
  rightArmX: number;
  rightArmZ: number;
};

const REST: Pose = {
  bodyY: 0,
  bodyRotZ: 0,
  bodyRotY: 0,
  headRotX: 0,
  headRotZ: 0,
  leftArmX: 0,
  leftArmZ: 0.12,
  rightArmX: 0,
  rightArmZ: -0.12,
};

/** Subtle idle breathing applied on top of every action. */
const breathe = (frame: number, fps: number) => 0.012 * osc(frame, fps, 0.25);

export function poseFor(action: Action, frame: number, fps: number): Pose {
  const p: Pose = { ...REST, bodyY: breathe(frame, fps) };
  switch (action) {
    case "idle":
      p.headRotX = 0.03 * osc(frame, fps, 0.2);
      break;
    case "nod":
      p.headRotX = 0.12 + 0.1 * osc(frame, fps, 1.1);
      break;
    case "sway":
      p.bodyRotZ = 0.05 * osc(frame, fps, 0.35);
      p.headRotZ = -0.04 * osc(frame, fps, 0.35, 0.6);
      break;
    case "strum_slow":
    case "strum_fast": {
      const hz = action === "strum_slow" ? 1.2 : 2.6;
      // Angles solved so the hands land on the guitar (see PROP_MOUNTS.acoustic_guitar):
      // fretting hand -> neck (character's left = screen right), strumming hand -> sound hole.
      p.leftArmX = -1.09;
      p.leftArmZ = 0.56;
      // strumming arm reaches further forward than the soundboard, so the hand reads in front of it
      p.rightArmX = -1.0 + 0.14 * osc(frame, fps, hz);
      p.rightArmZ = 0.55 + 0.05 * osc(frame, fps, hz, Math.PI / 2);
      p.headRotX = 0.18 + 0.05 * osc(frame, fps, hz / 2); // head bowed toward the guitar
      p.bodyRotZ = 0.025 * osc(frame, fps, hz / 4);
      break;
    }
    case "sing":
      p.headRotX = -0.08 + 0.05 * osc(frame, fps, 0.9);
      p.bodyRotZ = 0.03 * osc(frame, fps, 0.45);
      break;
  }
  return p;
}

/** 0→1 spring used for entrances (scale pop / slide-in). */
export const entrance = (frame: number, fps: number, delay = 0, damping = 14) =>
  spring({ frame: frame - delay, fps, config: { damping, mass: 0.8 } });

/** Camera presets: returns [position, lookAt] for the given progress through the scene. */
export function cameraFor(
  preset: "static" | "slow_push_in" | "pull_back_crane",
  frame: number,
  durationInFrames: number,
): { pos: [number, number, number]; look: [number, number, number] } {
  const t = interpolate(frame, [0, Math.max(1, durationInFrames - 1)], [0, 1], {
    extrapolateLeft: "clamp",
    extrapolateRight: "clamp",
  });
  // ease-out so the move settles rather than stopping abruptly
  const e = 1 - Math.pow(1 - t, 2);
  switch (preset) {
    case "static":
      return { pos: [0, 1.7, 6.2], look: [0, 1.45, 0] };
    case "slow_push_in":
      // full body -> waist-up framing on the face
      return { pos: [0.15 * (1 - e), 1.8 + 0.15 * e, 7.2 - 2.2 * e], look: [0, 1.45 + 0.35 * e, 0] };
    case "pull_back_crane":
      return { pos: [0, 1.8 + 4.5 * e, 5 + 6 * e], look: [0, 1.4 - 0.6 * e, 0] };
  }
}
