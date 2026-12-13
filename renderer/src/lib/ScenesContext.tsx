import { createContext, useContext } from "react";
import type { Scene } from "../types/manifest";

/** Gives inserts read access to the whole manifest's scenes (e.g. the Polaroid re-shoots scene_01). */
export const ScenesContext = createContext<Scene[]>([]);
export const useScenes = () => useContext(ScenesContext);
