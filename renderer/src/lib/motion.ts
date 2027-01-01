/**
 * Procedural motion library. Every function is a PURE function of (frame, fps, ...).
 * No clocks, no accumulated state, no R3F useFrame — Remotion renders frames out of
 * order and in parallel, so anything stateful would jitter.
 */
import { interpolate, spring } from "remotion";
import type { Action, CameraPreset, CharacterAction } from "../types/manifest";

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
const breathe = (frame: number, fps: number, energy = 0.5) => (0.012 + 0.01 * energy) * osc(frame, fps, 0.25 + 0.15 * energy);

/** Energy-scaled spring/ease helper: low energy = smooth/slow, high energy = snappy with overshoot. */
export function energyEase(frame: number, fps: number, delay = 0, energy = 0.5): number {
  const e = Math.max(0, Math.min(1, energy));
  const damping = Math.round(22 - 12 * e); // 22 (smooth) -> 10 (snappy overshoot)
  const stiffness = Math.round(90 + 180 * e);
  return spring({ frame: frame - delay, fps, config: { damping, stiffness, mass: 0.8 } });
}

export function poseFor(
  action: Action | CharacterAction,
  frame: number,
  fps: number,
  energy = 0.5,
): Pose {
  const e = Math.max(0, Math.min(1, energy));
  const amp = 0.65 + 0.7 * e;
  const speed = 0.75 + 0.6 * e;
  // Subtle micro-motion so the peg doll never freezes completely
  const p: Pose = {
    ...REST,
    bodyY: breathe(frame, fps, e),
    headRotZ: 0.02 * osc(frame, fps, 0.3, 0.4),
  };
  switch (action) {
    case "idle":
    case "idle_talk":
      p.headRotX = 0.04 * amp * osc(frame, fps, 0.45 * speed);
      p.leftArmX = -0.15 * amp * Math.max(0, osc(frame, fps, 0.8 * speed));
      p.rightArmX = -0.12 * amp * Math.max(0, osc(frame, fps, 0.7 * speed, 1.2));
      break;
    case "nod":
    case "head_nod":
      p.headRotX = 0.12 + 0.11 * amp * osc(frame, fps, 1.1 * speed);
      break;
    case "sway":
      p.bodyRotZ = 0.05 * amp * osc(frame, fps, 0.35 * speed);
      p.headRotZ = -0.04 * amp * osc(frame, fps, 0.35 * speed, 0.6);
      break;
    case "excited_bounce":
      p.bodyY += 0.06 * amp * Math.abs(osc(frame, fps, 1.8 * speed));
      p.leftArmZ = 0.25 + 0.25 * amp * Math.abs(osc(frame, fps, 1.8 * speed));
      p.rightArmZ = -0.25 - 0.25 * amp * Math.abs(osc(frame, fps, 1.8 * speed));
      p.headRotX = 0.06 * osc(frame, fps, 1.8 * speed);
      break;
    case "dramatic_lean":
      p.headRotX = 0.14 + 0.04 * osc(frame, fps, 0.4);
      p.bodyRotZ = 0.06 * amp;
      p.bodyRotY = 0.12 * Math.sin(Math.min(1, frame / Math.max(1, fps * 0.8)) * (Math.PI / 2));
      break;
    case "shrug": {
      const s = 0.5 + 0.5 * osc(frame, fps, 0.7 * speed);
      p.leftArmZ = 0.22 + 0.38 * amp * s;
      p.rightArmZ = -0.22 - 0.38 * amp * s;
      p.headRotZ = 0.09 * amp * s;
      p.bodyY += 0.025 * amp * s;
      break;
    }
    case "wave":
      p.rightArmZ = -1.25 + 0.32 * amp * osc(frame, fps, 2.2 * speed);
      p.rightArmX = -0.25;
      p.headRotZ = -0.05 * amp;
      break;
    case "strum_slow":
    case "strum_fast":
    case "strum_guitar": {
      const hz = (action === "strum_slow" ? 1.2 : action === "strum_fast" ? 2.6 : 1.9) * speed;
      p.leftArmX = -1.09;
      p.leftArmZ = 0.56;
      p.rightArmX = -1.0 + 0.14 * amp * osc(frame, fps, hz);
      p.rightArmZ = 0.55 + 0.05 * osc(frame, fps, hz, Math.PI / 2);
      p.headRotX = 0.18 + 0.05 * osc(frame, fps, hz / 2);
      p.bodyRotZ = 0.025 * osc(frame, fps, hz / 4);
      break;
    }
    case "sing":
      p.headRotX = -0.08 + 0.05 * amp * osc(frame, fps, 0.9 * speed);
      p.bodyRotZ = 0.03 * amp * osc(frame, fps, 0.45 * speed);
      break;
  }
  return p;
}

/** 0→1 spring used for entrances (scale pop / slide-in). */
export const entrance = (frame: number, fps: number, delay = 0, damping = 14) =>
  spring({ frame: frame - delay, fps, config: { damping, mass: 0.8 } });

/** Camera presets: returns [position, lookAt] for the given progress through the scene. */
export function cameraFor(
  preset: CameraPreset,
  frame: number,
  durationInFrames: number,
  energy = 0.5,
): { pos: [number, number, number]; look: [number, number, number]; roll?: number } {
  const t = interpolate(frame, [0, Math.max(1, durationInFrames - 1)], [0, 1], {
    extrapolateLeft: "clamp",
    extrapolateRight: "clamp",
  });
  const e = 1 - Math.pow(1 - t, 1.6 + 1.2 * Math.max(0, Math.min(1, energy)));
  switch (preset) {
    case "static":
    case "static_calm":
      return { pos: [0, 1.7, 6.2], look: [0, 1.45, 0] };
    case "wide_establish":
      return { pos: [0, 2.2 - 0.3 * e, 8.8 - 1.4 * e], look: [0, 1.4, 0] };
    case "slow_push_in":
    case "push_in":
      return { pos: [0.15 * (1 - e), 1.8 + 0.15 * e, 7.2 - 2.3 * e], look: [0, 1.45 + 0.35 * e, 0] };
    case "pull_back_crane":
      return { pos: [0, 1.8 + 4.5 * e, 5 + 6 * e], look: [0, 1.4 - 0.6 * e, 0] };
    case "orbit_slow": {
      const angle = (e - 0.5) * 0.65;
      const r = 6.2;
      return { pos: [Math.sin(angle) * r, 1.85, Math.cos(angle) * r], look: [0, 1.5, 0] };
    }
    case "dutch_dramatic":
      return { pos: [-0.4 + 0.6 * e, 1.65, 5.4 - 0.6 * e], look: [0, 1.55, 0], roll: -0.09 + 0.04 * e };
    case "closeup_react":
      return { pos: [0.08 * (1 - e), 1.95, 4.1 - 0.5 * e], look: [0, 1.88, 0] };
    case "pan_to_insert":
      return { pos: [1.4 * e, 1.75, 6.4 - 0.5 * e], look: [0.7 * e, 1.45, 0] };
  }
}
