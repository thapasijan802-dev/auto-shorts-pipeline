#!/usr/bin/env python3
"""
Stage 3 - Cache-first Sculta asset builder.

Builds static .glb geometry ONLY (never animation). Each assets/sculta/<name>.sculta source
compiles to assets/glb/<name>.glb. A part is rebuilt only when its .glb is missing or the
source's content hash changed (hashes live in assets/glb/.sculta-hashes.json). We use
content hashes, not mtimes, because a git checkout on CI resets every mtime.

Usage:
  python orchestrator/3_sculta_assets.py                       # ensure base parts
  python orchestrator/3_sculta_assets.py build/final_manifest.json   # + every *_glb the manifest references
  python orchestrator/3_sculta_assets.py build/storyboard.json --rebuild

The storyboard may also carry LLM-authored props that are not in the library yet:
  "new_props": [{"name": "vintage_radio", "sculta": "radio = box(...) | mat(...)"}]
Those sources are written to assets/sculta/ (only if absent) and built like any other part.

Interface for other stages:  ensure_assets(json_paths, rebuild=False) -> dict
"""
from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import shutil
import struct
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
SRC_DIR = ROOT / "assets" / "sculta"
GLB_DIR = ROOT / "assets" / "glb"
HASH_FILE = GLB_DIR / ".sculta-hashes.json"

BASE_PARTS = ["head", "torso", "arm", "leg", "hair_cap", "hair_messy", "acoustic_guitar", "mic_stand"]
TRI_BUDGET = 5000  # per .glb; CI renders on CPU (SwiftShader)
NAME_RE = re.compile(r"^[a-z][a-z0-9_]{1,40}$")


class ScultaError(RuntimeError):
    pass


# --------------------------------------------------------------------------- sculta binary
def sculta_cmd() -> list[str]:
    """Resolve how to invoke sculta. Order: $SCULTA_BIN, renderer's pinned npm package, PATH."""
    env = os.environ.get("SCULTA_BIN")
    if env:
        return [env]
    mjs = ROOT / "renderer" / "node_modules" / "sculta-3d" / "bin" / "sculta.mjs"
    node = shutil.which("node")
    if mjs.exists() and node:
        return [node, str(mjs)]
    on_path = shutil.which("sculta")
    if on_path:
        return [on_path]
    raise ScultaError(
        "sculta not found. Run `npm ci` in renderer/ (pins sculta-3d), or set SCULTA_BIN to a native binary."
    )


# --------------------------------------------------------------------------- helpers
def part_name(ref: str) -> str:
    """'assets/glb/acoustic_guitar.glb' | 'acoustic_guitar.glb' | 'acoustic_guitar' -> 'acoustic_guitar'."""
    name = Path(ref.replace("\\", "/")).name
    if name.endswith(".glb"):
        name = name[:-4]
    if not NAME_RE.match(name):
        raise ScultaError(f"invalid part name {ref!r} (expected lowercase snake_case)")
    return name


def collect_refs(node, out: set[str]) -> None:
    """Find every value whose key ends with '_glb' anywhere in a manifest/storyboard."""
    if isinstance(node, dict):
        for k, v in node.items():
            if k.endswith("_glb") and isinstance(v, str) and v:
                out.add(part_name(v))
            else:
                collect_refs(v, out)
    elif isinstance(node, list):
        for v in node:
            collect_refs(v, out)


def sha(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()[:16]


def glb_triangles(path: Path) -> int:
    data = path.read_bytes()
    magic, _ver, _len = struct.unpack_from("<III", data, 0)
    if magic != 0x46546C67:
        raise ScultaError(f"{path.name}: not a GLB")
    (json_len,) = struct.unpack_from("<I", data, 12)
    gltf = json.loads(data[20 : 20 + json_len])
    tris = 0
    for mesh in gltf.get("meshes", []):
        for prim in mesh["primitives"]:
            acc = prim.get("indices", prim["attributes"]["POSITION"])
            tris += gltf["accessors"][acc]["count"] // 3
    return tris


def load_hashes() -> dict[str, str]:
    try:
        return json.loads(HASH_FILE.read_text("utf-8"))
    except (FileNotFoundError, json.JSONDecodeError):
        return {}


# --------------------------------------------------------------------------- build
def build_part(name: str, cmd: list[str], preview: bool = True) -> dict:
    src = SRC_DIR / f"{name}.sculta"
    out = GLB_DIR / f"{name}.glb"
    tmp = GLB_DIR / f"{name}.tmp.glb"  # extension must stay .glb (sculta infers format)
    proc = subprocess.run(
        [*cmd, "eval", "--strict", "--scene", "--out", str(tmp), str(src)],
        capture_output=True,
        text=True,
        timeout=120,
    )
    if proc.returncode != 0 or not tmp.exists():
        tmp.unlink(missing_ok=True)
        detail = (proc.stdout + proc.stderr).strip()
        raise ScultaError(f"sculta failed for {name} (exit {proc.returncode}):\n{detail}")
    os.replace(tmp, out)  # atomic: never leave a half-written .glb in the cache
    tris = glb_triangles(out)
    preview_path = None
    if preview:
        prev_dir = GLB_DIR / "previews"
        prev_dir.mkdir(parents=True, exist_ok=True)
        prev_png = prev_dir / f"{name}.png"
        p_prev = subprocess.run(
            [*cmd, "render", "--out", str(prev_png), str(src)],
            capture_output=True,
            text=True,
            timeout=60,
        )
        if p_prev.returncode == 0 and prev_png.exists():
            preview_path = str(prev_png.relative_to(ROOT))
    return {"name": name, "tris": tris, "kb": round(out.stat().st_size / 1024, 1), "over_budget": tris > TRI_BUDGET, "preview": preview_path}


def write_new_props(doc: dict) -> list[str]:
    """Persist LLM-authored prop sources (never overwrites an existing library part)."""
    names = []
    for prop in doc.get("new_props", []) or []:
        name = part_name(prop["name"])
        src = SRC_DIR / f"{name}.sculta"
        if not src.exists():
            src.write_text(f"# Auto-generated by Stage 1 for prop '{name}'.\n{prop['sculta'].strip()}\n", "utf-8")
        names.append(name)
    return names


def ensure_assets(json_paths: list[str | Path] | None = None, rebuild: bool = False) -> dict:
    GLB_DIR.mkdir(parents=True, exist_ok=True)
    wanted: set[str] = set(BASE_PARTS)
    for p in json_paths or []:
        doc = json.loads(Path(p).read_text("utf-8"))
        wanted.update(write_new_props(doc))
        collect_refs(doc, wanted)

    missing_src = sorted(n for n in wanted if not (SRC_DIR / f"{n}.sculta").exists())
    if missing_src:
        raise ScultaError(
            f"no Sculta source for: {', '.join(missing_src)}. Add assets/sculta/<name>.sculta "
            "or have Stage 1 emit it under 'new_props'."
        )

    hashes = load_hashes()
    built, cached, failed = [], [], []
    cmd = None
    for name in sorted(wanted):
        src_hash = sha((SRC_DIR / f"{name}.sculta").read_text("utf-8"))
        glb = GLB_DIR / f"{name}.glb"
        if not rebuild and glb.exists() and hashes.get(name) == src_hash:
            cached.append(name)
            continue
        cmd = cmd or sculta_cmd()
        try:
            info = build_part(name, cmd)
            hashes[name] = src_hash
            built.append(info)
        except ScultaError as e:
            failed.append({"name": name, "error": str(e)})

    HASH_FILE.write_text(json.dumps(dict(sorted(hashes.items())), indent=2) + "\n", "utf-8")
    return {"built": built, "cached": cached, "failed": failed}


def main() -> int:
    ap = argparse.ArgumentParser(description="Cache-first Sculta .glb builder (Stage 3)")
    ap.add_argument("json", nargs="*", help="manifest/storyboard JSON files to scan for *_glb refs and new_props")
    ap.add_argument("--rebuild", action="store_true", help="ignore the cache and rebuild every wanted part")
    args = ap.parse_args()
    try:
        report = ensure_assets(args.json, rebuild=args.rebuild)
    except ScultaError as e:
        print(f"ERROR: {e}", file=sys.stderr)
        return 2
    for b in report["built"]:
        warn = f"  WARNING: over {TRI_BUDGET}-tri budget" if b["over_budget"] else ""
        print(f"built   {b['name']:<18} {b['tris']:>6} tris  {b['kb']:>7} KB{warn}")
    for n in report["cached"]:
        print(f"cached  {n}")
    for f in report["failed"]:
        print(f"FAILED  {f['name']}\n{f['error']}", file=sys.stderr)
    return 1 if report["failed"] else 0


if __name__ == "__main__":
    sys.exit(main())
