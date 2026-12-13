import React, { createContext, useContext } from "react";

/** Render-time knobs from manifest.render (set by the worker, never by the LLM). */
export type RenderSettings = { threeScale: number; liteFx: boolean; polaroidStill: boolean };
export const RenderContext = createContext<RenderSettings>({ threeScale: 1, liteFx: false, polaroidStill: false });
export const useRenderSettings = () => useContext(RenderContext);

/**
 * Lite effects for software rasterisation (--gl=swangle composites the whole page on the CPU).
 * Blurred shadows/glows and blend modes are the expensive parts. Every inline style that uses
 * them is swapped for a hard (blur-free) offset shadow, so cards, captions and labels keep their depth.
 * The attribute selectors match React's inline `style` output, so no component needs to know about this.
 */
export const LiteFxStyle: React.FC = () => (
  <style>{`
    .fx-lite [style*="box-shadow"] { box-shadow: 0 14px 0 rgba(0,0,0,0.45) !important; }
    .fx-lite [style*="text-shadow"] { text-shadow: 0 6px 0 rgba(0,0,0,0.85) !important; }
    .fx-lite [style*="background-blend-mode"] { background-blend-mode: normal !important; }
  `}</style>
);
