import { z } from "zod";
import { zColor } from "@remotion/zod-types";

/**
 * Mirrors the master JSON contract (final_manifest.json).
 * The Python compiler (Stage 4) is the producer; this schema is the consumer-side source of truth.
 */

export const EMOTIONS = ["neutral", "melancholy", "angry", "singing", "happy"] as const;
export const ACTIONS = ["idle", "nod", "sway", "strum_slow", "strum_fast", "sing"] as const;
export const ENVIRONMENTS = ["dim_studio", "dark_stage", "doorway"] as const;
export const CAMERA_PRESETS = [
  "static",
  "slow_push_in",
  "pull_back_crane",
  "wide_establish",
  "push_in",
  "orbit_slow",
  "dutch_dramatic",
  "closeup_react",
  "pan_to_insert",
  "static_calm",
] as const;
export const CHARACTER_ACTIONS = [
  "idle_talk",
  "excited_bounce",
  "strum_guitar",
  "head_nod",
  "dramatic_lean",
  "shrug",
  "wave",
] as const;
export const LIGHTING_MOODS = ["warm_stage", "cool_moody", "high_contrast", "golden_hour", "spotlight"] as const;
export const INSERT_TYPES = ["none", "chart", "tally", "setlist", "polaroid"] as const;
export const TEMPLATES = ["taped_setlist", "chart_card", "tally_counter", "polaroid_outro"] as const;

export const characterSchema = z.object({
  id: z.string(),
  nameplate: z.string().nullable().optional(),
  shirt_color: zColor().default("#2b2b2b"),
  skin_color: zColor().optional(),
  hair_color: zColor().optional(),
  hair_glb: z.string().nullable().optional(),
  prop_glb: z.string().nullable().optional(),
  emotion: z.enum(EMOTIONS).default("neutral"),
  action: z.enum(ACTIONS).default("idle"),
  position: z.tuple([z.number(), z.number(), z.number()]).optional(),
});

export const titleOverlaySchema = z.object({
  /** big white condensed uppercase header, e.g. "CREEP" */
  text: z.string(),
  /** gold handwritten accent under it, e.g. "explained" */
  accent: z.string().nullable().optional(),
});

const baseScene = {
  id: z.string(),
  start_frame: z.number().int().nonnegative(),
  duration_frames: z.number().int().positive(),
  sfx: z.string().nullable().optional(),
  /** hook header, normally only on the first scene */
  title_overlay: titleOverlaySchema.nullable().optional(),
  /** yellow tape tag for a place/date, e.g. "ISRAEL, 1992" */
  location_tag: z.string().nullable().optional(),
  /** dynamic scene direction fields */
  emotion: z.enum(EMOTIONS).nullable().optional(),
  energy: z.number().min(0).max(1).optional(),
  camera_preset: z.enum(CAMERA_PRESETS).nullable().optional(),
  character_action: z.enum(CHARACTER_ACTIONS).nullable().optional(),
  insert_type: z.enum(INSERT_TYPES).optional(),
  lighting_mood: z.enum(LIGHTING_MOODS).nullable().optional(),
};

export const scene3dSchema = z.object({
  ...baseScene,
  type: z.literal("3d_scene"),
  environment: z.enum(ENVIRONMENTS).default("dim_studio"),
  camera: z.object({
    preset: z.enum(CAMERA_PRESETS).default("slow_push_in"),
    target: z.string().optional(),
  }),
  characters: z.array(characterSchema),
});

export const tapedSetlistDataSchema = z.object({
  title: z.string(),
  items: z.array(z.string()).min(1),
  cross_out_index: z.number().int().nullable().optional(),
});

export const chartCardDataSchema = z.object({
  title: z.string(), // "SINGLES CHART 1992"
  highlight: z.object({
    rank: z.number().int().positive(),
    title: z.string(),
    artist: z.string().optional(),
  }),
  accent: z.enum(["circle", "underline"]).default("circle"),
  /** neighbouring (blurred, unlabeled) rows shown above and below the highlight */
  neighbors: z.number().int().min(0).max(4).default(3),
});

export const tallyCounterDataSchema = z.object({
  style: z.enum(["tally", "rolling"]).default("tally"),
  /** words wrapped in *asterisks* render in gold */
  label: z.string(),
  count: z.number().int().nonnegative(),
  /** yellow tape location/date tag, e.g. "SAN FRANCISCO" */
  tag: z.string().optional(),
  /** line under a rolling number, e.g. "views on YouTube" */
  suffix: z.string().optional(),
});

export const polaroidOutroDataSchema = z.object({
  caption: z.string(),
  cta: z.string().default("FOLLOW FOR MORE"),
  /** re-render this 3D scene live inside the photo (the reference's "opening shot" callback) */
  photo_scene_id: z.string().optional(),
  /** or a still image under assets/ (staticFile path) */
  image: z.string().optional(),
});

export const scene2dSchema = z.object({
  ...baseScene,
  type: z.literal("2d_insert"),
  template: z.enum(TEMPLATES),
  // Template-specific payload; each insert validates its own shape.
  data: z.record(z.string(), z.unknown()),
});

export const sceneSchema = z.discriminatedUnion("type", [scene3dSchema, scene2dSchema]);

export const captionSchema = z.object({
  word: z.string(),
  start_frame: z.number().int().nonnegative(),
  end_frame: z.number().int().nonnegative(),
});

export const manifestSchema = z.object({
  fps: z.number().int().positive(),
  width: z.number().int().positive(),
  height: z.number().int().positive(),
  aspect: z.enum(["portrait", "landscape"]).optional(),
  format: z.enum(["short", "long"]).optional(),
  chapters: z
    .array(z.object({ title: z.string(), start_frame: z.number().int().nonnegative(), start_s: z.number().nonnegative() }))
    .optional(),
  audio: z
    .object({
      voiceover: z.string().nullable().optional(),
      bgm: z.string().nullable().optional(),
      /** 30 s preview of the song the story is about; used by Stage 6 only */
      subject_song: z
        .object({ file: z.string(), title: z.string(), artist: z.string(), source: z.string() })
        .nullable()
        .optional(),
    })
    .optional(),
  scenes: z.array(sceneSchema).min(1),
  captions: z.array(captionSchema).default([]),
  /** consumed by Stage 6 (audio mastering), ignored by the renderer */
  sfx_cues: z
    .array(z.object({ file: z.string(), frame: z.number().int().nonnegative(), gain_db: z.number(), scene: z.string().optional() }))
    .optional(),
  duration_frames: z.number().int().positive().optional(),
  /** render-time knobs set by the worker (not by the LLM) */
  render: z
    .object({
      /** 3D canvas resolution factor (0.5 = 540x960 upscaled by the browser): ~4x cheaper on CPU WebGL */
      three_scale: z.number().min(0.25).max(1).default(1),
      /** CPU-friendly effects: no blurred shadows/glows, no blend modes (software raster on CI) */
      lite_fx: z.boolean().default(false),
      /** freeze the Polaroid's re-rendered 3D photo on one frame instead of animating a second WebGL canvas */
      polaroid_still: z.boolean().default(false),
    })
    .optional(),
  topic: z.string().nullable().optional(),
  /** first frame of the breakout beat; used by Stage 6 to place the song's chorus */
  climax_frame: z.number().int().nonnegative().nullable().optional(),
});

export type Manifest = z.infer<typeof manifestSchema>;
export type Scene = z.infer<typeof sceneSchema>;
export type Scene3D = z.infer<typeof scene3dSchema>;
export type Scene2D = z.infer<typeof scene2dSchema>;
export type Character = z.infer<typeof characterSchema>;
export type Emotion = (typeof EMOTIONS)[number];
export type Action = (typeof ACTIONS)[number];
export type CameraPreset = (typeof CAMERA_PRESETS)[number];
export type CharacterAction = (typeof CHARACTER_ACTIONS)[number];
export type LightingMood = (typeof LIGHTING_MOODS)[number];
export type TapedSetlistData = z.infer<typeof tapedSetlistDataSchema>;
export type ChartCardData = z.infer<typeof chartCardDataSchema>;
export type TallyCounterData = z.infer<typeof tallyCounterDataSchema>;
export type PolaroidOutroData = z.infer<typeof polaroidOutroDataSchema>;
export type Caption = z.infer<typeof captionSchema>;
