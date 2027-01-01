#!/usr/bin/env python3
"""
Stage 1 - Script & Director engine (Gemini Structured Outputs -> build/storyboard.json).

The LLM writes the voiceover AND directs the visuals in one call. Visual choices are restricted
to enums of what the renderer already supports (templates, emotions, actions, environments,
camera presets, hair, props), so it only requests a brand-new Sculta prop when truly needed.

Resilience:
  - GEMINI_API_KEYS (comma-separated) rotate on 429 / quota / 5xx errors.
  - GEMINI_MODEL is tried first, then GEMINI_FALLBACK_MODELS, on 404 "model not available".
  - Output is validated (word count, 5-beat order, visual-reset rule). It gets one repair
    round-trip with the exact problems listed.

Usage:  python orchestrator/1_script_gen.py "Why Creep by Radiohead almost ruined them"
"""
from __future__ import annotations

import argparse
import json
import os
import re
import sys
import threading
import time
from pathlib import Path
from typing import Literal, Optional

from dotenv import load_dotenv
from google import genai
from google.genai import types
from pydantic import BaseModel, Field

ROOT = Path(__file__).resolve().parent.parent
BUILD = ROOT / "build"
load_dotenv(ROOT / ".env")

# each model has its own free-tier quota pool, so a longer chain survives busy days
DEFAULT_FALLBACK_MODELS = "gemini-3.5-flash,gemini-3.5-flash-lite,gemini-3.1-flash-lite,gemini-2.5-flash-lite"
REQUEST_TIMEOUT_S = 75  # a normal call takes 10-40 s
# Stage 1's total time. The first draft is mandatory; the fact-check and rewrite are skipped (and the
# script flagged for review) rather than letting slow APIs push the whole job past its timeout.
SCRIPT_BUDGET_S = int(os.environ.get("SCRIPT_BUDGET_S", "270"))
REWRITE_MIN_S = 90  # don't start a rewrite + re-check with less time than this left

# ---------------------------------------------------------------- enums (mirror renderer/src/types/manifest.ts)
Beat = Literal["hook", "setup", "conflict", "breakout", "irony_cta"]
Emotion = Literal["neutral", "melancholy", "angry", "singing", "happy"]
Action = Literal["idle", "nod", "sway", "strum_slow", "strum_fast", "sing"]
Environment = Literal["dim_studio", "dark_stage", "doorway"]
CameraPreset = Literal[
    "static", "slow_push_in", "pull_back_crane",
    "wide_establish", "push_in", "orbit_slow", "dutch_dramatic",
    "closeup_react", "pan_to_insert", "static_calm",
]
CharacterAction = Literal[
    "idle_talk", "excited_bounce", "strum_guitar",
    "head_nod", "dramatic_lean", "shrug", "wave",
]
InsertType = Literal["none", "chart", "tally", "setlist", "polaroid"]
LightingMood = Literal["warm_stage", "cool_moody", "high_contrast", "golden_hour", "spotlight"]
SfxName = Literal["chalk_ticks", "counter_ticks", "ding", "marker_scribble", "paper_slide", "pop", "shutter"]
Template = Literal["taped_setlist", "chart_card", "tally_counter", "polaroid_outro"]
Hair = Literal["hair_cap", "hair_messy"]
BASE_PROPS = ["acoustic_guitar", "mic_stand"]
BEAT_ORDER = ["hook", "setup", "conflict", "breakout", "irony_cta"]


class SfxCueOut(BaseModel):
    name: SfxName
    offset_sec: float = Field(0.0, ge=0.0, description="Seconds after scene start")
    volume: float = Field(0.6, ge=0.1, le=1.0, description="Relative volume 0.1-1.0")
    trigger: str = Field("", description="Short beat description of what triggers this SFX")


class Character(BaseModel):
    nameplate: Optional[str] = Field(None, description="Real person's name in CAPS for the tape label, only the first time they appear")
    shirt_color: str = Field(description="hex like #3a3a3a; muted, mid-tone (not near-black)")
    hair: Hair
    prop: Optional[str] = Field(None, description=f"one of {BASE_PROPS}, a new_props name, or null")
    emotion: Emotion
    action: Action


class SceneOut(BaseModel):
    beat: Beat
    narration: str = Field(description="The exact words spoken in this scene (5-16 words), conversational, may contain [beat] or [pause] cues")
    type: Literal["3d_scene", "2d_insert"]
    # 3D scene fields
    environment: Optional[Environment] = None
    camera: Optional[CameraPreset] = None
    # Dynamic scene direction fields (applied to both 3D and 2D scenes)
    emotion: Optional[Emotion] = Field(None, description="Dominant scene emotion for face decal & pacing")
    energy: float = Field(0.5, ge=0.0, le=1.0, description="0.0 calm to 1.0 high energy")
    camera_preset: Optional[CameraPreset] = Field(None, description="Do NOT repeat on two consecutive scenes")
    character_action: Optional[CharacterAction] = Field(None, description="Do NOT repeat on two consecutive scenes")
    insert_type: InsertType = Field("none", description="Contextual insert type for this beat")
    lighting_mood: Optional[LightingMood] = Field(None, description="Lighting mood & color temperature")
    sfx_cues: list[SfxCueOut] = Field(default_factory=list, description="Contextual SFX from assets/sfx/")
    characters: Optional[list[Character]] = None
    location_tag: Optional[str] = Field(None, description="CAPS 'CITY, YEAR', only if this scene's own event happened in exactly that city and year; otherwise null")
    # 2D insert fields (flat, so structured output stays simple; filled per template)
    template: Optional[Template] = None
    setlist_title: Optional[str] = None
    setlist_items: Optional[list[str]] = None
    setlist_kind: Optional[Literal["songs", "note"]] = Field(
        None, description='"songs" = every item is a song title; "note" = contract, agreement, memo, checklist or any other list'
    )
    cross_out_index: Optional[int] = None
    chart_title: Optional[str] = None
    chart_rank: Optional[int] = None
    chart_song: Optional[str] = None
    chart_artist: Optional[str] = None
    tally_style: Optional[Literal["tally", "rolling"]] = None
    tally_label: Optional[str] = Field(None, description="wrap the key word in *asterisks* for gold")
    tally_count: Optional[int] = None
    tally_tag: Optional[str] = None
    tally_suffix: Optional[str] = None
    polaroid_caption: Optional[str] = Field(None, description="The emotional comment-bait question")
    polaroid_cta: Optional[str] = None


class NewProp(BaseModel):
    name: str = Field(description="snake_case")
    sculta: str = Field(description="Sculta-Pipe source following the conventions")


class YouTubeMeta(BaseModel):
    title: str = Field(description="Click-worthy YouTube title, <= 100 characters")
    description: str = Field(description="YouTube description (include chapter markers for long-form)")
    tags: list[str] = Field(default_factory=list, description="5-15 relevant search tags")
    thumbnail_concept: str = Field(default="", description="Brief visual concept for the custom thumbnail")
    thumbnail_text: str = Field(default="", description="2-4 bold words for the thumbnail overlay")


class ChapterOut(BaseModel):
    title: str = Field(description="Short chapter title")
    start_scene_index: int = Field(description="1-based scene index where this chapter starts")
    summary: str = Field(default="", description="1-sentence summary of the chapter")


class ShortExtractOut(BaseModel):
    title: str = Field(description="Hook title in CAPS")
    title_accent: str = Field(default="", description="Short handwritten accent")
    hook_reason: str = Field(default="", description="Why this 30-55s segment has high retention")
    start_scene_index: int = Field(description="1-based start scene index in the master script")
    end_scene_index: int = Field(description="1-based end scene index in the master script")
    youtube: YouTubeMeta


class StoryboardOut(BaseModel):
    title: str = Field(description="Hook header word(s) in CAPS, e.g. 'CREEP'")
    title_accent: str = Field(description="Short handwritten accent, e.g. 'explained'")
    song_title: Optional[str] = Field(None, description="Exact title of the ONE song this story is about; null if it isn't about one song")
    song_artist: Optional[str] = Field(None, description="Artist of the recording the story is about (the original, not a cover, unless the cover IS the story)")
    scenes: list[SceneOut]
    new_props: list[NewProp] = Field(default_factory=list)
    youtube: Optional[YouTubeMeta] = None


class LongFormStoryboardOut(StoryboardOut):
    chapters: list[ChapterOut] = Field(default_factory=list, description="4-7 chapters structuring the 5-10 min master script")
    shorts: list[ShortExtractOut] = Field(default_factory=list, description="2-3 high-retention 30-55s Shorts extracted from the master script")


# ---------------------------------------------------------------- prompt
SYSTEM = """You are the writer-director of 55-second vertical storytelling shorts about music and history,
told like a friend leaning in with a story they can't believe is true. Warm, close, a little wry. Not hyped.

VOICEOVER (the concatenated `narration` of all scenes):
- 165-180 words total (the narrator speaks about 3.2 words a second). It is SPOKEN. Write for the ear, not the page.
- Contractions everywhere: didn't, wasn't, couldn't, he'd, that's.
- Mix very short punches ("He hated it." "Then he snapped.") with longer lines that build.
- Plain, physical verbs. Say what people did, wanted and felt. Put us in the room.
- Talk to the viewer now and then: "Here's the thing.", "Guess what happened next."
- Every scene makes you need the next one. Hold the twist back until it lands.
- Never sound like an encyclopedia, press release or essay. Banned: "record their new potential tracks",
  "disrupt the delicate flow", "absolute, deliberate force", "went on to", "would later become",
  "was met with", "iconic", "legendary", "masterpiece", "commercial success", "critical acclaim", "testament to".
  STIFF: "The guitarist disliked the composition and attempted to disrupt the recording."
  SPOKEN: "He couldn't stand it. [beat] So he tried to wreck it."
- PAUSE CUES: put [beat] (short) or [pause] (longer) in the narration where a storyteller would stop. They are
  silent and never shown. Use 4-7 in total, always after a finished sentence: one after the hook, a [pause]
  right before the twist, and around the best punch lines. Never two in a row, never inside a sentence.
- Strict 5-beat arc, in order, labelled with `beat`:
  1 hook (0-4s): the strangest true thing about this story, in one or two short sentences.
  2 setup (4-18s): who they were and what they wanted.
  3 conflict (18-34s): it goes wrong.
  4 breakout (34-48s): the twist that changed everything. Its first sentence is the moment itself.
  5 irony_cta (48-58s): the irony, then a question people will want to answer in the comments.
- FACTS: only use well-documented facts. Never invent quotes, chart positions, numbers, dates or
  places. If unsure of a figure, leave it out or phrase it without the number. Vivid never means made up:
  no invented dialogue, reactions, gestures or scenes. Get the energy from rhythm and word choice.

VISUALS (one scene per narration chunk):
- Each scene's narration is 5-16 words (about 2-6 seconds of speech). 12-16 scenes total.
- Visual reset rule: alternate `3d_scene` and `2d_insert`; never 3 scenes of the same type in a row.
- Dynamic direction rule: for EVERY scene, set `emotion`, `energy` (0.0-1.0), `camera_preset`, `character_action`, `insert_type`, `lighting_mood`, and contextual `sfx_cues` (from chalk_ticks, counter_ticks, ding, marker_scribble, paper_slide, pop, shutter). NEVER use the same `camera_preset` or `character_action` on two consecutive scenes.
- Scene 1 is a 3d_scene. The LAST scene is a 2d_insert `polaroid_outro` whose polaroid_caption is the
  comment-bait question and polaroid_cta is like "FOLLOW FOR THE NEXT SONG".
- 3d_scene: minimalist peg-doll characters (1-3). Use `nameplate` for a real person the first time they appear.
  location_tag ("CITY, YEAR") is a factual claim shown on screen. Set it only when the event in THIS scene's
  narration happened in exactly that city and that year, and you are sure of both. Otherwise use null; most
  scenes should have none. Never carry a tag over from another part of the story: a guitar take in a recording
  studio is not "SAN FRANCISCO, 1993" because a San Francisco radio station broke the song later. Never tag
  scenes about feelings, sound, legacy or meaning. Props: acoustic_guitar, mic_stand, or null.
- 2d_insert templates (fill ONLY that template's fields):
  * taped_setlist: a taped paper list: setlist_title, setlist_items (3-5 CAPS), cross_out_index, setlist_kind:
      "songs" = a real, documented setlist or track list; every item is a song title. Never invent one
      (no "proposed songs", no made-up playlists). If you can't name a documented list, use a "note".
      "note" = a contract, agreement, memo or checklist. Its items only restate facts spoken in the narration.
      Never give a note a song-list title (SETLIST, SONGS, TRACKLIST, PLAYLIST), and never put song titles in
      a contract or agreement.
  * chart_card: chart_title (e.g. "SINGLES CHART 1992"), chart_rank, chart_song, chart_artist
  * tally_counter: tally_style "tally" (tally_count <= 30, tally_label, optional tally_tag place) or
    "rolling" (big number like 1000000000, tally_suffix e.g. "views on YouTube", tally_label may be "")
  * polaroid_outro: polaroid_caption, polaroid_cta
- Only invent a new prop (new_props) if the story truly needs an object that isn't available.
  Its Sculta source must follow: Z-up, metres, front faces -Y, origin = floor contact point, named
  materials via mat("name", color=(r,g,b)), each part a separate named line, under 3000 triangles,
  primitives box/cyl/sphere/cone/torus with | move(x,y,z) | rot(deg,deg,deg). cyl/box are centred on their origin.
"""


_subject = ""  # exact subject from the queue ("Artist - Song"); the topic alone can be ambiguous


def build_prompt(topic: str, problems: list[str] | None = None, previous: str | None = None) -> str:
    p = f"Topic: {topic}\n"
    if _subject:
        p += (f"This story is about: {_subject}\nThat is the only correct story. The topic line is just a teaser; do not "
              "guess a different artist or song. Name the artist and the song out loud within the first three scenes.\n")
    p += "\nWrite the storyboard."
    if problems:
        p += (
            "\n\nYour previous storyboard had these problems. Fix ALL of them and return the full corrected storyboard:\n- "
            + "\n- ".join(problems)
            + f"\n\nPrevious storyboard:\n{previous}"
        )
    return p


# ---------------------------------------------------------------- Gemini call with key/model fallback
class AllKeysExhausted(RuntimeError):
    pass


class TimeBudgetExceeded(AllKeysExhausted):
    """Out of time rather than out of quota; optional steps treat both the same way."""


_deadline: float | None = None
# Google Search grounding has never been allowed on the free keys and costs ~20-40 s to be refused, so it is
# opt-in (GOOGLE_SEARCH_CHECK=1). Set False after the first refusal in a run.
_search_grounding_ok = os.environ.get("GOOGLE_SEARCH_CHECK", "0") == "1"


_missing_models: set[str] = set()
_failed_models: dict[str, float] = {}


def _start_budget(seconds: float) -> None:
    global _deadline
    _deadline = time.monotonic() + seconds


def _left() -> float:
    return float("inf") if _deadline is None else _deadline - time.monotonic()


def _bounded(fn, seconds: float):
    """Run fn() but stop waiting after `seconds`, whatever the HTTP client's own timeouts and retries do."""
    box: dict = {}

    def work() -> None:
        try:
            box["value"] = fn()
        except BaseException as e:  # noqa: BLE001 - re-raised in the caller
            box["error"] = e

    th = threading.Thread(target=work, daemon=True)
    th.start()
    th.join(seconds)
    if th.is_alive():
        raise TimeoutError(f"timed out after {seconds:.0f}s")
    if "error" in box:
        raise box["error"]
    return box["value"]


def _keys() -> list[str]:
    raw = os.environ.get("GEMINI_API_KEYS") or os.environ.get("GEMINI_API_KEY") or ""
    keys = [k.strip() for k in raw.split(",") if k.strip()]
    if not keys:
        raise RuntimeError("Set GEMINI_API_KEYS in .env (comma-separated)")
    return keys


def _models() -> list[str]:
    primary = os.environ.get("GEMINI_MODEL", "gemini-3.5-flash").strip()
    fallbacks = os.environ.get("GEMINI_FALLBACK_MODELS", DEFAULT_FALLBACK_MODELS)
    out: list[str] = []
    for m in [primary, *fallbacks.split(",")]:
        m = m.strip()
        if m and m not in out:
            out.append(m)
    return out


def _status(e: Exception) -> int | None:
    code = getattr(e, "code", None) or getattr(e, "status_code", None)
    if isinstance(code, int):
        return code
    m = re.match(r"\s*(\d{3})\b", str(e))
    return int(m.group(1)) if m else None


def storyboard_config() -> types.GenerateContentConfig:
    return types.GenerateContentConfig(
        system_instruction=SYSTEM,
        response_mime_type="application/json",
        response_schema=StoryboardOut,
        temperature=0.8,
    )


def _call_openai_compat(prompt: str, config: types.GenerateContentConfig, base_url: str, api_key: str, model: str) -> tuple[str, str]:
    """Call OpenAI-compatible endpoints (DeepSeek or local Ollama) with JSON schema guidance."""
    from openai import OpenAI

    client = OpenAI(base_url=base_url, api_key=api_key, timeout=REQUEST_TIMEOUT_S)
    sys_msg = (config.system_instruction or SYSTEM) + "\nReturn ONLY valid JSON matching the requested storyboard schema."
    resp = client.chat.completions.create(
        model=model,
        messages=[{"role": "system", "content": sys_msg}, {"role": "user", "content": prompt}],
        response_format={"type": "json_object"},
        temperature=0.7,
    )
    txt = resp.choices[0].message.content or ""
    if not txt:
        raise RuntimeError(f"Empty response from {model}")
    return txt, model


def call_gemini(prompt: str, log=print, config: types.GenerateContentConfig | None = None, raw: list | None = None,
                max_s: float | None = None) -> tuple[str, str]:
    """Return (text, model_used). Routes to LLM_PROVIDER (gemini | deepseek | ollama); rotates Gemini keys."""
    config = config or storyboard_config()
    provider = os.environ.get("LLM_PROVIDER", "gemini").strip().lower()
    if provider == "ollama":
        base = os.environ.get("OLLAMA_BASE_URL", "http://127.0.0.1:11434/v1")
        model = os.environ.get("OLLAMA_MODEL", "qwen2.5:7b")
        return _call_openai_compat(prompt, config, base, "ollama", model)
    if provider == "deepseek":
        dk = os.environ.get("DEEPSEEK_API_KEY", "").strip()
        if not dk:
            raise RuntimeError("LLM_PROVIDER=deepseek requires DEEPSEEK_API_KEY in .env")
        base = os.environ.get("DEEPSEEK_BASE_URL", "https://api.deepseek.com")
        model = os.environ.get("DEEPSEEK_MODEL", "deepseek-chat")
        return _call_openai_compat(prompt, config, base, dk, model)

    keys = _keys()
    errors: list[str] = []
    stop_at = time.monotonic() + min(_left(), max_s or float("inf"))
    # models that failed on every key earlier in this run go last (and unavailable ones are skipped)
    order = sorted((m for m in _models() if m not in _missing_models), key=lambda m: _failed_models.get(m, 0))
    for model in order:
        model_missing = False
        for i, key in enumerate(keys):
            # keep a reference (an inline client is GC'd mid-request); hard timeout so a stalled
            # connection rotates to the next key instead of hanging the pipeline
            wait = min(REQUEST_TIMEOUT_S, stop_at - time.monotonic())
            if wait < 12:  # Gemini rejects deadlines under 10 s
                raise TimeBudgetExceeded("no time left for another Gemini call" + ("; last: " + errors[-1] if errors else ""))
            client = genai.Client(api_key=key, http_options=types.HttpOptions(timeout=int(wait * 1000)))
            try:
                resp = _bounded(lambda: client.models.generate_content(model=model, contents=prompt, config=config), wait + 2)
                if not resp.text:
                    raise RuntimeError("empty response")
                if raw is not None:
                    raw.append(resp)  # lets callers read grounding metadata (sources)
                return resp.text, model
            except Exception as e:  # noqa: BLE001
                code = _status(e)
                msg = str(e).replace(key, "<key>")[:160]
                errors.append(f"{model} key[{i}]: {msg}")
                if code == 404:
                    log(f"  model {model} unavailable -> next model")
                    model_missing = True
                    _missing_models.add(model)
                    break
                timed_out = "timeout" in type(e).__name__.lower() or "timed out" in msg.lower()
                if code in (429, 500, 502, 503, 504) or "RESOURCE_EXHAUSTED" in msg or timed_out:
                    log(f"  key[{i}] on {model}: {'timed out' if timed_out else code or 'quota'} -> rotating key")
                    time.sleep(1.5)
                    continue
                raise  # auth/schema errors: fail loudly, don't burn other keys
        if not model_missing:
            # every key hit quota on a model that exists; still try the next model (separate quota)
            log(f"  all keys exhausted on {model} -> next model")
            _failed_models[model] = time.monotonic()
    raise AllKeysExhausted("All Gemini keys/models failed:\n  " + "\n  ".join(errors))


# ---------------------------------------------------------------- validation + conversion
_CUE = re.compile(r"\s*\[(?:beat|pause)\]\s*", re.I)
_CONTRACTION = re.compile(r"\b\w+(?:n['’]t|['’](?:d|ll|re|ve|m)|(?:it|that|here|there|what|who|he|she|let)['’]s)\b", re.I)
_STIFF = re.compile(r"potential tracks|delicate flow|deliberate force|went on to|would later become|was met with|\biconic\b|"
                    r"\blegendary\b|masterpiece|commercial success|critical acclaim|testament to", re.I)


def strip_cues(text: str) -> str:
    """Narration as shown, checked and counted: without the [beat]/[pause] cues only Stage 2 needs."""
    return " ".join(_CUE.sub(" ", text).split())


def words_in(text: str) -> int:
    return len(re.findall(r"[A-Za-z0-9][A-Za-z0-9'’\-]*", text))


def names_subject(sb: StoryboardOut, subject: str) -> bool:
    """Does the script mention the queue's subject at all? Catches a model telling some other story."""
    words = {w for w in re.findall(r"[a-z0-9]+", subject.lower()) if len(w) >= 4 and w not in ("with", "from", "records", "song", "audition")}
    text = " ".join([*(strip_cues(s.narration) for s in sb.scenes), *(c.nameplate or "" for s in sb.scenes for c in s.characters or [])])
    return not words or bool(words & set(re.findall(r"[a-z0-9]+", text.lower())))


def validate(sb: StoryboardOut) -> list[str]:
    problems: list[str] = []
    if _subject and not names_subject(sb, _subject):
        problems.append(f"WRONG STORY: this must be about {_subject}, and must say so out loud. Start over with the right story.")
    total = sum(words_in(strip_cues(s.narration)) for s in sb.scenes)
    if not 155 <= total <= 190:
        problems.append(f"Voiceover is {total} words; it must be 165-180.")
    speech = " ".join(s.narration for s in sb.scenes)
    cues = len(_CUE.findall(speech))
    if not 3 <= cues <= 8:
        problems.append(f"There are {cues} [beat]/[pause] cues; use 4-7, after finished sentences, with a [pause] right before the twist.")
    if len(_CONTRACTION.findall(speech)) < 4:
        problems.append("It reads like an essay: use contractions (didn't, wasn't, he'd) and short spoken sentences throughout.")
    stiff = sorted({m.lower() for m in _STIFF.findall(speech)})
    if stiff:
        problems.append(f"Replace stiff or cliched phrasing with plain spoken words: {stiff}")
    beats = [s.beat for s in sb.scenes]
    seen = [b for i, b in enumerate(beats) if i == 0 or beats[i - 1] != b]
    if seen != BEAT_ORDER:
        problems.append(f"Beats must appear once each, in order {BEAT_ORDER}; got {seen}.")
    if sb.scenes and sb.scenes[0].type != "3d_scene":
        problems.append("Scene 1 must be a 3d_scene.")
    if not sb.scenes or sb.scenes[-1].template != "polaroid_outro":
        problems.append("The last scene must be a polaroid_outro 2d_insert.")
    run = 1
    for a, b in zip(sb.scenes, sb.scenes[1:]):
        run = run + 1 if a.type == b.type else 1
        if run >= 3:
            problems.append("Visual reset rule broken: 3+ consecutive scenes of the same type.")
            break
    prop_names = set(BASE_PROPS) | {p.name for p in sb.new_props}
    for i, s in enumerate(sb.scenes, 1):
        n = words_in(strip_cues(s.narration))
        if not 3 <= n <= 18:
            problems.append(f"Scene {i} narration has {n} words (needs 5-16).")
        if s.type == "3d_scene" and not s.characters:
            problems.append(f"Scene {i} is a 3d_scene with no characters.")
        if s.type == "2d_insert" and not s.template:
            problems.append(f"Scene {i} is a 2d_insert with no template.")
        for c in s.characters or []:
            if c.prop and c.prop not in prop_names:
                problems.append(f"Scene {i} uses unknown prop '{c.prop}' (use {sorted(prop_names)} or null).")
        t = s.template
        if t == "taped_setlist" and not s.setlist_items:
            problems.append(f"Scene {i} taped_setlist needs setlist_items.")
        if t == "chart_card" and not (s.chart_rank and s.chart_song):
            problems.append(f"Scene {i} chart_card needs chart_rank and chart_song.")
        if t == "tally_counter" and s.tally_count is None:
            problems.append(f"Scene {i} tally_counter needs tally_count.")
        if t == "polaroid_outro" and not s.polaroid_caption:
            problems.append(f"Scene {i} polaroid_outro needs polaroid_caption.")
    return problems


def _hex(c: str) -> str:
    return c if re.fullmatch(r"#[0-9a-fA-F]{6}", c or "") else "#3a3a3a"


def to_storyboard(sb: StoryboardOut, topic: str, model: str) -> dict:
    """Convert the LLM output into the storyboard contract Stage 3/4 consume."""
    scenes = []
    first_3d_id = None
    for i, s in enumerate(sb.scenes, 1):
        sid = f"scene_{i:02d}"
        base = {
            "id": sid,
            "beat": s.beat,
            "narration": strip_cues(s.narration),
            "speech": " ".join(s.narration.split()),
            "type": s.type,
            "emotion": s.emotion,
            "energy": s.energy,
            "camera_preset": s.camera_preset or s.camera,
            "character_action": s.character_action,
            "insert_type": s.insert_type,
            "lighting_mood": s.lighting_mood,
            "sfx_cues": [c.model_dump() for c in (s.sfx_cues or [])],
        }
        if i == 1:
            base["title_overlay"] = {"text": sb.title.upper(), "accent": sb.title_accent}
        if s.type == "3d_scene":
            first_3d_id = first_3d_id or sid
            base.update(
                environment=s.environment or "dim_studio",
                camera={"preset": s.camera or "slow_push_in", "target": "character_1"},
                location_tag=s.location_tag,
                characters=[
                    {
                        "id": f"character_{j}",
                        "nameplate": c.nameplate,
                        "shirt_color": _hex(c.shirt_color),
                        "hair_glb": f"assets/glb/{c.hair}.glb",
                        "prop_glb": f"assets/glb/{c.prop}.glb" if c.prop else None,
                        "emotion": c.emotion,
                        "action": c.action,
                    }
                    for j, c in enumerate(s.characters or [], 1)
                ],
            )
        else:
            t = s.template
            if t == "taped_setlist":
                title = s.setlist_title or ("NOTES" if s.setlist_kind == "note" else "SETLIST")
                data = {"title": title, "items": s.setlist_items or [], "cross_out_index": s.cross_out_index,
                        "kind": list_kind(title, s.setlist_kind)}
            elif t == "chart_card":
                data = {"title": s.chart_title or "SINGLES CHART", "highlight": {"rank": s.chart_rank, "title": s.chart_song, "artist": s.chart_artist}, "accent": "circle"}
            elif t == "tally_counter":
                data = {"style": s.tally_style or "tally", "label": s.tally_label or "", "count": s.tally_count or 0}
                if s.tally_tag:
                    data["tag"] = s.tally_tag
                if s.tally_suffix:
                    data["suffix"] = s.tally_suffix
            else:  # polaroid_outro
                data = {"caption": s.polaroid_caption, "cta": s.polaroid_cta or "FOLLOW FOR MORE", "photo_scene_id": first_3d_id}
            base.update(template=t, data=data)
        scenes.append(base)
    return {
        "topic": topic,
        "model": model,
        "word_count": sum(words_in(s["narration"]) for s in scenes),
        "scenes": scenes,
        "new_props": [p.model_dump() for p in sb.new_props],
        "song": {"title": sb.song_title, "artist": sb.song_artist} if sb.song_title and sb.song_artist else None,
    }


# ---------------------------------------------------------------- grounded fact-check
FACT_SYSTEM = """You are a strict music-history fact-checker. Use Google Search for every claim.
For each claim decide:
  "supported"     - reliable sources confirm the specific details,
  "contradicted"  - reliable sources say otherwise,
  "unverifiable"  - you could not find a reliable source for the specific detail.
Judge the concrete details: numbers, chart names and positions, dates, places, names, who did what.
Storytelling tone ("haunting", "exploded", "quietly faded") is fine if the underlying fact holds.
Return ONLY a JSON array, no prose:
[{"id": "c1", "verdict": "supported|contradicted|unverifiable", "note": "short reason", "correction": "accurate fact if known, else null"}]"""

_SENT = re.compile(r"(?<=[.!?])(?<!\b[A-Z]\.)\s+")  # not after an initial ("Paul Q. Kolderie")


_DOC_TITLE = re.compile(
    r"\b(CONTRACTS?|AGREEMENTS?|DEALS?|TERMS|CLAUSES?|RIGHTS|ROYALT(?:Y|IES)|LICEN[CS]E|MEMOS?|NOTES?|LETTERS?|"
    r"TELEGRAMS?|INVOICES?|RECEIPTS?|CHECKLIST|TO[- ]DO|DEMANDS?|RULES?|REASONS?)\b", re.I)
_SONG_TITLE = re.compile(r"\b(SONGS?|SET ?LISTS?|TRACK ?LISTS?|TRACKS?|PLAYLISTS?|SINGLES|B-SIDES?|SIDE (?:A|B|ONE|TWO))\b", re.I)


def list_kind(title: str | None, declared: str | None = None) -> str:
    """'note' (document prop) or 'songs' for a taped_setlist. The visible title outranks the LLM's own
    label, so a contract is never read as a setlist and a setlist can't skip checking by calling itself
    a note. Anything unclear counts as songs, i.e. it gets checked."""
    if _DOC_TITLE.search(title or ""):
        return "note"
    if _SONG_TITLE.search(title or ""):
        return "songs"
    return declared if declared in ("songs", "note") else "songs"


def song_list_claim(title: str | None, items: list[str], declared: str | None = None) -> str | None:
    """Claim text for a real song list; None for document notes, whose facts are checked via the narration."""
    if not items or list_kind(title, declared) == "note":
        return None
    return f'An on-screen song list titled "{title or "SETLIST"}" includes: {", ".join(items)}. (A partial list is fine.)'


def build_claims(sb: StoryboardOut) -> list[dict]:
    """Every checkable statement, tagged with its scene and kind."""
    claims: list[dict] = []

    def add(scene: int, kind: str, text: str) -> None:
        claims.append({"id": f"c{len(claims) + 1}", "scene": scene, "kind": kind, "text": text})

    for i, s in enumerate(sb.scenes, 1):
        for sentence in _SENT.split(strip_cues(s.narration)):
            if sentence and not sentence.endswith("?") and words_in(sentence) >= 4:  # skip the closing question and fragments like "Ever."
                add(i, "narration", sentence)
        if s.location_tag:
            add(i, "tag", f'The events narrated here ("{strip_cues(s.narration)}") took place at: {s.location_tag}')
        t = s.template
        if t == "chart_card" and s.chart_rank:
            add(i, "insert", f'"{s.chart_song}" by {s.chart_artist or "the artist"} was at #{s.chart_rank} on the chart "{s.chart_title}".')
        elif t == "tally_counter" and s.tally_count is not None:
            label = (s.tally_label or "").replace("*", "")
            if s.tally_style == "rolling":
                add(i, "insert", f"{s.tally_count:,} {s.tally_suffix or ''} ({label}).".strip())
            else:
                add(i, "insert", f'Count of "{label}": {s.tally_count}' + (f" (at {s.tally_tag})" if s.tally_tag else "") + ".")
        elif t == "taped_setlist":
            claim = song_list_claim(s.setlist_title, s.setlist_items or [], s.setlist_kind)
            if claim:
                add(i, "insert", claim)
    return claims


def claims_from_storyboard(storyboard: dict) -> list[dict]:
    """Same claims as build_claims(), but from a saved storyboard.json (used by --recheck)."""
    claims: list[dict] = []

    def add(scene: int, kind: str, text: str) -> None:
        claims.append({"id": f"c{len(claims) + 1}", "scene": scene, "kind": kind, "text": text})

    for i, s in enumerate(storyboard["scenes"], 1):
        for sentence in _SENT.split(s["narration"].strip()):
            if sentence and not sentence.endswith("?") and words_in(sentence) >= 4:  # skip fragments like "Ever."
                add(i, "narration", sentence)
        if s.get("location_tag"):
            add(i, "tag", f'The events narrated here ("{s["narration"]}") took place at: {s["location_tag"]}')
        d, t = s.get("data") or {}, s.get("template")
        if t == "chart_card" and d.get("highlight", {}).get("rank"):
            h = d["highlight"]
            add(i, "insert", f'"{h.get("title")}" by {h.get("artist") or "the artist"} was at #{h["rank"]} on the chart "{d.get("title")}".')
        elif t == "tally_counter" and d.get("count") is not None:
            label = (d.get("label") or "").replace("*", "")
            if d.get("style") == "rolling":
                add(i, "insert", f"{d['count']:,} {d.get('suffix') or ''} ({label}).".strip())
            else:
                add(i, "insert", f'Count of "{label}": {d["count"]}' + (f" (at {d['tag']})" if d.get("tag") else "") + ".")
        elif t == "taped_setlist":
            claim = song_list_claim(d.get("title"), d.get("items") or [], d.get("kind"))
            if claim:
                add(i, "insert", claim)
    return claims


def _parse_verdicts(text: str) -> list[dict]:
    a, b = text.find("["), text.rfind("]")
    if a < 0 or b <= a:
        raise ValueError("fact-check returned no JSON array")
    return json.loads(text[a : b + 1])


# ---- Wikipedia grounding: the $0 fallback when Google Search grounding has no free quota
WIKI_API = "https://en.wikipedia.org/w/api.php"
WIKI_UA = "auto-shorts-factcheck/1.0 (automated music-history fact checker)"
WIKI_FACT_SYSTEM = FACT_SYSTEM.replace(
    "Use Google Search for every claim.",
    "Judge every claim ONLY against the Wikipedia excerpts provided. If the excerpts do not state the "
    "specific detail, the verdict is \"unverifiable\" - never fill gaps from memory.",
)


def _wiki_get(params: dict) -> dict:
    import urllib.parse
    import urllib.request

    import urllib.error

    url = WIKI_API + "?" + urllib.parse.urlencode({**params, "format": "json", "formatversion": 2})
    for attempt in range(3):
        req = urllib.request.Request(url, headers={"User-Agent": WIKI_UA})
        try:
            with urllib.request.urlopen(req, timeout=15) as r:
                time.sleep(0.3)  # be polite: Wikimedia throttles bursty clients
                return json.loads(r.read())
        except urllib.error.HTTPError as e:
            if e.code not in (429, 503) or attempt == 2:
                raise
            wait = e.headers.get("Retry-After")
            time.sleep(min(float(wait), 6) if wait and wait.replace(".", "", 1).isdigit() else 2 * 2 ** attempt)
    raise RuntimeError("unreachable")


def wiki_context(queries: list[str], max_pages: int = 5, per_page: int = 40000,
                 max_s: float = 45) -> tuple[str, list[str]]:
    """Fetch plain-text Wikipedia articles: the top search hit for each query, in order."""
    t0 = time.monotonic()
    titles: list[str] = []
    for q in queries:
        if titles and time.monotonic() - t0 > max_s / 2:  # keep half the time for the articles themselves
            break
        try:
            r = _wiki_get({"action": "query", "list": "search", "srsearch": q, "srlimit": 1})
        except Exception:  # noqa: BLE001 - a failed search just means less context
            continue
        hits = (r.get("query") or {}).get("search") if isinstance(r, dict) else None
        for h in hits if isinstance(hits, list) else []:  # tolerate unexpected response shapes
            title = h.get("title") if isinstance(h, dict) else None
            if title and title not in titles:
                titles.append(title)
        if len(titles) >= max_pages:
            break
    parts, urls = [], []
    for title in titles[:max_pages]:
        if time.monotonic() - t0 > max_s:
            break
        try:
            r = _wiki_get({"action": "query", "prop": "extracts", "explaintext": 1, "redirects": 1, "titles": title})
        except Exception:  # noqa: BLE001
            continue
        pages = (r.get("query") or {}).get("pages") if isinstance(r, dict) else None
        for pg in pages if isinstance(pages, list) else []:
            if isinstance(pg, dict) and pg.get("extract"):
                parts.append(f"=== Wikipedia: {pg['title']} ===\n{pg['extract'][:per_page]}")
                urls.append("https://en.wikipedia.org/wiki/" + pg["title"].replace(" ", "_"))
    return "\n\n".join(parts), urls


def check_claims(claims: list[dict], topic: str, queries: list[str] | None = None, log=print) -> dict:
    """Verify claims: Google Search grounding first; if that has no quota, Wikipedia-grounded."""
    if not claims:
        return {"checked": 0, "issues": [], "sources": [], "method": "none"}
    listing = "\n".join(f'{c["id"]}: {c["text"]}' for c in claims)
    global _search_grounding_ok
    raw: list = []
    sources: list[str] = []
    try:
        if not _search_grounding_ok:
            raise AllKeysExhausted("search grounding is off or was refused")
        cfg = types.GenerateContentConfig(system_instruction=FACT_SYSTEM, tools=[types.Tool(google_search=types.GoogleSearch())], temperature=0.1)
        text, model = call_gemini(f"Topic: {topic}\n\nClaims to check:\n{listing}", log, config=cfg, raw=raw, max_s=40)
        method = "google_search"
        try:
            for ch in raw[-1].candidates[0].grounding_metadata.grounding_chunks or []:
                if ch.web and ch.web.uri and ch.web.uri not in sources:
                    sources.append(ch.web.uri)
        except (AttributeError, IndexError, TypeError):
            pass
    except AllKeysExhausted:
        if _search_grounding_ok:
            log("  Google Search grounding has no quota -> checking against Wikipedia instead")
            _search_grounding_ok = False
        # specific queries (subject, people, songs) first: a hook-style topic is a poor search query
        context, sources = wiki_context([*(queries or []), topic])
        if not context:
            raise
        cfg = types.GenerateContentConfig(system_instruction=WIKI_FACT_SYSTEM, response_mime_type="application/json", temperature=0.1)
        text, model = call_gemini(f"Topic: {topic}\n\nSOURCE EXCERPTS:\n{context}\n\nClaims to check:\n{listing}", log, config=cfg)
        method = "wikipedia"
    verdicts = {v.get("id"): v for v in _parse_verdicts(text)}
    issues = []
    for c in claims:
        v = verdicts.get(c["id"], {"verdict": "unverifiable", "note": "not returned by checker"})
        if v.get("verdict") != "supported":
            issues.append({**c, "verdict": v.get("verdict"), "note": v.get("note"), "correction": v.get("correction")})
    log(f"  fact-check ({method}, {model}): {len(claims)} claims, {len(issues)} not supported, {len(sources)} sources")
    return {"checked": len(claims), "issues": issues, "sources": sources[:20], "model": model, "method": method}


def subject_queries(subject: str | None) -> list[str]:
    """'Guns N' Roses - Sweet Child O' Mine' -> song article first, then the artist."""
    subject = (subject or "").strip()
    if not subject:
        return []
    for sep in (" - ", " – ", ": "):
        if sep in subject:
            artist, work = (p.strip() for p in subject.split(sep, 1))
            return [f"{work} {artist} song", artist]
    return [subject]


def _queries_from_storyboard(storyboard: dict) -> list[str]:
    """Wikipedia searches: the topic's subject first, then named people and charted songs."""
    q: list[str] = subject_queries(storyboard.get("subject"))
    for s in storyboard["scenes"]:
        for c in s.get("characters") or []:
            if c.get("nameplate"):
                q.append(c["nameplate"].title())
        h = (s.get("data") or {}).get("highlight") or {}
        if h.get("title"):
            q.append(f'{h["title"]} {h.get("artist") or ""} song'.strip())
    return list(dict.fromkeys(q))[:5]


def fact_check(sb: StoryboardOut, topic: str, log=print, subject: str = "") -> dict:
    queries = list(dict.fromkeys(
        subject_queries(subject)
        + [c.nameplate.title() for s in sb.scenes for c in (s.characters or []) if c.nameplate]
        + [f"{s.chart_song} {s.chart_artist or ''} song".strip() for s in sb.scenes if s.chart_song]
    ))[:5]
    return check_claims(build_claims(sb), topic, queries, log)


def recheck_storyboard(path: Path, log=print) -> dict:
    """Re-run the fact-check on a saved storyboard (e.g. one flagged 'unavailable' for quota).
    It only flags; rewriting would change the narration and need Stages 2 and 4 again."""
    sb = json.loads(path.read_text("utf-8"))
    report = check_claims(claims_from_storyboard(sb), sb.get("topic") or "", _queries_from_storyboard(sb), log)
    for x in report["issues"]:
        if x["kind"] == "tag":
            sb["scenes"][x["scene"] - 1]["location_tag"] = None
    remaining = [x for x in report["issues"] if x["kind"] != "tag"]
    sb["fact_check"] = {"enabled": True, "status": "done", "rounds": 1, "method": report["method"], "checked": report["checked"],
                        "issues": remaining, "sources": report["sources"], "rechecked": True}
    sb["needs_review"] = bool(remaining)
    path.write_text(json.dumps(sb, indent=2, ensure_ascii=False) + "\n", "utf-8")
    return sb["fact_check"]


def fact_problems(issues: list[dict]) -> list[str]:
    out = []
    for x in issues:
        fix = f"Accurate fact: {x['correction']}" if x.get("correction") else "Remove this detail or rephrase without it; do not guess."
        out.append(f"FACT CHECK - scene {x['scene']} ({x['kind']}): \"{x['text']}\" is {x['verdict']} ({x.get('note')}). {fix}")
    return out


# ---------------------------------------------------------------- orchestration
def _generate_valid(topic: str, log, extra_problems: list[str] | None = None, previous: str | None = None) -> tuple[StoryboardOut, str, str]:
    text, model = call_gemini(build_prompt(topic, extra_problems, previous), log)
    sb = StoryboardOut.model_validate_json(text)
    problems = validate(sb)
    if problems:
        log(f"  storyboard needs repair ({len(problems)} issues): {problems[:3]}")
        # Hard failures only; soft drift (e.g. 152 words) is tolerated by the downstream stages.
        is_hard = lambda p: "WRONG STORY" in p or "polaroid" in p or "no characters" in p or "no template" in p  # noqa: E731
        try:
            text2, model2 = call_gemini(build_prompt(topic, problems + (extra_problems or []), text), log)
            sb, text, model = StoryboardOut.model_validate_json(text2), text2, model2
        except (AllKeysExhausted, ValueError) as e:
            if any(is_hard(p) for p in problems):
                raise
            log(f"  repair unavailable ({type(e).__name__}); keeping the draft")
        problems = validate(sb)
        if problems:
            if any(is_hard(p) for p in problems):
                raise RuntimeError("Storyboard still invalid after repair:\n- " + "\n- ".join(problems))
            log(f"  accepted with minor issues: {problems}")
    return sb, text, model


def generate_storyboard(topic: str, out_path: Path = BUILD / "storyboard.json", log=print, subject: str | None = None) -> Path:
    BUILD.mkdir(parents=True, exist_ok=True)
    # the queue knows the exact subject ("Artist - Song"); it makes the Wikipedia check far more precise
    subject = (subject if subject is not None else os.environ.get("TOPIC_SUBJECT", "")).strip()
    global _subject
    _subject = subject
    _start_budget(SCRIPT_BUDGET_S)
    sb, text, model = _generate_valid(topic, log)
    log(f"  draft ready, {_left():.0f}s of {SCRIPT_BUDGET_S}s left")

    fc: dict = {"enabled": os.environ.get("FACT_CHECK", "1") != "0", "status": "skipped"}
    if fc["enabled"]:
        try:
            report = fact_check(sb, topic, log, subject)
            rounds = 1
            if report["issues"] and _left() < REWRITE_MIN_S:
                log(f"  {len(report['issues'])} unsupported claims but only {_left():.0f}s left: skipping the rewrite, flagging for review")
            elif report["issues"]:
                log("  rewriting with fact-check feedback:\n    " + "\n    ".join(fact_problems(report["issues"])[:6]))
                try:
                    sb2, text2, model2 = _generate_valid(topic, log, fact_problems(report["issues"]), text)
                    report2 = fact_check(sb2, topic, log, subject)
                    sb, text, model, report, rounds = sb2, text2, model2, report2, 2
                except Exception as e:  # noqa: BLE001
                    # quota, time or a bad rewrite: keep the checked first draft and its known issues
                    log(f"  repair round unavailable ({type(e).__name__}); keeping first draft + its issues")
            # Last resort: drop unverified location tags; anything else left is flagged for a human.
            for x in report["issues"]:
                if x["kind"] == "tag":
                    sb.scenes[x["scene"] - 1].location_tag = None
            remaining = [x for x in report["issues"] if x["kind"] != "tag"]
            fc.update(status="done", rounds=rounds, method=report.get("method"), checked=report["checked"], issues=remaining, sources=report["sources"])
        except Exception as e:  # noqa: BLE001
            # Never block the pipeline on the checker (quota, Wikipedia outage, odd responses, bugs),
            # but never let an unchecked script look checked: flag it for a human.
            log(f"  fact-check unavailable ({type(e).__name__}: {str(e)[:120]}); flagging for review")
            fc.update(status="unavailable", error=str(e)[:300], issues=[], checked=0)

    storyboard = to_storyboard(sb, topic, model)
    storyboard["subject"] = subject
    storyboard["fact_check"] = fc
    storyboard["needs_review"] = bool(fc.get("issues")) or fc.get("status") == "unavailable"
    if sb.youtube:
        storyboard["youtube"] = sb.youtube.model_dump()
    out_path.write_text(json.dumps(storyboard, indent=2, ensure_ascii=False) + "\n", "utf-8")
    flag = "  NEEDS REVIEW" if storyboard["needs_review"] else ""
    log(f"  {model}: {len(storyboard['scenes'])} scenes, {storyboard['word_count']} words -> {out_path}{flag}")
    return out_path


LONG_SYSTEM = SYSTEM + """

LONG-FORM MASTER MODE (5-10 minutes, 16:9 landscape):
- Target 750-1200 words total across 30-50 scenes.
- Structure the narrative into 4-7 clear `chapters` (1-based `start_scene_index`).
- Extract 2-3 high-retention `shorts` (each referencing a contiguous 30-55s slice via `start_scene_index` and `end_scene_index`), each with its own `youtube` metadata (`title` <= 100 chars, `description`, `tags`, `thumbnail_concept`, `thumbnail_text`).
- Populate the top-level `youtube` metadata with `title` (<= 100 chars), `description` (including chapter markers), `tags`, `thumbnail_concept`, and `thumbnail_text`.
"""


def generate_long_storyboard(topic: str, out_dir: Path = BUILD, log=print, subject: str | None = None) -> dict[str, Path]:
    """Generate a dual-format package: long-form master script + extracted Shorts + YouTube metadata."""
    out_dir.mkdir(parents=True, exist_ok=True)
    subject = (subject if subject is not None else os.environ.get("TOPIC_SUBJECT", "")).strip()
    global _subject
    _subject = subject
    _start_budget(SCRIPT_BUDGET_S)

    cfg = types.GenerateContentConfig(
        system_instruction=LONG_SYSTEM,
        response_mime_type="application/json",
        response_schema=LongFormStoryboardOut,
        temperature=0.8,
    )
    text, model = call_gemini(build_prompt(topic), log, config=cfg)
    lb = LongFormStoryboardOut.model_validate_json(text)

    long_sb = to_storyboard(lb, topic, model)
    long_sb["subject"] = subject
    long_sb["format"] = "long"
    long_sb["chapters"] = [c.model_dump() for c in lb.chapters]
    long_sb["youtube"] = lb.youtube.model_dump() if lb.youtube else {
        "title": f"{lb.title} - {lb.title_accent}".strip(" -")[:100],
        "description": topic,
        "tags": [],
        "thumbnail_concept": "",
        "thumbnail_text": lb.title[:24],
    }

    long_path = out_dir / "storyboard_long.json"
    long_path.write_text(json.dumps(long_sb, indent=2, ensure_ascii=False) + "\n", "utf-8")

    # Build extracted Shorts storyboards (default to the first extracted slice as storyboard_short.json)
    shorts_meta = []
    for idx, sh in enumerate(lb.shorts[:3], 1):
        s_start = max(0, sh.start_scene_index - 1)
        s_end = min(len(long_sb["scenes"]), sh.end_scene_index)
        slice_scenes = long_sb["scenes"][s_start:s_end]
        if not slice_scenes:
            continue
        short_sb = {
            "topic": topic,
            "subject": subject,
            "format": "short",
            "model": model,
            "title": sh.title,
            "title_accent": sh.title_accent,
            "hook_reason": sh.hook_reason,
            "word_count": sum(words_in(s["narration"]) for s in slice_scenes),
            "scenes": slice_scenes,
            "new_props": [],
            "song": long_sb.get("song"),
            "youtube": sh.youtube.model_dump(),
        }
        sp = out_dir / f"storyboard_short_{idx}.json"
        sp.write_text(json.dumps(short_sb, indent=2, ensure_ascii=False) + "\n", "utf-8")
        shorts_meta.append({"index": idx, "path": str(sp), "youtube": sh.youtube.model_dump()})

    meta_path = out_dir / "metadata.json"
    meta_path.write_text(json.dumps({
        "topic": topic,
        "subject": subject,
        "long": long_sb["youtube"],
        "chapters": long_sb["chapters"],
        "shorts": shorts_meta,
    }, indent=2, ensure_ascii=False) + "\n", "utf-8")

    log(f"  {model}: long-form ({len(long_sb['scenes'])} scenes, {len(lb.chapters)} chapters, {len(shorts_meta)} shorts) -> {long_path}")
    return {"long": long_path, "metadata": meta_path}


def main() -> int:
    ap = argparse.ArgumentParser(description="Stage 1: Gemini storyboard")
    ap.add_argument("topic", nargs="?")
    ap.add_argument("--recheck", metavar="STORYBOARD", help="re-run only the fact-check on a saved storyboard.json")
    ap.add_argument("--format", choices=["short", "long", "dual"], default="short", help="short (default), long, or dual")
    args = ap.parse_args()
    if args.recheck:
        fc = recheck_storyboard(Path(args.recheck))
        print(json.dumps({k: fc[k] for k in ("method", "checked", "sources")} | {"issues": [f"scene {x['scene']}: {x['text']} -> {x['verdict']}: {x.get('note')}" for x in fc["issues"]]}, indent=2, ensure_ascii=False))
        return 0
    if not args.topic:
        ap.error("topic is required (or use --recheck)")
    if args.format in ("long", "dual"):
        generate_long_storyboard(args.topic)
    else:
        generate_storyboard(args.topic)
    return 0


if __name__ == "__main__":
    sys.exit(main())
