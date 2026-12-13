import React from "react";
import * as THREE from "three";
import { staticFile } from "remotion";
import type { Emotion } from "../types/manifest";
import { useThreeAsset } from "../lib/useThreeAsset";

/**
 * Flat 2D face decal (eyes/brows/mouth) on a transparent plane just in front of the head sphere.
 * Emotions are swapped by changing the texture, never with sculpted geometry.
 */
const cache = new Map<Emotion, Promise<THREE.Texture>>();

function loadFace(emotion: Emotion): Promise<THREE.Texture> {
  let p = cache.get(emotion);
  if (!p) {
    p = new THREE.TextureLoader().loadAsync(staticFile(`faces/${emotion}.svg`)).then((t) => {
      t.colorSpace = THREE.SRGBColorSpace;
      t.anisotropy = 4;
      return t;
    });
    cache.set(emotion, p);
  }
  return p;
}

export const FaceDecal: React.FC<{ emotion: Emotion; headRadius: number }> = ({ emotion, headRadius }) => {
  const tex = useThreeAsset(`face:${emotion}`, () => loadFace(emotion));
  if (!tex) return null;
  const size = headRadius * 1.55;
  return (
    <mesh position={[0, -0.02, headRadius + 0.002]}>
      <planeGeometry args={[size, size]} />
      <meshBasicMaterial map={tex} transparent depthWrite={false} toneMapped={false} />
    </mesh>
  );
};
