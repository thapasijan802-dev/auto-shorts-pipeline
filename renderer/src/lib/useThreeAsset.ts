import { useEffect, useRef, useState } from "react";
import { useThree } from "@react-three/fiber";
import { useDelayRender } from "remotion";

/**
 * Load an async Three.js asset (texture, glTF...) inside a <ThreeCanvas>, holding the Remotion
 * frame with delayRender until it is loaded AND drawn.
 *
 * Why the manual advance(): <ThreeCanvas> only redraws when the frame number changes, so an
 * asset that arrives after the frame's draw would otherwise be missing from that frame.
 *
 * `load` must be cached by the caller (module-level Map), so every Remotion tab parses each
 * asset once.
 */
export function useThreeAsset<T>(key: string, load: () => Promise<T>): T | null {
  const [value, setValue] = useState<{ key: string; v: T } | null>(null);
  const { delayRender, continueRender, cancelRender } = useDelayRender();
  const handle = useRef<number | null>(null);
  const { advance } = useThree();

  useEffect(() => {
    let alive = true;
    handle.current = delayRender(`Loading 3D asset "${key}"`);
    load()
      .then((v) => alive && setValue({ key, v }))
      .catch((err) => cancelRender(err));
    return () => {
      alive = false;
      if (handle.current !== null) {
        continueRender(handle.current);
        handle.current = null;
      }
    };
    // `load` is intentionally keyed by `key`
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [key, delayRender, continueRender, cancelRender]);

  useEffect(() => {
    if (!value || value.key !== key || handle.current === null) return;
    advance(performance.now());
    continueRender(handle.current);
    handle.current = null;
  }, [value, key, advance, continueRender]);

  return value && value.key === key ? value.v : null;
}
