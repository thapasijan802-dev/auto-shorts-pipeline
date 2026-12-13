import React, { useMemo } from "react";
import * as THREE from "three";
import { GLTFLoader } from "three/examples/jsm/loaders/GLTFLoader.js";
import type { ThreeElements } from "@react-three/fiber";
import { staticFile } from "remotion";
import { useThreeAsset } from "../lib/useThreeAsset";

/**
 * Renders one cached Sculta part from assets/glb/<name>.glb.
 *
 * Material slots: Sculta parts name their materials (`shirt`, `skin`, `hair`, `pants`...).
 * Any slot listed in `slots` is recoloured; every other material keeps its baked colour.
 * All materials become MeshLambertMaterial: matte look, and much cheaper than PBR under SwiftShader.
 */
const cache = new Map<string, Promise<THREE.Group>>();

export const glbName = (ref: string) => ref.replace(/\\/g, "/").split("/").pop()!.replace(/\.glb$/, "");

function loadGlb(name: string): Promise<THREE.Group> {
  let p = cache.get(name);
  if (!p) {
    p = new GLTFLoader().loadAsync(staticFile(`glb/${name}.glb`)).then((g) => g.scene);
    cache.set(name, p);
  }
  return p;
}

export type MaterialSlots = Partial<Record<string, string>>;

export const GlbPart: React.FC<{ name: string; slots?: MaterialSlots } & ThreeElements["group"]> = ({
  name,
  slots = {},
  ...groupProps
}) => {
  const src = useThreeAsset(`glb:${name}`, () => loadGlb(name));
  const slotKey = JSON.stringify(slots);

  const object = useMemo(() => {
    if (!src) return null;
    const clone = src.clone(true); // each instance (e.g. left + right arm) gets its own graph
    clone.traverse((o) => {
      const mesh = o as THREE.Mesh;
      if (!mesh.isMesh) return;
      const orig = mesh.material as THREE.MeshStandardMaterial;
      const override = slots[orig.name];
      mesh.material = new THREE.MeshLambertMaterial({
        name: orig.name,
        color: override ? new THREE.Color(override) : orig.color.clone(),
        transparent: orig.transparent,
        opacity: orig.opacity,
      });
    });
    return clone;
    // slotKey captures `slots` by value
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [src, slotKey]);

  if (!object) return null;
  return (
    <group {...groupProps}>
      <primitive object={object} />
    </group>
  );
};
