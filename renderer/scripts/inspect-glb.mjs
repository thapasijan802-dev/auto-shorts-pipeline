#!/usr/bin/env node
/**
 * Tiny dependency-free .glb inspector: prints nodes, meshes, materials, triangle counts and
 * the overall Y-up bounding box. Used to sanity-check Sculta output (pivots, scale, polycount).
 *   node scripts/inspect-glb.mjs ../assets/glb/head.glb [...more.glb]
 */
import { readFileSync } from "node:fs";

function inspect(path) {
  const buf = readFileSync(path);
  if (buf.readUInt32LE(0) !== 0x46546c67) throw new Error(`${path}: not a GLB`);
  const jsonLen = buf.readUInt32LE(12);
  const gltf = JSON.parse(buf.subarray(20, 20 + jsonLen).toString("utf8"));
  const min = [Infinity, Infinity, Infinity];
  const max = [-Infinity, -Infinity, -Infinity];
  let tris = 0;
  const meshes = (gltf.meshes ?? []).map((m, i) => {
    let t = 0;
    for (const p of m.primitives) {
      const pos = gltf.accessors[p.attributes.POSITION];
      const idx = p.indices !== undefined ? gltf.accessors[p.indices].count : pos.count;
      t += idx / 3;
    }
    tris += t;
    return { i, name: m.name, tris: t, material: m.primitives.map((p) => gltf.materials?.[p.material]?.name ?? p.material) };
  });
  // world bbox: walk the node tree with full TRS (Sculta instances shared meshes via node scale/rotation)
  const mul = (a, b) => {
    const r = new Array(16).fill(0);
    for (let i = 0; i < 4; i++) for (let j = 0; j < 4; j++) for (let k = 0; k < 4; k++) r[j * 4 + i] += a[k * 4 + i] * b[j * 4 + k];
    return r;
  };
  const trs = (n) => {
    if (n.matrix) return n.matrix;
    const [x, y, z, w] = n.rotation ?? [0, 0, 0, 1];
    const [sx, sy, sz] = n.scale ?? [1, 1, 1];
    const [tx, ty, tz] = n.translation ?? [0, 0, 0];
    return [
      (1 - 2 * (y * y + z * z)) * sx, 2 * (x * y + z * w) * sx, 2 * (x * z - y * w) * sx, 0,
      2 * (x * y - z * w) * sy, (1 - 2 * (x * x + z * z)) * sy, 2 * (y * z + x * w) * sy, 0,
      2 * (x * z + y * w) * sz, 2 * (y * z - x * w) * sz, (1 - 2 * (x * x + y * y)) * sz, 0,
      tx, ty, tz, 1,
    ];
  };
  const walk = (ni, parent) => {
    const n = gltf.nodes[ni];
    const m = mul(parent, trs(n));
    if (n.mesh !== undefined) {
      for (const p of gltf.meshes[n.mesh].primitives) {
        const a = gltf.accessors[p.attributes.POSITION];
        for (let c = 0; c < 8; c++) {
          const v = [c & 1 ? a.max[0] : a.min[0], c & 2 ? a.max[1] : a.min[1], c & 4 ? a.max[2] : a.min[2]];
          for (let k = 0; k < 3; k++) {
            const w = m[k] * v[0] + m[4 + k] * v[1] + m[8 + k] * v[2] + m[12 + k];
            min[k] = Math.min(min[k], w);
            max[k] = Math.max(max[k], w);
          }
        }
      }
    }
    for (const c of n.children ?? []) walk(c, m);
  };
  const I = [1, 0, 0, 0, 0, 1, 0, 0, 0, 0, 1, 0, 0, 0, 0, 1];
  for (const r of gltf.scenes[gltf.scene ?? 0].nodes) walk(r, I);
  const f = (v) => v.map((x) => x.toFixed(3)).join(", ");
  console.log(`\n${path}  (${(buf.length / 1024).toFixed(1)} KB, ${tris} tris)`);
  console.log(`  bbox min (${f(min)})  max (${f(max)})`);
  console.log(`  nodes: ${gltf.nodes.map((n) => `${n.name ?? "?"}${n.translation ? `@(${f(n.translation)})` : ""}${n.rotation ? " rot" : ""}${n.scale ? " scl" : ""}`).join(" | ")}`);
  for (const m of meshes) console.log(`  mesh ${m.i} "${m.name}": ${m.tris} tris, materials ${JSON.stringify(m.material)}`);
  for (const [i, m] of (gltf.materials ?? []).entries())
    console.log(`  material ${i} "${m.name}": baseColor ${JSON.stringify(m.pbrMetallicRoughness?.baseColorFactor)}`);
}

for (const p of process.argv.slice(2)) inspect(p);
