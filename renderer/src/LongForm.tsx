import React from "react";
import { AbsoluteFill, Sequence } from "remotion";
import { Manifest, Scene2D } from "./types/manifest";
import { Stage3D } from "./components/Stage3D";
import { Captions } from "./components/Captions";
import { TapedSetlist } from "./components/inserts/TapedSetlist";
import { ChartCard } from "./components/inserts/ChartCard";
import { TallyCounter } from "./components/inserts/TallyCounter";
import { PolaroidOutro } from "./components/inserts/PolaroidOutro";
import { ScenesContext } from "./lib/ScenesContext";
import { TitleOverlay } from "./components/TitleOverlay";
import { LiteFxStyle, RenderContext } from "./lib/RenderContext";

type InsertProps = { data: Record<string, unknown>; aspect?: "portrait" | "landscape" };

const INSERTS: Record<Scene2D["template"], React.FC<InsertProps>> = {
  taped_setlist: TapedSetlist,
  chart_card: ChartCard,
  tally_counter: TallyCounter,
  polaroid_outro: PolaroidOutro,
};

/** 16:9 landscape composition (1920x1080 @ 30fps) sharing the existing 3D engine & inserts. */
export const LongForm: React.FC<Manifest> = ({ scenes, captions, render }) => {
  const aspect: "landscape" = "landscape";
  const settings = {
    threeScale: render?.three_scale ?? 1,
    liteFx: render?.lite_fx ?? false,
    polaroidStill: render?.polaroid_still ?? false,
  };
  return (
    <RenderContext.Provider value={settings}>
      <ScenesContext.Provider value={scenes}>
        {settings.liteFx ? <LiteFxStyle /> : null}
        <AbsoluteFill className={settings.liteFx ? "fx-lite" : undefined} style={{ backgroundColor: "#000" }}>
          {scenes.map((scene) => {
            const Insert = scene.type === "2d_insert" ? INSERTS[scene.template] : null;
            return (
              <Sequence
                key={scene.id}
                name={`${scene.id} · ${scene.type === "3d_scene" ? "3D" : scene.template}`}
                from={scene.start_frame}
                durationInFrames={scene.duration_frames}
                premountFor={12}
              >
                {scene.type === "3d_scene" ? (
                  <Stage3D scene={scene} threeScale={settings.threeScale} aspect={aspect} />
                ) : Insert ? (
                  <Insert data={scene.data} aspect={aspect} />
                ) : null}
                {scene.title_overlay ? (
                  <TitleOverlay text={scene.title_overlay.text} accent={scene.title_overlay.accent} aspect={aspect} />
                ) : null}
              </Sequence>
            );
          })}
          <Captions
            captions={captions}
            aspect={aspect}
            hidden={scenes
              .filter((s) => s.type === "2d_insert" && s.template === "polaroid_outro")
              .map((s) => [s.start_frame, s.start_frame + s.duration_frames] as [number, number])}
          />
        </AbsoluteFill>
      </ScenesContext.Provider>
    </RenderContext.Provider>
  );
};
