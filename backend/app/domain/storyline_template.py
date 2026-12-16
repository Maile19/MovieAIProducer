"""JSON storyline template export + import validation for Blue Screen projects.

Pure helpers shared by the ``storyline-template`` (download) and
``import-storyline`` (upload) blueprint endpoints in ``scenes.py``. This
module owns no DB access: callers pass roster names, act bounds (tuples
from ``screenwriter.get_act_bounds``), and cast rows already loaded from
the database, and receive plain dicts.

Import contract (see ``validate_storyline``): scenes must be numbered
contiguously 1..N, required text fields must be non-empty, and every
``characters_present`` entry must match the project roster
case-insensitively. Soft problems (missing optional fields, missing or
out-of-range acts, casing drift) are repaired with warnings instead of
failing the import.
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
        name = _text(_get(character, "name", default="")) or "Unnamed"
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

        blue_screen.append(
            {
                "name": name,
                "role": role,
                "narrative_summary": narrative_summary,
                "base_visual_prompt": base_prompt,
                "voice_dna_profile": voice_dna,
                "states": states,
            }
        )
    return blue_screen


def _clean_plant_map(raw: Any, total_scenes: int) -> list[dict[str, Any]]:
    entries: list[dict[str, Any]] = []
    if not isinstance(raw, list):
        return entries
    for entry in raw:
        if not isinstance(entry, dict):
            continue
        plant = _text(entry.get("plant"))
        payoff = _text(entry.get("payoff"))
        payoff_scene = _coerce_int(entry.get("payoff_scene"))
        if plant and payoff and payoff_scene is not None and 1 <= payoff_scene <= total_scenes:
            entries.append(
                {"plant": plant, "payoff": payoff, "payoff_scene": payoff_scene}
            )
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
) -> dict[str, Any]:
    """Build the downloadable fill-in template for one project."""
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
    return {
        "template_version": TEMPLATE_VERSION,
        "kind": TEMPLATE_KIND,
        "instructions": copy.deepcopy(_TEMPLATE_INSTRUCTIONS),
        "project": {
            "id": str(project_id),
            "title": str(title or ""),
            "premise": str(premise or ""),
            "total_scenes": total,
            "structure_type": str(structure_type or "4_act"),
            "act_bounds": act_bounds_dicts(bounds),
        },
        "master_blueprint": {
            "slug": V61_SLUG,
            "version": V61_VERSION,
            "name": V61_NAME,
            "quality_aspects": list(CANONICAL_QUALITY_ASPECTS),
            "guidance": _BLUEPRINT_GUIDANCE,
        },
        "characters": copy.deepcopy(characters),
        "plant_and_payoff_map": plants,
        "scenes": [
            {
                "scene_number": number,
                "act": act_for_scene(number, bounds),
                "title": "",
                "location": "",
                "time_of_day": "",
                "characters_present": list(roster_names),
                "beat_goal": "",
                "conflict": "",
                "plot_summary": "",
                "transition_out": "",
            }
            for number in range(1, total + 1)
        ],
    }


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

    ``normalized`` is None whenever ``errors`` is non-empty. On success it
    carries ``total_scenes``, ``structure_type``, ``logline``, ``theme``,
    ``acts`` (raw passthrough or None), ``plant_and_payoff_map`` (cleaned
    entries or None), ``characters_matched`` (roster-order names used by at
    least one scene), and ``scenes`` sorted by scene_number with canonical
    keys and acts derived/corrected from ``act_bounds``.
    """
    errors: list[str] = []
    warnings: list[str] = []
    if not isinstance(storyline, dict):
        return ["storyline must be a JSON object."], warnings, None

    project_block = storyline.get("project") if isinstance(storyline.get("project"), dict) else {}

    raw_scenes = storyline.get("scenes")
    if not isinstance(raw_scenes, list) or not raw_scenes:
        return ["storyline.scenes must be a non-empty list."], warnings, None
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
    roster_by_lower: dict[str, str] = {}
    for name in roster:
        roster_by_lower.setdefault(name.lower(), name)

    numbers: list[int] = []
    unknown_characters: set[str] = set()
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
                canonical = roster_by_lower.get(cleaned.lower())
                if canonical is None:
                    if roster:
                        unknown_characters.add(cleaned)
                    else:
                        canonical = cleaned
                elif canonical != cleaned:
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

        normalized_scenes.append(
            {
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
        )

    if unknown_characters:
        errors.append(
            "Unknown character(s) in characters_present (not in project roster): "
            + ", ".join(sorted(unknown_characters))
            + "."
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
    characters_matched = [name for name in roster if name in used] if roster else sorted(used)

    plant_map: list[dict[str, Any]] | None = None
    if "plant_and_payoff_map" in storyline:
        cleaned_map = _clean_plant_map(storyline.get("plant_and_payoff_map"), total)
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

    normalized = {
        "total_scenes": total,
        "structure_type": structure_type,
        "logline": logline,
        "theme": theme,
        "acts": acts,
        "plant_and_payoff_map": plant_map,
        "characters_matched": characters_matched,
        "scenes": normalized_scenes,
    }
    return errors, warnings, normalized


_TOD_TAIL_RE = re.compile(
    r"\s*-\s*(DAY|NIGHT|DAWN|DUSK|SUNSET|SUNRISE|MORNING|EVENING|CONTINUOUS|LATER|MAGIC HOUR)\s*$",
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
    loc = _TOD_TAIL_RE.sub("", loc).strip()
    slugline = f"{prefix} {loc} - {tod}"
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
        beats.append(beat_dict)
    beats.sort(key=lambda b: int(b["scene_number"]))
    return beats


