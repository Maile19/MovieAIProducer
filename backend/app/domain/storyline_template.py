"""JSON storyline template export + import validation for Blue Screen projects.

Pure helpers shared by the ``storyline-template`` (download) and
``import-storyline`` (upload) blueprint endpoints in ``scenes.py``, and by
the production-package exporter in ``export.py``. This module owns no DB
access: callers pass roster names, act bounds (tuples from
``screenwriter.get_act_bounds``), and cast rows already loaded from the
database, and receive plain dicts.

Canonical schema (single source of truth, mirrored by
``CANONICAL_STORYLINE_JSON_SCHEMA`` below and the TypeScript types in
``frontend/src/lib/storylineImport.ts`` / ``frontend/src/lib/api.ts``):
``movieai_blue_screen_storyline`` at ``template_version`` ``"1.0"`` with
root ``scenes`` (1..N contiguous), ``project`` (incl. ``character_roster``
and ``total_scenes``), ``characters`` (each with ``dialogue_mode``),
``master_blueprint``, ``plant_and_payoff_map``, ``director_sync``,
``anti_loop_markers``, ``strict_non_verbal_lock`` and
``render_pipeline_policy``. A file produced by Export JSON or by the
template download MUST re-import through Import Preview cleanly:
``normalize_storyline_payload`` deterministically unwraps known legacy
envelopes (``data.scenes``, ``storyline.scenes``, ``project.scenes``,
``acts[].scenes`` ...) and derives canonical scene fields from legacy
export fields before ``validate_storyline`` runs, so round-trip fidelity
holds for both fresh and previously-downloaded files.

Import contract (see ``validate_storyline``): scenes must be numbered
contiguously 1..N and required text fields must be non-empty (hard
errors, reported with inspected candidate paths and scene counts).
``characters_present`` entries missing from the project roster are
roster WARNINGS, not hard errors: the names are preserved verbatim so
the user can auto-sync the roster on import or fix the names by
inspecting the exact scenes listed. Soft problems (missing optional
fields, missing or out-of-range acts, casing drift) are repaired with
warnings instead of failing the import.
"""

from __future__ import annotations

import copy
import re
from typing import Any, Iterable

from backend.app.domain.scene_beat_sheet import SceneBeat
from backend.app.domain.screenwriter_v61_content import (
    CANONICAL_QUALITY_ASPECTS,
    V61_NAME,
    V61_SLUG,
    V61_VERSION,
)

TEMPLATE_VERSION = "1.0"
TEMPLATE_KIND = "movieai_blue_screen_storyline"

# Canonical dialogue modes (mirror: frontend/src/lib/storylineImport.ts).
VERBAL_ALLOWED = "VERBAL_ALLOWED"
NON_VERBAL_ONLY = "NON_VERBAL_ONLY"
DIALOGUE_MODES = (VERBAL_ALLOWED, NON_VERBAL_ONLY)

# Characters locked to NON_VERBAL_ONLY whenever present on the roster.
STRICT_NON_VERBAL_LOCK_NAMES = ("Mother", "Ignis", "Umbra", "Cinder")

# Phrases in voice_dna_profile (or narrative_summary) that indicate a
# character cannot speak and must be locked to NON_VERBAL_ONLY.
NON_VERBAL_HINTS = (
    "non-verbal",
    "non verbal",
    "zero spoken words",
    "no spoken dialogue",
    "vocalizations only",
    "mute",
    "silent",
    "chirps",
    "purrs",
    "squeaks",
    "growls",
    "roar",
)

_NON_VERBAL_WORD_BOUNDARY = {"mute", "silent"}


def voice_dna_indicates_non_verbal(
    voice_dna_profile: Any, narrative_summary: Any = None
) -> bool:
    """Return True when Voice DNA or summary indicates zero spoken dialogue."""
    combined = " ".join(
        part for part in (_text(voice_dna_profile).lower(), _text(narrative_summary).lower()) if part
    )
    if not combined:
        return False
    for hint in NON_VERBAL_HINTS:
        if hint in _NON_VERBAL_WORD_BOUNDARY:
            if re.search(rf"\b{re.escape(hint)}\b", combined):
                return True
        elif hint in combined:
            return True
    return False

DEFAULT_RENDER_PIPELINE = "Photorealistic 35mm Film Grain"

# Top-level blocks carried verbatim across export -> import -> re-export.
PRESERVED_BLOCK_KEYS = (
    "master_blueprint",
    "plant_and_payoff_map",
    "director_sync",
    "anti_loop_markers",
    "strict_non_verbal_lock",
    "render_pipeline_policy",
)

CANONICAL_SCENE_FIELDS = (
    "scene_number",
    "act",
    "title",
    "location",
    "time_of_day",
    "characters_present",
    "beat_goal",
    "conflict",
    "plot_summary",
    "transition_out",
)

# Optional per-scene director fields carried verbatim when present on an
# input scene (real 200-scene storylines ship director_sync guidance plus
# director_note / camera_blocking / mood / tags per scene). They ride
# alongside the canonical fields through validation, the beat sheet, DB
# scene metadata, and re-export — never invented, never stripped.
# Arbitrary untyped keys (e.g. a generic "custom_key") stay OUT of this
# allowlist on purpose: unknown keys are dropped at validation/export
# canonicalization rather than silently persisted.
PRESERVED_SCENE_EXTRA_KEYS = (
    "director_sync",
    "recommended_character_state",
    "backdrop_policy",
    "pacing_weight",
    "estimated_duration_sec",
    "spatial_anchor",
    "exposition_budget",
    "director_note",
    "camera_blocking",
    "mood",
    "tags",
)


def carry_scene_extras(target: dict[str, Any], *sources: Any) -> dict[str, Any]:
    """Copy preserved per-scene director extras from sources into target.

    Later sources win, so callers pass lower-priority sources first
    (e.g. legacy scene, then treatment beat).
    """
    for source in sources:
        if isinstance(source, dict):
            for key in PRESERVED_SCENE_EXTRA_KEYS:
                if key in source and source[key] is not None:
                    target[key] = copy.deepcopy(source[key])
    return target

# Scene-list candidate paths, in priority order (first non-empty wins).
# Mirrored by normalize_storyline_payload in storylineImport.ts.
SCENE_CANDIDATE_PATHS = (
    "scenes",
    "data.storyline.scenes",
    "data.scenes",
    "storyline.scenes",
    "result.scenes",
    "output.scenes",
    "project.scenes",
    "data.project.scenes",
    "acts[].scenes",
    "data.acts[].scenes",
    "storyline.acts[].scenes",
)

CANONICAL_STORYLINE_JSON_SCHEMA: dict[str, Any] = {
    "$schema": "https://json-schema.org/draft/2020-12/schema",
    "$id": "movieai_blue_screen_storyline@1.0",
    "title": "movieai_blue_screen_storyline",
    "type": "object",
    "required": ["template_version", "kind", "project", "characters", "scenes"],
    "properties": {
        "template_version": {"const": TEMPLATE_VERSION},
        "kind": {"const": TEMPLATE_KIND},
        "total_scenes": {"type": "integer", "minimum": 1},
        "project": {
            "type": "object",
            "required": ["id", "title", "total_scenes", "structure_type"],
            "properties": {
                "id": {"type": "string"},
                "title": {"type": "string"},
                "premise": {"type": "string"},
                "total_scenes": {"type": "integer", "minimum": 1},
                "structure_type": {"type": "string"},
                "character_roster": {
                    "type": "array",
                    "items": {"type": "string"},
                },
                "act_bounds": {
                    "type": "array",
                    "items": {
                        "type": "object",
                        "required": ["act_number", "start_scene", "end_scene"],
                    },
                },
            },
        },
        "master_blueprint": {"type": "object"},
        "characters": {
            "type": "array",
            "items": {
                "type": "object",
                "required": ["name", "dialogue_mode"],
                "properties": {
                    "name": {"type": "string", "minLength": 1},
                    "role": {"type": "string"},
                    "dialogue_mode": {"enum": list(DIALOGUE_MODES)},
                    "narrative_summary": {"type": "string"},
                    "base_visual_prompt": {"type": "string"},
                    "voice_dna_profile": {"type": "string"},
                    "states": {"type": "array"},
                },
            },
        },
        "plant_and_payoff_map": {
            "type": "array",
            "items": {
                "type": "object",
                "required": ["plant", "payoff", "payoff_scene"],
            },
        },
        "director_sync": {
            "description": "Summary block or per-scene list; preserved verbatim.",
            "anyOf": [{"type": "object"}, {"type": "array"}],
        },
        "anti_loop_markers": {"type": "array"},
        "strict_non_verbal_lock": {
            "description": "Canonical lock object, or a bare list of locked names; preserved verbatim.",
            "anyOf": [
                {
                    "type": "object",
                    "required": ["enabled", "characters", "dialogue_mode"],
                    "properties": {
                        "enabled": {"type": "boolean"},
                        "characters": {"type": "array", "items": {"type": "string"}},
                        "dialogue_mode": {"const": NON_VERBAL_ONLY},
                    },
                },
                {"type": "array", "items": {"type": "string"}},
            ],
        },
        "render_pipeline_policy": {"type": "object"},
        "scenes": {
            "type": "array",
            "minItems": 1,
            "items": {
                "type": "object",
                "required": [
                    "scene_number",
                    "act",
                    "title",
                    "location",
                    "characters_present",
                    "beat_goal",
                    "plot_summary",
                ],
                "properties": {
                    "scene_number": {"type": "integer", "minimum": 1},
                    "act": {"type": "integer", "minimum": 1},
                    "title": {"type": "string", "minLength": 1},
                    "location": {"type": "string", "minLength": 1},
                    "time_of_day": {"type": "string"},
                    "characters_present": {
                        "type": "array",
                        "items": {"type": "string"},
                    },
                    "beat_goal": {"type": "string", "minLength": 1},
                    "conflict": {"type": "string"},
                    "plot_summary": {"type": "string", "minLength": 1},
                    "transition_out": {"type": "string"},
                    "director_sync": {"type": "object"},
                    "recommended_character_state": {"type": "string"},
                    "backdrop_policy": {"type": "string"},
                    "pacing_weight": {"type": "number"},
                    "estimated_duration_sec": {"type": "number"},
                    "spatial_anchor": {"type": "string"},
                    "exposition_budget": {"type": "string"},
                },
            },
        },
    },
}


def canonical_storyline_json_schema() -> dict[str, Any]:
    """Deep copy of the canonical storyline JSON Schema (v1.0)."""
    return copy.deepcopy(CANONICAL_STORYLINE_JSON_SCHEMA)


def dialogue_mode_for_name(
    name: Any,
    explicit: Any = None,
    *,
    voice_dna_profile: Any = None,
    narrative_summary: Any = None,
) -> str:
    """Canonical dialogue mode for a character name.

    Roster members of the strict non-verbal lock (Mother/Ignis/Umbra/Cinder,
    case-insensitive) and characters whose Voice DNA / summary indicates
    non-verbal / zero spoken words are locked to NON_VERBAL_ONLY; otherwise
    an explicit valid mode wins, defaulting to VERBAL_ALLOWED.
    """
    clean = str(name or "").strip()
    if clean.lower() in {n.lower() for n in STRICT_NON_VERBAL_LOCK_NAMES}:
        return NON_VERBAL_ONLY
    if voice_dna_indicates_non_verbal(voice_dna_profile, narrative_summary):
        return NON_VERBAL_ONLY
    if isinstance(explicit, str) and explicit.strip().upper() in DIALOGUE_MODES:
        return explicit.strip().upper()
    return VERBAL_ALLOWED


_LOCK_BY_LOWER = {n.lower(): n for n in STRICT_NON_VERBAL_LOCK_NAMES}


def canonical_lock_spelling(name: Any) -> str | None:
    """Canonical spelling for a strict-lock name, or None if not locked."""
    return _LOCK_BY_LOWER.get(_text(name).lower())


def canonical_character_spelling(
    name: Any, roster_names: Iterable[Any] = ()
) -> str:
    """Resolve a character name to its canonical spelling.

    Strict-lock names (Mother/Ignis/Umbra/Cinder) always resolve to the
    canonical lock spelling — a lowercase ``ignis`` entry or a lowercase
    roster row is casing drift, normalized here so characters_present,
    roster sync, the lock block, and every display agree. Other names
    resolve to the roster spelling on a case-insensitive match, else
    pass through verbatim (unknown names are preserved, never invented).
    Callers that rewrite a name record the verbatim original in a
    warning, keeping the audit trail intact.
    """
    clean = _text(name)
    if not clean:
        return clean
    lock = _LOCK_BY_LOWER.get(clean.lower())
    if lock is not None:
        return lock
    for roster_name in roster_names or []:
        candidate = _text(roster_name)
        if candidate and candidate.lower() == clean.lower():
            return candidate
    return clean


def strict_non_verbal_lock_for_roster(roster_names: Iterable[Any]) -> dict[str, Any]:
    """Canonical strict_non_verbal_lock block derived from a roster."""
    roster = [str(n).strip() for n in roster_names or [] if str(n or "").strip()]
    locked: list[str] = []
    for name in roster:
        lock = _LOCK_BY_LOWER.get(name.lower())
        if lock is not None and lock not in locked:
            locked.append(lock)
    return {
        "enabled": bool(locked),
        "characters": locked,
        "dialogue_mode": NON_VERBAL_ONLY,
    }


def default_render_pipeline_policy(render_pipeline: Any = None) -> dict[str, Any]:
    """Canonical render_pipeline_policy block (preserved verbatim)."""
    pipeline = str(render_pipeline or "").strip() or DEFAULT_RENDER_PIPELINE
    return {"render_pipeline": pipeline, "certification": "draft"}


_NIGHT_LIGHTING_TOKENS: frozenset[str] = frozenset(
    {"NIGHT", "LATE NIGHT", "DUSK", "EVENING", "ECLIPSE", "MIDNIGHT"}
)


def _infer_lighting_time_token(text: str) -> str:
    upper = str(text or "").upper()
    for token in ("LATE NIGHT", "NIGHT", "DUSK", "EVENING", "ECLIPSE", "MIDNIGHT", "DAWN"):
        if re.search(rf"\b{re.escape(token)}\b", upper):
            return token
    return ""


def default_camera_lighting_slots(
    scene: dict[str, Any] | None = None,
    *,
    backdrop_policy: str | None = None,
    spatial_anchor: str | None = None,
) -> dict[str, str]:
    sc = scene if isinstance(scene, dict) else {}
    loc = str(sc.get("location") or sc.get("title") or "").upper()
    tod = str(sc.get("time_of_day") or "").strip().upper()
    anchor_text = str(spatial_anchor or sc.get("spatial_anchor") or "").strip()
    if tod in ("", "DAY"):
        inferred = _infer_lighting_time_token(anchor_text) or _infer_lighting_time_token(loc)
        if inferred:
            tod = inferred
    bp = str(backdrop_policy or "").lower()
    is_ext = loc.startswith("EXT.") or "environment" in bp

    shot_size = "WS" if is_ext else "MS"
    camera_move = "STEADICAM_FOLLOW" if is_ext else "SLOW_DOLLY_IN"
    focal_length = "24mm" if is_ext else "35mm"
    if tod in _NIGHT_LIGHTING_TOKENS:
        lighting_key = "LOW_KEY_CHIAROSCURO"
    elif tod == "DAWN":
        lighting_key = "NATURAL_GOLDEN_HOUR"
    elif is_ext:
        lighting_key = "HIGH_KEY_DAYLIGHT"
    else:
        lighting_key = "MOTIVATED_KEY_SOFT"
    return {
        "shot_size": shot_size,
        "camera_move": camera_move,
        "focal_length": focal_length,
        "lighting_key": lighting_key,
    }


def default_director_sync(
    act_bounds: Iterable[Any], scenes: Iterable[Any] | None = None
) -> dict[str, Any] | list[dict[str, Any]]:
    """Canonical director_sync default.

    With scenes: one entry per scene (the shape real 200-scene
    storylines ship), aligned to the act bounds. Without scenes: the
    summary block. A supplied director_sync (dict or per-scene list)
    always passes through the builder verbatim instead of this default.
    """
    scene_list = [s for s in (scenes or []) if isinstance(s, dict)]
    if not scene_list:
        return {
            "sync_mode": "act_aligned",
            "act_bounds": act_bounds_dicts(act_bounds),
        }
    entries: list[dict[str, Any]] = []
    for scene in scene_list:
        number = _coerce_int(scene.get("scene_number")) or (len(entries) + 1)
        cam_slots = default_camera_lighting_slots(scene, backdrop_policy="studio_gray_D4D4D4")
        entries.append(
            {
                "scene_number": number,
                "recommended_character_state": "#State 01",
                "backdrop_policy": "studio_gray_D4D4D4",
                "pacing_weight": 1.0,
                "estimated_duration_sec": 9.0,
                "spatial_anchor": f"<scene {number} spatial anchor>",
                "exposition_budget": f"<scene {number} exposition budget>",
                **cam_slots,
            }
        )
    return entries


def default_anti_loop_markers(
    total_scenes: int,
    *,
    start_scene: int = 1,
    end_scene: int | None = None,
    project_total_scenes: int | None = None,
) -> list[dict[str, Any]]:
    """Canonical anti-loop markers: cold-open plant echoed only at full climax."""
    total = max(1, int(total_scenes))
    actual_start = max(1, int(start_scene or 1))
    actual_end = int(end_scene) if (end_scene is not None and int(end_scene) > 0) else total
    proj_total = (
        int(project_total_scenes)
        if (project_total_scenes is not None and int(project_total_scenes) > 0)
        else total
    )
    markers: list[dict[str, Any]] = []
    if actual_start <= 1:
        markers.append({"scene_number": 1, "marker": "cold_open_plant"})
    if actual_end > 1 and actual_end >= proj_total:
        markers.append({"scene_number": actual_end, "marker": "echo_cold_open"})
    return markers

# Same default labels the screenwriter uses when an LLM cast omits states
# (screenwriter.py state_labels_default); kept identical so template,
# generation, and import all speak the same five-state language.
DEFAULT_STATE_LABELS = [
    "Normal Baseline",
    "Fatigue & Wear",
    "Crisis / Battle Damaged",
    "Psychological Fracture",
    "Climax / Metamorphosis",
]

_STUDIO_BACKDROP = (
    "isolated on a flat seamless Neutral Matte Light-Medium Studio Gray "
    "(#D4D4D4) studio background, even softbox lighting, zero environment "
    "props or color cast"
)

_TEMPLATE_INSTRUCTIONS = {
    "usage": (
        "Give this file (filled in) to ChatGPT, Gemini, or another LLM together with the "
        "instruction text below, or fill it in yourself and re-upload it unchanged in shape."
    ),
    "instructions": (
        "You are completing a MovieAIProducer Blue Screen storyline template. Fill every scene "
        "slot and return the complete JSON object with the same keys. Keep character names "
        "verbatim exactly as listed in the characters array. Scene numbers must stay contiguous "
        "from 1 to the declared total_scenes with no gaps or duplicates, and every scene needs a "
        "distinct beat_goal that changes the dramatic situation. Keep plant_and_payoff_map payoff "
        "scenes inside 1..total_scenes, give each act a clear goal, and make the climax converge "
        "the planted anchors through the protagonist's active choice."
    ),
    "rules": [
        "Keep character names verbatim; characters_present must only use names from the characters array.",
        "Keep scene_number contiguous 1..total_scenes with no gaps or duplicates.",
        "Give every scene a distinct beat_goal and a concrete plot_summary; no mood-only filler scenes.",
        "Every payoff_scene in plant_and_payoff_map must fall inside 1..total_scenes.",
        "Keep exactly 5 states per character (#State 01..#State 05) and the #D4D4D4 studio backdrop in base_visual_prompt.",
        "Conflicts, time_of_day (DAY/NIGHT/...), and transition_out may be left empty when a scene needs none.",
        "Keep dialogue_mode per character (VERBAL_ALLOWED / NON_VERBAL_ONLY); Mother, Ignis, Umbra and Cinder stay NON_VERBAL_ONLY under strict_non_verbal_lock.",
        "Keep the canonical blocks (master_blueprint, plant_and_payoff_map, director_sync, anti_loop_markers, strict_non_verbal_lock, render_pipeline_policy) so export/import round-trips preserve them; fill the closing scene's transition_out.",
    ],
}

_BLUEPRINT_GUIDANCE = (
    "Screenwriter V.6.1: open in-media-res and register ONE cold-open plant in "
    "plant_and_payoff_map, escalate want-versus-need pressure act by act, vary the "
    "micro-rhythm every 2-4 scenes, plant fair-play clues before any twist, converge "
    "every mandatory plant in a protagonist-chosen climax, and echo the cold-open "
    "image transformed in the final scene."
)

_REQUIRED_SCENE_FIELDS = ("title", "location", "beat_goal", "plot_summary")
# Accepted input aliases per canonical field (first present alias wins).
_FIELD_ALIASES: dict[str, tuple[str, ...]] = {
    "beat_goal": ("beat_goal", "narrative_goal", "goal"),
    "plot_summary": ("plot_summary", "summary"),
    "transition_out": ("transition_out", "transition_to_next_scene", "transition"),
    "time_of_day": ("time_of_day", "time"),
}


def clamp_total_scenes(value: Any, default: int = 50) -> int:
    """Clamp a template total to the supported 12..500 scene range."""
    try:
        total = int(value)  # type: ignore[arg-type]
    except (TypeError, ValueError):
        total = default
    return max(12, min(500, total))


def _coerce_int(value: Any) -> int | None:
    if isinstance(value, bool):
        return None
    if isinstance(value, int):
        return value
    if isinstance(value, str) and value.strip().lstrip("-").isdigit():
        return int(value.strip())
    return None


def _get(obj: Any, *keys: str, default: Any = "") -> Any:
    """Read the first present key/attribute from a dict or model object."""
    for key in keys:
        if isinstance(obj, dict):
            if key in obj and obj[key] not in (None, ""):
                return obj[key]
        else:
            value = getattr(obj, key, None)
            if value not in (None, ""):
                return value
    return default


def _text(value: Any) -> str:
    return str(value or "").strip()


def normalize_bounds(
    act_bounds: Iterable[Any] | None,
) -> list[tuple[int, int]]:
    """Accept get_act_bounds tuples or {start_scene,end_scene} dicts."""
    bounds: list[tuple[int, int]] = []
    for entry in act_bounds or []:
        if isinstance(entry, dict):
            start = _coerce_int(entry.get("start_scene"))
            end = _coerce_int(entry.get("end_scene"))
            if start is not None and end is not None:
                bounds.append((start, end))
        else:
            try:
                start, end = int(entry[0]), int(entry[1])
            except (TypeError, ValueError, IndexError, KeyError):
                continue
            bounds.append((start, end))
    return bounds


def act_bounds_dicts(act_bounds: Iterable[Any]) -> list[dict[str, Any]]:
    return [
        {"act_number": idx, "start_scene": start, "end_scene": end}
        for idx, (start, end) in enumerate(normalize_bounds(act_bounds), start=1)
    ]


def act_for_scene(scene_number: int, act_bounds: Iterable[Any]) -> int:
    """Derive the act containing scene_number (clamped to the last act)."""
    bounds = normalize_bounds(act_bounds)
    for idx, (start, end) in enumerate(bounds, start=1):
        if start <= scene_number <= end:
            return idx
    return len(bounds) if bounds else 1


def default_states_for_character(name: str) -> list[dict[str, Any]]:
    """The canonical five Blue Screen states with character-aware defaults."""
    who = _text(name) or "the character"
    per_state = [
        (
            f"Pristine signature attire for {who}, sharply pressed with zero defects or wrinkles.",
            "Zero fresh wounds or defects; clean, well-groomed baseline.",
            "Vigilant, disciplined focus with calm composure.",
        ),
        (
            f"Signature attire for {who} showing minor wear, fine atmospheric dust in the folds, loosened collar.",
            "Faint perspiration sheen and mild fatigue; minor superficial wear.",
            "Fatigued yet vigilant; guarded focus under mounting pressure.",
        ),
        (
            f"Signature attire for {who} scuffed and torn at the seams from acute impacts.",
            "Measured tears, scuffs, fresh cuts or bruises, grime carried from the struggle.",
            "Adrenaline-charged intensity; fierce defiance held through pain.",
        ),
        (
            f"Heavily disheveled signature attire for {who}, soiled and partially unravelled.",
            "Heavy grime and bruising; exhaustion etched across face and hands.",
            "Hollow, haunted focus; psychological fracture under maximum strain.",
        ),
        (
            f"Transformed signature attire for {who} reflecting the climax revelation.",
            "Peak climactic wear resolved into earned, story-carrying marks.",
            "Climax resolve; cathartic clarity after the final choice.",
        ),
    ]
    return [
        {
            "state_number": number,
            "state_label": DEFAULT_STATE_LABELS[number - 1],
            "wardrobe": wardrobe,
            "physical_damage": damage,
            "emotional_anchor": anchor,
        }
        for number, (wardrobe, damage, anchor) in enumerate(per_state, start=1)
    ]


def _state_number_for(raw_state: Any, index: int) -> int:
    number = _coerce_int(_get(raw_state, "state_number", default=None))
    if number is None:
        code = _text(_get(raw_state, "state_code", "code", default=""))
        match = re.search(r"(\d+)", code)
        number = int(match.group(1)) if match else index + 1
    return max(1, min(5, number))


def characters_to_blue_screen(characters: Iterable[Any]) -> list[dict[str, Any]]:
    """Map DB cast rows (dicts from _load_cast_with_states or models) to Blue Screen shape.

    Every character emits exactly five states; DB states fill their numbered
    slot and missing slots fall back to ``default_states_for_character``.
    """
    blue_screen: list[dict[str, Any]] = []
    for character in characters or []:
        name = (
            canonical_character_spelling(_text(_get(character, "name", default="")))
            or "Unnamed"
        )
        role = _text(_get(character, "role", default="")) or "SUPPORTING"
        narrative_summary = _text(
            _get(character, "narrative_summary", "summary", default="")
        )
        base_prompt = _text(
            _get(character, "base_visual_prompt", "base_prompt", default="")
        )
        if "#D4D4D4" not in base_prompt:
            base_prompt = (
                f"{base_prompt.rstrip('. ')}. {_STUDIO_BACKDROP}."
                if base_prompt
                else f"Character portrait of {name}. {_STUDIO_BACKDROP}."
            )
        voice_dna = _text(_get(character, "voice_dna_profile", default=""))

        defaults = {s["state_number"]: s for s in default_states_for_character(name)}
        by_number: dict[int, dict[str, Any]] = {}
        raw_states = character.get("states") if isinstance(character, dict) else getattr(character, "states", None)
        for idx, raw_state in enumerate(raw_states or []):
            number = _state_number_for(raw_state, idx)
            if number in by_number:
                continue
            by_number[number] = {
                "state_number": number,
                "state_label": _text(_get(raw_state, "state_label", "label", default=""))
                or defaults[number]["state_label"],
                "wardrobe": _text(_get(raw_state, "wardrobe", default=""))
                or defaults[number]["wardrobe"],
                "physical_damage": _text(
                    _get(raw_state, "physical_damage", "injuries_and_wear", default="")
                )
                or defaults[number]["physical_damage"],
                "emotional_anchor": _text(
                    _get(raw_state, "emotional_anchor", "expression_anchor", default="")
                )
                or defaults[number]["emotional_anchor"],
            }
        states = [by_number.get(n) or defaults[n] for n in range(1, 6)]

        char_id = _text(_get(character, "character_id", "id", default=""))
        entry: dict[str, Any] = {
            "name": name,
            "role": role,
            "dialogue_mode": dialogue_mode_for_name(
                name,
                _get(character, "dialogue_mode", default=None),
                voice_dna_profile=voice_dna,
                narrative_summary=narrative_summary,
            ),
            "narrative_summary": narrative_summary,
            "base_visual_prompt": base_prompt,
            "voice_dna_profile": voice_dna,
            "states": states,
        }
        if char_id:
            entry["character_id"] = char_id
        blue_screen.append(entry)
    return blue_screen


def scope_act_bounds_to_range(
    act_bounds: Iterable[Any],
    start_scene: int,
    end_scene: int,
) -> list[dict[str, int]]:
    """Clamp act_bounds to ``[start_scene, end_scene]`` for partial-batch exports."""
    lo = max(1, int(start_scene))
    hi = max(lo, int(end_scene))
    normalized = normalize_bounds(act_bounds)
    scoped: list[dict[str, int]] = []
    for idx, (s, e) in enumerate(normalized, start=1):
        if e < lo or s > hi:
            continue
        scoped.append(
            {
                "act_number": idx,
                "start_scene": max(lo, s),
                "end_scene": min(hi, e),
            }
        )
    return scoped or [{"act_number": 1, "start_scene": lo, "end_scene": hi}]


def _clean_plant_map(
    raw: Any,
    total_scenes: int,
    *,
    project_total_scenes: int | None = None,
    batch_end_scene: int | None = None,
) -> list[dict[str, Any]]:
    entries: list[dict[str, Any]] = []
    if not isinstance(raw, list):
        return entries
    max_valid = max(
        int(total_scenes or 0),
        int(project_total_scenes or 0),
    )
    end_scene = (
        int(batch_end_scene)
        if (batch_end_scene is not None and int(batch_end_scene) > 0)
        else int(total_scenes or 0)
    )
    for entry in raw:
        if not isinstance(entry, dict):
            continue
        plant = _text(entry.get("plant"))
        payoff = _text(entry.get("payoff"))
        payoff_scene = _coerce_int(entry.get("payoff_scene"))
        if plant and payoff and payoff_scene is not None and 1 <= payoff_scene <= max_valid:
            item: dict[str, Any] = {
                "plant": plant,
                "payoff": payoff,
                "payoff_scene": payoff_scene,
            }
            if end_scene > 0 and payoff_scene > end_scene:
                item["deferred_to_next_batch"] = True
            elif entry.get("deferred_to_next_batch") is True:
                item["deferred_to_next_batch"] = True
            entries.append(item)
    return entries


def build_storyline_template(
    *,
    project_id: str,
    title: str,
    premise: str,
    total_scenes: int,
    structure_type: str,
    act_bounds: Iterable[Any],
    characters: list[dict[str, Any]],
    plant_and_payoff_map: Any = None,
    master_blueprint: Any = None,
    director_sync: Any = None,
    anti_loop_markers: Any = None,
    strict_non_verbal_lock: Any = None,
    render_pipeline_policy: Any = None,
) -> dict[str, Any]:
    """Build the downloadable fill-in template for one project.

    The template IS a canonical storyline (``build_canonical_storyline``)
    whose scene slots carry realistic minimal-valid placeholder text, so
    downloading the template and importing it unchanged succeeds through
    Import Preview; the user/LLM then replaces the ``<...>`` guidance
    with real story content per scene.
    """
    total = clamp_total_scenes(total_scenes)
    bounds = normalize_bounds(act_bounds)
    roster_names = [str(c.get("name") or "") for c in characters if str(c.get("name") or "").strip()]
    plants = _clean_plant_map(plant_and_payoff_map, total)
    if not plants:
        plants = [
            {
                "plant": "<cold-open anchor: object, line or conflict planted in Scene 1>",
                "payoff": "<how the anchor returns transformed at the climax>",
                "payoff_scene": total,
            },
            {
                "plant": "<midpoint clue planted before the twist>",
                "payoff": "<payoff action or revelation using the same plant>",
                "payoff_scene": max(2, total // 2),
            },
        ]
    scenes = []
    for number in range(1, total + 1):
        is_closing = number == total
        scenes.append(
            {
                "scene_number": number,
                "act": act_for_scene(number, bounds),
                "title": f"Scene {number}: <working title>",
                "location": f"<INT./EXT. location for scene {number} — e.g. INT. Lisbon Apartment Kitchen>",
                "time_of_day": "DAY" if number % 2 else "NIGHT",
                "characters_present": list(roster_names),
                "beat_goal": (
                    f"<beat goal for scene {number}: the want-versus-need pressure "
                    "this scene must change>"
                ),
                "conflict": f"<scene {number} conflict: concrete opposition to the beat goal>",
                "plot_summary": (
                    f"<scene {number} plot summary: action taken, information "
                    "revealed, and the turn by scene end>"
                ),
                "transition_out": (
                    "FADE OUT."
                    if is_closing
                    else f"<transition out of scene {number} into the next scene>"
                ),
            }
        )
    return build_canonical_storyline(
        project_id=project_id,
        title=title,
        premise=premise,
        total_scenes=total,
        structure_type=structure_type or "4_act",
        act_bounds=bounds,
        characters=characters,
        scenes=scenes,
        plant_and_payoff_map=plants,
        master_blueprint=master_blueprint,
        director_sync=director_sync,
        anti_loop_markers=anti_loop_markers,
        strict_non_verbal_lock=strict_non_verbal_lock,
        render_pipeline_policy=render_pipeline_policy,
        instructions=copy.deepcopy(_TEMPLATE_INSTRUCTIONS),
    )


def _first_present_text(scene: dict[str, Any], *keys: str) -> str:
    for key in keys:
        value = scene.get(key)
        if isinstance(value, str) and value.strip():
            return value.strip()
    return ""


def derive_canonical_scene_fields(scene: Any) -> tuple[Any, bool]:
    """Fill missing canonical scene fields from legacy export fields.

    Only empty/missing targets are filled, only from real legacy sources
    (slugline, narrative_goal, dialogue, speaking_character,
    transition_type, act_number) — never from synthetic placeholders — so
    a canonical scene with a genuinely empty required field still fails
    validation instead of being silently masked. Returns (copy, derived).
    """
    if not isinstance(scene, dict):
        return scene, False
    out = copy.deepcopy(scene)
    derived = False

    def _fill(field: str, value: Any) -> None:
        nonlocal derived
        current = out.get(field)
        if isinstance(current, str) and current.strip():
            return
        if current not in (None, "") and field != "characters_present":
            return
        if value not in (None, "", []):
            out[field] = value
            derived = True

    _fill("act", out.get("act_number"))
    _fill("beat_goal", _first_present_text(out, "narrative_goal", "dramatic_objective", "goal"))
    _fill(
        "plot_summary",
        _first_present_text(
            out, "summary", "information_revealed", "dialogue", "narrative_goal", "slugline"
        ),
    )
    _fill("title", _first_present_text(out, "slugline"))
    _fill("location", _first_present_text(out, "slugline"))
    _fill("time_of_day", _first_present_text(out, "time"))
    transition_type = _first_present_text(out, "transition_to_next_scene", "transition", "transition_type")
    _fill("transition_out", "" if transition_type == "NONE" else transition_type)
    if not isinstance(out.get("characters_present"), list) or not out.get("characters_present"):
        present = out.get("characters") if isinstance(out.get("characters"), list) else None
        speaker = _first_present_text(out, "speaking_character")
        if present:
            names = [
                e.strip()
                for e in present
                if isinstance(e, str) and e.strip()
            ]
            _fill("characters_present", names)
        elif speaker:
            _fill("characters_present", [speaker])
    return out, derived


def canonicalize_export_scene(
    legacy_scene: dict[str, Any],
    beat: dict[str, Any] | None = None,
    act_bounds: Iterable[Any] | None = None,
    roster_names: Iterable[Any] | None = None,
) -> dict[str, Any]:
    """Map one legacy Export-JSON scene (+ optional treatment beat) to the
    canonical import scene shape. Beat-sheet text wins where present;
    otherwise deterministic fallbacks from slugline/narrative_goal/
    dialogue/speaker keep previously-downloaded exports importable.
    ``characters_present`` entries resolve through
    ``canonical_character_spelling`` against the project roster (locked
    names always use their canonical lock spelling), so an export never
    re-emits casing drift such as a lowercase ``ignis``."""
    beat = beat if isinstance(beat, dict) else {}
    scene_number = _coerce_int(legacy_scene.get("scene_number")) or _coerce_int(
        beat.get("scene_number")
    ) or 0
    act = (
        _coerce_int(beat.get("act_number"))
        or _coerce_int(legacy_scene.get("act_number"))
        or _coerce_int(legacy_scene.get("act"))
        or (act_for_scene(scene_number, act_bounds) if act_bounds else 1)
    )
    slugline = _first_present_text(legacy_scene, "slugline") or _first_present_text(beat, "slugline")
    title = (
        _first_present_text(beat, "title")
        or _first_present_text(legacy_scene, "title")
        or slugline
        or (f"Scene {scene_number}" if scene_number else "")
    )
    location = (
        _first_present_text(beat, "location")
        or _first_present_text(legacy_scene, "location")
        or slugline
        or title
    )
    beat_goal = (
        _first_present_text(beat, "beat_goal", "narrative_goal", "dramatic_objective")
        or _first_present_text(legacy_scene, "beat_goal", "narrative_goal")
    )
    plot_summary = (
        _first_present_text(beat, "plot_summary", "information_revealed")
        or _first_present_text(
            legacy_scene, "plot_summary", "summary", "dialogue", "narrative_goal"
        )
        or beat_goal
        or slugline
    )
    characters_present: list[str] = []
    for source in (beat.get("characters_present"), legacy_scene.get("characters_present")):
        if isinstance(source, list) and source:
            characters_present = [
                canonical_character_spelling(str(e).strip(), roster_names or ())
                for e in source
                if isinstance(e, str) and e.strip()
            ]
            break
    if not characters_present:
        speaker = _first_present_text(legacy_scene, "speaking_character")
        characters_present = (
            [canonical_character_spelling(speaker, roster_names or ())] if speaker else []
        )
    roster_list = [
        canonical_character_spelling(str(r).strip(), roster_names or ())
        for r in (roster_names or ())
        if str(r or "").strip()
    ]
    if roster_list:
        from backend.app.domain.dramatic_integrity import reconcile_characters_present

        _has_dialogue = bool(_first_present_text(legacy_scene, "dialogue"))
        _reconcile_input = {
            "characters_present": characters_present,
            "speaking_character": (
                _first_present_text(legacy_scene, "speaking_character")
                if _has_dialogue
                else _first_present_text(beat, "speaking_character")
            ),
            "dialogue": legacy_scene.get("dialogue"),
            "beat_goal": beat_goal,
            "conflict": _first_present_text(beat, "conflict")
            or _first_present_text(legacy_scene, "conflict"),
            "plot_summary": plot_summary,
        }
        characters_present, _ = reconcile_characters_present(
            _reconcile_input, roster_list, beat=beat
        )
    transition_out = (
        _first_present_text(beat, "transition_out", "transition_to_next_scene")
        or _first_present_text(
            legacy_scene, "transition_out", "transition_to_next_scene", "transition"
        )
        or ""
    )
    if not transition_out:
        legacy_transition = _first_present_text(legacy_scene, "transition_type")
        transition_out = "" if legacy_transition == "NONE" else legacy_transition
    canonical = {
        "scene_number": scene_number,
        "act": act,
        "title": title,
        "location": location,
        "time_of_day": _first_present_text(beat, "time_of_day")
        or _first_present_text(legacy_scene, "time_of_day", "time"),
        "characters_present": characters_present,
        "beat_goal": beat_goal,
        "conflict": _first_present_text(beat, "conflict")
        or _first_present_text(legacy_scene, "conflict"),
        "plot_summary": plot_summary,
        "transition_out": transition_out,
    }
    # Per-scene director extras ride along (beat wins over legacy scene).
    return carry_scene_extras(canonical, legacy_scene, beat)


def _dig_mapping(obj: Any, *keys: str) -> dict[str, Any] | None:
    current = obj
    for key in keys:
        if not isinstance(current, dict) or not isinstance(current.get(key), dict):
            return None
        current = current[key]
    return current


def _flatten_act_scenes(container: Any) -> list[Any]:
    acts = container.get("acts") if isinstance(container, dict) else None
    if not isinstance(acts, list):
        return []
    flattened: list[Any] = []
    for act in acts:
        if isinstance(act, dict) and isinstance(act.get("scenes"), list):
            flattened.extend(act["scenes"])
    return flattened


def _merge_chain(chain: list[dict[str, Any]]) -> dict[str, Any]:
    """Merge outer->inner containers; inner keys win, wrappers skipped."""
    merged: dict[str, Any] = {}
    for container in reversed(chain):
        for key, value in (container or {}).items():
            if key in ("data", "storyline", "result", "output", "scenes"):
                continue
            merged.setdefault(key, copy.deepcopy(value))
    return merged


def normalize_storyline_payload(raw: Any) -> dict[str, Any]:
    """Deterministically unwrap known envelopes to canonical root scenes.

    Returns a JSON-serializable diagnostics dict:
    ``{storyline, warnings, inspected_paths, unwrapped_from, scene_count}``.
    The first non-empty scene list among ``SCENE_CANDIDATE_PATHS`` wins;
    every inspected path is recorded so failures can name exactly where
    scenes were (and were not) found. Legacy per-scene fields are derived
    via ``derive_canonical_scene_fields``. Mirrored in
    ``frontend/src/lib/storylineImport.ts``.
    """
    inspected: list[str] = []
    warnings: list[str] = []
    detected_keys = list(raw.keys())[:20] if isinstance(raw, dict) else []
    if not isinstance(raw, dict):
        raw_scene_type = "null" if raw is None else type(raw).__name__
    elif "scenes" not in raw:
        raw_scene_type = "missing"
    elif isinstance(raw.get("scenes"), list):
        raw_scene_type = f"array({len(raw['scenes'])})"
    else:
        raw_scene_type = type(raw.get("scenes")).__name__
    if not isinstance(raw, dict):
        return {
            "storyline": raw,
            "warnings": warnings,
            "inspected_paths": ["$"],
            "unwrapped_from": None,
            "scene_count": 0,
            "detected_keys": detected_keys,
            "envelope_path": None,
            "raw_scene_type": raw_scene_type,
        }

    candidates: list[tuple[str, Any, list[dict[str, Any]]]] = []

    def _add(path: str, scenes: Any, chain: list[dict[str, Any]]) -> None:
        candidates.append((path, scenes, chain))

    storyline_block = raw.get("storyline") if isinstance(raw.get("storyline"), dict) else None
    data_block = raw.get("data") if isinstance(raw.get("data"), dict) else None
    data_storyline = (
        data_block.get("storyline") if isinstance(data_block, dict) and isinstance(data_block.get("storyline"), dict) else None
    )
    project_block = raw.get("project") if isinstance(raw.get("project"), dict) else None
    data_project = (
        data_block.get("project") if isinstance(data_block, dict) and isinstance(data_block.get("project"), dict) else None
    )

    _add("scenes", raw.get("scenes"), [raw])
    if data_block is not None and data_storyline is not None:
        _add("data.storyline.scenes", data_storyline.get("scenes"), [raw, data_block, data_storyline])
    if data_block is not None:
        _add("data.scenes", data_block.get("scenes"), [raw, data_block])
    if storyline_block is not None:
        _add("storyline.scenes", storyline_block.get("scenes"), [raw, storyline_block])
    for wrapper in ("result", "output"):
        block = raw.get(wrapper) if isinstance(raw.get(wrapper), dict) else None
        if block is not None:
            _add(f"{wrapper}.scenes", block.get("scenes"), [raw, block])
    if project_block is not None:
        _add("project.scenes", project_block.get("scenes"), [raw, {"project": project_block}])
    if data_block is not None and data_project is not None:
        _add("data.project.scenes", data_project.get("scenes"), [raw, data_block, {"project": data_project}])
    _add("acts[].scenes", _flatten_act_scenes(raw), [raw])
    if data_block is not None:
        _add("data.acts[].scenes", _flatten_act_scenes(data_block), [raw, data_block])
    if storyline_block is not None:
        _add("storyline.acts[].scenes", _flatten_act_scenes(storyline_block), [raw, storyline_block])

    for path, scenes, chain in candidates:
        inspected.append(path)
        if isinstance(scenes, list) and scenes:
            merged = _merge_chain(chain)
            derived_any = False
            derived_scenes: list[Any] = []
            for scene in scenes:
                derived_scene, did_derive = derive_canonical_scene_fields(scene)
                derived_any = derived_any or did_derive
                derived_scenes.append(derived_scene)
            merged["scenes"] = derived_scenes
            if path != "scenes":
                warnings.append(
                    f"Unwrapped storyline from legacy envelope '{path}': scenes found at {path} "
                    f"(scene_count={len(scenes)}). Re-export will emit canonical root 'scenes'."
                )
            if derived_any:
                warnings.append(
                    "Derived canonical scene fields (beat_goal/plot_summary/title/location/"
                    "characters_present/transition_out) from legacy export field aliases "
                    "(narrative_goal/slugline/dialogue/speaking_character/transition_type) "
                    "where they were missing."
                )
            return {
                "storyline": merged,
                "warnings": warnings,
                "inspected_paths": inspected,
                "unwrapped_from": path,
                "scene_count": len(scenes),
                "detected_keys": detected_keys,
                "envelope_path": path,
                "raw_scene_type": raw_scene_type,
            }

    for path in SCENE_CANDIDATE_PATHS:
        if path not in inspected:
            inspected.append(path)
    return {
        "storyline": copy.deepcopy(raw),
        "warnings": warnings,
        "inspected_paths": inspected,
        "unwrapped_from": None,
        "scene_count": 0,
        "detected_keys": detected_keys,
        "envelope_path": None,
        "raw_scene_type": raw_scene_type,
    }


def build_canonical_storyline(
    *,
    project_id: str,
    title: str,
    premise: str,
    total_scenes: int,
    structure_type: str,
    act_bounds: Iterable[Any],
    characters: list[dict[str, Any]],
    scenes: list[dict[str, Any]],
    plant_and_payoff_map: Any = None,
    master_blueprint: Any = None,
    director_sync: Any = None,
    anti_loop_markers: Any = None,
    strict_non_verbal_lock: Any = None,
    render_pipeline_policy: Any = None,
    instructions: Any = None,
    project_total_scenes: int | None = None,
) -> dict[str, Any]:
    """Build the canonical ``movieai_blue_screen_storyline`` v1.0 object.

    Single builder behind both the downloadable template and the Export
    JSON ``data.storyline`` block, so the two artifacts cannot drift.
    Preserved blocks pass through verbatim when supplied; safe defaults
    are derived from the roster/bounds/total when they are absent.
    ``total_scenes`` (root and ``project``) always equals ``len(scenes)``
    when scenes are supplied, which is what import validation requires.
    """
    bounds = normalize_bounds(act_bounds)
    scene_list = copy.deepcopy(scenes) if isinstance(scenes, list) else []
    total = len(scene_list) if scene_list else clamp_total_scenes(total_scenes)
    scene_nums = [
        n
        for n in (_coerce_int(s.get("scene_number")) for s in scene_list if isinstance(s, dict))
        if n is not None and n > 0
    ]
    batch_start = min(scene_nums) if scene_nums else 1
    batch_end = max(scene_nums) if scene_nums else total
    explicit_proj_total = _coerce_int(project_total_scenes)
    resolved_project_total = (
        explicit_proj_total
        if (explicit_proj_total is not None and explicit_proj_total >= batch_end)
        else max(total, batch_end)
    )
    scoped_act_bounds = (
        scope_act_bounds_to_range(bounds, batch_start, batch_end)
        if scene_list
        else act_bounds_dicts(bounds)
    )
    canonical_characters: list[dict[str, Any]] = []
    for character in characters or []:
        if isinstance(character, dict):
            entry = copy.deepcopy(character)
            if _text(entry.get("name")):
                entry["name"] = canonical_character_spelling(entry.get("name"))
            entry["dialogue_mode"] = dialogue_mode_for_name(
                entry.get("name"),
                entry.get("dialogue_mode"),
                voice_dna_profile=entry.get("voice_dna_profile"),
                narrative_summary=entry.get("narrative_summary"),
            )
            canonical_characters.append(entry)
    roster_names = [
        str(c.get("name") or "").strip()
        for c in canonical_characters
        if str(c.get("name") or "").strip()
    ]
    # Canonical invariant: scenes reference characters by their canonical
    # spelling (locked names always in lock spelling; roster matched
    # case-insensitively), whichever caller built the scene list.
    for scene in scene_list:
        if isinstance(scene, dict) and isinstance(scene.get("characters_present"), list):
            scene["characters_present"] = [
                canonical_character_spelling(entry, roster_names)
                if isinstance(entry, str)
                else entry
                for entry in scene["characters_present"]
            ]
    # 6.1.0 closing-transition contract: the final scene always closes
    # on FADE OUT. when it carries no transition of its own, so
    # export -> import -> re-export never loses the closing transition.
    # An existing non-empty transition is preserved verbatim.
    if scene_list:
        closing_scene = max(
            (s for s in scene_list if isinstance(s, dict)),
            key=lambda s: _coerce_int(s.get("scene_number")) or 0,
            default=None,
        )
        if closing_scene is not None and not _text(closing_scene.get("transition_out")):
            closing_scene["transition_out"] = "FADE OUT."
    # Anti-loop markers supplied by the blueprint/treatment (e.g. the
    # 55/65/113/158 escalation markers on 200-scene 6.1.0 projects) pass
    # through verbatim in whatever shape they arrive; a
    # {"markers": [...]} wrapper unwraps to its list. Defaults apply
    # only when no markers were supplied at all.
    resolved_anti_loop_markers = anti_loop_markers
    if isinstance(resolved_anti_loop_markers, dict) and isinstance(
        resolved_anti_loop_markers.get("markers"), list
    ):
        resolved_anti_loop_markers = resolved_anti_loop_markers.get("markers")
    blueprint = (
        copy.deepcopy(master_blueprint)
        if isinstance(master_blueprint, dict) and master_blueprint
        else {
            "slug": V61_SLUG,
            "version": V61_VERSION,
            "name": V61_NAME,
            "quality_aspects": list(CANONICAL_QUALITY_ASPECTS),
            "guidance": _BLUEPRINT_GUIDANCE,
        }
    )
    plants = (
        _clean_plant_map(
            plant_and_payoff_map,
            total,
            project_total_scenes=resolved_project_total,
            batch_end_scene=batch_end,
        )
        if plant_and_payoff_map is not None
        else []
    )
    final_anti_loop = (
        copy.deepcopy(resolved_anti_loop_markers)
        if resolved_anti_loop_markers is not None and resolved_anti_loop_markers != ""
        else default_anti_loop_markers(
            total,
            start_scene=batch_start,
            end_scene=batch_end,
            project_total_scenes=resolved_project_total,
        )
    )
    has_cold_open_plant = isinstance(final_anti_loop, list) and any(
        isinstance(m, dict) and m.get("marker") == "cold_open_plant"
        for m in final_anti_loop
    )
    if has_cold_open_plant and not plants and scene_list:
        first_scene = next(
            (s for s in scene_list if isinstance(s, dict) and _coerce_int(s.get("scene_number")) == 1),
            scene_list[0] if isinstance(scene_list[0], dict) else {},
        )
        plant_text = (
            _text(first_scene.get("beat_goal"))
            or _text(first_scene.get("plot_summary"))
            or _text(first_scene.get("title"))
            or "Cold-open motif planted in Scene 1"
        )[:160]
        cold_open_entry: dict[str, Any] = {
            "plant": plant_text,
            "payoff": "Cold-open motif echoed/resolved at climax",
            "payoff_scene": resolved_project_total,
        }
        if resolved_project_total > batch_end:
            cold_open_entry["deferred_to_next_batch"] = True
        plants.append(cold_open_entry)
    result: dict[str, Any] = {
        "template_version": TEMPLATE_VERSION,
        "kind": TEMPLATE_KIND,
    }
    if instructions is not None:
        result["instructions"] = copy.deepcopy(instructions)
    result.update(
        {
            "project": {
                "id": str(project_id),
                "title": str(title or ""),
                "premise": str(premise or ""),
                "total_scenes": total,
                "project_total_scenes": resolved_project_total,
                "batch_range": {
                    "start_scene": batch_start,
                    "end_scene": batch_end,
                    "count": len(scene_list) if scene_list else total,
                },
                "structure_type": str(structure_type or "4_act"),
                "character_roster": roster_names,
                "act_bounds": scoped_act_bounds,
            },
            "total_scenes": total,
            "master_blueprint": blueprint,
            "characters": canonical_characters,
            "plant_and_payoff_map": plants,
            # Preserved blocks pass through verbatim in WHATEVER shape
            # the source carries (dict, per-scene list, or scalar) —
            # shape-narrowing here previously dropped list-shaped
            # director_sync / strict_non_verbal_lock on re-export.
            "director_sync": copy.deepcopy(director_sync)
            if director_sync is not None and director_sync != ""
            else default_director_sync(bounds, scene_list),
            "anti_loop_markers": final_anti_loop,
            "strict_non_verbal_lock": copy.deepcopy(strict_non_verbal_lock)
            if strict_non_verbal_lock is not None and strict_non_verbal_lock != ""
            else strict_non_verbal_lock_for_roster(roster_names),
            "render_pipeline_policy": copy.deepcopy(render_pipeline_policy)
            if render_pipeline_policy is not None and render_pipeline_policy != ""
            else default_render_pipeline_policy(),
            "scenes": scene_list,
        }
    )
    return result


def _pick_field(scene: dict[str, Any], field: str) -> tuple[Any, str | None, bool]:
    """Return (value, alias_used, present) for a canonical scene field."""
    for key in _FIELD_ALIASES.get(field, (field,)):
        if key in scene:
            return scene.get(key), (key if key != field else None), True
    return None, None, False


def validate_storyline(
    storyline: Any,
    roster_names: Iterable[str],
    act_bounds: Iterable[Any],
) -> tuple[list[str], list[str], dict[str, Any] | None]:
    """Validate an uploaded storyline; return (errors, warnings, normalized).

    The payload is first unwrapped/derived by
    ``normalize_storyline_payload`` (legacy envelopes such as the Export
    JSON ``{data: {scenes: [...]}}`` package are accepted with warnings).
    ``normalized`` is None whenever ``errors`` is non-empty. On success it
    carries ``total_scenes``, ``structure_type``, ``logline``, ``theme``,
    ``acts`` (raw passthrough or None), ``plant_and_payoff_map`` (cleaned
    entries or None), ``characters``/``character_roster`` (canonical
    passthrough with ``dialogue_mode`` filled), the preserved canonical
    blocks (``master_blueprint``, ``director_sync``, ``anti_loop_markers``,
    ``strict_non_verbal_lock``, ``render_pipeline_policy`` — verbatim or
    derived defaults), ``characters_matched`` (roster-order names used by
    at least one scene), ``unknown_characters`` (roster-warning names,
    preserved in scenes), normalization diagnostics
    (``unwrapped_from``/``inspected_paths``), and ``scenes`` sorted by
    scene_number with canonical keys and acts derived/corrected from
    ``act_bounds``. ``plot_summary``/``beat_goal``/``conflict`` text is
    never wiped: required-field failures are hard errors naming the scene.
    """
    errors: list[str] = []
    warnings: list[str] = []
    if not isinstance(storyline, dict):
        return ["storyline must be a JSON object (inspected_paths=['$'], scene_count=0)."], warnings, None

    normalized_payload = normalize_storyline_payload(storyline)
    warnings.extend(normalized_payload["warnings"])
    inspected_paths = list(normalized_payload["inspected_paths"])
    unwrapped_from = normalized_payload["unwrapped_from"]
    storyline = normalized_payload["storyline"]
    if not isinstance(storyline, dict):
        return ["storyline must be a JSON object."], warnings, None

    project_block = storyline.get("project") if isinstance(storyline.get("project"), dict) else {}

    raw_scenes = storyline.get("scenes")
    if not isinstance(raw_scenes, list) or not raw_scenes:
        return (
            [
                "No scenes found: scenes must be a non-empty array at one of "
                f"{', '.join(SCENE_CANDIDATE_PATHS)} "
                f"(scene_count=0, inspected_paths={inspected_paths!r}). "
                "Upload the canonical storyline/template JSON or an Export JSON package."
            ],
            warnings,
            None,
        )
    total = len(raw_scenes)
    bounds = normalize_bounds(act_bounds)

    # Declared total (top level wins over project block) must equal scenes length.
    declared_raw: Any = None
    declared_present = False
    for container in (storyline, project_block):
        if "total_scenes" in container:
            declared_raw = container.get("total_scenes")
            declared_present = True
            break
    if declared_present:
        declared = _coerce_int(declared_raw)
        if declared is None:
            errors.append(f"declared total_scenes must be an integer (got {declared_raw!r}).")
        elif declared != total:
            errors.append(
                f"declared total_scenes ({declared}) does not equal scenes length ({total})."
            )

    roster = [_text(name) for name in roster_names if _text(name)]
    # Canonical roster spellings (locked names in lock spelling, deduped,
    # roster order preserved) — the single spelling every layer agrees on.
    roster_canonical: list[str] = []
    for _roster_name in roster:
        _canonical_roster_name = canonical_character_spelling(_roster_name, roster)
        if _canonical_roster_name not in roster_canonical:
            roster_canonical.append(_canonical_roster_name)
    roster_canonical_set = set(roster_canonical)

    numbers: list[int] = []
    unknown_characters: set[str] = set()
    unknown_scenes: dict[str, list[int]] = {}
    normalized_scenes: list[dict[str, Any]] = []

    for position, raw_scene in enumerate(raw_scenes, start=1):
        if not isinstance(raw_scene, dict):
            errors.append(f"scenes[{position}] must be an object.")
            continue

        raw_number = raw_scene.get("scene_number")
        if isinstance(raw_number, bool) or not isinstance(raw_number, int):
            errors.append(
                f"scene at position {position}: scene_number must be an integer (got {raw_number!r})."
            )
            continue
        numbers.append(raw_number)
        scene_number = raw_number
        label = f"scene {scene_number}"

        values: dict[str, str] = {}
        for field in ("title", "location", "beat_goal", "plot_summary", "conflict", "time_of_day", "transition_out"):
            value, alias_used, present = _pick_field(raw_scene, field)
            if alias_used:
                warnings.append(f"{label}: used alias '{alias_used}' for '{field}'.")
            if field in _REQUIRED_SCENE_FIELDS:
                if not present:
                    errors.append(f"{label}: missing required field '{field}'.")
                    values[field] = ""
                elif not isinstance(value, str) or not value.strip():
                    errors.append(f"{label}: field '{field}' must be a non-empty string.")
                    values[field] = ""
                else:
                    values[field] = value.strip()
            else:
                if not present:
                    warnings.append(f"{label}: missing optional field '{field}' filled with empty default.")
                    values[field] = ""
                elif value is None:
                    values[field] = ""
                elif not isinstance(value, str):
                    warnings.append(f"{label}: field '{field}' was not a string; converted to text.")
                    values[field] = _text(value)
                else:
                    values[field] = value.strip()

        # characters_present: canonical roster spelling, deduped.
        canonical_present: list[str] = []
        if "characters_present" not in raw_scene:
            warnings.append(f"{label}: missing 'characters_present' filled with empty default.")
        elif not isinstance(raw_scene.get("characters_present"), list):
            errors.append(f"{label}: 'characters_present' must be a list of character names.")
        else:
            for entry in raw_scene["characters_present"]:
                if not isinstance(entry, str) or not entry.strip():
                    errors.append(f"{label}: 'characters_present' entries must be non-empty strings.")
                    continue
                cleaned = entry.strip()
                canonical = canonical_character_spelling(cleaned, roster)
                if roster and canonical not in roster_canonical_set:
                    # Roster warning, not a hard error: preserve the name
                    # (in canonical spelling — locked variants such as
                    # 'ignis' become 'Ignis') so plot/beat text is never
                    # wiped and the user can auto-sync the roster or fix
                    # exact scenes. The verbatim entry is named in the
                    # casing warning below when it was rewritten.
                    unknown_characters.add(canonical)
                    unknown_scenes.setdefault(canonical, []).append(scene_number)
                if canonical != cleaned:
                    if canonical_lock_spelling(cleaned) is not None:
                        warnings.append(
                            f"{label}: character '{cleaned}' normalized to canonical lock spelling '{canonical}'."
                        )
                    else:
                        warnings.append(
                            f"{label}: character '{cleaned}' normalized to roster spelling '{canonical}'."
                        )
                if canonical is not None and canonical not in canonical_present:
                    canonical_present.append(canonical)

        # act: keep only when it agrees with the bounds; otherwise derive.
        derived_act = act_for_scene(scene_number, bounds) if bounds else _coerce_int(raw_scene.get("act")) or 1
        raw_act = raw_scene.get("act", raw_scene.get("act_number"))
        supplied_act = _coerce_int(raw_act)
        if supplied_act is None:
            warnings.append(f"{label}: act missing or invalid; derived act {derived_act} from scene_number.")
            act_value = derived_act
        elif supplied_act != derived_act:
            warnings.append(
                f"{label}: act {supplied_act} is outside the act bounds for this scene; derived act {derived_act}."
            )
            act_value = derived_act
        else:
            act_value = supplied_act

        normalized_scene = {
            "scene_number": scene_number,
            "act": act_value,
            "title": values.get("title", ""),
            "location": values.get("location", ""),
            "time_of_day": values.get("time_of_day", ""),
            "characters_present": canonical_present,
            "beat_goal": values.get("beat_goal", ""),
            "conflict": values.get("conflict", ""),
            "plot_summary": values.get("plot_summary", ""),
            "transition_out": values.get("transition_out", ""),
        }
        normalized_scenes.append(carry_scene_extras(normalized_scene, raw_scene))

    if unknown_characters:
        details = "; ".join(
            f"{name} (scenes {sorted(set(unknown_scenes.get(name, [])))})"
            for name in sorted(unknown_characters)
        )
        warnings.append(
            "Unknown character(s) in characters_present (not in project roster): "
            + details
            + ". Preserved verbatim on import — enable auto_sync_roster to add "
            "them to the project cast, or fix the names in those scenes."
        )

    if normalized_scenes:
        closing_scene = max(normalized_scenes, key=lambda s: s["scene_number"])
        if not _text(closing_scene.get("transition_out")):
            warnings.append(
                f"scene {closing_scene['scene_number']}: closing scene has no transition_out; "
                "expected 'FADE OUT.' per the 6.1.0 contract (re-export fills it)."
            )

    # Contiguity: unique 1..N with no gaps, duplicates, or out-of-range values.
    duplicates = sorted({n for n in numbers if numbers.count(n) > 1})
    if duplicates:
        errors.append(f"duplicate scene_number(s): {duplicates}.")
    expected = list(range(1, total + 1))
    missing = [n for n in expected if n not in set(numbers)]
    if missing:
        errors.append(
            f"missing scene_number(s) {missing}: scenes must be contiguous 1..{total} with no gaps."
        )
    out_of_range = sorted({n for n in numbers if n < 1 or n > total})
    if out_of_range:
        errors.append(f"scene_number(s) out of range 1..{total}: {out_of_range}.")

    if errors:
        return errors, warnings, None

    normalized_scenes.sort(key=lambda s: s["scene_number"])
    used = {name for scene in normalized_scenes for name in scene["characters_present"]}
    characters_matched = (
        [name for name in roster_canonical if name in used] if roster else sorted(used)
    )

    plant_map: list[dict[str, Any]] | None = None
    if "plant_and_payoff_map" in storyline:
        _imp_proj_total = _coerce_int(project_block.get("project_total_scenes"))
        _imp_batch_end = max(numbers) if numbers else total
        cleaned_map = _clean_plant_map(
            storyline.get("plant_and_payoff_map"),
            total,
            project_total_scenes=_imp_proj_total,
            batch_end_scene=_imp_batch_end,
        )
        raw_map = storyline.get("plant_and_payoff_map")
        raw_count = len(raw_map) if isinstance(raw_map, list) else 0
        if len(cleaned_map) < raw_count:
            warnings.append(
                "Dropped invalid plant_and_payoff_map entries (need plant, payoff, and payoff_scene within 1..total_scenes)."
            )
        plant_map = cleaned_map or None

    structure_type = _text(storyline.get("structure_type")) or _text(project_block.get("structure_type")) or None
    logline = (
        _text(storyline.get("logline"))
        or _text(storyline.get("premise"))
        or _text(project_block.get("premise"))
        or None
    )
    theme = _text(storyline.get("theme")) or None
    raw_acts = storyline.get("acts")
    acts = [dict(a) for a in raw_acts if isinstance(a, dict)] if isinstance(raw_acts, list) else None

    # Canonical characters passthrough: dialogue_mode filled/coerced so
    # re-export speaks the same modes the template declared.
    raw_characters = storyline.get("characters") if isinstance(storyline.get("characters"), list) else None
    canonical_characters: list[dict[str, Any]] | None = None
    if raw_characters is not None:
        canonical_characters = []
        for entry in raw_characters:
            if not isinstance(entry, dict):
                continue
            character = copy.deepcopy(entry)
            explicit = character.get("dialogue_mode")
            if explicit is not None and not (
                isinstance(explicit, str) and explicit.strip().upper() in DIALOGUE_MODES
            ):
                warnings.append(
                    f"character '{_text(character.get('name'))}': invalid dialogue_mode "
                    f"{explicit!r}; coerced via strict non-verbal lock rules."
                )
            raw_character_name = _text(character.get("name"))
            canonical_name = canonical_character_spelling(raw_character_name, roster)
            if canonical_name != raw_character_name:
                warnings.append(
                    f"character '{raw_character_name}': normalized to canonical spelling '{canonical_name}'."
                )
                character["name"] = canonical_name
            character["dialogue_mode"] = dialogue_mode_for_name(
                character.get("name"),
                explicit,
                voice_dna_profile=character.get("voice_dna_profile"),
                narrative_summary=character.get("narrative_summary"),
            )
            canonical_characters.append(character)

    project_roster_raw = project_block.get("character_roster")
    file_roster = (
        [canonical_character_spelling(_text(n), roster) for n in project_roster_raw if _text(n)]
        if isinstance(project_roster_raw, list)
        else []
    )
    if not file_roster and canonical_characters:
        file_roster = [_text(c.get("name")) for c in canonical_characters if _text(c.get("name"))]
    # Dedupe after canonicalization (e.g. a file listing both 'Ignis' and
    # a drifted 'ignis' collapses to the single canonical spelling).
    _deduped_roster: list[str] = []
    for _roster_entry in file_roster:
        if _roster_entry not in _deduped_roster:
            _deduped_roster.append(_roster_entry)
    character_roster = _deduped_roster or list(roster_canonical if roster else roster)

    # Preserved canonical blocks: verbatim when the file carries them;
    # strict_non_verbal_lock falls back to the roster-derived default.
    preserved_present: list[str] = []
    preserved: dict[str, Any] = {}
    for key in PRESERVED_BLOCK_KEYS:
        if key in storyline and storyline.get(key) is not None:
            preserved[key] = copy.deepcopy(storyline.get(key))
            preserved_present.append(key)
        else:
            preserved[key] = None
    if canonical_characters is not None:
        preserved_present.append("characters")
    if preserved.get("strict_non_verbal_lock") is None:
        preserved["strict_non_verbal_lock"] = strict_non_verbal_lock_for_roster(
            roster or character_roster
        )
    elif isinstance(preserved["strict_non_verbal_lock"], dict):
        lock_names = preserved["strict_non_verbal_lock"].get("characters")
        if isinstance(lock_names, list):
            canonical_lock_names = [
                canonical_character_spelling(str(n).strip(), roster or character_roster)
                if isinstance(n, str)
                else n
                for n in lock_names
            ]
            if canonical_lock_names != lock_names:
                rewrites = [
                    f"'{before}' -> '{after}'"
                    for before, after in zip(lock_names, canonical_lock_names)
                    if before != after
                ]
                warnings.append(
                    "strict_non_verbal_lock characters normalized to canonical spelling: "
                    + ", ".join(rewrites)
                    + "."
                )
                preserved["strict_non_verbal_lock"] = {
                    **preserved["strict_non_verbal_lock"],
                    "characters": canonical_lock_names,
                }
                lock_names = canonical_lock_names
            lock_roster = {n.lower() for n in (roster or character_roster)}
            stray = [
                str(n).strip()
                for n in lock_names
                if lock_roster and str(n).strip().lower() not in lock_roster
            ]
            if stray:
                warnings.append(
                    "strict_non_verbal_lock characters not in project roster (preserved verbatim): "
                    + ", ".join(stray)
                    + "."
                )
    elif isinstance(preserved["strict_non_verbal_lock"], list):
        lock_list = preserved["strict_non_verbal_lock"]
        canonical_lock_list = [
            canonical_character_spelling(str(n).strip(), roster or character_roster)
            if isinstance(n, str)
            else n
            for n in lock_list
        ]
        if canonical_lock_list != lock_list:
            rewrites = [
                f"'{before}' -> '{after}'"
                for before, after in zip(lock_list, canonical_lock_list)
                if before != after
            ]
            warnings.append(
                "strict_non_verbal_lock characters normalized to canonical spelling: "
                + ", ".join(rewrites)
                + "."
            )
            preserved["strict_non_verbal_lock"] = canonical_lock_list

    normalized = {
        "total_scenes": total,
        "structure_type": structure_type,
        "logline": logline,
        "theme": theme,
        "acts": acts,
        "plant_and_payoff_map": plant_map,
        "characters": canonical_characters,
        "character_roster": character_roster,
        "characters_matched": characters_matched,
        "unknown_characters": sorted(unknown_characters),
        "unknown_character_scenes": {
            name: sorted(set(unknown_scenes.get(name, []))) for name in sorted(unknown_characters)
        },
        "master_blueprint": preserved.get("master_blueprint"),
        "director_sync": preserved.get("director_sync"),
        "anti_loop_markers": preserved.get("anti_loop_markers"),
        "strict_non_verbal_lock": preserved.get("strict_non_verbal_lock"),
        "render_pipeline_policy": preserved.get("render_pipeline_policy"),
        "preserved_present": preserved_present,
        "unwrapped_from": unwrapped_from,
        "inspected_paths": inspected_paths,
        "detected_keys": normalized_payload.get("detected_keys") or [],
        "envelope_path": normalized_payload.get("envelope_path"),
        "raw_scene_type": normalized_payload.get("raw_scene_type"),
        "missing_scene_numbers": missing,
        "duplicate_scene_numbers": duplicates,
        "out_of_range_scene_numbers": out_of_range,
        "scenes": normalized_scenes,
    }
    return errors, warnings, normalized


_TOD_TAIL_RE = re.compile(
    r"\s*-\s*(?:DAY|NIGHT|DAWN|DUSK|SUNSET|SUNRISE|MORNING|EVENING|CONTINUOUS|LATER|MAGIC HOUR|ECLIPSE|WHITEOUT)"
    r"(?:\s*(?P<annotation>\([^)]*\)))?\s*$",
    re.IGNORECASE,
)


def build_slugline(location: Any, time_of_day: Any = "", title: Any = "") -> str:
    """Build a SceneModel slugline from storyline location/time/title parts."""
    loc = " ".join(_text(location).split()) or (" ".join(_text(title).split()) or "LOCATION")
    tod = " ".join(_text(time_of_day).split()).upper() or "DAY"
    prefix = "INT."
    upper = loc.upper()
    for candidate in ("INT/EXT.", "EXT.", "INT."):
        if upper.startswith(candidate):
            prefix = candidate.rstrip(".") + "."
            loc = loc[len(candidate):].strip(" .")
            break
    annotation = ""
    tail = _TOD_TAIL_RE.search(loc)
    if tail:
        loc = loc[: tail.start()].strip()
        annotation = f" {tail.group('annotation')}" if tail.group("annotation") else ""
    slugline = f"{prefix} {loc} - {tod}{annotation}"
    return " ".join(slugline.split())[:255]


def build_beat_sheet(normalized_scenes: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Map validated storyline scenes onto SceneBeat dicts for treatment storage.

    ``beat_goal`` becomes both narrative_goal and dramatic_objective;
    ``plot_summary`` becomes information_revealed; missing conflict/transition
    text is filled from the scene itself so the stored beats stay complete.
    Storyline-only keys (title, location, characters_present, ...) ride along
    as extra dict keys beside the SceneBeat fields.
    """
    beats: list[dict[str, Any]] = []
    for scene in normalized_scenes:
        conflict = _text(scene.get("conflict"))
        transition = _text(scene.get("transition_out"))
        characters_present = [str(c) for c in scene.get("characters_present") or []]
        beat = SceneBeat(
            scene_number=int(scene["scene_number"]),
            act_number=int(scene.get("act") or 1),
            slugline=build_slugline(scene.get("location"), scene.get("time_of_day"), scene.get("title")),
            narrative_goal=_text(scene.get("beat_goal")),
            dramatic_objective=_text(scene.get("beat_goal")),
            character_objective=(
                f"{characters_present[0]} pursues the scene objective" if characters_present else ""
            ),
            conflict=conflict or "Dramatic opposition pressures the scene objective.",
            obstacle=conflict or "Concrete obstacle forces a changed decision, not restated exposition",
            emotional_state_before="State at scene opening",
            emotional_state_after="Changed state by scene end",
            information_revealed=_text(scene.get("plot_summary")),
            decision_or_reversal=transition or "Decision under pressure changes the next scene's options",
            transition_to_next_scene=transition,
        )
        beat_dict = beat.model_dump(mode="json")
        beat_dict.update(
            {
                "title": _text(scene.get("title")),
                "location": _text(scene.get("location")),
                "time_of_day": _text(scene.get("time_of_day")),
                "characters_present": characters_present,
                "beat_goal": _text(scene.get("beat_goal")),
                "plot_summary": _text(scene.get("plot_summary")),
            }
        )
        carry_scene_extras(beat_dict, scene)
        beats.append(beat_dict)
    beats.sort(key=lambda b: int(b["scene_number"]))
    return beats


CROSS_CHUNK_LEDGER_KEY = "cross_chunk_ledger"


def _state_index_from_label(state: Any) -> int:
    text = str(state or "").strip()
    m = re.search(r"(\d+)", text)
    if not m:
        return 1
    return max(1, min(5, int(m.group(1))))


def _state_label_from_index(idx: int) -> str:
    clamped = max(1, min(5, int(idx)))
    return f"#State 0{clamped}"


def _progress_state_for_scene(scene_num: int, project_total: int) -> tuple[int, str]:
    total = max(1, int(project_total or 1))
    ratio = max(0.0, float(scene_num) / float(total))
    if ratio <= 0.125:
        idx = 1
    elif ratio <= 0.375:
        idx = 2
    elif ratio <= 0.625:
        idx = 3
    elif ratio <= 0.875:
        idx = 4
    else:
        idx = 5
    return idx, _state_label_from_index(idx)


def extract_cross_chunk_ledger(settings: dict[str, Any] | None) -> dict[str, Any]:
    """Read the persisted cross-chunk state ledger from ``project.settings``."""
    raw = (settings or {}).get(CROSS_CHUNK_LEDGER_KEY) if isinstance(settings, dict) else None
    if not isinstance(raw, dict):
        return {
            "version": "1.0",
            "last_character_states": {},
            "open_plants": [],
            "timeline_cursor": {},
        }
    return {
        "version": str(raw.get("version") or "1.0"),
        "last_character_states": copy.deepcopy(raw.get("last_character_states"))
        if isinstance(raw.get("last_character_states"), dict)
        else {},
        "open_plants": copy.deepcopy(raw.get("open_plants"))
        if isinstance(raw.get("open_plants"), list)
        else [],
        "timeline_cursor": copy.deepcopy(raw.get("timeline_cursor"))
        if isinstance(raw.get("timeline_cursor"), dict)
        else {},
    }


def update_cross_chunk_ledger(
    existing_ledger: dict[str, Any] | None,
    *,
    scenes: Iterable[dict[str, Any]],
    treatment: dict[str, Any] | None = None,
    characters: Iterable[Any] | None = None,
    project_total_scenes: int | None = None,
) -> dict[str, Any]:
    """Update the cross-chunk state ledger deterministically after a chunk commit.

    Supports safe per-scene/per-chunk retries: when advancing forward
    (``scene_number > prev_scene``), character state indices never regress below
    the prior chunk's state; when retrying an existing or earlier range,
    states are bounded cleanly without inflating past the target scale.
    """
    ledger = extract_cross_chunk_ledger({CROSS_CHUNK_LEDGER_KEY: existing_ledger} if existing_ledger else None)
    scene_list = [s for s in (scenes or []) if isinstance(s, dict)]
    if not scene_list:
        return ledger

    scene_nums = [
        n for n in (_coerce_int(s.get("scene_number")) for s in scene_list) if n is not None and n > 0
    ]
    batch_end = max(scene_nums) if scene_nums else 0
    try:
        treat_total = _coerce_int((treatment or {}).get("total_scenes"))
    except Exception:
        treat_total = None
    proj_total = max(
        int(project_total_scenes or 0),
        int(treat_total or 0),
        batch_end,
        1,
    )

    last_states: dict[str, Any] = dict(ledger.get("last_character_states") or {})
    roster: list[str] = []
    for ch in characters or []:
        if isinstance(ch, dict):
            name = _text(ch.get("name"))
        else:
            name = _text(getattr(ch, "name", None))
        if name and name not in roster:
            roster.append(name)

    sorted_scenes = sorted(scene_list, key=lambda s: _coerce_int(s.get("scene_number")) or 0)
    for sc in sorted_scenes:
        snum = _coerce_int(sc.get("scene_number"))
        if not snum or snum <= 0:
            continue
        computed_idx, _ = _progress_state_for_scene(snum, proj_total)
        explicit_state = sc.get("recommended_character_state")
        if explicit_state:
            computed_idx = max(computed_idx, _state_index_from_label(explicit_state))
        present = sc.get("characters_present")
        names_for_scene = (
            [canonical_character_spelling(str(n), roster) for n in present if _text(n)]
            if isinstance(present, list) and present
            else roster
        )
        for name in names_for_scene:
            prev = last_states.get(name) if isinstance(last_states.get(name), dict) else {}
            prev_scene = _coerce_int(prev.get("scene_number")) or 0
            prev_idx = _coerce_int(prev.get("state_index")) or 1
            if snum > prev_scene:
                next_idx = max(prev_idx, computed_idx)
            else:
                # Safe retry on same/earlier scene: keep within [1, computed_idx]
                next_idx = computed_idx
            last_states[name] = {
                "state": _state_label_from_index(next_idx),
                "state_index": next_idx,
                "scene_number": max(snum, prev_scene) if snum > prev_scene else snum,
                "min_state_index": min(prev_idx, next_idx) if prev_idx else next_idx,
                "max_state_index": 5,
            }

    raw_plants = (treatment or {}).get("plant_and_payoff_map") if isinstance(treatment, dict) else []
    cleaned_plants = _clean_plant_map(
        raw_plants or [],
        len(scene_list),
        project_total_scenes=proj_total,
        batch_end_scene=batch_end,
    )
    open_plants = [
        p
        for p in cleaned_plants
        if (_coerce_int(p.get("payoff_scene")) or 0) > batch_end
    ]

    last_scene = sorted_scenes[-1]
    last_snum = _coerce_int(last_scene.get("scene_number")) or batch_end
    last_act = _coerce_int(last_scene.get("act_number") or last_scene.get("act")) or 1
    prev_cursor = ledger.get("timeline_cursor") if isinstance(ledger.get("timeline_cursor"), dict) else {}
    prev_end = _coerce_int(prev_cursor.get("end_scene")) or 0

    return {
        "version": "1.0",
        "last_character_states": last_states,
        "open_plants": open_plants,
        "timeline_cursor": {
            "last_scene_number": last_snum,
            "end_scene": max(prev_end, batch_end),
            "act_number": last_act,
            "project_total_scenes": proj_total,
        },
    }


def format_ledger_seam_context(ledger: dict[str, Any] | None, start_scene: int) -> str:
    """Render a compact cross-chunk ledger block for subsequent chunk prompts."""
    if not isinstance(ledger, dict):
        return ""
    states = ledger.get("last_character_states")
    plants = ledger.get("open_plants")
    cursor = ledger.get("timeline_cursor")
    lines: list[str] = []
    if isinstance(cursor, dict) and cursor.get("end_scene"):
        lines.append(
            f"Cursor: completed through Scene {cursor.get('end_scene')} / {cursor.get('project_total_scenes') or '?'} "
            f"(Act {cursor.get('act_number') or 1}); resuming at Scene {start_scene}."
        )
    if isinstance(states, dict) and states:
        state_summary = ", ".join(
            f"{name}={info.get('state', '#State 01')} (Sc {info.get('scene_number', '?')})"
            for name, info in sorted(states.items())
            if isinstance(info, dict)
        )
        if state_summary:
            lines.append(f"Character states (monotonic floor): {state_summary}")
    if isinstance(plants, list) and plants:
        plant_summary = "; ".join(
            f"{str(p.get('plant') or '')[:60]} -> payoff Sc {p.get('payoff_scene')}"
            for p in plants[:8]
            if isinstance(p, dict)
        )
        if plant_summary:
            lines.append(f"Open deferred plants: {plant_summary}")
    if not lines:
        return ""
    return "[CROSS-CHUNK STATE LEDGER]\n" + "\n".join(lines)



