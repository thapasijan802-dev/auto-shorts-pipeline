/**
 * Typography hierarchy (see production breakdown §6):
 *  - Montserrat 800  → spoken captions + tape nameplates
 *  - Permanent Marker → handwritten/marker accents, setlists, Polaroid captions
 * loadFont() registers a delayRender internally, so frames wait for the font.
 */
import { loadFont as loadMontserrat } from "@remotion/google-fonts/Montserrat";
import { loadFont as loadMarker } from "@remotion/google-fonts/PermanentMarker";

export const { fontFamily: MONTSERRAT } = loadMontserrat("normal", { weights: ["800"], subsets: ["latin"] });
export const { fontFamily: MARKER } = loadMarker("normal", { weights: ["400"], subsets: ["latin"] });

export const COLORS = {
  white: "#FFFFFF",
  gold: "#F5C542",
  tapePerson: "#F1ECE0",
  tapePlace: "#F5C542",
  ink: "#161616",
  markerRed: "#D62828",
  paper: "#F3EEE2",
} as const;
