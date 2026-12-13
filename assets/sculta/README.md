# Sculta part sources

Each `<name>.sculta` here builds `assets/glb/<name>.glb` (via `orchestrator/3_sculta_assets.py`).
The `.glb` is a **cache**: it's only regenerated when missing, or when the source is newer (`--rebuild` forces it).

## Authoring conventions (the renderer relies on these)

| Rule | Why |
|---|---|
| Sculta is **Z-up**; export maps `(x, y, z) → glTF (x, z, −y)` | Three.js is Y-up |
| **Front faces −Y** in Sculta (→ +Z in Three.js, toward the camera) | Face decals and props assume the camera is at +Z |
| Units are metres. A peg-doll is about 2.6 m tall | Keeps camera presets valid |
| The **origin is the part's pivot** (head = centre, arm = shoulder, leg = hip, torso = hip line) | `PegDoll.tsx` rotates parts about their origin |
| Use **named material slots**: `shirt`, `skin`, `hair`, `pants`, `shoes`, plus prop-specific names | The renderer recolours slots per character from the manifest; any other name keeps its baked colour |
| Always build with `--scene`, one named part per material | Each part becomes a glTF node/mesh with a single material |
| Keep each part low-poly (well under 5k triangles) | CI renders WebGL on the CPU (SwiftShader) |

New props requested by Stage 1 must follow the same rules (the LLM is given this file as context).
