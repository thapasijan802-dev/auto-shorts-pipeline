import React from "react";
import { CalculateMetadataFunction, Composition } from "remotion";
import { Short } from "./Short";
import { LongForm } from "./LongForm";
import { Manifest, manifestSchema } from "./types/manifest";
import mockManifest from "./mock/final_manifest.mock.json";

/**
 * Duration, fps and size all come from the manifest (which itself is derived from audio
 * timestamps by Stage 4). Nothing is hardcoded here.
 * In CI the real manifest is injected with `--props=../build/final_manifest.json`.
 */
const calculateMetadata: CalculateMetadataFunction<Manifest> = ({ props }) => {
  const parsed = manifestSchema.parse(props);
  const lastFrame = Math.max(...parsed.scenes.map((s) => s.start_frame + s.duration_frames));
  return {
    durationInFrames: lastFrame,
    fps: parsed.fps,
    width: parsed.width,
    height: parsed.height,
    props: parsed,
  };
};

export const RemotionRoot: React.FC = () => {
  return (
    <>
      <Composition
        id="Short"
        component={Short}
        schema={manifestSchema}
        defaultProps={mockManifest as Manifest}
        calculateMetadata={calculateMetadata}
        // Placeholders; overwritten by calculateMetadata.
        durationInFrames={120}
        fps={30}
        width={1080}
        height={1920}
      />
      <Composition
        id="LongForm"
        component={LongForm}
        schema={manifestSchema}
        defaultProps={{ ...(mockManifest as Manifest), width: 1920, height: 1080, fps: 30, aspect: "landscape", format: "long" }}
        calculateMetadata={calculateMetadata}
        durationInFrames={120}
        fps={30}
        width={1920}
        height={1080}
      />
    </>
  );
};
