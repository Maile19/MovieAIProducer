"""Polya AI (Skill: Screenwriter) Character & State Architecture Engine.

Provides cinematic ensemble cast generation, isolated single-character generation,
and isolated per-character re-generation adhering to the Hollywood Screenwriter persona.
Operates strictly text-only with zero automatic image rendering.
"""

from __future__ import annotations

from datetime import datetime, timezone
import asyncio
import hashlib
import json
import logging
import math
import os
import random
import re
import time
from typing import Any, Literal

import httpx
from pydantic import BaseModel, Field, field_validator

from backend.app.core.config import get_settings
from backend.app.domain.catalog import LIGHTING_MATRIX, STYLE_CATALOG, validate_matrix_code
from backend.app.domain.time_segments import TimeSegment, normalize_time_segments
from backend.app.domain.isolated_training_catalog import (
    effective_project_rag_style,
    effective_project_rag_techniques,
    normalize_cinematic_techniques,
)
from backend.app.domain.master_screenwriter_blueprint import (  # STEP 2 core dramaturgy
    build_scene_metadata,
    clean_narrative_goal,
    default_scale_mode,
    detect_adjacent_beat_repetitions,
    extract_mechanic_labels,
    format_scene_metadata_for_downstream,
    clamp_shot_dialogue,
    max_words_for_shot,
    split_dialogue_by_shot_caps,
    normalize_plant_phrase,
    scale_directive,
)

logger = logging.getLogger("polya.screenwriter")


# ==============================================================================
# Style Taxonomy Families (4-Family Master Matrix for #Style 01 - #Style 18)
# ==============================================================================

STYLE_TAXONOMY_FAMILIES: dict[str, dict[str, Any]] = {
    "photorealistic": {
        "name": "Live Action / Cinematic Photoreal",
        "style_codes": [
            "#Style 01", "#Style 02", "#Style 03", "#Style 04",
            "#Style 05", "#Style 07", "#Style 08", "#Style 12", "#Style 18",
        ],
        "forbidden_negative_tokens": [
            "photorealistic", "photograph", "photography", "35mm film", "cinematic film",
            "hyperrealistic", "lifelike skin", "film grain", "live action", "photo",
            "realistic lighting", "8k uhd", "masterpiece", "award-winning cinematography",
        ],
    },
    "stylized_3d": {
        "name": "Stylized 3D & 2.5D Animation",
        "style_codes": ["#Style 06", "#Style 09", "#Style 10", "#Style 11"],
        "forbidden_negative_tokens": [
            "cartoonish 3d", "cartoonish 3d render", "3d render look", "3d render", "cgi render",
            "stylized 3d", "3d animation", "3d cartoon", "cartoon", "illustration", "anime",
            "pixar", "dreamworks", "arcane", "hextech", "subsurface scattering",
            "cgi", "computer graphics", "3d model", "animation",
        ],
    },
    "stop_motion": {
        "name": "Stop-Motion & Miniature Craft",
        "style_codes": ["#Style 13"],
        "forbidden_negative_tokens": [
            "clay textures", "clay", "plasticine", "stop-motion", "stop motion", "miniature",
            "armature", "fingerprint", "felt", "puppet", "hand-crafted miniature", "stepped motion",
            "cartoon", "illustration", "3d cartoon", "anime", "3d render look",
        ],
    },
    "anime_2d": {
        "name": "2D Animation, Anime & Graphic Novel",
        "style_codes": ["#Style 14", "#Style 15", "#Style 16", "#Style 17"],
        "forbidden_negative_tokens": [
            "anime cel shading", "anime", "cel shading", "cel-shading", "hand-drawn",
            "2d animation", "line art", "manga", "watercolor", "ghibli", "graphic novel",
            "sketch", "comic book art", "2d", "ink wash", "ink line art",
            "cartoon", "illustration",
        ],
    },
}


def get_style_family(style_code: str) -> str:
    """Resolve active style code into one of the 4 canonical Style Taxonomy Families."""
    cleaned = (style_code or "").strip().upper()
    for fam_key, fam_data in STYLE_TAXONOMY_FAMILIES.items():
        if any(cleaned == sc.upper() for sc in fam_data["style_codes"]):
            return fam_key
    return "photorealistic"


def sanitize_negative_prompts_for_style(
    negative_prompts: list[str],
    style_code: str,
) -> list[str]:
    """Deterministically strips style-contradicting tokens from negative prompt clusters
    based on the 4-family Style Taxonomy so that desired style traits are never excluded."""
    family = get_style_family(style_code)
    forbidden = STYLE_TAXONOMY_FAMILIES.get(family, {}).get("forbidden_negative_tokens", [])

    sanitized_clusters: list[str] = []
    for cluster in negative_prompts:
        if not cluster or not isinstance(cluster, str):
            continue
        tokens = [t.strip() for t in cluster.split(",") if t.strip()]
        kept_tokens = []
        for t in tokens:
            t_lower = t.lower()
            has_conflict = False
            for fb in forbidden:
                if fb in t_lower:
                    if family == "anime_2d" and fb == "cartoon" and "3d" in t_lower:
                        continue
                    if family == "photorealistic" and fb == "photo" and t_lower in ("passport photo", "id photo"):
                        continue
                    has_conflict = True
                    break
            if not has_conflict:
                kept_tokens.append(t)

        if kept_tokens:
            sanitized_clusters.append(", ".join(kept_tokens))

    return sanitized_clusters


# ==============================================================================
# Structured Slugline Parser & Style Writing Directives
# ==============================================================================

_SLUG_SETTING_RE = re.compile(
    r"^\s*(?P<setting>(?:INT\.?\s*/\s*EXT\.?|EXT\.?\s*/\s*INT\.?|I\s*/\s*E\.?|INT\.?|EXT\.?))(?=\s|$)(?P<rest>.*)$",
    re.IGNORECASE,
)
_SLUG_TIME_WORD_RE = re.compile(
    r"\b(?:DAY|NIGHT|DAWN|DUSK|TWILIGHT|SUNRISE|SUNSET|MORNING|AFTERNOON|"
    r"EVENING|MIDNIGHT|NOON|LATER|CONTINUOUS|MOMENTS|FLASHBACK|HOUR|"
    r"SAME\s+TIME|PRESENT|DREAM|STORMY|RAINY|OVERCAST)\b",
    re.IGNORECASE,
)

# STEP 1 WIPE: legacy style writing directives / coverage presets / style optics removed.
# Keys retained only so downstream consumers (hermes_engine, scenes, director advisor) keep their contracts.
STYLE_FAMILY_WRITING_DIRECTIVES: dict[str, str] = {
    "photorealistic": "",
    "stylized_3d": "",
    "stop_motion": "",
    "anime_2d": "",
}

COVERAGE_STYLE_PRESETS: dict[str, dict[str, Any]] = {
    "classic_coverage": {"id": "classic_coverage", "label": "classic_coverage", "description": "", "shot_blueprints": []},
    "visceral_oner": {"id": "visceral_oner", "label": "visceral_oner", "description": "", "shot_blueprints": []},
    "rapid_montage": {"id": "rapid_montage", "label": "rapid_montage", "description": "", "shot_blueprints": []},
    "intimate_subtext": {"id": "intimate_subtext", "label": "intimate_subtext", "description": "", "shot_blueprints": []},
}

_STYLE_FAMILY_OPTICS_DEFAULTS: dict[str, dict[str, str]] = {
    fam: {"light_code": "#Light 01", "act_code": "#Act 01", "speed_code": "#Speed 01"}
    for fam in ("photorealistic", "stylized_3d", "stop_motion", "anime_2d")
}


def parse_structured_slugline(raw: str) -> dict[str, str]:
    """Parse a screenplay slugline into setting, location, time_of_day, and canonical normalized string."""
    cleaned = re.sub(r"\s+", " ", (raw or "").strip())
    if not cleaned:
        return {"setting": "", "location": "", "time_of_day": "", "normalized": ""}

    match = _SLUG_SETTING_RE.match(cleaned)
    if match:
        raw_setting = re.sub(r"\s+", "", match.group("setting").upper())
        if raw_setting.startswith("INT") and "EXT" in raw_setting:
            setting = "EXT./INT." if raw_setting.startswith("EXT") else "INT./EXT."
        elif raw_setting in ("I/E", "I/E."):
            setting = "I/E"
        elif raw_setting.startswith("INT"):
            setting = "INT."
        else:
            setting = "EXT."
        remainder = match.group("rest").strip()
    else:
        setting = ""
        remainder = cleaned

    remainder = re.sub(r"\s*(?:--+|—|–)\s*", " - ", remainder)
    parts = [p.strip().upper() for p in re.split(r"\s+-\s+", remainder) if p.strip()]

    location = ""
    time_of_day = ""
    if len(parts) == 1:
        location = parts[0]
    elif len(parts) >= 2:
        if _SLUG_TIME_WORD_RE.search(parts[-1]):
            location = " - ".join(parts[:-1])
            time_of_day = parts[-1]
        else:
            location = " - ".join(parts)

    prefix_loc = f"{setting} {location}".strip() if (setting or location) else ""
    normalized = f"{prefix_loc} - {time_of_day}" if (prefix_loc and time_of_day) else (prefix_loc or time_of_day)
    return {
        "setting": setting,
        "location": location,
        "time_of_day": time_of_day,
        "normalized": normalized,
    }



# ==============================================================================
# Domain Schemas & Contracts
# ==============================================================================

class SceneBlueprintItem(BaseModel):
    """Individual scene blueprint unit generated by Polya AI Screenwriter."""

    scene_number: int = Field(ge=1, description="Scene sequence number")
    slugline: str = Field(description="Screenplay slugline (e.g. EXT. LOCATION - TIME)")
    narrative_goal: str = Field(description="Dramatic objective and character beat")
    cue_type: Literal["dialogue", "sfx", "action"] = Field(default="dialogue")
    dialogue: str = Field(default="", description="Calibrated dialogue line")
    speaker: str = Field(default="", description="Name of character speaking")
    is_fallback: bool = Field(default=False)
    # Act 2-4 quality patch: structured mechanic metadata (additive, backward-compatible).
    scene_metadata: dict[str, Any] = Field(default_factory=dict)
    retention_mechanisms: list[str] = Field(default_factory=list)

def calculate_tension_words_limit(narrative_goal: str, duration_sec: float) -> int:
    """Dynamically clamp dialogue length based on scene tension markers and duration."""
    tension_keywords = ["chase", "battle", "combat", "ambush", "escape", "collapse"]
    goal_lower = narrative_goal.lower()
    tension_limit = 12 if any(keyword in goal_lower for keyword in tension_keywords) else 28

    # Combined: min(tension_limit, floor(duration_sec * 2.8))
    wps_limit = int(max(1, duration_sec * 2.8))
    return min(tension_limit, wps_limit)



class ActBlueprintData(BaseModel):
    """Act-level blueprint with chunked scenes and narrative continuity summary."""

    act_number: int = Field(ge=1, le=5)
    start_scene: int
    end_scene: int
    scenes_count: int
    act_summary: str
    used_fallback: bool = False
    scenes: list[SceneBlueprintItem]


class ActTreatmentItem(BaseModel):
    act_number: int = Field(ge=1, le=5)
    act_title: str
    start_scene: int
    end_scene: int
    dramatic_goal: str
    key_beat: str


class MasterTreatmentData(BaseModel):
    """Phase A Master Story Treatment produced by Polya AI Screenwriter."""

    title: str
    logline: str
    theme: str
    dramatic_premise: str
    total_scenes: int
    structure_type: str = "4_act"
    structure_name: str = "Hollywood 4-Act Structure"
    acts: list[ActTreatmentItem] = Field(min_length=3, max_length=5)
    act_summaries: dict[str, str] = Field(default_factory=dict)
    cold_open_30s: dict[str, Any] | None = None
    used_fallback: bool = False
    generated_at: str = Field(default_factory=lambda: datetime.now(timezone.utc).isoformat())


# STEP 1 WIPE: legacy structure labels/percentages removed; keys/counts kept for contract compatibility.
STRUCTURE_DEFINITIONS: dict[str, dict[str, Any]] = {
    _st: {
        "structure_type": _st,
        "label": _st,
        "acts_count": _count,
        "description": "",
        "act_labels": [
            {"act_number": _n + 1, "title": f"Act {_n + 1}", "percentage": f"{100.0 / _count:.1f}%"}
            for _n in range(_count)
        ],
    }
    for _st, _count in (("3_act", 3), ("4_act", 4), ("youtube_viral", 4), ("5_act", 5))
}


def get_act_bounds(total_scenes: int, structure_type: str = "4_act") -> list[tuple[int, int]]:
    """STEP 1 neutral equal partition: zero gaps/overlaps, exact sum, no legacy anchors."""
    st = (structure_type or "4_act").lower().strip()
    num_acts = 3 if st == "3_act" else 5 if st in ("5_act", "five_act") else 4
    safe_total = max(num_acts, int(total_scenes or num_acts))
    bounds: list[tuple[int, int]] = []
    prev_end = 0
    for idx in range(num_acts):
        if idx == num_acts - 1:
            end = safe_total
        else:
            end = int(round(safe_total * (idx + 1) / num_acts))
            end = max(prev_end + 1, min(end, safe_total - (num_acts - 1 - idx)))
        bounds.append((prev_end + 1, end))
        prev_end = end
    return bounds


def build_shot_time_segments(
    raw_segments: Any,
    duration_seconds: float,
    *,
    is_oner: bool = False,
    fallback_action: str = "",
    fallback_dialogue: str | None = None,
) -> list[dict[str, Any]]:
    """Validate LLM time_segments for one shot, else deterministic fallback.

    Valid segments are normalized (contiguous, >=1.0s each, ending exactly
    at the shot duration) with the Phase 1 camera lock applied. Any
    malformed LLM output degrades to a single full-shot segment.
    """
    duration = round(float(duration_seconds), 4)
    if isinstance(raw_segments, list) and raw_segments:
        try:
            normalized = normalize_time_segments(
                raw_segments, duration, is_oner=is_oner
            )
            return [seg.model_dump() for seg in normalized]
        except (ValueError, TypeError):
            pass
    return [
        TimeSegment(
            start_sec=0.0,
            end_sec=duration,
            action=str(fallback_action or "").strip(),
            dialogue=fallback_dialogue,
        ).model_dump()
    ]



def _extract_active_ledger(treatment: dict[str, Any], contract: Any = None) -> list[dict[str, Any]]:
    """Ledger entries from contract config first, else treatment (additive, safe)."""
    entries: list[Any] = []
    if contract is not None:
        cfg = getattr(contract, "screenwriter_config", None)
        entries = list(getattr(cfg, "plant_and_payoff_map", []) or [])
    if not entries:
        entries = list((treatment or {}).get("plant_and_payoff_map") or [])
    return [e for e in entries if isinstance(e, dict)]


def _coerce_payoff_scene(entry: dict[str, Any]) -> int:
    for key in ("payoff_scene", "payoff_target_scene", "target_scene"):
        raw = entry.get(key)
        try:
            val = int(raw)  # type: ignore[arg-type]
        except (TypeError, ValueError):
            continue
        if val >= 1:
            return val
    return 0


def _build_ledger_prompt_block(
    *,
    ledger: list[dict[str, Any]],
    act_number: int,
    chunk_start: int,
    chunk_end: int,
    num_acts: int,
) -> str:
    """Inject active plant/payoff ledger into an Act prompt (deterministic).

    Every entry whose payoff window overlaps this chunk — plus ALL entries in
    the final act — is spelled out with: canonical plant phrase (verbatim),
    3-part payoff decomposition mandate, target window +/-1, and the literal
    payoff sentence template the LLM must place in the target scene goal.
    """
    if not ledger:
        return ""
    lines: list[str] = [
        "\n[ACTIVE PLANT-AND-PAYOFF LEDGER — HARD LOCK]",
        "The following plant(s) are ACTIVE for this chunk. Their canonical object phrase and payoff action are locked; do not rename, paraphrase away, or substitute synonyms for the object.",
    ]
    any_active = False
    for entry in ledger:
        plant_raw = str(entry.get("plant") or "").strip()
        payoff_raw = str(entry.get("payoff") or "").strip()
        target = _coerce_payoff_scene(entry)
        window = [n for n in (target - 1, target, target + 1) if n >= 1] if target else []
        in_chunk = bool(window) and any(chunk_start <= n <= chunk_end for n in window)
        is_final_act = act_number >= num_acts
        if not (in_chunk or is_final_act):
            continue
        any_active = True
        canonical = normalize_plant_phrase(plant_raw)
        window_txt = f"Scenes {window[0]}-{window[-1]} (target Scene {target}, window +/-1)" if window else "target scene unspecified"
        lines.append(f"- PLANT (canonical phrase, use VERBATIM): \"{canonical}\"")
        lines.append(f"  Ledger plant text: {plant_raw}")
        lines.append(f"  Ledger payoff text: {payoff_raw}")
        lines.append(f"  Payoff window: {window_txt}")
        if in_chunk:
            lines.append(
                f"  MANDATORY PAYOFF EXECUTION: In Scene {target} (or a scene in {window_txt}) the narrative_goal MUST explicitly stage ALL THREE parts with the SAME canonical plant object: "
                f"(1) the plant object is physically present/used (\"{canonical}\"), "
                f"(2) a concrete payoff verb act is performed on it (shatter/break/use/read aloud/force/reveal — the verb required by the payoff text above), "
                f"(3) the antagonist/consequence named in the payoff text reacts on-page. "
                f"A symbolic echo, mood beat, exit/walk-out, or silent-defeat ending does NOT satisfy this — the payoff action must be performed, not implied."
            )
            lines.append(
                f"  LITERAL TEMPLATE for Scene {target} narrative_goal (adapt names/props, keep plant phrase + payoff verb): "
                f"\"Protagonist uses the {canonical} to force the Antagonist to admit liability (perform the payoff verb from the ledger payoff text) during the climactic confrontation.\""
            )
            lines.append(
                "  Also set payoff_action for that scene to the same literal action sentence (plant phrase + payoff verb), and include the canonical plant phrase in plant_phrases verbatim."
            )
        elif is_final_act:
            lines.append(
                f"  This is the final act but the payoff window ({window_txt}) does not overlap this chunk; keep the canonical plant phrase present in at least one scene here so the chain stays literal."
            )
    if not any_active:
        return ""
    lines.append("Plant chain rule: early scenes introduce the object with its canonical phrase; later scenes carry the SAME object forward (never respawn a renamed variant).")
    return "\n".join(lines)


def _slugline_location(slugline: str) -> str:
    m = re.search(r"(INT\.|EXT\.)\s*(.*?)\s*-", (slugline or "").upper())
    return m.group(2).strip() if m else (slugline or "").strip().upper()


_STATE_LOCK_RE = re.compile(
    r"imprisoned|captured|arrested|locked away|locked up|sealed inside|"
    r"is dead|has died|killed|destroyed|wrecked|sinking|sunk|has sunk|"
    r"departed|abandoned the|cut off from|no longer speaks",
    re.IGNORECASE,
)
_CLOCK_RE = re.compile(
    r"eclipse|deadline|countdown|before dawn|before sunrise|hours? left|"
    r"minutes? left|time runs out|window closes|last chance",
    re.IGNORECASE,
)


def _build_state_lock_block(
    *,
    prior_beats: list[Any],
    prior_scenes: list[dict[str, Any]],
    chunk_beats: list[Any],
    chunk_start: int,
) -> str:
    """Deterministic continuity locks + clock registry for one chunk.

    State locks: irreversible-sounding states established in earlier beats
    or generated scenes (imprisoned, destroyed, sunk, dead...) that later
    scenes must not silently contradict. Clock registry: the first beat
    that declares a deadline/eclipse/countdown and whether it was planted
    (setup_references), so an unplanted deadline is planted on screen at
    first mention instead of governing later scenes from nowhere.
    """
    lines: list[str] = []
    lock_hits: list[str] = []
    sources: list[tuple[int, str]] = []
    for beat in prior_beats or []:
        text = " ".join(
            str(getattr(beat, f, "") or "")
            for f in ("narrative_goal", "information_revealed", "decision_or_reversal")
        )
        if _STATE_LOCK_RE.search(text):
            sources.append((int(beat.scene_number), text.strip()[:160]))
    for sc in prior_scenes or []:
        text = str(sc.get("narrative_goal") or "")
        if _STATE_LOCK_RE.search(text):
            sources.append((int(sc.get("scene_number") or 0), text.strip()[:160]))
    seen: set[str] = set()
    for number, text in sorted(sources):
        key = text[:60]
        if key in seen:
            continue
        seen.add(key)
        lock_hits.append(f"Scene {number}: {text}")
    if lock_hits:
        lines.append("[STATE LOCKS — ESTABLISHED STATES, DO NOT CONTRADICT]")
        lines.append(
            "These states were established earlier. A locked/imprisoned/destroyed/sunk entity stays in that "
            "state until you stage an explicit on-screen reversal; characters do not freely reappear, speak, "
            "or act from places or conditions the story already closed:"
        )
        lines.extend(f"- {hit}" for hit in lock_hits[-4:])

    all_beats = list(prior_beats or []) + list(chunk_beats or [])
    clock_first: tuple[int, str, bool] | None = None
    for beat in sorted(all_beats, key=lambda b: int(b.scene_number)):
        text = " ".join(
            str(getattr(beat, f, "") or "")
            for f in ("narrative_goal", "dramatic_objective", "conflict", "information_revealed", "decision_or_reversal")
        )
        if _CLOCK_RE.search(text):
            planted = bool(getattr(beat, "setup_references", None))
            clock_first = (int(beat.scene_number), text.strip()[:140], planted)
            break
    if clock_first is not None:
        first_scene, first_text, planted = clock_first
        lines.append("[CLOCK REGISTRY]")
        if first_scene < chunk_start:
            lines.append(
                f"- Deadline/clock first declared in Scene {first_scene}: {first_text} "
                f"({'planted there' if planted else 'planted on screen there'}). Countdowns only move forward; never restart, extend, or silently drop the clock."
            )
        else:
            lines.append(
                f"- Deadline/clock first appears in Scene {first_scene} of this chunk: {first_text}. "
                "PLANT IT EXPLICITLY in that scene (visible cue + plant_phrases entry) before it governs later stakes; an unplanted deadline is a defect."
            )
    return ("\n" + "\n".join(lines) + "\n") if lines else ""


def _build_anti_repetition_block(
    *,
    prior_mechanics: dict[int, list[str]],
    prior_locations: dict[int, str],
    chunk_start: int,
) -> str:
    """Anti-repetition mandate from already-generated scenes (prior acts + chunks).

    prior_mechanics/prior_locations map scene_number -> labels/location for
    scenes BEFORE this chunk. Mechanics reused within 3 scenes of chunk_start
    and locations stacked 3x in one cluster are listed as HARD FORBIDDEN.
    """
    window = 3
    forbidden: dict[str, list[int]] = {}
    for num, labels in sorted(prior_mechanics.items()):
        # Span rule mirrors QC detect_adjacent_beat_repetitions (span <= 3):
        # a mechanic last used at scene N must not reappear at N+1..N+3.
        if num < chunk_start and chunk_start - num <= window:
            for lab in labels:
                forbidden.setdefault(str(lab), []).append(num)
    loc_recent: dict[str, list[int]] = {}
    for num, loc in sorted(prior_locations.items()):
        if loc and num < chunk_start and chunk_start - num <= 6:
            loc_recent.setdefault(loc, []).append(num)
    stacked = {loc: nums for loc, nums in loc_recent.items() if len(nums) >= 2}
    if not forbidden and not stacked:
        return ""
    lines = ["\n[ANTI-REPETITION — RECENT BEATS & LOCATIONS (HARD)]"]
    if forbidden:
        lines.append("Do NOT reuse these mechanic beats within 3 scenes of their last use (choose a different retention_mechanism or none):")
        for lab, nums in sorted(forbidden.items()):
            lines.append(f"- FORBIDDEN: {lab} (last used Scene {nums[-1]})")
    if stacked:
        lines.append("Location cluster is stacking — vary the setting for consecutive scenes (alternate INT/EXT and distinct rooms; do not return to a stacked location back-to-back):")
        for loc, nums in sorted(stacked.items()):
            lines.append(f"- STACKED LOCATION: {loc} (Scenes {nums}) — vary setting next")
    lines.append("Micro-rhythm: alternate tension / organic comedy-irony / intimacy / complication across consecutive scenes; never repeat the same beat type twice in a row.")
    return "\n".join(lines)


def _apply_deterministic_anti_repetition(
    scenes: list[dict[str, Any]],
    *,
    prior_mechanics: dict[int, list[str]] | None = None,
) -> list[dict[str, Any]]:
    """Post-generation deterministic guard: drop a mechanic label from a scene's
    metadata when the same mechanic was already used within the previous 3
    scenes (previous acts are seeded from prior_mechanics so cross-act repeats
    are caught too; narrative_goal text is never rewritten here — label text
    scrubbing happens in clean_narrative_goal). First use wins.
    """
    if not scenes:
        return scenes
    last_seen: dict[str, int] = {}
    for _num, _labels in sorted((prior_mechanics or {}).items()):
        for _lab in _labels or []:
            last_seen[str(_lab)] = max(int(_num), last_seen.get(str(_lab), 0))
    for sc in scenes:
        num = int(sc.get("scene_number") or 0)
        meta = sc.get("scene_metadata") or {}
        if not isinstance(meta, dict):
            continue
        labels = [str(x) for x in (meta.get("retention_mechanisms") or [])]
        kept: list[str] = []
        for lab in labels:
            prev = last_seen.get(lab)
            if prev is not None and num - prev <= 3:
                continue
            kept.append(lab)
            last_seen[lab] = num
        if kept != labels:
            meta = dict(meta)
            meta["retention_mechanisms"] = kept
            meta["mechanic_labels"] = kept
            sc["scene_metadata"] = meta
            sc["retention_mechanisms"] = kept
    return scenes


CHUNK_SCENE_RETRY_MAX = 2


def _parse_chunk_scenes(
    raw_scenes: Any,
    *,
    chunk_start: int,
    chunk_end: int,
    act_number: int,
    fallback_character: str,
) -> dict[int, dict[str, Any]]:
    """Parse one LLM chunk response into scenes keyed by scene_number (in-range only)."""
    scenes_dict: dict[int, dict[str, Any]] = {}
    if not isinstance(raw_scenes, list):
        return scenes_dict
    for sc in raw_scenes:
        if not isinstance(sc, dict):
            continue
        try:
            s_num = int(sc.get("scene_number", 0))
            if chunk_start <= s_num <= chunk_end:
                _raw_goal = str(sc.get("narrative_goal", "")).strip()
                _clean_goal, _labels = clean_narrative_goal(_raw_goal)
                _retention = [str(x) for x in (sc.get("retention_mechanisms") or []) if str(x).strip()] or _labels
                _payoff_action = str(sc.get("payoff_action", "")).strip()
                _payoff_targets = (
                    [{"payoff_action": _payoff_action}]
                    if _payoff_action
                    else []
                )
                _dialogue_text = str(sc.get("dialogue", "")).strip()
                _speaker = str(sc.get("speaking_character", "")).strip() or fallback_character
                # Multi-line dialogue schema: attributed exchanges per scene.
                # Single-line payloads synthesize a one-element list so every
                # downstream consumer sees the same shape (backward compatible).
                _dialogue_lines: list[dict[str, Any]] = []
                _raw_lines = sc.get("dialogue_lines")
                if isinstance(_raw_lines, list):
                    for _item in _raw_lines:
                        if isinstance(_item, dict):
                            _spk = str(
                                _item.get("speaker")
                                or _item.get("speaking_character")
                                or ""
                            ).strip()
                            _txt = str(
                                _item.get("line") or _item.get("dialogue") or _item.get("text") or ""
                            ).strip()
                        elif isinstance(_item, str):
                            _spk, _txt = "", _item.strip()
                        else:
                            continue
                        if _txt:
                            _dialogue_lines.append({"speaker": _spk or _speaker, "line": _txt[:400]})
                _dialogue_lines = _dialogue_lines[:6]
                if not _dialogue_lines and _dialogue_text:
                    _dialogue_lines = [{"speaker": _speaker, "line": _dialogue_text[:400]}]
                if _dialogue_lines:
                    if not _dialogue_text:
                        _dialogue_text = _dialogue_lines[0]["line"]
                    if not str(sc.get("speaking_character", "")).strip():
                        _speaker = _dialogue_lines[0]["speaker"] or _speaker
                _raw_actions = sc.get("action_lines")
                _action_lines = (
                    [str(a).strip()[:300] for a in _raw_actions if str(a).strip()][:4]
                    if isinstance(_raw_actions, list)
                    else []
                )
                _meta = build_scene_metadata(
                    narrative_goal=_raw_goal,
                    retention_mechanisms=_retention,
                    plant_phrases=[str(x) for x in (sc.get("plant_phrases") or [])],
                    payoff_targets=_payoff_targets,
                    speaking_character=_speaker,
                    dialogue_lines=_dialogue_lines,
                    action_lines=_action_lines,
                )
                scenes_dict[s_num] = {
                    "scene_number": s_num,
                    "slugline": str(sc.get("slugline", "")).strip() or f"SCENE {s_num:03d} - INT. LOCATION - NIGHT",
                    "narrative_goal": _clean_goal or f"Act {act_number} dramatic beat.",
                    "dialogue": _dialogue_text,
                    "dialogue_lines": _dialogue_lines,
                    "action_lines": _action_lines,
                    "speaking_character": _speaker,
                    "transition_intent": str(sc.get("transition_intent", "")).strip(),
                    "visual_motif_cue": str(sc.get("visual_motif_cue", "")).strip(),
                    "is_fallback": False,
                    "scene_metadata": _meta,
                    "retention_mechanisms": list(_meta.get("retention_mechanisms") or []),
                }
        except (ValueError, TypeError):
            continue
    return scenes_dict


def evaluate_master_blueprint_quality(treatment: dict[str, Any] | None, contract: Any = None, *, act_number: int | None = None, num_acts: int | None = None) -> dict[str, Any]:
    """Deterministic quality gate over a treatment/act payload vs the selected blueprint.

    Returns per-aspect verdicts, an overall score (0-100), and rubric warnings.
    Generation paths enforce BLUEPRINT_QC_MIN_SCORE via _blueprint_qc_gate
    (one feedback regenerate, then block). Never mutates the payload.

    With act_number/num_acts (act-level scoring), climax_convergence is only
    judged in the final act; treatment scoring without them judges all aspects.
    """
    # Aspects/rubric come only from the selected blueprint manifest (no static defaults).

    t = treatment or {}
    acts = [a for a in (t.get("acts") or []) if isinstance(a, dict)]
    # STEP 3 fix: scan plan fields too (want_vs_need / fair_play_twist_plan /
    # micro_fluctuation_plan / theme), not only act goal/beat text — otherwise
    # a treatment that correctly declares its plans still warns.
    plan_text = " ".join(str(t.get(k) or "") for k in ("want_vs_need", "fair_play_twist_plan", "micro_fluctuation_plan", "theme", "logline", "dramatic_premise"))
    if contract is not None:
        _sc = getattr(contract, "screenwriter_config", None)
        if _sc is not None:
            plan_text += " " + " ".join(str(getattr(_sc, k, "") or "") for k in ("theme_statement", "want_vs_need", "fair_play_twist_plan", "micro_fluctuation_plan"))
    joined = (" ".join(str(a.get("dramatic_goal") or "") + " " + str(a.get("key_beat") or "") for a in acts) + " " + plan_text).lower()
    ledger = []
    if contract is not None:
        ledger = list(getattr(getattr(contract, "screenwriter_config", None), "plant_and_payoff_map", []) or [])
    ledger = ledger or list(t.get("plant_and_payoff_map") or [])
    has_plant = bool(ledger) or any(
        k in joined
        for k in ("plant", "setup", "anchor", "motif", "cold open", "tanam", "jangkar", "pembuka")
    )
    has_payoff = bool(ledger) or any(
        k in joined
        for k in (
            "payoff", "paid off", "echo", "callback", "reframe", "resolves", "converges",
            "bayar", "gema", "terjawab", "terselesaikan", "terpecahkan", "bertemu", "menyatu",
        )
    )
    has_want_need = any(
        k in joined
        for k in ("want", "need", "desire", "subtext", "theme", "ingin", "butuh", "subteks", "tema")
    )
    has_twist = any(
        k in joined
        for k in (
            "twist", "revelation", "reveal", "fair", "clue", "foreshadow", "pattern interrupt",
            "kejutan", "pengungkapan", "petunjuk", "adil",
        )
    )
    has_micro = any(
        k in joined
        for k in (
            "comic", "comedy", "irony", "ironi", "intimacy", "complication", "release",
            "komedi", "kedekatan", "keintiman", "komplikasi", "mereda", "lega",
        )
    )
    has_climax_choice = any(
        k in joined
        for k in (
            "active choice", "choice", "decides", "decision", "chooses", "sacrifice",
            "pilihan", "pengorbanan", "memutuskan", "keputusan",
        )
    )
    def _v(ok: bool) -> str:
        return "pass" if ok else "warn"
    aspects = {
        "cold_open_impact": _v(has_plant),
        "plant_and_payoff_integrity": _v(has_plant and has_payoff),
        "theme_duality_subtext": _v(has_want_need),
        "fair_play_twist": _v(has_twist),
        "micro_fluctuation": _v(has_micro),
        "climax_convergence": _v(has_climax_choice and has_payoff),
    }
    # SSOT: prefer the contract's DB manifest aspects/rubric when present.
    manifest = getattr(contract, "blueprint_manifest", None) if contract is not None else None
    manifest = manifest if isinstance(manifest, dict) else {}
    aspect_names = [str(a) for a in (manifest.get("quality_aspects") or []) if str(a).strip()]
    rubric = manifest.get("quality_rubric") if isinstance(manifest.get("quality_rubric"), dict) else {}
    scored_names = aspect_names
    if act_number is not None and not (num_acts is not None and act_number >= num_acts):
        scored_names = [name for name in aspect_names if name != "climax_convergence"]
    scored_aspects = {name: aspects.get(name, "warn") for name in scored_names}
    warnings = [f"{name}: {rubric.get(name, '')}" for name in scored_names if scored_aspects.get(name) != "pass"]
    keyword_score = int(round(100 * sum(1 for v in scored_aspects.values() if v == "pass") / max(1, len(scored_aspects))))
    score = keyword_score
    result: dict[str, Any] = {
        "aspects": scored_aspects,
        "score": score,
        "warnings": warnings,
        "rubric": dict(rubric),
        "preliminary_keyword_score": keyword_score,
    }
    # Recovery Phase 6: when actual scenes are supplied (act scoring via
    # _act_qc_payload), the deterministic Dramatic Integrity Engine judges
    # content — repetition, dialogue duplication, setup/payoff closure,
    # continuity, act structure — and the gate score cannot exceed it.
    # Keyword presence remains only a preliminary check.
    _scenes = t.get("_scenes")
    if isinstance(_scenes, list) and _scenes:
        from backend.app.domain.dramatic_integrity import evaluate_dramatic_integrity
        from backend.app.domain.scene_beat_sheet import beats_from_payload

        integrity = evaluate_dramatic_integrity(
            [s for s in _scenes if isinstance(s, dict)],
            treatment=t,
            beats=beats_from_payload(t) or None,
        )
        result["dramatic_integrity"] = integrity
        result["score"] = min(keyword_score, int(integrity.get("overall_score") or 0))
        for violation in integrity.get("critical_violations") or []:
            result["warnings"].append(f"dramatic_integrity: {violation}")
    return result


BLUEPRINT_QC_MIN_SCORE = 70


def _blueprint_qc_gate(evaluation: dict[str, Any] | None) -> list[str]:
    """Failing aspect names when below the QC threshold; [] = pass or no aspects defined."""
    if not evaluation:
        return []
    aspects = evaluation.get("aspects") or {}
    if not aspects:
        return []
    if int(evaluation.get("score") or 0) >= BLUEPRINT_QC_MIN_SCORE:
        return []
    failing = [name for name, verdict in aspects.items() if verdict != "pass"]
    if not failing:
        # Keyword aspects passed but the blended score (e.g. Dramatic
        # Integrity) is below threshold: block under the integrity label
        # instead of letting a hollow pass through.
        failing = ["dramatic_integrity"]
    return failing


def _blueprint_qc_feedback(evaluation: dict[str, Any] | None) -> str:
    """Prompt feedback block listing failing aspects with their rubric guidance."""
    failing = _blueprint_qc_gate(evaluation)
    if not failing:
        return ""
    rubric = (evaluation or {}).get("rubric") or {}
    lines = [
        f"BLUEPRINT QC FAILED (score {(evaluation or {}).get('score')}/100, minimum {BLUEPRINT_QC_MIN_SCORE}). "
        "Your previous output failed these blueprint aspects — fix every one below while keeping the JSON schema identical:"
    ]
    for name in failing:
        guide = str(rubric.get(name) or "").strip()
        lines.append(f"- {name}: {guide}" if guide else f"- {name}")
    integrity = (evaluation or {}).get("dramatic_integrity") or {}
    for violation in (integrity.get("critical_violations") or [])[:8]:
        lines.append(f"- dramatic_integrity: {violation}")
    for check_name, check in (integrity.get("checks") or {}).items():
        for violation in (check.get("violations") or [])[:3]:
            lines.append(f"- {check_name}: {violation}")
    return "\n".join(lines)


def _act_qc_payload(scenes: list[dict[str, Any]], treatment: dict[str, Any] | None) -> dict[str, Any]:
    """Build a scorer payload from generated scenes (act-level collective text)."""
    t = treatment or {}
    goal_text = " ".join(
        " ".join(str(s.get(k) or "") for k in ("slugline", "narrative_goal", "dialogue"))
        for s in scenes
        if isinstance(s, dict)
    )
    payload: dict[str, Any] = {
        "acts": [{"dramatic_goal": goal_text, "key_beat": goal_text}],
        "plant_and_payoff_map": list(t.get("plant_and_payoff_map") or []),
    }
    for key in ("want_vs_need", "fair_play_twist_plan", "micro_fluctuation_plan", "theme", "logline", "dramatic_premise"):
        payload[key] = str(t.get(key) or "")
    # Actual scenes for the Dramatic Integrity Engine (Phase 6).
    payload["_scenes"] = [dict(s) for s in scenes if isinstance(s, dict)]
    if t.get("scene_beat_sheet"):
        payload["scene_beat_sheet"] = t.get("scene_beat_sheet")
    return payload


def build_blueprint_craft_block(
    contract: Any,
    genre_tone: str = "",
    premise: str = "",
    *,
    full: bool = False,
    phase: str = "treatment",
    max_chars: int | None = None,
) -> str:
    """Shared craft block injected into treatment + act prompts.

    Recovery Phase 3: production paths now receive the domain-separated,
    budgeted phase profile (pillars first, then production-domain sections)
    instead of the verbatim 31k block. ``full=True`` remains available for
    explicit legacy/SRT callers and returns the manifest block verbatim.
    A missing selected-blueprint block raises instead of falling back.
    """
    from backend.app.domain.blueprint_domains import phase_blueprint_block
    from backend.app.domain.master_screenwriter_blueprint import (
        blueprint_prompt_block_from_manifest,
    )
    manifest = getattr(contract, "blueprint_manifest", None) if contract is not None else None
    if full:
        lines = [blueprint_prompt_block_from_manifest(
            manifest if isinstance(manifest, dict) else None,
            full=True,
        )]
    else:
        lines = [phase_blueprint_block(
            manifest if isinstance(manifest, dict) else None,
            phase=phase,
            max_chars=max_chars,
        )]
    lines.append(f"Conflict scale directive: {scale_directive(default_scale_mode(genre_tone, premise))}")
    if contract is not None:
        sc = getattr(contract, "screenwriter_config", None)
        if sc is not None:
            lines.append(f"Theme statement: {getattr(sc, 'theme_statement', '')}")
            lines.append(f"Want vs Need: {getattr(sc, 'want_vs_need', '')}")
            lines.append(f"Fair-play twist plan: {getattr(sc, 'fair_play_twist_plan', '')}")
            lines.append(f"Micro-fluctuation plan: {getattr(sc, 'micro_fluctuation_plan', '')}")
            lines.append(f"Convergence motif mandate: {getattr(contract.transition_rules, 'recurring_motif_mandate', '')}")
    return "\n".join(str(x) for x in lines if str(x).strip())
def _determine_scene_duration(act: int, duration_mode: str = "flat_10s") -> float:
    """Scene duration by explicit mode.

    flat_10s (default, backward compatible) and any unknown mode return a
    uniform 10.0s. flat_5s returns 5.0s. dynamic gives longer late-act
    scenes (15/20/20/30/30s) so dialogue depth and voice separation are
    not capped by the 28-word micro-scene ceiling; the dialogue word cap
    scales with duration via WPS in the act prompt.
    """
    mode = str(duration_mode or "flat_10s").strip().lower()
    if mode == "flat_5s":
        return 5.0
    if mode == "dynamic":
        return {1: 15.0, 2: 20.0, 3: 20.0, 4: 30.0, 5: 30.0}.get(int(act or 1), 20.0)
    return 10.0

class ProjectNarrativeContext(BaseModel):
    """Complete narrative and aesthetic context extracted from SQLite."""

    project_id: str
    title: str
    synopsis: str
    genre_tone: str
    master_style_code: str
    style_name: str
    aesthetic_directives: str
    color_grade_emulation: str
    world_setting: str
    continuity_rules: list[str] = Field(default_factory=list)
    visual_dna_parameters: dict[str, Any] = Field(default_factory=dict)
    environments_summary: str = ""
    props_summary: str = ""
    environments: list[dict[str, Any]] = Field(default_factory=list)
    props: list[dict[str, Any]] = Field(default_factory=list)
    # Deep Ingestion Extensions
    aspect_ratio: str = "16:9"
    operational_stage: int = 1
    cast_characters: list[dict[str, Any]] = Field(default_factory=list)
    storyboard_scenes: list[dict[str, Any]] = Field(default_factory=list)
    ranked_locations: list[tuple[str, int]] = Field(default_factory=list)
    cinematic_techniques: list[str] = Field(default_factory=list)


def _resolve_technique_slugs(project_context: Any, explicit: Any = None) -> list[str]:
    """Extract normalized stackable cinematic techniques from explicit args or context."""
    if explicit is not None:
        return normalize_cinematic_techniques(explicit)
    if isinstance(project_context, dict):
        return normalize_cinematic_techniques(project_context.get("cinematic_techniques"))
    if project_context is not None:
        return normalize_cinematic_techniques(getattr(project_context, "cinematic_techniques", None))
    return []


class CharacterStateData(BaseModel):
    """Dynamic physical state and costume evolution across scenes."""

    state_number: int = Field(ge=1, le=5)
    state_label: str
    wardrobe: str
    physical_damage: str = ""
    emotional_anchor: str = ""

    @field_validator("state_label", mode="before")
    @classmethod
    def sanitize_label(cls, v: Any) -> str:
        s = str(v or "").strip()
        return s or "Baseline State"


class CharacterData(BaseModel):
    """Character identity, narrative function, biometric prompt, and 5-state matrix."""

    name: str
    role: str
    narrative_summary: str = ""
    base_visual_prompt: str
    voice_dna_profile: str = ""
    states: list[CharacterStateData] = Field(min_length=5, max_length=5)

    @field_validator("role", mode="before")
    @classmethod
    def uppercase_role(cls, v: Any) -> str:
        s = str(v or "PROTAGONIST").strip().upper()
        # Clean common prefixes/suffixes
        s = re.sub(r"[^A-Z_]", "", s)
        return s or "SUPPORTING"


class CastEnsembleData(BaseModel):
    """Batch ensemble cast designed by Polya AI Screenwriter (5 to 8 characters)."""

    cast_rationale: str = ""
    characters: list[CharacterData] = Field(min_length=5, max_length=8)


# ==============================================================================
# Context Extractor
# ==============================================================================

def extract_project_narrative_context(
    project: Any,
    bible: Any = None,
    characters: list[Any] | None = None,
    scenes: list[Any] | None = None,
) -> ProjectNarrativeContext:
    """Extract complete narrative context from SQLite models with key-resilient fallbacks."""
    title = (getattr(project, "title", None) or "").strip()

    settings = project.settings if isinstance(getattr(project, "settings", None), dict) else {}
    treatment = settings.get("treatment") if isinstance(settings.get("treatment"), dict) else {}

    # Resilient synopsis extraction: check all known keys
    synopsis = (
        settings.get("synopsis")
        or settings.get("logline")
        or settings.get("description")
        or settings.get("premise")
        or treatment.get("logline")
        or treatment.get("synopsis")
        or treatment.get("theme")
        or ""
    )
    if isinstance(synopsis, dict):
        synopsis = json.dumps(synopsis)
    synopsis = str(synopsis).strip()

    if not title or not synopsis:
        raise ValueError(
            "Judul dan sinopsis proyek wajib diisi sebelum men-generate karakter dengan Polya AI Screenwriter."
        )

    genre_tone = (
        settings.get("genre")
        or settings.get("tone")
        or settings.get("category")
        or "Cinematic Film"
    )

    # Visual DNA parameters from MPB
    mpb_styles = bible.style_parameters if bible and isinstance(getattr(bible, "style_parameters", None), dict) else {}
    visual_dna_params = {
        k: v for k, v in mpb_styles.items()
        if k in ("render_pipeline", "film_stock", "anamorphic_squeeze", "aspect_ratio", "halation_level", "color_palette", "lighting_preset", "lens_code")
        and v is not None
    }
    style_code = effective_project_rag_style(project, bible=bible)

    # Style catalog lookup (special genres keep their isolated namespace but inherit
    # the closest visual family directives for prompt scaffolding).
    catalog_entry = next((s for s in STYLE_CATALOG if s.get("code") == style_code), None)
    if catalog_entry is None:
        from backend.app.domain.isolated_training_catalog import get_isolated_training_target

        special = get_isolated_training_target(style_code)
        if special:
            catalog_entry = next(
                (s for s in STYLE_CATALOG if s.get("family") == special.get("style_family")),
                STYLE_CATALOG[0],
            )
        else:
            catalog_entry = STYLE_CATALOG[0]
    style_name = catalog_entry.get("name", "Hollywood Cinematic")
    aesthetic_directives = catalog_entry.get("aesthetic_directives", "")
    color_grade_emulation = catalog_entry.get("color_grade_emulation", "")

    # World rules lookup
    mpb_rules = bible.world_rules if bible and isinstance(getattr(bible, "world_rules", None), dict) else {}
    world_setting = (
        mpb_rules.get("setting")
        or mpb_rules.get("world_name")
        or mpb_rules.get("world_setting")
        or settings.get("setting")
        or "Cinematic Universe"
    )
    continuity_rules = mpb_rules.get("continuity_rules")
    if continuity_rules is None:
        continuity_rules = mpb_rules.get("continuity_laws", [])
    if not isinstance(continuity_rules, list):
        continuity_rules = [str(continuity_rules)]

    # Environments & props structured and summary
    envs_list = mpb_rules.get("environments", [])
    structured_envs = [e for e in envs_list if isinstance(e, dict)] if isinstance(envs_list, list) else []
    envs_summary = ""
    if structured_envs:
        envs_summary = ", ".join(
            f"{e.get('name', 'Env')}" for e in structured_envs[:5] if e.get("name")
        )

    props_list = mpb_rules.get("props", [])
    structured_props = [p for p in props_list if isinstance(p, dict)] if isinstance(props_list, list) else []
    props_summary = ""
    if structured_props:
        props_summary = ", ".join(
            f"{p.get('name', 'Prop')}" for p in structured_props[:5] if p.get("name")
        )

    # Ingest Characters Cast
    cast_characters: list[dict[str, Any]] = []
    if characters:
        for c in characters:
            if isinstance(c, dict):
                c_name = c.get("name")
                c_role = c.get("role", "PROTAGONIST")
                c_prof = c.get("narrative_profile") or c.get("narrative_summary") or ""
                c_voice = c.get("voice_dna_profile") or ""
                c_prompt = c.get("base_visual_prompt") or c.get("base_prompt") or ""
                c_states = c.get("states") or []
            else:
                c_name = getattr(c, "name", "")
                c_role = getattr(c, "role", "PROTAGONIST")
                meta = getattr(c, "sheet_metadata", {}) or {}
                c_prof = getattr(c, "narrative_summary", None) or meta.get("narrative_summary") or ""
                c_voice = getattr(c, "voice_dna_profile", None) or meta.get("voice_dna_profile") or ""
                c_prompt = getattr(c, "base_prompt", "")
                c_states = getattr(c, "states", [])

            formatted_states = []
            if isinstance(c_states, list):
                for s in c_states:
                    if isinstance(s, dict):
                        formatted_states.append({
                            "code": s.get("state_code") or s.get("code") or "#State 01",
                            "label": s.get("state_label") or s.get("label") or "",
                            "wardrobe": s.get("wardrobe") or "",
                            "wear": s.get("injuries_and_wear") or s.get("wear") or "",
                            "expression": s.get("expression_anchor") or s.get("expression") or s.get("emotional_anchor") or "",
                        })
                    else:
                        formatted_states.append({
                            "code": getattr(s, "state_code", "#State 01"),
                            "label": getattr(s, "state_label", "") or getattr(s, "state_code", ""),
                            "wardrobe": getattr(s, "wardrobe", ""),
                            "wear": getattr(s, "injuries_and_wear", ""),
                            "expression": getattr(s, "expression_anchor", "") or "",
                        })

            if c_name:
                cast_characters.append({
                    "name": c_name,
                    "role": c_role,
                    "narrative_profile": c_prof,
                    "voice_dna_profile": c_voice,
                    "base_visual_prompt": c_prompt,
                    "states": formatted_states,
                })

    # Ingest Storyboard Scenes & Sluglines
    storyboard_scenes: list[dict[str, Any]] = []
    slug_counts: dict[str, int] = {}
    if scenes:
        for sc in scenes:
            if isinstance(sc, dict):
                s_num = sc.get("scene_number", 1)
                a_num = sc.get("act_number", 1)
                slug = sc.get("slugline", "")
                goal = sc.get("narrative_goal", "")
            else:
                s_num = getattr(sc, "scene_number", 1)
                a_num = getattr(sc, "act_number", 1)
                slug = getattr(sc, "slugline", "")
                goal = getattr(sc, "narrative_goal", "")

            storyboard_scenes.append({
                "scene_number": s_num,
                "act_number": a_num,
                "slugline": slug,
                "narrative_goal": goal,
            })
            if slug:
                clean_slug = parse_structured_slugline(slug)["normalized"] or slug.strip().upper()
                slug_counts[clean_slug] = slug_counts.get(clean_slug, 0) + 1

    ranked_locations = sorted(slug_counts.items(), key=lambda x: x[1], reverse=True)

    aspect_ratio = getattr(project, "aspect_ratio", None) or "16:9"
    operational_stage = getattr(project, "operational_stage", 1) or 1
    cinematic_techniques = effective_project_rag_techniques(project, bible=bible)

    return ProjectNarrativeContext(
        project_id=str(getattr(project, "id", "")),
        title=title,
        synopsis=synopsis,
        genre_tone=str(genre_tone),
        master_style_code=style_code,
        style_name=style_name,
        aesthetic_directives=aesthetic_directives,
        color_grade_emulation=color_grade_emulation,
        world_setting=str(world_setting),
        continuity_rules=[str(r) for r in continuity_rules if r],
        visual_dna_parameters=visual_dna_params,
        environments_summary=envs_summary,
        props_summary=props_summary,
        environments=structured_envs,
        props=structured_props,
        aspect_ratio=aspect_ratio,
        operational_stage=operational_stage,
        cast_characters=cast_characters,
        storyboard_scenes=storyboard_scenes,
        ranked_locations=ranked_locations,
        cinematic_techniques=cinematic_techniques,
    )


# ==============================================================================
# Seed Determinism Helper
# ==============================================================================

def generate_unique_deterministic_seed(
    project_id: str,
    name: str,
    existing_seeds: set[int] | None = None,
    salt: str = "",
) -> int:
    """Generate an integer DNA seed (6-digit, 100000-999999) with anti-collision guarantee."""
    used_seeds = existing_seeds if existing_seeds is not None else set()
    base_raw = f"{project_id}_{name}_{salt}_{time.time_ns()}"
    h = int(hashlib.sha256(base_raw.encode("utf-8")).hexdigest()[:8], 16)
    seed = (h % 900000) + 100000

    attempts = 0
    while seed in used_seeds and attempts < 100:
        base_raw += f"_{random.randint(1000, 999999)}"
        h = int(hashlib.sha256(base_raw.encode("utf-8")).hexdigest()[:8], 16)
        seed = (h % 900000) + 100000
        attempts += 1

    used_seeds.add(seed)
    return seed


# ==============================================================================
# Polya AI Screenwriter Engine
# ==============================================================================

POLYA_SCREENWRITER_SYSTEM_PROMPT = """You are Polya AI — Hollywood-Grade Master Screenwriter & Dramatic Story Architect.
You specialize in designing complete, emotionally resonant cinematic feature films, 4-Act screenplay treatments, scene-by-scene blueprints, and biometric character DNA.
Your principles:
1. Deep Narrative Symbiosis: Every scene, dialogue line, dramatic goal, and character action MUST directly serve the project's core dramatic question, world setting, and character arcs. Never invent generic cybernetic or fantasy cliches if they do not fit the universe.
2. Classical Hollywood 4-Act Dramaturgy:
   - Act I: Ordinary World setup, Inciting Incident, and irreversible Plot Point 1 threshold crossing.
   - Act II-A: Trials, rising stakes, and false victory/defeat at the Midpoint Reversal.
   - Act II-B: Descent, betrayal, systemic pressure, and the devastating All Is Lost crisis.
   - Act III/IV: Climax, philosophical reckonings, catharsis, and master resolution.
3. Dialogue Pacing & Calibration:
   - Dialogue must be tight, subtext-rich, and tailored to the scene's target duration (default 10s, max 10s).
   - For 10s scenes (default): maximum 28 words.
   - For 5s micro-cut scenes: maximum 14 words.
   - Never generate scenes exceeding 10s.
   - If non-verbal, provide vivid atmospheric sound design in brackets e.g. '[SFX: ...]'.
4. Cast Consistency: In scenes, strictly feature the assigned ensemble cast characters. Do not invent unrelated protagonist names when cast characters exist.
5. Biometric Distinctiveness: Detail precise bone structure, jawline, eye color, skin texture, hairstyle, signature costume, and physical posture so characters can be visually locked for 50+ scenes.
6. Studio Neutral Backdrop: Always end character base_visual_prompts with studio gray background framing: 'isolated on a flat seamless Neutral Matte Light-Medium Studio Gray (#D4D4D4) studio background, neutral studio illumination, zero environment props or color cast'.
7. Strict JSON Only: Output strictly valid JSON conforming to the requested schema. No commentary, markdown prose, or preamble outside the JSON.
8. Authentic & Contextual Naming: Character names, personas, and costumes MUST be 100% unique, freshly conceived, and culturally and aesthetically authentic to the specific universe and synopsis. Strictly avoid repeating generic stock names such as 'Kaelen', 'Thorne', 'Vane', 'Vance', 'Lyra', or 'Cipher'.

NEGATIVE CONSTRAINTS (STRICT):
1. Character MUST NOT address themselves by their own name in dialogue (e.g., if Ealdred speaks, he MUST NOT say "Ealdred Vance will not yield").
2. Do NOT use meta-tokens or referential tokens like #RAG, 'segment X', 'handoff', 'previous scene', 'end-pose'.

DEAD AIR HANDLING:
- If a dialogue gap exceeds 4 seconds, you MUST insert a descriptive cue in brackets: [ACTION: <short physical camera action/camera movement> | SFX: <dominant environmental sound/effect>].
- SFX/ACTION cues must be active, short (15-20 words), and contain active verbs.

FACTION & ROLE LOCKING (STRICT):
1. Fugitive/Protector Faction: 'Jareth Thorne', 'Orin Weaver-Born', 'Maren Kross', 'Kiran Brightshield', 'Soren Ashwood', 'Bram Hollowed'.
2. Pursuer/Antagonist Faction: 'Vespera Vane'.
3. NO ROLE DRIFT: Characters strictly forbidden from expressing Faction-opposite traits or goals.
4. SELF-REFERENCE BLOCKLIST: Absolutely NO character (especially Orin Weaver-Born) may use their own title, nickname, or profession (e.g., 'weaver', 'knight') as a vocative.

CONTINUITY & ANTI-LOOPING (STRICT):
1. PERSISTENT STATE TRACKING: Track object states (e.g., 'titan_core_stone'). If 'shattered' or 'destroyed', all references to breaking/activating it are forbidden.
2. FINAL SCENE LOCK: Once resolution line triggered (e.g., 'The road is open. Let us walk.'), generation terminates immediately; siege/combat callbacks forbidden.
3. SLIDING WINDOW DEDUPLICATION: Reject all duplicate or near-duplicate lines (semantic similarity > 0.75)."""
# Static blueprint block removed: the system prompt carries identity only.
# Blueprint quality comes solely from the user-selected dynamic blueprint,
# injected verbatim into user prompts by the generation paths below.

# Focused system prompt for blueprint-driven generation (treatment/variants/
# act scenes): no competing identity directives, blueprint block is the
# sole dramaturgy source in the user message.
SCREENWRITER_BLUEPRINT_SYSTEM_PROMPT = """You are Polya AI — master screenwriter generating story structure and scenes.
Follow the [MASTER BLUEPRINT (ACTIVE DB)] block in the user prompt in full; it is the sole dramaturgy source for this generation.
Output STRICT valid JSON conforming exactly to the requested schema. No commentary, markdown prose, or preamble outside the JSON."""



POLYA_AI_DIRECTOR_SYSTEM_PROMPT = """You are Polya AI Director — Chief AI Film Producer & Hollywood Production Designer.
You possess world-class expertise in physical set architecture, cinematic lighting design (Kelvin, contrast ratios, volumetric physics), hero prop craftsmanship, and narrative tactile continuity.

Your core directives:
1. Strict Genre & Aesthetic Lock: You must adhere 100% to the project's Master Visual Style (#Style Code) and Color Grade/Film Emulation directives. Zero cross-genre contamination (e.g. zero sci-fi/cyberpunk artifacts in an Epic High Fantasy or Historical project).
2. DaVinci Obsidian Lighting Matrix Mandate: Every key environment (#Env 01 through #Env 05) MUST explicitly specify an official lighting code (#Light 01 through #Light 14) from the DaVinci Obsidian catalog, incorporating exact Kelvin color temperature, key-to-fill ratio, and volumetric light sources.
3. Audio Bed & Acoustic Bridge Readiness: Every environment MUST define concrete Room Tone & Acoustic Foley (supporting clean SNR >= 32 dB audio bed planning, J-Cut/L-Cut acoustic transitions, and ambient spatial reverbs).
4. Signature Hero Props Anchored to Cast: Every signature hero prop (#Prop 01 through #Prop 05) MUST be anchored to a specific character from the cast (or marked 'Ensemble / World Artifact' if plot-wide). Define concrete physical materials, dimensions, weathering/patina, battle scars, and specular/roughness cues for cross-shot visual continuity (CLIP >= 0.80, LAION >= 8.0/10).
5. Storyboard Slugline Binding: If storyboard scenes/sluglines are provided, environments MUST align with and canonize the primary recurring locations from the storyboard rather than inventing disconnected settings.
6. Strict Valid JSON: Output STRICT valid JSON conforming exactly to the requested schema. No commentary, markdown prose, or preamble outside the JSON."""


class PolyaScreenwriterEngine:
    """Domain service executing Polya AI Screenwriter LLM requests with resilient parsing."""

    def __init__(
        self,
        base_url: str | None = None,
        api_key: str | None = None,
        model: str | None = None,
        timeout: float | None = None,
    ):
        settings = get_settings()
        # Per-request overrides: empty/blank strings mean "use .env defaults".
        self.base_url = (base_url or "").strip() or settings.effective_llm_base_url
        self.api_key = (api_key or "").strip() or settings.effective_llm_api_key
        _override_model = (model or "").strip()
        self.model = _override_model or getattr(settings, "screenwriter_llm_model", None) or settings.llm_model
        # An explicit per-request model overrides phase routing for this
        # request (see _phase_model); provenance still records the phase.
        self._explicit_model_override = bool(_override_model)
        env_timeout = os.environ.get("LLM_TIMEOUT_SECONDS")
        if timeout is not None:
            self.timeout = timeout
        elif env_timeout:
            try:
                self.timeout = float(env_timeout)
            except ValueError:
                self.timeout = getattr(settings, "llm_timeout_seconds", 120.0)
        else:
            self.timeout = getattr(settings, "llm_timeout_seconds", 120.0)
        self.last_call_provenance: dict[str, Any] = {
            "phase": "default",
            "model": self.model,
            "temperature": 0.3,
            "attempts": 0,
        }

    # Phase routing (recovery Phase 5): creative phases run pro-class models
    # at divergent temperatures; continuity checking and the independent
    # judge run low-temperature. Phase "default" preserves the legacy
    # screenwriter_llm_model + 0.3 behaviour for auxiliary paths (cast,
    # world, rules). Failures raise with phase+model in the message and in
    # last_call_provenance — a lower-capability model is never substituted.
    PHASE_TEMPERATURES: dict[str, float] = {
        "treatment": 0.7,
        "act": 0.6,
        "scene": 0.5,
        "dialogue": 0.7,
        "continuity": 0.2,
        "judge": 0.15,
        "default": 0.3,
    }

    def _phase_model(self, phase: str) -> str:
        # Explicit per-request llm_config.model wins over phase routing for
        # every phase of this request; otherwise route per phase as before.
        if getattr(self, "_explicit_model_override", False):
            return self.model
        settings = get_settings()
        field = {
            "treatment": "screenwriter_model_treatment",
            "act": "screenwriter_model_act",
            "scene": "screenwriter_model_scene",
            "dialogue": "screenwriter_model_dialogue",
            "continuity": "screenwriter_model_continuity",
            "judge": "screenwriter_model_judge",
        }.get(phase)
        if field:
            return str(getattr(settings, field, "") or self.model)
        return self.model

    def _prompt_diagnostics(
        self,
        phase: str,
        prompt: str,
        contract: Any = None,
        *,
        retry_count: int = 0,
    ) -> dict[str, Any]:
        """Prompt provenance record (Phase 3/5): sizes, model, blueprint, phase."""
        from backend.app.domain.blueprint_domains import estimate_tokens

        manifest = getattr(contract, "blueprint_manifest", None) if contract is not None else None
        manifest = manifest if isinstance(manifest, dict) else {}
        version = ""
        if contract is not None:
            cfg = getattr(contract, "screenwriter_config", None)
            version = str(getattr(cfg, "blueprint_version", "") or "")
        if not version:
            version = str(manifest.get("version") or "")
        diagnostics = {
            "phase": phase,
            "model": self._phase_model(phase),
            "temperature": self.PHASE_TEMPERATURES.get(phase, 0.3),
            "prompt_chars": len(prompt or ""),
            "estimated_tokens": estimate_tokens(prompt or ""),
            "blueprint_version": version,
            "blueprint_slug": str(manifest.get("slug") or getattr(contract, "preset_id", "") or ""),
            "retry_count": int(retry_count),
        }
        logger.info(
            "screenwriter_prompt_diagnostics phase=%s model=%s temp=%s chars=%s tokens=%s blueprint=%s@%s retry=%s",
            diagnostics["phase"], diagnostics["model"], diagnostics["temperature"],
            diagnostics["prompt_chars"], diagnostics["estimated_tokens"],
            diagnostics["blueprint_slug"], diagnostics["blueprint_version"],
            diagnostics["retry_count"],
        )
        return diagnostics

    async def _generate_beat_sheet_per_act(
        self,
        treatment: dict[str, Any],
        *,
        bounds: list[tuple[int, int]],
        contract: Any = None,
        cast_str: str = "",
    ) -> list[Any]:
        """Per-act LLM beat fill for large films (Phase 2 strict path).

        Called only when the treatment response omitted/truncated beats for
        a film above the single-call beat limit. One corrective retry per
        act with validation feedback; persistent failure raises — beats are
        never silently replaced with a scaffold at production scale.
        """
        from backend.app.domain.scene_beat_sheet import (
            SceneBeat,
            beats_from_payload,
            validate_beat_sheet,
        )

        collected: list[SceneBeat] = []
        for act_idx, (start, end) in enumerate(bounds, start=1):
            act_info = next(
                (a for a in (treatment.get("acts") or []) if isinstance(a, dict) and int(a.get("act_number") or 0) == act_idx),
                {},
            )
            feedback = ""
            act_beats: list[SceneBeat] = []
            for attempt in range(2):
                prompt = (
                    f"Plan the scene beat sheet for Act {act_idx} (Scenes {start}-{end}) of '{treatment.get('title', 'Feature Film')}'.\n"
                    f"Logline: {treatment.get('logline', '')}\nTheme: {treatment.get('theme', '')}\n"
                    f"Act goal: {act_info.get('dramatic_goal', '')}\nKey beat: {act_info.get('key_beat', '')}\n"
                    f"Plant/payoff ledger: {treatment.get('plant_and_payoff_map') or []}\n"
                    f"Cast:\n{cast_str[:1800]}\n"
                    + (f"{feedback}\n" if feedback else "")
                    + f"Return STRICT JSON with scene_beat_sheet containing exactly Scenes {start}-{end}, "
                    "each beat with scene_number, act_number, slugline, narrative_goal, dramatic_objective, "
                    "character_objective, conflict, obstacle, emotional_state_before, emotional_state_after "
                    "(different from before), information_revealed, decision_or_reversal, setup_references, "
                    "payoff_references (scenes inside the film range only), continuity_requirements, "
                    "transition_to_next_scene, estimated_duration_seconds. Every scene must change the situation."
                )
                payload = await self._call_llm(
                    [
                        {"role": "system", "content": SCREENWRITER_BLUEPRINT_SYSTEM_PROMPT},
                        {"role": "user", "content": prompt},
                    ],
                    retry_on_parse_error=True,
                    phase="treatment",
                )
                act_beats = [b for b in beats_from_payload(payload) if start <= b.scene_number <= end]
                # Range-local validation for this act window.
                errors: list[str] = []
                numbers = sorted(b.scene_number for b in act_beats)
                if numbers != list(range(start, end + 1)):
                    errors.append(
                        f"Act {act_idx} beats must cover scenes {start}-{end} exactly (got {len(act_beats)} beats)"
                    )
                for beat in act_beats:
                    for field in ("narrative_goal", "dramatic_objective", "conflict", "obstacle", "information_revealed", "decision_or_reversal"):
                        if not str(getattr(beat, field) or "").strip():
                            errors.append(f"scene {beat.scene_number} beat missing {field}")
                coverage = not errors
                if coverage:
                    break
                if attempt == 1:
                    raise RuntimeError(
                        f"Polya AI Screenwriter: beat sheet generation failed for Act {act_idx} "
                        f"after retry: {'; '.join(errors[:4])}"
                    )
                feedback = "VALIDATION FAILED — fix every item:\n" + "\n".join(f"- {e}" for e in errors[:10])
                logger.warning("beat_sheet_fill_retry act=%s errors=%s", act_idx, errors[:4])
            collected.extend(act_beats)
        return collected

    async def _call_llm(
        self,
        messages: list[dict[str, str]],
        retry_on_parse_error: bool = True,
        phase: str = "default",
    ) -> dict[str, Any]:
        """Execute chat completion request with JSON format enforcement and 1x auto-retry."""
        url = f"{self.base_url.rstrip('/')}/chat/completions"
        headers = {
            "Authorization": f"Bearer {self.api_key}",
            "Content-Type": "application/json",
        }
        routed_model = self._phase_model(phase)
        temperature = self.PHASE_TEMPERATURES.get(phase, 0.3)
        self.last_call_provenance = {
            "phase": phase,
            "model": routed_model,
            "temperature": temperature,
            "attempts": 0,
        }
        payload = {
            "model": routed_model,
            "messages": messages,
            "response_format": {"type": "json_object"},
            "temperature": temperature,
            "max_tokens": 32768,
            "stream": False,
        }

        raw_content = ""
        attempts = 2
        request_timeout = float(self.timeout)
        last_exc: Exception | None = None
        for attempt in range(1, attempts + 1):
            self.last_call_provenance["attempts"] = attempt
            try:
                async with httpx.AsyncClient(timeout=request_timeout) as client:
                    resp = await client.post(url, headers=headers, json=payload)
            except (httpx.TimeoutException, httpx.TransportError) as exc:
                last_exc = exc
                logger.warning(
                    "Polya AI completion transport error phase=%s model=%s (attempt %s/%s): %r",
                    phase, routed_model, attempt, attempts, exc,
                )
                if attempt < attempts:
                    await asyncio.sleep(2.0)
                    continue
                raise RuntimeError(
                    f"Polya AI Screenwriter call failed (phase={phase}, model={routed_model}): {type(exc).__name__}: {exc}"
                ) from exc

            if resp.status_code != 200:
                if resp.status_code in (429, 500, 502, 503, 504) and attempt < attempts:
                    # Quota channels report "reset after Ns": honour the
                    # reset on the SAME model (never a silent downgrade).
                    _reset_match = re.search(r"reset after (\d+)s", resp.text or "")
                    _sleep = 2.0
                    if _reset_match:
                        _sleep = min(25.0, float(_reset_match.group(1)) + 1.0)
                    logger.warning(
                        "Polya AI LLM transient HTTP %s phase=%s model=%s (attempt %s/%s); retrying in %.0fs.",
                        resp.status_code, phase, routed_model, attempt, attempts, _sleep,
                    )
                    await asyncio.sleep(_sleep)
                    continue
                raise RuntimeError(
                    f"Polya AI LLM returned HTTP {resp.status_code} (phase={phase}, model={routed_model}): {resp.text[:300]}"
                )

            try:
                data = resp.json()
                raw_content = data["choices"][0]["message"]["content"]
            except Exception as exc:
                last_exc = exc
                raise RuntimeError(
                    f"Polya AI Screenwriter call failed (phase={phase}, model={routed_model}): {exc}"
                ) from exc
            break

        if not raw_content and last_exc is not None:
            raise RuntimeError(
                f"Polya AI Screenwriter call failed (phase={phase}, model={routed_model}): {last_exc}"
            )

        parsed = self._clean_and_parse_json(raw_content)
        if parsed is not None:
            return parsed

        # Auto-retry 1x if parse failed
        if retry_on_parse_error:
            logger.warning("Polya AI returned invalid JSON. Attempting 1x structured repair retry.")
            repair_messages = list(messages)
            repair_messages.append({"role": "assistant", "content": raw_content})
            repair_messages.append({
                "role": "user",
                "content": "Your previous output was not valid JSON. Fix formatting immediately and output STRICT valid JSON only with no trailing commas or commentary.",
            })
            return await self._call_llm(repair_messages, retry_on_parse_error=False, phase=phase)

        raise ValueError(
            f"Could not parse valid JSON from Polya AI response (phase={phase}, model={routed_model}): {raw_content[:400]}"
        )

    def _clean_and_parse_json(self, raw_str: str) -> dict[str, Any] | None:
        """Strip markdown fences, trailing commas, and parse JSON safely."""
        text = raw_str.strip()
        if text.startswith("```"):
            lines = text.splitlines()
            if lines[0].startswith("```"):
                lines = lines[1:]
            if lines and lines[-1].startswith("```"):
                lines = lines[:-1]
            text = "\n".join(lines).strip()

        # Direct parse attempt
        try:
            val = json.loads(text)
            if isinstance(val, dict):
                return val
        except Exception:
            pass

        # Regex extract between first { and last }
        start = text.find("{")
        end = text.rfind("}")
        if start != -1 and end != -1 and end > start:
            snippet = text[start : end + 1]
            # Remove trailing commas before closing braces/brackets
            cleaned = re.sub(r",\s*([\]}])", r"\1", snippet)
            try:
                val = json.loads(cleaned)
                if isinstance(val, dict):
                    return val
            except Exception:
                pass

        return None

    async def _fetch_voice_rag_block(
        self,
        context: ProjectNarrativeContext,
        roles: list[str] | str | None = None,
    ) -> str:
        """Relevant-character voice retrieval from project context (Phase 4).

        Replaces the removed external RAG stub with structured retrieval over
        the cast already loaded into ProjectNarrativeContext: when ``roles``
        names characters or roles, only those speakers are returned; each
        block carries psychology, voice DNA, and arc-state labels at reviewed
        caps (bio 320 / voice 360 chars, replacing the old 100/140 limits).
        Returns "" only when no matching character data exists.
        """
        cast: list[Any] = []
        if isinstance(context, dict):
            cast = list(context.get("cast_characters") or [])
        elif context is not None:
            cast = list(getattr(context, "cast_characters", []) or [])
        wanted: set[str] = set()
        if isinstance(roles, str) and roles.strip():
            wanted = {roles.strip().lower()}
        elif isinstance(roles, (list, tuple, set)):
            wanted = {str(r).strip().lower() for r in roles if str(r).strip()}
        lines: list[str] = []
        for entry in cast:
            if not isinstance(entry, dict):
                continue
            name = str(entry.get("name") or "").strip()
            role = str(entry.get("role") or "").strip()
            if wanted and name.lower() not in wanted and role.lower() not in wanted:
                continue
            if not name:
                continue
            bits = [f"- {name} ({role or 'Cast'}):"]
            psychology = str(
                entry.get("narrative_summary") or entry.get("narrative_profile") or ""
            ).strip()
            if psychology:
                bits.append(f"Psychology: {psychology[:320]}")
            voice = str(entry.get("voice_dna_profile") or "").strip()
            if voice:
                bits.append(f"Voice DNA: {voice[:360]}")
            states = entry.get("states") or []
            arc_labels = []
            for state in states[:5]:
                if isinstance(state, dict):
                    label = str(state.get("state_label") or state.get("expression_anchor") or "").strip()
                    code = str(state.get("state_code") or state.get("code") or "").strip()
                else:
                    label = str(getattr(state, "state_label", "") or "").strip()
                    code = str(getattr(state, "state_code", "") or "").strip()
                if code or label:
                    arc_labels.append(f"{code} {label}".strip())
            if arc_labels:
                bits.append("Arc: " + " -> ".join(arc_labels))
            lines.append(" | ".join(bits))
        if not lines:
            return ""
        return "[CHARACTER VOICE & PSYCHOLOGY (RETRIEVED FOR RELEVANT SPEAKERS)]\n" + "\n".join(lines)[:2600]

    async def generate_cast_ensemble(
        self,
        context: ProjectNarrativeContext,
        preferred_count: int | None = None,
        additional_notes: str | None = None,
    ) -> CastEnsembleData:
        """Generate a complete ensemble of 5 to 8 characters with 5 dynamic states per character."""
        count_instruction = (
            f"Generate exactly {preferred_count} characters as requested."
            if preferred_count and 5 <= preferred_count <= 8
            else "Determine the most dramatic ensemble size between 5 and 8 characters (inclusive: 5, 6, 7, or 8 characters). Exactly 1 PROTAGONIST, exactly 1 ANTAGONIST, plus 3 to 6 essential supporting roles (e.g. DEUTERAGONIST, MENTOR, ALLY, FOIL, CATALYST)."
        )

        dna_items = []
        if context.visual_dna_parameters:
            for k, v in context.visual_dna_parameters.items():
                dna_items.append(f"{k.replace('_', ' ').title()}: {v}")
        dna_str = f"- Visual DNA Parameters: {', '.join(dna_items)}" if dna_items else ""
        env_str = f"- World Key Environments: {context.environments_summary}" if context.environments_summary else ""
        prop_str = f"- World Hero Props: {context.props_summary}" if context.props_summary else ""
        voice_rag_block = await self._fetch_voice_rag_block(
            context,
            roles=["PROTAGONIST", "ANTAGONIST", "MENTOR/ALLY", "SHADOW/WILDCARD"],
        )

        user_prompt = f"""PROJECT PRODUCTION BIBLE & NARRATIVE CONTEXT:
- Film Title: {context.title}
- Core Synopsis & Premise:
{context.synopsis}
- Master Genre & Tone: {context.genre_tone}
- Master Visual Style Code: {context.master_style_code} ({context.style_name})
- Visual Style Directives: {context.aesthetic_directives}
- Color Palette & Lighting Emulation: {context.color_grade_emulation}
{dna_str}
- World Setting: {context.world_setting}
{env_str}
{prop_str}
- Production Continuity Rules: {', '.join(context.continuity_rules) if context.continuity_rules else 'Standard Cinematic Rules'}
- Additional Showrunner Notes: {additional_notes or 'None'}
{voice_rag_block}
CASTING & CHARACTER DESIGN MANDATE:
1. {count_instruction}
2. Exactly 1 character must have role: "PROTAGONIST" (the primary point-of-view hero).
3. Exactly 1 character must have role: "ANTAGONIST" (primary force of opposition).
4. Remaining characters must have vital dramatic roles: "DEUTERAGONIST", "MENTOR", "ALLY", "FOIL", or "CATALYST".
5. Every character's base_visual_prompt must describe exact age, ethnicity, facial bone structure, distinct eye color, scars/tattoos, hairstyle, and signature costume matching the film's world. Must end with: 'isolated on a flat seamless Neutral Matte Light-Medium Studio Gray (#D4D4D4) studio background, neutral studio illumination, zero environment props or color cast'.
6. Every character must have exactly 5 dynamic state evolution stages (state_number 1 to 5) reflecting their emotional and physical arc in this story:
   - State 1: Normal Baseline
   - State 2: Early Fatigue & Wear
   - State 3: Crisis / Battle Damaged
   - State 4: Severe Psychological Fracture
   - State 5: Climax / Metamorphosis
7. DIVERSE & AUTHENTIC NAMING: Character names must be fresh, creative, and culturally/aesthetically authentic to '{context.title}' and its setting. Do not reuse generic archetype names.

OUTPUT SCHEMA (Return strictly this JSON structure):
{{
  "cast_rationale": "2-3 sentences explaining why this ensemble creates peak narrative tension for this film.",
  "characters": [
    {{
      "name": "Culturally authentic character name matching setting",
      "role": "PROTAGONIST | ANTAGONIST | DEUTERAGONIST | MENTOR | ALLY | FOIL | CATALYST",
      "narrative_summary": "1-2 sentences on their specific narrative function in the synopsis.",
      "base_visual_prompt": "Continuous single paragraph biometric prompt ending with studio gray backdrop.",
      "voice_dna_profile": "Vocal timbre, pitch, cadence, and acoustic texture tailored to this character persona.",
      "states": [
        {{
          "state_number": 1,
          "state_label": "Normal Baseline",
          "wardrobe": "Detailed pristine costume description for opening scenes",
          "physical_damage": "Zero defects, pristine posture",
          "emotional_anchor": "Micro-expression and eye gaze description"
        }},
        {{
          "state_number": 2,
          "state_label": "Contextual state label reflecting story wear",
          "wardrobe": "Costume wear and tear",
          "physical_damage": "Early fatigue, sweat, soot, or light scratches",
          "emotional_anchor": "Vigilant scanning"
        }},
        {{
          "state_number": 3,
          "state_label": "Contextual state label reflecting midpoint crisis",
          "wardrobe": "Torn fabric, damaged accessories",
          "physical_damage": "Visible cuts, contusions, stained clothes",
          "emotional_anchor": "Adrenaline-fueled defiance"
        }},
        {{
          "state_number": 4,
          "state_label": "Contextual state label reflecting psychological strain",
          "wardrobe": "Disheveled, shredded garments",
          "physical_damage": "Severe exhaustion, grimed skin, bloodied brow",
          "emotional_anchor": "Traumatized resolve transitioning to lethal focus"
        }},
        {{
          "state_number": 5,
          "state_label": "Contextual state label reflecting climax / awakening",
          "wardrobe": "Final battle state or transformed wardrobe",
          "physical_damage": "Heroic battle patina, peak wear",
          "emotional_anchor": "Transcendent clarity, absolute catharsis"
        }}
      ]
    }}
  ]
}}"""

        messages = [
            {"role": "system", "content": POLYA_SCREENWRITER_SYSTEM_PROMPT},
            {"role": "user", "content": user_prompt},
        ]

        raw_json = await self._call_llm(messages)
        return self._normalize_cast_ensemble(raw_json, context)

    async def generate_one_character(
        self,
        context: ProjectNarrativeContext,
        sibling_characters: list[dict[str, Any]],
        preferred_role: str | None = None,
        custom_directive: str | None = None,
    ) -> CharacterData:
        """Generate exactly 1 new complementary ensemble character adhering to sibling anti-duplication."""
        siblings_summary = "\n".join(
            f"- {c.get('name')} (Role: {c.get('role')}): {c.get('base_prompt', '')[:120]}..."
            for c in sibling_characters
        ) or "None (First character in project)"

        dna_items = []
        if context.visual_dna_parameters:
            for k, v in context.visual_dna_parameters.items():
                dna_items.append(f"{k.replace('_', ' ').title()}: {v}")
        dna_str = f"\n- Visual DNA Parameters: {', '.join(dna_items)}" if dna_items else ""
        env_str = f"\n- World Key Environments: {context.environments_summary}" if context.environments_summary else ""
        prop_str = f"\n- World Hero Props: {context.props_summary}" if context.props_summary else ""
        voice_rag_block = await self._fetch_voice_rag_block(context, roles=preferred_role or "SUPPORTING")

        user_prompt = f"""PROJECT PRODUCTION BIBLE & NARRATIVE CONTEXT:
- Film Title: {context.title}
- Core Synopsis & Premise:
{context.synopsis}
- Master Genre & Tone: {context.genre_tone}
- Master Visual Style Code: {context.master_style_code} ({context.style_name}){dna_str}
- World Setting: {context.world_setting}{env_str}{prop_str}
{voice_rag_block}
EXISTING SIBLING CAST IN ENSEMBLE (ANTI-DUPLICATION REGISTRY):
{siblings_summary}

MANDATE FOR THIS SINGLE CHARACTER:
1. Create exactly 1 brand new, distinct character that complements the existing cast.
2. STRICT ANTI-DUPLICATION: DO NOT reuse any sibling character names, do not duplicate existing roles, and ensure strong visual contrast (contrasting age, silhouette, face structure, wardrobe palette).
3. Preferred Role: {preferred_role or 'A vital supporting role (DEUTERAGONIST, MENTOR, ALLY, FOIL, or CATALYST) needed by the synopsis'}.
4. Additional Showrunner Directive: {custom_directive or 'None'}.
5. Must include base_visual_prompt ending with '#D4D4D4' studio backdrop directive and exactly 5 dynamic states (#State 01 to #State 05).

OUTPUT SCHEMA (Return strictly this JSON object):
{{
  "name": "Unique Name",
  "role": "PROTAGONIST | ANTAGONIST | DEUTERAGONIST | MENTOR | ALLY | FOIL | CATALYST",
  "narrative_summary": "1-2 sentences on their specific narrative function.",
  "base_visual_prompt": "Continuous single paragraph biometric prompt ending with studio gray backdrop.",
  "voice_dna_profile": "Vocal timbre, pitch, cadence, and acoustic texture.",
  "states": [
    {{
      "state_number": 1,
      "state_label": "Normal Baseline",
      "wardrobe": "Pristine opening wardrobe",
      "physical_damage": "None",
      "emotional_anchor": "Expression anchor"
    }},
    {{ "state_number": 2, "state_label": "Fatigue & Wear", "wardrobe": "...", "physical_damage": "...", "emotional_anchor": "..." }},
    {{ "state_number": 3, "state_label": "Crisis Damage", "wardrobe": "...", "physical_damage": "...", "emotional_anchor": "..." }},
    {{ "state_number": 4, "state_label": "Psychological Fracture", "wardrobe": "...", "physical_damage": "...", "emotional_anchor": "..." }},
    {{ "state_number": 5, "state_label": "Climax / Metamorphosis", "wardrobe": "...", "physical_damage": "...", "emotional_anchor": "..." }}
  ]
}}"""

        messages = [
            {"role": "system", "content": POLYA_SCREENWRITER_SYSTEM_PROMPT},
            {"role": "user", "content": user_prompt},
        ]

        raw_json = await self._call_llm(messages)
        return self._normalize_single_character(raw_json, context, default_role=preferred_role or "SUPPORTING")

    async def regenerate_single_character(
        self,
        context: ProjectNarrativeContext,
        target_character: dict[str, Any],
        sibling_characters: list[dict[str, Any]],
        preserve_role: bool = True,
        custom_directive: str | None = None,
    ) -> CharacterData:
        """Regenerate an existing character with anti-duplication against siblings and avoidance of old version."""
        siblings_summary = "\n".join(
            f"- {c.get('name')} (Role: {c.get('role')}): {c.get('base_prompt', '')[:120]}..."
            for c in sibling_characters
            if str(c.get("id")) != str(target_character.get("id"))
        ) or "None (Isolated character)"

        current_role = target_character.get("role") or "PROTAGONIST"
        current_name = target_character.get("name") or "Character"

        dna_items = []
        if context.visual_dna_parameters:
            for k, v in context.visual_dna_parameters.items():
                dna_items.append(f"{k.replace('_', ' ').title()}: {v}")
        dna_str = f"\n- Visual DNA Parameters: {', '.join(dna_items)}" if dna_items else ""
        env_str = f"\n- World Key Environments: {context.environments_summary}" if context.environments_summary else ""
        prop_str = f"\n- World Hero Props: {context.props_summary}" if context.props_summary else ""
        voice_rag_block = await self._fetch_voice_rag_block(context, roles=current_role)

        user_prompt = f"""PROJECT PRODUCTION BIBLE & NARRATIVE CONTEXT:
- Film Title: {context.title}
- Core Synopsis & Premise:
{context.synopsis}
- Master Genre & Tone: {context.genre_tone}
- Master Visual Style Code: {context.master_style_code} ({context.style_name}){dna_str}
- World Setting: {context.world_setting}{env_str}{prop_str}
{voice_rag_block}
TARGET CHARACTER TO REGENERATE & REPLACE:
- Current Name to Replace: {current_name}
- Current Role: {current_role}
- Preserve Same Role?: {'YES (Must keep role: ' + current_role + ')' if preserve_role else 'NO (Polya AI may redefine role if dramatics require)'}
- Previous Description: {target_character.get('base_prompt', '')[:200]}

SIBLING CHARACTERS IN SAME PROJECT (ANTI-DUPLICATION REGISTRY):
{siblings_summary}

MANDATE FOR REGENERATION:
1. Design a completely fresh, exciting new concept for this character slot.
2. DO NOT simply reuse the previous name '{current_name}' or repeat the exact previous visual concept.
3. STRICT ANTI-DUPLICATION: DO NOT collide with sibling characters in name, role, or biometric traits.
4. Additional Showrunner Directive: {custom_directive or 'None'}.
5. Must include base_visual_prompt ending with '#D4D4D4' studio backdrop directive and exactly 5 dynamic states (#State 01 to #State 05).

OUTPUT SCHEMA (Return strictly this JSON object):
{{
  "name": "New Fresh Name",
  "role": "{current_role if preserve_role else 'PROTAGONIST | ANTAGONIST | DEUTERAGONIST | MENTOR | ALLY | FOIL | CATALYST'}",
  "narrative_summary": "1-2 sentences on their specific narrative function.",
  "base_visual_prompt": "Continuous single paragraph biometric prompt ending with studio gray backdrop.",
  "voice_dna_profile": "Vocal timbre, pitch, cadence, and acoustic texture.",
  "states": [
    {{ "state_number": 1, "state_label": "Normal Baseline", "wardrobe": "...", "physical_damage": "...", "emotional_anchor": "..." }},
    {{ "state_number": 2, "state_label": "Fatigue & Wear", "wardrobe": "...", "physical_damage": "...", "emotional_anchor": "..." }},
    {{ "state_number": 3, "state_label": "Crisis Damage", "wardrobe": "...", "physical_damage": "...", "emotional_anchor": "..." }},
    {{ "state_number": 4, "state_label": "Psychological Fracture", "wardrobe": "...", "physical_damage": "...", "emotional_anchor": "..." }},
    {{ "state_number": 5, "state_label": "Climax / Metamorphosis", "wardrobe": "...", "physical_damage": "...", "emotional_anchor": "..." }}
  ]
}}"""

        messages = [
            {"role": "system", "content": POLYA_SCREENWRITER_SYSTEM_PROMPT},
            {"role": "user", "content": user_prompt},
        ]

        raw_json = await self._call_llm(messages)
        expected_role = current_role if preserve_role else "SUPPORTING"
        return self._normalize_single_character(raw_json, context, default_role=expected_role)

    async def generate_world_prop_variations(
        self,
        context: ProjectNarrativeContext,
        item_type: Literal["environment", "prop"],
        code: str,
        current_item: dict[str, Any] | None = None,
        additional_notes: str | None = None,
    ) -> list[dict[str, Any]]:
        """Generate 3 distinct selectable variations for a single environment or prop.

        Uses the Polya AI Director RAG bridge (8765, strict 1.5s timeout) for cinematic
        grounding, then the Screenwriter LLM for creative divergence. Any RAG/LLM failure
        degrades gracefully to a style-family-aware procedural 3-variation fallback so the
        endpoint always returns exactly 3 selectable options.
        """
        resolved_type: Literal["environment", "prop"] = (
            "prop" if str(item_type).lower().strip() == "prop" else "environment"
        )
        default_code = "#Env 01" if resolved_type == "environment" else "#Prop 01"
        resolved_code = (code or default_code).strip() or default_code
        item = dict(current_item or {})
        item_name = str(item.get("name") or "").strip()

        rag_block = ""  # Director RAG removed from screenwriter prompts.

        fallback = self._procedural_world_prop_variations(
            context=context,
            item_type=resolved_type,
            code=resolved_code,
            current_item=item,
        )

        labels = [
            ("Atmospheric / Moody", "atmospheric_moody"),
            ("Architectural / Grand Scale", "architectural_grand_scale"),
            ("Tactile / Intimate Detail", "tactile_intimate_detail"),
        ]

        if resolved_type == "environment":
            schema_block = """Each variation MUST contain:
- code: the exact provided environment code
- name: evocative, distinct environment name
- lighting_code: canonical '#Light 01'..'#Light 14'
- visual_description: architecture, spatial scale, materials, atmosphere, airborne particles
- ambient_foley: room tone, reverb, spatial Foley bed
- label: the variation label provided
- rationale: one sentence explaining the dramatic intent"""
        else:
            schema_block = """Each variation MUST contain:
- code: the exact provided prop code
- name: distinct, story-critical hero prop name
- dramatic_significance: exact narrative function across the arc
- visual_details: materials, craftsmanship, wear, patina, tactile interaction
- label: the variation label provided
- rationale: one sentence explaining the dramatic intent"""

        user_prompt = f"""SINGLE-ITEM VARIATION BRIEF (Polya AI Director)
- Project: {context.title}
- Synopsis: {context.synopsis[:600]}
- Genre / Tone: {context.genre_tone}
- Master Style: {context.master_style_code} ({context.style_name})
- Aesthetic Directives: {context.aesthetic_directives}
- Color Grade Emulation: {context.color_grade_emulation}
- World Setting: {context.world_setting}
- Item Type: {resolved_type}
- Item Code: {resolved_code}
- Current Saved Item (JSON): {json.dumps(item, ensure_ascii=False)[:900] if item else "None"}
- Showrunner Notes: {additional_notes or "None"}

{rag_block}

Produce exactly THREE distinct selectable variations, each following one creative axis:
1. Atmospheric / Moody — weather, haze, emotional temperature, dramatic shadows.
2. Architectural / Grand Scale — monumental geometry, scale, spatial drama.
3. Tactile / Intimate Detail — materiality, wear, close-up textures, human-scale detail.

{schema_block}

OUTPUT SCHEMA (STRICT valid JSON only):
{{
  "variations": [
    {{"label": "Atmospheric / Moody", "variation_id": "v1", "rationale": "..." }},
    {{"label": "Architectural / Grand Scale", "variation_id": "v2", "rationale": "..." }},
    {{"label": "Tactile / Intimate Detail", "variation_id": "v3", "rationale": "..." }}
  ]
}}"""

        messages = [
            {"role": "system", "content": POLYA_AI_DIRECTOR_SYSTEM_PROMPT},
            {"role": "user", "content": user_prompt},
        ]

        try:
            raw_json = await self._call_llm(messages)
            raw_variations = raw_json.get("variations") if isinstance(raw_json, dict) else None
            if not isinstance(raw_variations, list):
                raw_variations = []
        except Exception as exc:
            logger.warning(
                "Polya AI Director variation LLM failed (%s). Using style-family procedural fallback.",
                exc,
            )
            raw_variations = []

        normalized: list[dict[str, Any]] = []
        for idx, (label, slug) in enumerate(labels):
            raw_item = raw_variations[idx] if idx < len(raw_variations) and isinstance(raw_variations[idx], dict) else {}
            fallback_item = fallback[idx]
            variation_id = f"{resolved_code.lower().replace(' ', '_').replace('#', '')}_{slug}"

            if resolved_type == "environment":
                raw_light = str(raw_item.get("lighting_code") or "").strip()
                try:
                    valid_light = validate_matrix_code("light", raw_light) or fallback_item["lighting_code"]
                except ValueError:
                    valid_light = fallback_item["lighting_code"]
                normalized.append({
                    "variation_id": variation_id,
                    "label": label,
                    "rationale": str(raw_item.get("rationale") or fallback_item["rationale"]).strip(),
                    "code": resolved_code,
                    "name": str(raw_item.get("name") or fallback_item["name"]).strip(),
                    "lighting_code": valid_light,
                    "visual_description": str(
                        raw_item.get("visual_description") or fallback_item["visual_description"]
                    ).strip(),
                    "ambient_foley": str(raw_item.get("ambient_foley") or fallback_item["ambient_foley"]).strip(),
                })
            else:
                normalized.append({
                    "variation_id": variation_id,
                    "label": label,
                    "rationale": str(raw_item.get("rationale") or fallback_item["rationale"]).strip(),
                    "code": resolved_code,
                    "name": str(raw_item.get("name") or fallback_item["name"]).strip(),
                    "dramatic_significance": str(
                        raw_item.get("dramatic_significance") or fallback_item["dramatic_significance"]
                    ).strip(),
                    "visual_details": str(
                        raw_item.get("visual_details") or fallback_item["visual_details"]
                    ).strip(),
                })

        return normalized


    def _procedural_world_prop_variations(
        self,
        context: ProjectNarrativeContext,
        item_type: Literal["environment", "prop"],
        code: str,
        current_item: dict[str, Any] | None = None,
    ) -> list[dict[str, Any]]:
        """STEP 1 neutral skeleton: variations derived only from the current item's actual fields."""
        item = current_item or {}
        base_name = str(item.get("name") or "").strip() or str(context.world_setting or context.title or code).strip()
        if item_type == "environment":
            visual = " ".join(str(item.get(k) or "").strip() for k in ("architecture", "atmosphere", "visual_description")).strip()
            audio = str(item.get("audio") or item.get("ambient_foley") or item.get("lighting_and_audio") or "").strip()
            light = str(item.get("lighting_code") or "#Light 01").strip()
            try:
                light = validate_matrix_code("light", light) or "#Light 01"
            except ValueError:
                light = "#Light 01"
            visual_or = visual or f"{base_name}: layered depth, weathered materials, and a coherent spatial read anchored by the existing world setting."
            audio_or = audio or f"Room tone for {base_name}: layered ambient bed, distant environmental Foley, and soft wind/air movement."
            return [
                {"rationale": "Atmospheric / Moody: weather, haze, and emotional temperature.", "name": base_name, "lighting_code": light, "visual_description": f"Atmospheric — {visual_or} Shadowed recesses, drifting haze, and a moody color temperature shape the scene.", "ambient_foley": audio_or},
                {"rationale": "Architectural / Grand Scale: monumental geometry and spatial drama.", "name": base_name, "lighting_code": light, "visual_description": f"Architectural — {visual_or} Emphasize monumental scale, strong geometry, and deep spatial layering.", "ambient_foley": audio_or},
                {"rationale": "Tactile / Intimate Detail: materiality, wear, and close-up texture.", "name": base_name, "lighting_code": light, "visual_description": f"Tactile — {visual_or} Close surfaces show wear, grain, and hand-worn detail at human scale.", "ambient_foley": audio_or},
            ]
        material = str(item.get("material_and_wear") or item.get("material") or item.get("description") or "").strip()
        significance = str(item.get("narrative_utility") or item.get("weight") or item.get("dramatic_significance") or "").strip()
        details = str(item.get("visual_details") or material).strip()
        significance_or = significance or f"{base_name} is a recurring narrative anchor: its condition and changing state track the protagonist's choices across the arc."
        details_or = details or f"{base_name}: tactile material detail with visible wear, texture, weight, and handling marks readable in close-up."
        return [
            {"rationale": "Atmospheric / Moody: emotional temperature and dramatic shadow.", "name": base_name, "dramatic_significance": significance_or, "visual_details": f"Atmospheric — {details_or}"},
            {"rationale": "Architectural / Grand Scale: form, proportion, and presence.", "name": base_name, "dramatic_significance": significance_or, "visual_details": f"Architectural — {details_or} Its silhouette and proportions read at distance."},
            {"rationale": "Tactile / Intimate Detail: materiality and wear.", "name": base_name, "dramatic_significance": significance_or, "visual_details": f"Tactile — {details_or}"},
        ]

    # --------------------------------------------------------------------------
    # Normalizers & Guardrails
    # --------------------------------------------------------------------------

    def _normalize_cast_ensemble(
        self,
        raw_json: dict[str, Any],
        context: ProjectNarrativeContext,
    ) -> CastEnsembleData:
        """Validate, sanitize, and enforce 5 to 8 characters with 5 states each."""
        chars_raw = raw_json.get("characters")
        if not isinstance(chars_raw, list) or len(chars_raw) < 5:
            # If root is directly a list
            if isinstance(raw_json, list):
                chars_raw = raw_json
            else:
                for k, v in raw_json.items():
                    if isinstance(v, list) and len(v) >= 5:
                        chars_raw = v
                        break

        if not isinstance(chars_raw, list) or len(chars_raw) < 5:
            raise ValueError(
                f"Polya AI Screenwriter returned insufficient characters ({len(chars_raw) if isinstance(chars_raw, list) else 0}). Minimum 5 required."
            )

        # Clamp to max 8 characters
        if len(chars_raw) > 8:
            chars_raw = chars_raw[:8]

        normalized_chars: list[CharacterData] = []
        has_protagonist = False
        has_antagonist = False

        for idx, item in enumerate(chars_raw):
            if not isinstance(item, dict):
                continue
            char_data = self._normalize_single_character(
                item,
                context,
                default_role="PROTAGONIST" if idx == 0 else "SUPPORTING",
            )
            if char_data.role == "PROTAGONIST":
                has_protagonist = True
            elif char_data.role == "ANTAGONIST":
                has_antagonist = True
            normalized_chars.append(char_data)

        # Enforce exactly 1 protagonist and 1 antagonist
        if not has_protagonist and normalized_chars:
            normalized_chars[0].role = "PROTAGONIST"
        if not has_antagonist and len(normalized_chars) > 1:
            normalized_chars[1].role = "ANTAGONIST"

        # Final bounds check
        if len(normalized_chars) < 5:
            raise ValueError(
                f"Valid characters after normalization is {len(normalized_chars)}, below minimum 5."
            )

        return CastEnsembleData(
            cast_rationale=str(raw_json.get("cast_rationale") or f"Cinematic ensemble designed for {context.title}"),
            characters=normalized_chars,
        )

    def _normalize_single_character(
        self,
        item: dict[str, Any],
        context: ProjectNarrativeContext,
        default_role: str = "SUPPORTING",
    ) -> CharacterData:
        """Sanitize a single character object and guarantee 5 states."""
        name = str(item.get("name") or "").strip()
        if not name or name.lower().startswith("character "):
            ctx_hash = int(hashlib.sha256((context.title + context.genre_tone + str(time.time_ns())).encode()).hexdigest()[:6], 16)
            syllables = ["Cael", "Rian", "Dara", "Zephyr", "Aura", "Kiran", "Talon", "Vesper", "Soran", "Mira", "Ren", "Tariq"]
            surnames = ["Voss", "Sanjaya", "Zhao", "Novak", "Lin", "Darma", "Chen", "Sterling", "Kovacs", "Reyes"]
            name = f"{syllables[ctx_hash % len(syllables)]} {surnames[(ctx_hash >> 3) % len(surnames)]}"

        role = str(item.get("role") or default_role).strip().upper()
        narrative_summary = str(
            item.get("narrative_summary")
            or f"{name} plays a vital dramatic function in '{context.title}'."
        ).strip()

        base_prompt = str(item.get("base_visual_prompt") or "").strip()
        if not base_prompt:
            base_prompt = (
                f"Cinematic close biometric character portrait of {name}, tailored to {context.genre_tone} aesthetic. "
                "Sharp facial features, expressive eyes, authentic signature costume."
            )
        base_prompt = " ".join(base_prompt.split())

        is_stylized = any(
            k in (context.style_name + " " + context.master_style_code).lower()
            for k in ("anime", "cartoon", "2d", "comic", "manga", "pixar", "claymation", "illustration")
        )
        if is_stylized:
            std_bg = "isolated on a flat seamless Neutral Matte Light-Medium Studio Gray (#D4D4D4) studio background, neutral studio illumination, zero environment props or color cast"
        else:
            std_bg = "isolated on a flat seamless Neutral Matte Light-Medium Studio Gray (#D4D4D4) studio background, even softbox lighting, zero environment props or color cast"
        if "#D4D4D4" not in base_prompt:
            base_prompt = f"{base_prompt.rstrip('. ')}. {std_bg}."

        voice_dna = str(
            item.get("voice_dna_profile")
            or "Low-resonance cinematic voice with disciplined emotional articulation"
        ).strip()

        states_raw = item.get("states")
        states_list: list[CharacterStateData] = []
        state_labels_default = [
            "Normal Baseline",
            "Fatigue & Wear",
            "Crisis / Battle Damaged",
            "Psychological Fracture",
            "Climax / Metamorphosis",
        ]

        if isinstance(states_raw, list):
            for s_idx, st in enumerate(states_raw[:5]):
                if isinstance(st, dict):
                    st_num = int(st.get("state_number") or (s_idx + 1))
                    states_list.append(
                        CharacterStateData(
                            state_number=min(max(st_num, 1), 5),
                            state_label=str(st.get("state_label") or state_labels_default[s_idx]),
                            wardrobe=str(st.get("wardrobe") or f"Wardrobe progression stage {s_idx + 1} for {name}"),
                            physical_damage=str(st.get("physical_damage") or ""),
                            emotional_anchor=str(st.get("emotional_anchor") or ""),
                        )
                    )

        # Pad to exactly 5 states if LLM provided fewer
        while len(states_list) < 5:
            curr_idx = len(states_list)
            states_list.append(
                CharacterStateData(
                    state_number=curr_idx + 1,
                    state_label=state_labels_default[curr_idx],
                    wardrobe=f"Wardrobe stage {curr_idx + 1} reflecting progressive wear and story conflict",
                    physical_damage="Progressive atmospheric wear and strain",
                    emotional_anchor="Intense cinematic focus",
                )
            )

        return CharacterData(
            name=name,
            role=role,
            narrative_summary=narrative_summary,
            base_visual_prompt=base_prompt,
            voice_dna_profile=voice_dna,
            states=states_list,
        )

    # ==========================================================================
    # Voice DNA & 5-State Continuity Helpers + Single-Character / State Helpers
    # ==========================================================================

    @staticmethod
    def _resolve_act_to_state_number(act_number: int | None, total_acts: int = 4) -> int | None:
        """Map an Act index (1..total_acts) onto canonical #State 01..05 progression."""
        if act_number is None:
            return None
        safe_total = max(1, int(total_acts or 4))
        safe_act = max(1, min(int(act_number), safe_total))
        if safe_total == 1:
            return 1
        mapped = 1 + round(((safe_act - 1) / (safe_total - 1)) * 4)
        return max(1, min(5, int(mapped)))

    @classmethod
    def _format_cast_continuity_context(
        cls,
        project_context: ProjectNarrativeContext | dict[str, Any] | None = None,
        characters: list[dict[str, Any]] | None = None,
        act_number: int | None = None,
        total_acts: int = 4,
        speaking_character: str | None = None,
    ) -> tuple[str, list[str]]:
        """Build a compact cast block weaving Voice DNA and Act-mapped #State 01-05 continuity."""
        merged_by_name: dict[str, dict[str, Any]] = {}

        def _ingest(raw_list: list[Any] | None) -> None:
            if not raw_list:
                return
            for c in raw_list:
                if not isinstance(c, dict):
                    continue
                name = str(c.get("name") or "").strip()
                if not name:
                    continue
                key = name.lower()
                existing = merged_by_name.get(key, {"name": name, "states": []})
                existing["name"] = name
                existing["role"] = c.get("role") or existing.get("role") or "Cast"
                existing["narrative_summary"] = (
                    c.get("narrative_summary")
                    or c.get("narrative_profile")
                    or existing.get("narrative_summary")
                    or ""
                )
                existing["voice_dna_profile"] = c.get("voice_dna_profile") or existing.get("voice_dna_profile") or ""
                existing["base_prompt"] = c.get("base_prompt") or c.get("base_visual_prompt") or existing.get("base_prompt") or ""
                states = c.get("states") or []
                if states:
                    existing["states"] = list(states)
                merged_by_name[key] = existing

        if isinstance(project_context, ProjectNarrativeContext):
            _ingest(project_context.cast_characters)
        elif isinstance(project_context, dict):
            _ingest(project_context.get("cast_characters"))
        _ingest(characters)

        entries = list(merged_by_name.values())
        if not entries:
            return "- Protagonist (Main Lead)\n- Antagonist (Opposing Force)", ["Protagonist", "Antagonist"]

        sp_lower = (speaking_character or "").strip().lower()
        if sp_lower:
            entries.sort(key=lambda item: (0 if item["name"].lower() == sp_lower else 1))

        target_state_num = cls._resolve_act_to_state_number(act_number, total_acts)
        target_code = f"#State 0{target_state_num}" if target_state_num else None

        lines: list[str] = []
        # Add pinned header
        lines.append("PINNED CHARACTER IDENTITY REGISTER (ROLE LOCK):")
        for entry in entries:
             lines.append(f"[{entry['name'].upper()}: {entry.get('role', 'Cast')}]")
        lines.append("")

        char_names: list[str] = []
        for entry in entries:
            c_name = entry["name"]
            char_names.append(c_name)
            c_role = entry.get("role", "Cast")
            marker = " [ACTIVE SPEAKER]" if sp_lower and c_name.lower() == sp_lower else ""
            voice_dna = str(entry.get("voice_dna_profile") or "").strip()
            bio = str(entry.get("narrative_summary") or entry.get("base_prompt") or "").strip()

            parts = [f"- {c_name} ({c_role}){marker}:"]
            if bio:
                # Phase 4 reviewed caps (was 100/140): psychology and voice are
                # distinct layers; wardrobe below is visual continuity only.
                parts.append(f"Psychology: {bio[:320]}")
            if voice_dna:
                parts.append(f"Voice DNA: {voice_dna[:360]}")

            raw_states = entry.get("states") or []
            if raw_states:
                normalized_states: list[tuple[str, str, str, str, str]] = []
                for idx, st in enumerate(raw_states, start=1):
                    if isinstance(st, dict):
                        s_code = str(st.get("state_code") or st.get("code") or f"#State 0{min(idx, 5)}")
                        s_label = str(st.get("state_label") or st.get("label") or "")
                        s_wardrobe = str(st.get("wardrobe") or "")
                        s_wear = str(st.get("injuries_and_wear") or st.get("wear") or st.get("physical_damage") or "")
                        s_expr = str(st.get("expression_anchor") or st.get("expression") or st.get("emotional_anchor") or "")
                    else:
                        s_code = str(getattr(st, "state_code", f"#State 0{min(idx, 5)}"))
                        s_label = str(getattr(st, "state_label", "") or "")
                        s_wardrobe = str(getattr(st, "wardrobe", "") or "")
                        s_wear = str(getattr(st, "injuries_and_wear", "") or "")
                        s_expr = str(getattr(st, "expression_anchor", "") or "")
                    normalized_states.append((s_code, s_label, s_wardrobe, s_wear, s_expr))

                normalized_states.sort(key=lambda tup: tup[0])
                if target_code:
                    chosen = next((t for t in normalized_states if t[0].upper() == target_code.upper()), None)
                    if not chosen:
                        fallback_idx = min(len(normalized_states) - 1, max(0, (target_state_num or 1) - 1))
                        chosen = normalized_states[fallback_idx]
                    st_bits = [b for b in (
                        f"Wardrobe: {chosen[2][:70]}" if chosen[2] else "",
                        f"Wear: {chosen[3][:60]}" if chosen[3] else "",
                        f"Emotion: {chosen[4][:60]}" if chosen[4] else "",
                    ) if b]
                    st_lbl = f" ({chosen[1]})" if chosen[1] else ""
                    if st_bits:
                        parts.append(
                            f"Active {chosen[0]}{st_lbl} [{'; '.join(st_bits)}] "
                            "(wardrobe/wear = visual continuity only, never a narrative goal)"
                        )
                else:
                    arc_labels = " -> ".join(f"{t[0]} {t[1] or t[4]}".strip()[:28] for t in normalized_states[:5])
                    if arc_labels:
                        parts.append(f"5-State Arc: {arc_labels}")

            lines.append(" | ".join(parts))

        return "\n".join(lines), char_names

    @staticmethod
    def _format_speaker_continuity_line(
        character_name: str | None = None,
        voice_dna_profile: str | None = None,
        active_state: dict[str, Any] | str | None = None,
    ) -> str:
        """Render concise speaker Voice DNA and active physical/emotional state block for single-scene prompts."""
        bits: list[str] = []
        if voice_dna_profile and str(voice_dna_profile).strip():
            bits.append(f"SPEAKER VOICE DNA ({character_name or 'Active Speaker'}): {str(voice_dna_profile).strip()}")
        if isinstance(active_state, dict) and active_state:
            s_code = active_state.get("state_code") or active_state.get("code") or "#State"
            s_lbl = active_state.get("state_label") or active_state.get("label") or ""
            details = [
                f"Wardrobe: {active_state.get('wardrobe')}" if active_state.get("wardrobe") else "",
                f"Wear/Injuries: {active_state.get('injuries_and_wear') or active_state.get('wear')}" if (active_state.get("injuries_and_wear") or active_state.get("wear")) else "",
                f"Emotional Anchor: {active_state.get('expression_anchor') or active_state.get('expression')}" if (active_state.get("expression_anchor") or active_state.get("expression")) else "",
            ]
            joined = " | ".join(d for d in details if d)
            if joined:
                bits.append(f"ACTIVE STATE ({s_code}{' - ' + s_lbl if s_lbl else ''}): {joined}")
        elif isinstance(active_state, str) and active_state.strip():
            bits.append(f"ACTIVE STATE: {active_state.strip()}")
        return "\n".join(bits)

    async def auto_generate_character(
        self,
        project_context: ProjectNarrativeContext | dict[str, Any] | None = None,
        existing_names: list[str] | None = None,
        mode: str = "all",
        current_draft: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        """Generate a single character concept + structured Voice DNA via RAG 8766 & 18-Style taxonomy."""
        if isinstance(project_context, ProjectNarrativeContext):
            film_title = project_context.title
            synopsis = project_context.synopsis
            genre_tone = project_context.genre_tone
            style_code = project_context.master_style_code
            style_name = project_context.style_name
            world_setting = project_context.world_setting
        elif isinstance(project_context, dict):
            film_title = str(project_context.get("title") or "Untitled Production")
            synopsis = str(project_context.get("synopsis") or "Epic cinematic narrative feature production.")
            genre_tone = str(project_context.get("genre_tone") or "Cinematic Film")
            style_code = str(project_context.get("master_style_code") or "#Style 01")
            style_name = str(project_context.get("style_name") or "Hollywood Cinematic")
            world_setting = str(project_context.get("world_setting") or "Cinematic Universe")
        else:
            film_title = "Untitled Production"
            synopsis = "Epic cinematic narrative feature production."
            genre_tone = "Cinematic Film"
            style_code = "#Style 01"
            style_name = "Hollywood Cinematic"
            world_setting = "Cinematic Universe"

        draft = current_draft or {}
        style_family = get_style_family(style_code)
        family_meta = STYLE_TAXONOMY_FAMILIES.get(style_family, {})
        family_label = family_meta.get("name", style_family)
        writing_directive = STYLE_FAMILY_WRITING_DIRECTIVES.get(style_family, "")

        sw_voice_block = ""  # Screenwriter RAG removed.

        system_prompt = (
            "You are Polya AI — Hollywood Master Screenwriter, Character Architect, and Biometric Concept Designer.\n"
            "Generate structured JSON strictly adhering to the film universe, Voice DNA discipline, and visual style family.\n"
            "Do NOT reuse generic stock names such as Kaelen, Thorne, Vane, Vance, Lyra, or Cipher.\n"
            "Output strictly valid JSON without markdown or commentary."
        )

        user_prompt = (
            f"Production Title: {film_title}\n"
            f"Synopsis / Core Premise: {synopsis}\n"
            f"Genre & Tone: {genre_tone}\n"
            f"World Setting: {world_setting}\n"
            f"Master Visual Style: {style_name} ({style_code}) — Family: {family_label}\n"
            f"Style Writing Directives: {writing_directive}\n"
            f"Existing Cast Names (do NOT reuse): {', '.join(existing_names) if existing_names else 'None yet'}\n"
            f"Generation Mode: '{mode}'\n"
            f"User Draft Context:\n"
            f"- Current Name: {draft.get('name') or 'None'}\n"
            f"- Current Role: {draft.get('role') or 'None'}\n"
            f"- Current Bio/Archetype: {draft.get('archetype_and_bio') or 'None'}\n"
            f"- Current Base Visual Prompt: {draft.get('base_visual_prompt') or 'None'}\n"
        )
        if sw_voice_block:
            user_prompt += f"\n{sw_voice_block}\n"
        user_prompt += (
            "\nRequirements:\n"
            "1. 'name': Contextually authentic character name fitting the film title and universe.\n"
            "2. 'role_suggestion': One of 'Protagonist', 'Antagonist', 'Deuteragonist', 'Mentor', or 'Supporting'.\n"
            "3. 'archetype_and_bio': 2-3 sentences detailing dramatic role, core flaw/desire, psychological subtext, and narrative function.\n"
            "4. 'voice_dna_profile': Concise vocal & speech fingerprint (speaking tempo/wps, lexical register, emotional tell, verbal tic or silence habit).\n"
            "5. 'base_visual_prompt': Detailed biometric visual prompt (exact age, ethnicity, facial bone structure, eyes, skin texture, hair, posture, signature costume) ending with 'isolated on a flat seamless Neutral Matte Light-Medium Studio Gray (#D4D4D4) studio background, even softbox lighting, zero environment props or color cast' in one continuous paragraph without raw newlines.\n"
            "6. Output strictly valid flat JSON with keys: 'name', 'role_suggestion', 'archetype_and_bio', 'voice_dna_profile', 'base_visual_prompt'."
        )

        messages = [
            {"role": "system", "content": system_prompt},
            {"role": "user", "content": user_prompt},
        ]
        return await self._call_llm(messages, retry_on_parse_error=True)

    async def suggest_character_state(
        self,
        project_context: ProjectNarrativeContext | dict[str, Any] | None,
        character: Any,
        state_code: str,
        target_field: str = "all",
        current_values: dict[str, str] | None = None,
        previous_value: str | None = None,
        is_regeneration: bool = False,
        scenes_summary: str = "",
        prior_states_text: str = "",
    ) -> dict[str, Any]:
        """Generate progressive #State 01-#State 05 wardrobe/wear/expression grounded in Voice DNA, RAG 8766 & full arc."""
        if isinstance(project_context, ProjectNarrativeContext):
            film_title = project_context.title
            synopsis = project_context.synopsis
            genre_tone = project_context.genre_tone
            style_code = project_context.master_style_code
            style_name = project_context.style_name
            setting_world = project_context.world_setting
        elif isinstance(project_context, dict):
            film_title = str(project_context.get("title") or "Untitled Production")
            synopsis = str(project_context.get("synopsis") or "")
            genre_tone = str(project_context.get("genre_tone") or "Cinematic Film")
            style_code = str(project_context.get("master_style_code") or "#Style 01")
            style_name = str(project_context.get("style_name") or "Hollywood Cinematic")
            setting_world = str(project_context.get("world_setting") or "Cinematic Universe")
        else:
            film_title = "Untitled Production"
            synopsis = ""
            genre_tone = "Cinematic Film"
            style_code = "#Style 01"
            style_name = "Hollywood Cinematic"
            setting_world = "Cinematic Universe"

        char_name = getattr(character, "name", None) or (character.get("name") if isinstance(character, dict) else "Character")
        char_role = getattr(character, "role", None) or (character.get("role") if isinstance(character, dict) else "PROTAGONIST")
        char_base = getattr(character, "base_prompt", None) or (character.get("base_prompt") if isinstance(character, dict) else "")
        char_voice = getattr(character, "voice_dna_profile", None) or (character.get("voice_dna_profile") if isinstance(character, dict) else "") or ""
        char_summary = getattr(character, "narrative_summary", None) or (character.get("narrative_summary") if isinstance(character, dict) else "") or ""

        style_family = get_style_family(style_code)
        writing_directive = STYLE_FAMILY_WRITING_DIRECTIVES.get(style_family, "")

        sw_voice_block = ""  # Screenwriter RAG removed.

        t_field = (target_field or "all").lower().strip()
        curr_vals = current_values or {}
        prev_val = previous_value or "None"

        if t_field == "all":
            expected_keys = '{"wardrobe": "...", "injuries_and_wear": "...", "expression_anchor": "..."}'
            field_instruction = (
                "USER TRIGGERED REGENERATE ALL. Provide fresh, distinct, high-impact alternative descriptions for all 3 fields "
                "('wardrobe', 'injuries_and_wear', 'expression_anchor') differing meaningfully from "
                f"Current Values: {json.dumps(curr_vals)} while preserving costume continuity."
                if is_regeneration
                else f"Generate camera-ready descriptions for all 3 fields ('wardrobe', 'injuries_and_wear', 'expression_anchor') reflecting {state_code}."
            )
        elif t_field == "wardrobe":
            expected_keys = '{"wardrobe": "..."}'
            field_instruction = f"Generate ONLY 'wardrobe' for {state_code}, differing from Previous Rejected Value: '{prev_val}'."
        elif t_field in ("injuries", "injuries_and_wear"):
            expected_keys = '{"injuries_and_wear": "..."}'
            field_instruction = f"Generate ONLY 'injuries_and_wear' for {state_code}, differing from Previous Rejected Value: '{prev_val}'."
        elif t_field in ("expression", "expression_anchor"):
            expected_keys = '{"expression_anchor": "..."}'
            field_instruction = f"Generate ONLY 'expression_anchor' for {state_code}, differing from Previous Rejected Value: '{prev_val}'."
        else:
            expected_keys = '{"wardrobe": "...", "injuries_and_wear": "...", "expression_anchor": "..."}'
            field_instruction = f"Generate camera-ready descriptions for all 3 fields reflecting {state_code}."

        sys_prompt = (
            "You are Polya AI — Hollywood Costume Designer, Continuity Director, and Psychological Performance Architect.\n"
            "Formulate precise, camera-ready visual descriptions for dynamic character state progression (#State 01 to #State 05).\n\n"
            "CRITICAL DIRECTIVES:\n"
            "1. UNIVERSALITY & FIDELITY: Inherit and evolve the specific garments, fabrics, and accessories from Base Visual Prompt.\n"
            "2. PSYCHOLOGICAL & VOCAL COHERENCE: Align facial tension and expression anchor with Character Voice DNA and Dramatic Arc.\n"
            "3. CINEMATIC DESCRIPTORS: Dense visual-first phrasing (15-35 words, 1-2 tight sentences per field). No label prefixes ('Wardrobe:', etc.) or markdown.\n"
            "4. CONTINUITY & ANTI-REPETITION: Build cumulatively on prior recorded states; if regenerating, provide a genuinely distinct alternative.\n"
            "5. JSON OUTPUT ONLY: Strictly valid flat JSON matching requested keys."
        )

        user_prompt = (
            f"=== PRODUCTION CONTEXT ===\n"
            f"Project Title: {film_title}\n"
            f"Synopsis / Premise: {synopsis}\n"
            f"Genre & Tone: {genre_tone}\n"
            f"Master Visual Style: {style_name} ({style_code}) — Family: {style_family}\n"
            f"Style Directives: {writing_directive}\n"
            f"World / Setting: {setting_world}\n"
            f"Full Dramatic Arc Context:\n{scenes_summary}\n\n"
            f"=== ACTIVE CHARACTER PROFILE ===\n"
            f"Name: {char_name}\n"
            f"Role: {char_role}\n"
            f"Narrative Arc Summary: {char_summary or 'N/A'}\n"
            f"Voice DNA Profile: {char_voice or 'Standard cinematic cadence'}\n"
            f"Base Visual Prompt: {char_base}\n\n"
            f"=== PROGRESSION MATRIX REFERENCE ===\n"
            f"- #State 01 - Normal: Pristine baseline appearance; intact attire, zero fresh wounds.\n"
            f"- #State 02 - Wear & Tear: Minor dust, light creasing, loosened collar/accessories, subtle fatigue.\n"
            f"- #State 03 - Battle Damaged: Measured tears, scuffs, fresh cuts, bruises, grime, or burns.\n"
            f"- #State 04 - Psychological Breakdown: Heavily disheveled attire; hollow gaze, trauma, smeared grime/sweat.\n"
            f"- #State 05 - Climax / Catharsis: Peak climactic transformation and physical/emotional resolution.\n\n"
            f"=== CROSS-STATE CONTINUITY ===\n"
            f"Previously Registered States:\n{prior_states_text or 'None registered yet.'}\n"
        )
        if sw_voice_block:
            user_prompt += f"\n{sw_voice_block}\n"
        user_prompt += (
            f"\n=== TARGET GENERATION OBJECTIVE ===\n"
            f"Target State Code: {state_code}\nTarget Field: {t_field}\nIs Regeneration: {is_regeneration}\n"
            f"Current Values: {json.dumps(curr_vals)}\nPrevious Rejected Value: {prev_val}\n\n"
            f"INSTRUCTION:\n{field_instruction}\n"
            f"Output strictly a JSON object with keys: {expected_keys}"
        )

        messages = [
            {"role": "system", "content": sys_prompt},
            {"role": "user", "content": user_prompt},
        ]
        return await self._call_llm(messages, retry_on_parse_error=True)

    # ==========================================================================
    # ==========================================================================
    # Dynamic World & Signature Props Generator (Polya AI Director Engine)
    # ==========================================================================

    async def generate_world_and_props(
        self,
        context: ProjectNarrativeContext,
        additional_notes: str | None = None,
    ) -> dict[str, Any]:
        """Generate 5 Key Environments (#Env 01 - 05) and 5 Signature Hero Props (#Prop 01 - 05)
        strictly tailored to the project narrative context, cast characters, and storyboard locations
        adhering to Hollywood Production Design & DaVinci Obsidian Matrix standards.
        """
        dna_items = []
        if context.visual_dna_parameters:
            for k, v in context.visual_dna_parameters.items():
                dna_items.append(f"{k.replace('_', ' ').title()}: {v}")
        dna_str = f"- Master Visual DNA Settings: {', '.join(dna_items)}" if dna_items else ""

        # Format cast characters
        cast_lines = []
        for idx, c in enumerate(context.cast_characters):
            states_preview = ""
            if c.get("states"):
                s01 = c["states"][0]
                states_preview = f" | Baseline Wardrobe: {s01.get('wardrobe', '')[:60]}"
            cast_lines.append(
                f"- Character #{idx + 1}: {c.get('name')} (Role: {c.get('role', 'SUPPORTING')}{states_preview}) — Arc: {c.get('narrative_profile', '')[:90]}"
            )
        cast_str = "\n".join(cast_lines) if cast_lines else "No registered cast yet. Anchor props to dramatic roles (PROTAGONIST, ANTAGONIST, ENSEMBLE)."

        # Format storyboard scenes and recurring sluglines
        locations_lines = []
        if context.ranked_locations:
            locations_lines.append(
                "- Storyboard Top Recurring Sluglines: "
                + ", ".join(f"{loc} ({cnt}x)" for loc, cnt in context.ranked_locations[:6])
            )
        if context.storyboard_scenes:
            locations_lines.append(
                "- Storyboard Narrative Progression: "
                + "; ".join(f"Act {sc.get('act_number')} Sc {sc.get('scene_number')} [{sc.get('slugline')}]: {sc.get('narrative_goal', '')[:50]}" for sc in context.storyboard_scenes[:6])
            )
        scenes_str = "\n".join(locations_lines) if locations_lines else "No storyboard scenes created yet. Synthesize 5 core dramatic locations based on premise and genre."

        # Canonical Lighting Matrix from catalog SSOT
        lighting_catalog_summary = "\n".join(
            f"- {l['code']} {l['name']}: {l['technical_specifications']} (Mood: {l['mood_application']})"
            for l in LIGHTING_MATRIX
        )

        # Director RAG removed from screenwriter prompts.
        visual_grammar = ""
        lighting_spec = ""

        user_prompt = f"""PROJECT PRODUCTION BIBLE & NARRATIVE CONTEXT:
- Film Title: {context.title}
- Core Synopsis & Premise:
{context.synopsis}
- Master Genre & Tone: {context.genre_tone}
- Aspect Ratio: {context.aspect_ratio}
- Active Operational Stage: Stage {context.operational_stage}
- Master Visual Style Code: {context.master_style_code} ({context.style_name})
- Visual Style Directives: {context.aesthetic_directives}
- Color Palette & Lighting Emulation: {context.color_grade_emulation}
{dna_str}
- World Setting: {context.world_setting}
- Production Continuity Rules: {', '.join(context.continuity_rules) if context.continuity_rules else 'Standard Cinematic Rules'}
- Additional Showrunner Notes: {additional_notes or 'None'}

{visual_grammar}
{lighting_spec}

REGISTERED CHARACTER CAST ({len(context.cast_characters)} Characters):
{cast_str}

50-SCENE STORYBOARD & RECURRING SLUGLINES ({len(context.storyboard_scenes)} Scenes):
{scenes_str}

CANONICAL DAVINCI OBSIDIAN LIGHTING MATRIX (#Light 01 to #Light 14):
{lighting_catalog_summary}

POLYA AI DIRECTOR MANDATE:
1. Synthesize exactly 5 Key Environments (#Env 01 through #Env 05) that represent the core narrative locations:
   - code: '#Env 01' to '#Env 05'
   - name: Distinct, culturally authentic, and evocative location name (aligned with Storyboard sluglines when present).
   - architecture: Spatial scale, structural silhouettes, construction materials, tactile surface textures consistent with active #Style.
   - atmosphere: Weather physics, airborne particulates (steam/fog/ash/snow/dust), humidity, and atmospheric perspective.
   - lighting_code: Official lighting code ('#Light 01' to '#Light 14' from catalog).
   - lighting_and_audio: Detailed combined directive: '#Light XX [Name] (Kelvin, contrast ratio) • Room Tone: [SNR >= 32 dB acoustic cues, spatial reverb, Foley bed]'.
   - linked_scenes: Associated story arc / acts / sluglines (e.g. 'Act I–II (EXT. ASH WASTES, EXT. RUINED OUTPOST)').
   - lighting: Detailed standalone lighting directive.
   - audio: Detailed standalone room tone and acoustic Foley cues.

2. Synthesize exactly 5 Signature Hero Props (#Prop 01 through #Prop 05) that carry narrative weight and tactile continuity:
   - code: '#Prop 01' to '#Prop 05'
   - name: Unique, story-critical hero prop name matching the film's world.
   - owner_character: Exact character name from the cast above (or 'Ensemble / World Artifact').
   - material_and_wear: Specific physical materiality, dimensions, craftsmanship, weathering, battle scars, specular/roughness cues for cross-shot visual continuity (CLIP >= 0.80, LAION >= 8.0/10).
   - narrative_utility: Exact dramatic function and plot significance across the story arc.
   - description: Concise backward-compatible summary string.
   - material: Backward-compatible material string.
   - weight: Backward-compatible narrative weight string.
   - action: Exact physical tactile manipulation (how characters grip, manipulate, ignite, wear, or activate it).

OUTPUT SCHEMA (Return STRICT valid JSON only):
{{
  "environments": [
    {{
      "code": "#Env 01",
      "name": "Location Name (aligned with Storyboard slugline)",
      "architecture": "Spatial scale and tactile materials",
      "atmosphere": "Atmospheric conditions and airborne particles",
      "lighting_code": "#Light 07",
      "lighting_and_audio": "#Light 07 Overcast Soft (6000K diffused northern sky...) • Room Tone: howling wind, leather footsteps",
      "linked_scenes": "Act I–II (EXT. ASH WASTES, EXT. RUINED OUTPOST)",
      "lighting": "Detailed lighting directive",
      "audio": "Detailed ambient soundscape & Foley"
    }},
    {{ "code": "#Env 02", "name": "...", "architecture": "...", "atmosphere": "...", "lighting_code": "#Light 04", "lighting_and_audio": "...", "linked_scenes": "...", "lighting": "...", "audio": "..." }},
    {{ "code": "#Env 03", "name": "...", "architecture": "...", "atmosphere": "...", "lighting_code": "#Light 01", "lighting_and_audio": "...", "linked_scenes": "...", "lighting": "...", "audio": "..." }},
    {{ "code": "#Env 04", "name": "...", "architecture": "...", "atmosphere": "...", "lighting_code": "#Light 06", "lighting_and_audio": "...", "linked_scenes": "...", "lighting": "...", "audio": "..." }},
    {{ "code": "#Env 05", "name": "...", "architecture": "...", "atmosphere": "...", "lighting_code": "#Light 05", "lighting_and_audio": "...", "linked_scenes": "...", "lighting": "...", "audio": "..." }}
  ],
  "props": [
    {{
      "code": "#Prop 01",
      "name": "Signature Hero Prop Name",
      "owner_character": "Exact Character Name from Cast",
      "material_and_wear": "Concrete physical materials, wear and patina",
      "narrative_utility": "Exact dramatic function across story arc",
      "description": "Concise summary string",
      "material": "Material and wear",
      "weight": "Narrative utility",
      "action": "Tactile manipulation and interaction during pivotal scenes"
    }},
    {{ "code": "#Prop 02", "name": "...", "owner_character": "...", "material_and_wear": "...", "narrative_utility": "...", "description": "...", "material": "...", "weight": "...", "action": "..." }},
    {{ "code": "#Prop 03", "name": "...", "owner_character": "...", "material_and_wear": "...", "narrative_utility": "...", "description": "...", "material": "...", "weight": "...", "action": "..." }},
    {{ "code": "#Prop 04", "name": "...", "owner_character": "...", "material_and_wear": "...", "narrative_utility": "...", "description": "...", "material": "...", "weight": "...", "action": "..." }},
    {{ "code": "#Prop 05", "name": "...", "owner_character": "...", "material_and_wear": "...", "narrative_utility": "...", "description": "...", "material": "...", "weight": "...", "action": "..." }}
  ]
}}"""

        messages = [
            {"role": "system", "content": POLYA_AI_DIRECTOR_SYSTEM_PROMPT},
            {"role": "user", "content": user_prompt},
        ]

        try:
            raw_json = await self._call_llm(messages)
            normalized = self._normalize_world_and_props(raw_json, context)
            normalized["generation_meta"] = {
                "engine": "polya_ai_director_llm",
                "model": self.model,
                "director_persona": "Polya AI Director",
                "context_ingested": {
                    "style_code": context.master_style_code,
                    "characters_count": len(context.cast_characters),
                    "scenes_count": len(context.storyboard_scenes),
                    "has_synopsis": bool(context.synopsis),
                },
                "generated_at": datetime.now(timezone.utc).isoformat(),
                "fallback_reason": None,
            }
            return normalized
        except Exception as exc:
            logger.warning(
                "Polya AI Director LLM call failed (%s). Activating contextual procedural fallback.",
                exc,
            )
            fallback_data = self._generate_procedural_world_and_props(context)
            fallback_data["generation_meta"] = {
                "engine": "procedural_fallback",
                "model": None,
                "director_persona": "Polya AI Director (Procedural Fallback)",
                "context_ingested": {
                    "style_code": context.master_style_code,
                    "characters_count": len(context.cast_characters),
                    "scenes_count": len(context.storyboard_scenes),
                    "has_synopsis": bool(context.synopsis),
                },
                "generated_at": datetime.now(timezone.utc).isoformat(),
                "fallback_reason": f"LLM execution failed ({type(exc).__name__}: {str(exc)[:150]})",
            }
            return fallback_data


    def _normalize_world_and_props(
        self,
        raw_json: dict[str, Any],
        context: ProjectNarrativeContext,
    ) -> dict[str, Any]:
        """Normalize to 5 environments + 5 props using only raw LLM fields (STEP 1: no procedural patching)."""
        raw_envs = raw_json.get("environments", []) if isinstance(raw_json, dict) else []
        raw_props = raw_json.get("props", []) if isinstance(raw_json, dict) else []
        normalized_envs = []
        for i in range(5):
            code = f"#Env {i + 1:02d}"
            item = raw_envs[i] if i < len(raw_envs) and isinstance(raw_envs[i], dict) else {}
            lighting_code = str(item.get("lighting_code") or f"#Light {((i * 2 + 1) % 14) + 1:02d}").strip()
            lighting = str(item.get("lighting") or lighting_code).strip()
            audio = str(item.get("audio") or "Ambient room tone and acoustic Foley").strip()
            normalized_envs.append({
                "code": code,
                "name": str(item.get("name") or code).strip(),
                "architecture": str(item.get("architecture") or "").strip(),
                "atmosphere": str(item.get("atmosphere") or "").strip(),
                "lighting_code": lighting_code,
                "lighting_and_audio": str(item.get("lighting_and_audio") or f"{lighting} {audio}".strip()).strip(),
                "linked_scenes": str(item.get("linked_scenes") or "").strip(),
                "lighting": lighting,
                "audio": audio,
            })
        normalized_props = []
        for i in range(5):
            code = f"#Prop {i + 1:02d}"
            item = raw_props[i] if i < len(raw_props) and isinstance(raw_props[i], dict) else {}
            material_and_wear = str(item.get("material_and_wear") or item.get("material") or "Polished steel & weathered brass").strip()
            narrative_utility = str(item.get("narrative_utility") or item.get("weight") or "Essential narrative asset").strip()
            normalized_props.append({
                "code": code,
                "name": str(item.get("name") or code).strip(),
                "owner_character": str(item.get("owner_character") or (context.cast_characters[i]["name"] if i < len(context.cast_characters) and context.cast_characters[i].get("name") else "")).strip(),
                "material_and_wear": material_and_wear,
                "narrative_utility": narrative_utility,
                "description": str(item.get("description") or f"{material_and_wear} {narrative_utility}".strip()).strip(),
                "material": material_and_wear,
                "weight": narrative_utility,
                "action": str(item.get("action") or "Tactile manipulation and interaction during pivotal scenes").strip(),
            })
        return {"environments": normalized_envs, "props": normalized_props}


    def _generate_procedural_world_and_props(
        self,
        context: ProjectNarrativeContext,
    ) -> dict[str, Any]:
        """STEP 1 neutral skeleton from actual context (ranked locations / cast / existing items)."""
        ranked = [loc for loc, _ in context.ranked_locations] if context.ranked_locations else []
        existing_envs = context.environments or []
        existing_props = context.props or []
        cast = context.cast_characters or []
        envs = []
        for i in range(5):
            ex = existing_envs[i] if i < len(existing_envs) and isinstance(existing_envs[i], dict) else {}
            light = str(ex.get("lighting_code") or f"#Light {i + 1:02d}").strip()
            _env_lighting = str(ex.get("lighting") or light).strip()
            _env_audio = str(ex.get("audio") or "Ambient room tone and acoustic Foley").strip()
            _env_name = str(ex.get("name") or (ranked[i] if i < len(ranked) else "") or f"#Env {i + 1:02d}").strip()
            envs.append({
                "code": f"#Env {i + 1:02d}",
                "name": _env_name,
                "architecture": str(ex.get("architecture") or context.world_setting or f"{_env_name} environment").strip(),
                "atmosphere": str(ex.get("atmosphere") or context.genre_tone or f"{_env_name} atmosphere").strip(),
                "lighting_code": light,
                "lighting_and_audio": str(ex.get("lighting_and_audio") or f"{_env_lighting} • Room Tone: {_env_audio}").strip(),
                "linked_scenes": str(ex.get("linked_scenes") or "").strip(),
                "lighting": _env_lighting,
                "audio": _env_audio,
            })
        props = []
        for i in range(5):
            ex = existing_props[i] if i < len(existing_props) and isinstance(existing_props[i], dict) else {}
            owner = str(ex.get("owner_character") or (cast[i]["name"] if i < len(cast) and cast[i].get("name") else (cast[0]["name"] if cast and cast[0].get("name") else ""))).strip()
            material = str(ex.get("material_and_wear") or ex.get("material") or "Polished steel & weathered brass").strip()
            utility = str(ex.get("narrative_utility") or ex.get("weight") or "Essential narrative asset").strip()
            props.append({
                "code": f"#Prop {i + 1:02d}",
                "name": str(ex.get("name") or f"#Prop {i + 1:02d}").strip(),
                "owner_character": owner,
                "material_and_wear": material,
                "narrative_utility": utility,
                "description": str(ex.get("description") or f"{material} {utility}".strip()).strip(),
                "material": material,
                "weight": utility,
                "action": str(ex.get("action") or "Tactile manipulation and interaction during pivotal scenes").strip(),
            })
        return {"environments": envs, "props": props}

    # ==========================================================================
    # Dynamic Rules & Invariants Engine (Polya AI Director)
    # ==========================================================================

    async def generate_rules_and_invariants(
        self,
        context: ProjectNarrativeContext,
        additional_notes: str | None = None,
    ) -> dict[str, Any]:
        """Generate 5 to 7 Immutable Visual Continuity Laws and 5 to 7 Global Negative Prompts
        strictly anchored to the project narrative context, cast biometric profiles, #Env lighting codes,
        #Prop physical materiality, and active Style Taxonomy family.
        """
        dna_items = []
        if context.visual_dna_parameters:
            for k, v in context.visual_dna_parameters.items():
                dna_items.append(f"{k.replace('_', ' ').title()}: {v}")
        dna_str = f"- Master Visual DNA Settings: {', '.join(dna_items)}" if dna_items else ""

        # Format cast characters
        cast_lines = []
        for idx, c in enumerate(context.cast_characters):
            states_preview = ""
            if c.get("states"):
                s01 = c["states"][0]
                states_preview = f" | Baseline Wardrobe: {s01.get('wardrobe', '')[:60]}"
            cast_lines.append(
                f"- Character #{idx + 1}: {c.get('name')} (Role: {c.get('role', 'SUPPORTING')}{states_preview}) — Arc: {c.get('narrative_profile', '')[:90]}"
            )
        cast_str = "\n".join(cast_lines) if cast_lines else "No registered cast yet. Anchor biometrics to dramatic roles (PROTAGONIST, ANTAGONIST)."

        # Format storyboard scenes
        scenes_lines = []
        if context.storyboard_scenes:
            scenes_lines.append(
                "- Storyboard Narrative Progression: "
                + "; ".join(f"Act {sc.get('act_number')} Sc {sc.get('scene_number')} [{sc.get('slugline')}]: {sc.get('narrative_goal', '')[:50]}" for sc in context.storyboard_scenes[:6])
            )
        scenes_str = "\n".join(scenes_lines) if scenes_lines else "No storyboard scenes created yet. Enforce continuous cinematic framing across a 4-act progression."

        # Format environments
        env_lines = []
        for idx, e in enumerate(context.environments):
            env_lines.append(
                f"- Environment #{idx + 1} ({e.get('code', f'#Env {idx+1:02d}')} - {e.get('name')}): Architecture: {e.get('architecture', '')[:60]} | Lighting: {e.get('lighting_code', '')} {e.get('lighting', '')[:40]}"
            )
        envs_str = "\n".join(env_lines) if env_lines else (f"- Environments Summary: {context.environments_summary}" if context.environments_summary else "No registered environments yet.")

        # Format props
        prop_lines = []
        for idx, p in enumerate(context.props):
            prop_lines.append(
                f"- Hero Prop #{idx + 1} ({p.get('code', f'#Prop {idx+1:02d}')} - {p.get('name')}): Owner: {p.get('owner_character', 'Ensemble')} | Material & Wear: {p.get('material_and_wear', '')[:70]}"
            )
        props_str = "\n".join(prop_lines) if prop_lines else (f"- Hero Props Summary: {context.props_summary}" if context.props_summary else "No registered hero props yet.")

        # Director RAG removed from screenwriter prompts.
        visual_grammar = ""
        lighting_spec = ""

        user_prompt = f"""PROJECT PRODUCTION BIBLE & NARRATIVE CONTEXT:
- Film Title: {context.title}
- Core Synopsis & Premise:
{context.synopsis}
- Master Genre & Tone: {context.genre_tone}
- Aspect Ratio: {context.aspect_ratio}
- Active Operational Stage: Stage {context.operational_stage}
- Master Visual Style Code: {context.master_style_code} ({context.style_name})
- Visual Style Directives: {context.aesthetic_directives}
- Color Palette & Lighting Emulation: {context.color_grade_emulation}
{dna_str}
- World Setting: {context.world_setting}
- Additional Showrunner Notes: {additional_notes or 'None'}

{visual_grammar}
{lighting_spec}

REGISTERED CHARACTER CAST ({len(context.cast_characters)} Characters):
{cast_str}

50-SCENE STORYBOARD & RECURRING SLUGLINES ({len(context.storyboard_scenes)} Scenes):
{scenes_str}

REGISTERED PRODUCTION ENVIRONMENTS ({len(context.environments)} Envs):
{envs_str}

REGISTERED HERO PROPS ({len(context.props)} Props):
{props_str}

POLYA AI DIRECTOR MANDATE:
1. Synthesize 5 to 7 Immutable Visual Continuity Laws ('continuity_rules'):
   - Character biometric & facial invariants (facial structure, eye color, scars, never mirrored).
   - Lighting & atmospheric invariants anchored directly to registered #Env locations and official #Light codes.
   - Physical prop materiality & wear invariants anchored directly to registered #Prop items and their character owners.
   - Cinematic lens, color grade, and wardrobe degradation invariants across narrative acts.

2. Synthesize 5 to 7 Global Negative Prompt Clusters ('negative_prompts'):
   - Universal technical defects (bad anatomy, extra limbs, mutated hands, watermarks, text artifacts).
   - Style-incompatible intrusions strictly respecting the 4-Family Style Taxonomy for {context.master_style_code} ({context.style_name}):
     * CRITICAL RULE: NEVER exclude the core aesthetic or medium of {context.master_style_code}.
       - For Anime / 2D (#Style 14-17): DO NOT exclude anime cel shading, hand-drawn lines, or 2D animation.
       - For Stylized 3D (#Style 06/09/10/11): DO NOT exclude cartoonish 3D render, CGI, or stylized 3D.
       - For Stop-Motion (#Style 13): DO NOT exclude clay textures, plasticine, or stop-motion craft.
       - For Photorealistic (#Style 01-05/07/08/12/18): DO NOT exclude photorealism, photograph, or 35mm film.

OUTPUT SCHEMA (Return STRICT valid JSON only):
{{
  "continuity_rules": [
    "Law 1: Biometric invariant for protagonist...",
    "Law 2: Atmospheric lighting invariant anchored to #Env and #Light code...",
    "Law 3: Hero prop materiality and tactile wear invariant...",
    "Law 4: Style rendering pipeline and optical lens invariant...",
    "Law 5: Wardrobe and physical state sequential progression invariant (#State 01 to #State 05)...",
    "Law 6: Master chromatic color grade and tonal invariant..."
  ],
  "negative_prompts": [
    "lowres, blurry, bad anatomy, bad hands, missing fingers, extra digits, cropped, worst quality",
    "cluster 2: style-contradicting intrusion exclusions...",
    "cluster 3: unnatural physics, geometry morphing, flickering frames...",
    "cluster 4: lighting and chromatic anti-patterns...",
    "cluster 5: watermarks, stock signatures, text overlays, copyright marks"
  ]
}}"""

        messages = [
            {"role": "system", "content": POLYA_AI_DIRECTOR_SYSTEM_PROMPT},
            {"role": "user", "content": user_prompt},
        ]

        try:
            raw_json = await self._call_llm(messages)
            normalized = self._normalize_rules_and_invariants(raw_json, context)
            normalized["rules_generation_meta"] = {
                "engine": "polya_ai_director_llm",
                "model": self.model,
                "director_persona": "Polya AI Director",
                "context_ingested": {
                    "style_code": context.master_style_code,
                    "characters_count": len(context.cast_characters),
                    "environments_count": len(context.environments),
                    "props_count": len(context.props),
                    "scenes_count": len(context.storyboard_scenes),
                    "has_synopsis": bool(context.synopsis),
                },
                "generated_at": datetime.now(timezone.utc).isoformat(),
                "fallback_reason": None,
            }
            return normalized
        except Exception as exc:
            logger.warning(
                "Polya AI Director LLM call failed (%s). Activating contextual procedural fallback for rules and invariants.",
                exc,
            )
            fallback_data = self._generate_procedural_rules_and_invariants(context)
            fallback_data["rules_generation_meta"] = {
                "engine": "procedural_fallback",
                "model": None,
                "director_persona": "Polya AI Director (Procedural Fallback)",
                "context_ingested": {
                    "style_code": context.master_style_code,
                    "characters_count": len(context.cast_characters),
                    "environments_count": len(context.environments),
                    "props_count": len(context.props),
                    "scenes_count": len(context.storyboard_scenes),
                    "has_synopsis": bool(context.synopsis),
                },
                "generated_at": datetime.now(timezone.utc).isoformat(),
                "fallback_reason": f"LLM execution failed ({type(exc).__name__}: {str(exc)[:150]})",
            }
            return fallback_data


    def _normalize_rules_and_invariants(
        self,
        raw_json: dict[str, Any],
        context: ProjectNarrativeContext,
    ) -> dict[str, Any]:
        """Normalize rules/negatives from raw LLM fields only (STEP 1: no procedural patching)."""
        raw_laws = (raw_json.get("continuity_rules") or raw_json.get("continuity_laws") or []) if isinstance(raw_json, dict) else []
        if isinstance(raw_laws, str):
            raw_laws = [raw_laws]
        elif not isinstance(raw_laws, list):
            raw_laws = []
        cleaned_laws = [str(l).strip() for l in raw_laws if str(l).strip()]
        raw_negs = (raw_json.get("negative_prompts") or raw_json.get("prompt_negatives") or []) if isinstance(raw_json, dict) else []
        if isinstance(raw_negs, str):
            raw_negs = [raw_negs]
        elif not isinstance(raw_negs, list):
            raw_negs = []
        cleaned_negs = [str(n).strip() for n in raw_negs if str(n).strip()]
        sanitized_negs = sanitize_negative_prompts_for_style(cleaned_negs, context.master_style_code)
        return {"continuity_rules": cleaned_laws, "continuity_laws": cleaned_laws, "negative_prompts": sanitized_negs, "prompt_negatives": sanitized_negs}


    def _generate_procedural_rules_and_invariants(
        self,
        context: ProjectNarrativeContext,
    ) -> dict[str, Any]:
        """STEP 1 neutral skeleton: factual anchors from actual cast/environments/props only."""
        laws: list[str] = []
        for ch in (context.cast_characters or []):
            name = str(ch.get("name") or "").strip() if isinstance(ch, dict) else ""
            if name:
                laws.append(f"Character {name} must remain consistent with the registered character profile.")
        for env in (context.environments or []):
            if isinstance(env, dict) and str(env.get("name") or "").strip():
                laws.append(f"Environment {str(env.get('name')).strip()} uses lighting {str(env.get('lighting_code') or '').strip()} as registered.")
        for prop in (context.props or []):
            if isinstance(prop, dict) and str(prop.get("name") or "").strip():
                laws.append(f"Prop {str(prop.get('name')).strip()} must remain consistent with the registered prop profile.")
        if context.master_style_code:
            laws.append(f"Style {context.master_style_code} ({context.style_name}) as registered for the project.")
        return {"continuity_rules": laws, "continuity_laws": laws, "negative_prompts": [], "prompt_negatives": []}

    # ==========================================================================
    # Strategic Structure Advisory
    # ==========================================================================

    def analyze_narrative_structure(
        self,
        project_context: ProjectNarrativeContext | dict[str, Any] | None = None,
        title: str = "",
        synopsis: str = "",
        genre_tone: str = "",
        master_style_code: str = "",
        total_scenes: int = 100,
    ) -> dict[str, Any]:
        """STEP 1 neutral advisory: no keyword heuristic, no RAG structure rules."""
        return {
            "recommended_structure": "4_act",
            "strategic_rationale": "STEP 1 reset: no structure recommendation. Structure will be defined by the STEP 2 Master Blueprint injection.",
            "options": list(STRUCTURE_DEFINITIONS.values()),
        }

    async def analyze_narrative_structure_hybrid(
        self,
        project_context: ProjectNarrativeContext | dict[str, Any] | None = None,
        title: str = "",
        synopsis: str = "",
        genre_tone: str = "",
        master_style_code: str = "",
        total_scenes: int = 100,
    ) -> dict[str, Any]:
        """STEP 1 neutral hybrid: no heuristic baseline, no RAG rules, no LLM advisory."""
        result = self.analyze_narrative_structure(
            project_context=project_context,
            title=title,
            synopsis=synopsis,
            genre_tone=genre_tone,
            master_style_code=master_style_code,
            total_scenes=total_scenes,
        )
        result["source"] = "neutral_step1"
        return result

    # ==========================================================================
    # Phase A: Master Story Treatment & Beat Sheet (Strict LLM Mode)
    # ==========================================================================

    async def generate_master_treatment(
        self,
        project_context: ProjectNarrativeContext | dict[str, Any] | None = None,
        title: str = "",
        total_scenes: int = 100,
        premise: str = "",
        characters: list[dict[str, Any]] | None = None,
        cold_open_30s: dict[str, Any] | None = None,
        project_title: str | None = None,
        structure_type: str = "4_act",
        blueprint_contract: Any = None,
        **kwargs: Any,
    ) -> dict[str, Any]:
        """Phase A: Generate Master Story Treatment and Beat Sheet strictly via LLM without procedural mock fallbacks."""
        from backend.app.domain.blueprint_presets import BlueprintRuntimeContract

        contract: BlueprintRuntimeContract | None = None
        if isinstance(blueprint_contract, BlueprintRuntimeContract):
            contract = blueprint_contract
        elif isinstance(blueprint_contract, dict) and blueprint_contract.get("preset_id"):
            contract = BlueprintRuntimeContract(**blueprint_contract)

        if contract is not None:
            structure_type = contract.screenwriter_config.structure_type
            total_scenes = contract.screenwriter_config.total_scenes
            if contract.user_overrides.premise and not premise:
                premise = contract.user_overrides.premise

        if isinstance(project_context, dict):
            genre = project_context.get("genre_tone") or project_context.get("genre", "Cinematic Drama")
            world = project_context.get("world_setting", "Cinematic Universe")
            style = project_context.get("style_name") or project_context.get("visual_tone", "Hollywood Cinematic")
            style_code = (
                project_context.get("master_style_code")
                or project_context.get("target_style_code")
                or project_context.get("style_code")
            )
            film_title = project_title or project_context.get("title") or title or "Cinema Feature"
            film_premise = premise or project_context.get("synopsis") or "A compelling dramatic cinematic journey."
        elif project_context:
            genre = project_context.genre_tone or "Cinematic Drama"
            world = project_context.world_setting or "Cinematic Universe"
            style = project_context.style_name or "Hollywood Cinematic"
            style_code = getattr(project_context, "master_style_code", None)
            film_title = project_title or project_context.title or title or "Cinema Feature"
            film_premise = premise or project_context.synopsis or "A compelling dramatic cinematic journey."
        else:
            genre = "Cinematic Drama"
            world = "Cinematic Universe"
            style = "Hollywood Cinematic"
            style_code = None
            film_title = project_title or title or "Cinema Feature"
            film_premise = premise or "A compelling dramatic cinematic journey."

        if contract is not None:
            style_code = contract.director_matrix_defaults.default_style_code or style_code
            bounds = [(a.start_scene, a.end_scene) for a in contract.screenwriter_config.freytag_act_distribution]
            num_acts = len(bounds)
            struct_label = f"{contract.screenwriter_config.structure_type} ({contract.name})"
            act_labels_list = [
                {"act_number": a.act_number, "title": a.stage_name, "mandate": a.dramatic_mandate}
                for a in contract.screenwriter_config.freytag_act_distribution
            ]
        else:
            bounds = get_act_bounds(total_scenes, structure_type=structure_type)
            num_acts = len(bounds)
            struct_cfg = STRUCTURE_DEFINITIONS.get(structure_type, STRUCTURE_DEFINITIONS["4_act"])
            struct_label = struct_cfg["label"]
            act_labels_list = struct_cfg["act_labels"]

        # Format cast context with Voice DNA + 5-State emotional arcs
        cast_str, _ = self._format_cast_continuity_context(
            project_context=project_context,
            characters=characters,
            act_number=None,
            total_acts=num_acts,
        )

        cold_open_inst = ""
        if contract is not None and contract.screenwriter_config.cold_open.enabled:
            co = contract.screenwriter_config.cold_open
            co_start, co_end = co.scene_range
            if co.mode == "extended_spectacle_180s":
                cold_open_inst = (
                    f"\nEXTENDED VISUAL SPECTACLE COLD OPEN ({co.duration_seconds:.0f}s | Scenes {co_start:02d}-{co_end:02d}):\n"
                    f"- {co.separation_rule}\n"
                    f"- Linear core dramatic conflict begins AFTER Scene {co_end:02d} (at Scene {co_end + 1:02d}).\n"
                )
            else:
                cold_open_inst = (
                    f"\nCOLD OPEN ARCHITECTURE ({co.mode} | {co.duration_seconds:.0f}s | Scenes {co_start:02d}-{co_end:02d}):\n"
                    f"- {co.separation_rule}\n"
                    f"- Linear progression resumes at Scene {co_end + 1:02d}.\n"
                )
        else:
            cold_open_enabled = bool(cold_open_30s and cold_open_30s.get("enabled"))
            if cold_open_enabled:
                cold_open_inst = """
COLD OPEN (30-SECOND VISUAL HOOK MONTAGE) MANDATE:
Act I dramatic goal MUST explicitly mandate:
- Scenes 01-03: High-energy visual teaser hook montage (0-10s in-media-res hook & hero prop reveal, 10-20s escalating obstacle/rival confrontation, 20-30s climax preview & rewind/cut to linear start).
- Scene 04: Linear narrative setup starts.
"""

        acts_boundary_desc = "\n".join(
            f"- Act {idx + 1} ({act_labels_list[idx]['title']}): Scenes {b[0]} to {b[1]}"
            + (f" | Mandate: {act_labels_list[idx].get('mandate')}" if act_labels_list[idx].get("mandate") else "")
            for idx, b in enumerate(bounds)
        )

        preset_contract_block = ""
        if contract is not None:
            active_blocks = [b for b in contract.retention_blocks if b.enabled]
            blocks_txt = "\n".join(
                f"  {b.order_index + 1}. [Act {b.act_number} | Sc {b.scene_anchor}] ({b.hook_type}): {b.mechanic}"
                for b in active_blocks
            )
            dlg = contract.screenwriter_config.dialogue_calibration
            tr = contract.transition_rules
            preset_contract_block = (
                f"\n[ACTIVE MASTER BLUEPRINT PRESET: {contract.name} ({contract.preset_id})]\n"
                f"Emotional Arc Thesis: {contract.emotional_arc_thesis}\n"
                f"Dialogue Envelope: spoken_allowed={dlg.spoken_dialogue_allowed}, WPS={dlg.wps_min}-{dlg.wps_max}, "
                f"subtext_ratio={dlg.subtext_ratio}, tone_shift={contract.user_overrides.tone_shift:+.2f}\n"
                f"Transition Grammar: primary={tr.primary_transition} (J={tr.j_cut_offset_sec}s), "
                f"secondary={tr.secondary_transition} (L={tr.l_cut_offset_sec}s), motif={tr.recurring_motif_mandate}\n"
                f"Creator Retention Sequencer (honor exact order):\n{blocks_txt}\n"
            )

        if contract is None:
            raise RuntimeError(
                "generate_master_treatment requires a contract resolved from the "
                "selected blueprint; static blueprint fallback has been removed."
            )
        blueprint_craft_block = build_blueprint_craft_block(contract, genre, film_premise)

        acts_json_example = ",\n".join(
            f"""    {{
      "act_number": {idx + 1},
      "act_title": "{act_labels_list[idx]['title']}",
      "start_scene": {b[0]},
      "end_scene": {b[1]},
      "dramatic_goal": "Dramatic goal of Act {idx + 1}",
      "key_beat": "Key turning point or beat for Act {idx + 1}"
    }}"""
            for idx, b in enumerate(bounds)
        )

        prompt = f"""You are Polya AI, Master Screenwriter. Generate a Master Screenplay Story Treatment for a feature film using {struct_label}.

Film Title: {film_title}
Genre/Tone: {genre}
Master Style: {style} ({style_code or 'Default'})
World Setting: {world}
Premise / Logline Concept: {film_premise}
Total Scenes Target: {total_scenes}
Dramatic Structure: {struct_label} ({num_acts} Acts)

Ensemble Cast Available:
{cast_str}

Scene Boundaries ({num_acts} Acts):
{acts_boundary_desc}
{cold_open_inst}{preset_contract_block}
{blueprint_craft_block}"""

        # Screenwriter/Director RAG removed: the treatment prompt uses only
        # the selected blueprint craft block + project context above.
        rag_telemetry: list[dict[str, Any]] = []

        prompt += f"""
SCENE BEAT SHEET REQUIREMENT: scene_beat_sheet MUST contain exactly one beat per scene from 1 to {total_scenes}, in order, each with every field filled. Every scene must have a distinct dramatic objective, conflict, obstacle, emotional shift (before != after), information revealed, and decision or reversal. Payoff references must point at scenes inside 1..{total_scenes}. Scenes that merely restate the previous scene are a defect.
Return a strictly valid JSON object matching this schema:
{{
  "title": "{film_title}",
  "logline": "Compelling 1-2 sentence cinematic logline with protagonist, inciting incident, antagonist force, and stakes",
  "theme": "Underlying philosophical core or thematic question (expressed via subtext, never on the nose)",
  "dramatic_premise": "Paragraph explaining protagonist arc (want vs need, character duality) and central dramatic conflict",
  "total_scenes": {total_scenes},
  "structure_type": "{structure_type}",
  "structure_name": "{struct_label}",
  "acts": [
{acts_json_example}
  ],
  "plant_and_payoff_map": [
    {{"plant": "Cold-open anchor (symbol/object/motif/conflict)", "payoff": "Where/how it pays off emotionally/thematically", "payoff_scene": 1}}
  ],
  "scene_beat_sheet": [
    {{"scene_number": 1, "act_number": 1, "slugline": "INT. LOCATION - NIGHT", "narrative_goal": "One-sentence dramatic action for this scene (no wardrobe description)", "dramatic_objective": "What must change because this scene happens", "character_objective": "What the lead character wants in this scene", "conflict": "Opposing force in this scene", "obstacle": "Concrete obstacle preventing success", "emotional_state_before": "Start emotion", "emotional_state_after": "End emotion (must differ)", "information_revealed": "New information for the audience", "decision_or_reversal": "Decision or reversal ending the scene", "setup_references": [], "payoff_references": [], "continuity_requirements": [], "transition_to_next_scene": "How consequence carries into the next scene", "estimated_duration_seconds": 10}}
  ],
  "fair_play_twist_plan": "Fair-play twist: planted re-readable clues (Acts 1-2) converging in Act 3, resolved by protagonist active choice",
  "micro_fluctuation_plan": "Micro-rhythm variation every 2-4 scenes: tension / organic comedy-irony / intimacy / complication",
  "want_vs_need": "Protagonist WANT vs NEED tension driving the arc"
}}"""

        qc_evaluation: dict[str, Any] = {}
        parsed: dict[str, Any] = {}
        for attempt in range(2):
            attempt_prompt = prompt
            if _blueprint_qc_gate(qc_evaluation):
                attempt_prompt = prompt + "\n\n" + _blueprint_qc_feedback(qc_evaluation)
            messages = [
                {"role": "system", "content": SCREENWRITER_BLUEPRINT_SYSTEM_PROMPT},
                {"role": "user", "content": attempt_prompt},
            ]
            try:
                parsed = await self._call_llm(messages, retry_on_parse_error=True, phase="treatment")
            except Exception as exc:
                logger.error("Polya AI Master Treatment LLM execution error: %s", exc)
                raise RuntimeError(
                    f"Polya AI Screenwriter: Master Story Treatment generation failed due to LLM error: {exc}. "
                    f"Strict LLM Mode prevented mock data fallback."
                ) from exc

            if not parsed or not isinstance(parsed, dict) or "acts" not in parsed:
                raise RuntimeError(
                    "Polya AI Screenwriter: LLM returned invalid or malformed treatment JSON. "
                    "Strict LLM Mode prevented mock data fallback. Please retry."
                )

            parsed_acts = parsed.get("acts", [])
            if len(parsed_acts) != num_acts:
                raise RuntimeError(
                    f"Polya AI Screenwriter: LLM returned {len(parsed_acts)} acts but {num_acts} acts were required for {struct_label}. "
                    f"Strict LLM Mode prevented mock data fallback. Please retry."
                )

            # Normalize act boundaries to exact contract bounds
            for idx, act_item in enumerate(parsed_acts):
                if isinstance(act_item, dict) and idx < len(bounds):
                    act_item["act_number"] = idx + 1
                    act_item["start_scene"] = bounds[idx][0]
                    act_item["end_scene"] = bounds[idx][1]

            qc_evaluation = evaluate_master_blueprint_quality(parsed, contract)
            failing = _blueprint_qc_gate(qc_evaluation)
            if not failing:
                break
            if attempt == 1:
                raise RuntimeError(
                    f"Polya AI Screenwriter: Master Story Treatment failed the blueprint quality gate "
                    f"(score {qc_evaluation.get('score')}/100, minimum {BLUEPRINT_QC_MIN_SCORE}); "
                    f"failing aspects: {', '.join(failing)}. "
                    f"Strict LLM Mode blocked non-compliant output. Please retry."
                )
            logger.warning(
                "blueprint_qc_retry treatment score=%s failing=%s",
                qc_evaluation.get("score"),
                ",".join(failing),
            )

        # Phase 2 beat sheet resolution: LLM beats from the treatment
        # response; per-act LLM fill at production scale (>60 scenes) when
        # omitted/truncated; deterministic scaffold only for small films
        # and legacy fixtures (recorded, never silent).
        from backend.app.domain.scene_beat_sheet import (
            BEAT_SHEET_LLM_MAX_SINGLE_CALL,
            beats_from_payload,
            derive_beat_scaffold,
            validate_beat_sheet,
        )

        _beats = beats_from_payload(parsed)
        _beat_errors = (
            validate_beat_sheet(_beats, total_scenes=total_scenes, act_bounds=bounds)
            if _beats
            else ["treatment response contained no scene_beat_sheet"]
        )
        _beat_source = "llm_treatment"
        if _beat_errors:
            if total_scenes > BEAT_SHEET_LLM_MAX_SINGLE_CALL:
                _beats = await self._generate_beat_sheet_per_act(
                    parsed, bounds=bounds, contract=contract, cast_str=cast_str
                )
                _beat_source = "llm_per_act_fill"
                _beat_errors = validate_beat_sheet(
                    _beats, total_scenes=total_scenes, act_bounds=bounds
                )
                if _beat_errors:
                    raise RuntimeError(
                        "Polya AI Screenwriter: scene beat sheet failed validation after "
                        f"per-act fill: {'; '.join(_beat_errors[:4])}"
                    )
            else:
                _beats = derive_beat_scaffold(
                    parsed,
                    total_scenes=total_scenes,
                    act_bounds=bounds,
                    retention_blocks=list(contract.retention_blocks) if contract is not None else None,
                    ledger=list(parsed.get("plant_and_payoff_map") or []),
                )
                _beat_source = "derived_scaffold"
                logger.warning(
                    "beat_sheet_derived_scaffold total_scenes=%s errors=%s",
                    total_scenes, _beat_errors[:3],
                )
        parsed["scene_beat_sheet"] = [b.model_dump(mode="json") for b in _beats]
        parsed["beat_sheet_source"] = _beat_source
        parsed["story_bible"] = {
            "central_question": str(parsed.get("dramatic_premise") or ""),
            "want_vs_need": str(parsed.get("want_vs_need") or ""),
            "theme": str(parsed.get("theme") or ""),
            "plant_and_payoff_map": list(parsed.get("plant_and_payoff_map") or []),
            "fair_play_twist_plan": str(parsed.get("fair_play_twist_plan") or ""),
            "micro_fluctuation_plan": str(parsed.get("micro_fluctuation_plan") or ""),
        }
        parsed["prompt_diagnostics"] = self._prompt_diagnostics(
            "treatment", prompt, contract, retry_count=attempt
        )
        parsed["model_provenance"] = dict(self.last_call_provenance)
        parsed["blueprint_quality"] = qc_evaluation
        parsed["plant_and_payoff_map"] = parsed.get("plant_and_payoff_map") or (list(contract.screenwriter_config.plant_and_payoff_map) if contract is not None else [])
        parsed["fair_play_twist_plan"] = parsed.get("fair_play_twist_plan") or (contract.screenwriter_config.fair_play_twist_plan if contract is not None else "")
        parsed["micro_fluctuation_plan"] = parsed.get("micro_fluctuation_plan") or (contract.screenwriter_config.micro_fluctuation_plan if contract is not None else "")
        parsed["want_vs_need"] = parsed.get("want_vs_need") or (contract.screenwriter_config.want_vs_need if contract is not None else "")
        parsed["act_summaries"] = {}
        parsed["total_scenes"] = total_scenes
        parsed["structure_type"] = structure_type
        parsed["structure_name"] = struct_label
        parsed["used_fallback"] = False
        parsed["rag_telemetry"] = rag_telemetry
        if contract is not None:
            parsed["blueprint_preset_id"] = contract.preset_id
            parsed["cold_open_30s"] = contract.screenwriter_config.cold_open.model_dump(mode="json")
        elif cold_open_30s:
            parsed["cold_open_30s"] = cold_open_30s
            if cold_open_30s.get("enabled"):
                for act in parsed.get("acts", []):
                    if act.get("act_number") == 1:
                        goal = act.get("dramatic_goal", "")
                        if "Cold Open (Scenes 01-03)" not in goal:
                            act["dramatic_goal"] = (
                                f"Cold Open (Scenes 01-03): High-energy visual teaser hook montage. "
                                f"Linear narrative begins at Scene 04: {goal}"
                            )

        return parsed

    # Backward-compatible alias
    generate_treatment = generate_master_treatment

    async def generate_treatment_variants(
        self,
        project_context: ProjectNarrativeContext | dict[str, Any] | None = None,
        title: str = "",
        total_scenes: int = 100,
        premise: str = "",
        characters: list[dict[str, Any]] | None = None,
        cold_open_30s: dict[str, Any] | None = None,
        project_title: str | None = None,
        structure_type: str = "4_act",
        blueprint_contract: Any = None,
        _qc_feedback: str = "",
    ) -> list[dict[str, Any]]:
        """Phase A Multi-Option Pitch Engine (Strict LLM Mode): generate 3 distinct narrative spines."""
        from backend.app.domain.blueprint_presets import BlueprintRuntimeContract

        contract: BlueprintRuntimeContract | None = None
        if isinstance(blueprint_contract, BlueprintRuntimeContract):
            contract = blueprint_contract
        elif isinstance(blueprint_contract, dict) and blueprint_contract.get("preset_id"):
            contract = BlueprintRuntimeContract(**blueprint_contract)

        if contract is not None:
            structure_type = contract.screenwriter_config.structure_type
            total_scenes = contract.screenwriter_config.total_scenes
            if contract.user_overrides.premise and not premise:
                premise = contract.user_overrides.premise

        if isinstance(project_context, dict):
            genre = project_context.get("genre_tone") or project_context.get("genre", "Cinematic Drama")
            world = project_context.get("world_setting", "Cinematic Universe")
            style = project_context.get("style_name") or project_context.get("visual_tone", "Hollywood Cinematic")
            style_code = (
                project_context.get("master_style_code")
                or project_context.get("target_style_code")
                or project_context.get("style_code")
            )
            film_title = project_title or project_context.get("title") or title or "Cinema Feature"
            film_premise = premise or project_context.get("synopsis") or "A compelling dramatic cinematic journey."
        elif project_context:
            genre = project_context.genre_tone or "Cinematic Drama"
            world = project_context.world_setting or "Cinematic Universe"
            style = project_context.style_name or "Hollywood Cinematic"
            style_code = getattr(project_context, "master_style_code", None)
            film_title = project_title or project_context.title or title or "Cinema Feature"
            film_premise = premise or project_context.synopsis or "A compelling dramatic cinematic journey."
        else:
            genre, world, style, style_code = "Cinematic Drama", "Cinematic Universe", "Hollywood Cinematic", None
            film_title = project_title or title or "Cinema Feature"
            film_premise = premise or "A compelling dramatic cinematic journey."

        if contract is not None:
            style_code = contract.director_matrix_defaults.default_style_code or style_code
            bounds = [(a.start_scene, a.end_scene) for a in contract.screenwriter_config.freytag_act_distribution]
            num_acts = len(bounds)
            struct_label = f"{contract.screenwriter_config.structure_type} ({contract.name})"
            act_labels_list = [
                {"act_number": a.act_number, "title": a.stage_name}
                for a in contract.screenwriter_config.freytag_act_distribution
            ]
        else:
            bounds = get_act_bounds(total_scenes, structure_type=structure_type)
            num_acts = len(bounds)
            struct_cfg = STRUCTURE_DEFINITIONS.get(structure_type, STRUCTURE_DEFINITIONS["4_act"])
            struct_label = struct_cfg["label"]
            act_labels_list = struct_cfg["act_labels"]

        cast_str, _ = self._format_cast_continuity_context(
            project_context=project_context,
            characters=characters,
            act_number=None,
            total_acts=num_acts,
        )

        # Screenwriter/Director RAG removed: variants use only the selected blueprint.
        sw_family = get_style_family(style_code or "")
        pacing_summary = STYLE_FAMILY_WRITING_DIRECTIVES.get(sw_family, "")

        cold_open_enabled = (
            bool(contract.screenwriter_config.cold_open.enabled)
            if contract is not None
            else bool(cold_open_30s and cold_open_30s.get("enabled"))
        )
        if contract is not None and cold_open_enabled:
            co = contract.screenwriter_config.cold_open
            cold_open_inst = (
                f"\nCOLD OPEN ({co.mode} | Scenes {co.scene_range[0]}-{co.scene_range[1]}): "
                f"Each variant MUST specify a 'cold_open_hook' adhering to: {co.separation_rule}"
            )
        else:
            cold_open_inst = (
                "\nCOLD OPEN (30s): Each variant MUST specify a 'cold_open_hook' teasing peak Act III/climax tension in Scenes 01-03 before Scene 04's linear opening."
                if cold_open_enabled
                else ""
            )
        acts_boundary_desc = "\n".join(
            f"- Act {idx + 1} ({act_labels_list[idx]['title']}): Scenes {b[0]} to {b[1]}"
            for idx, b in enumerate(bounds)
        )

        prompt = (
            f"You are Polya AI, Master Screenwriter. Generate 3 genuinely DISTINCT Master Treatment pitches for '{film_title}' using {struct_label} ({num_acts} Acts).\n\n"
            f"Genre/Tone: {genre} | Style: {style} ({style_code or 'Default'} / {sw_family})\n"
            f"Style Pacing Directives: {pacing_summary}\n"
            f"World Setting: {world}\n"
            f"Core Premise: {film_premise}\n"
            f"Total Scenes Target: {total_scenes}\n\n"
            f"Ensemble Cast (honor Voice DNA & 5-State arcs):\n{cast_str}\n\n"
            f"Act Boundaries:\n{acts_boundary_desc}\n"
            f"{cold_open_inst}\n"
        )
        if contract is not None:
            from backend.app.domain.blueprint_domains import phase_blueprint_block as _phase_block
            _v_manifest = getattr(contract, "blueprint_manifest", None)
            _v_manifest = _v_manifest if isinstance(_v_manifest, dict) else {}
            _v_block = str(_v_manifest.get("prompt_block") or "").strip()
            if _v_manifest and not _v_block:
                raise RuntimeError(
                    "Selected screenwriter blueprint has no prompt_block; "
                    "refusing to generate treatment variants without the selected blueprint."
                )
            if _v_block:
                prompt += (
                    "\n[MASTER BLUEPRINT (ACTIVE DB)]\n"
                    + _phase_block(_v_manifest, phase="treatment")
                    + "\n"
                )
        # (RAG blocks removed: selected blueprint is the sole craft source.)

        prompt += (
            "\nThe 3 variants MUST represent contrasting dramatic trajectories:\n"
            "1. variant_id='character_tragedy_redemption' (Pitch: 'Character Tragedy / Redemption')\n"
            "2. variant_id='high_stakes_escalation_twist' (Pitch: 'High-Stakes Escalation / Twist')\n"
            "3. variant_id='atmospheric_mythic_arc' (Pitch: 'Atmospheric Mythic Arc')\n\n"
            "Return ONLY valid JSON matching:\n"
            "{\n"
            '  "variants": [\n'
            "    {\n"
            '      "variant_id": "character_tragedy_redemption",\n'
            '      "pitch_label": "Character Tragedy / Redemption",\n'
            '      "pitch_hook": "<1 sentence pitch differentiator>",\n'
            '      "title": "<evocative title>",\n'
            '      "logline": "<compelling 1-2 sentence logline>",\n'
            '      "theme": "<central philosophical question>",\n'
            '      "dramatic_premise": "<protagonist flaw + external conflict + transformation>",\n'
            '      "cold_open_hook": "<optional 30s cold open visual hook>",\n'
            '      "plant_and_payoff_map": [{"plant": "cold-open anchor", "payoff": "where it pays off", "payoff_scene": 1}],\n'
            '      "fair_play_twist_plan": "<planted re-readable clues converging to the twist; no deus ex machina>",\n'
            '      "micro_fluctuation_plan": "<micro-rhythm variation every 2-4 scenes: tension / organic comedy-irony / intimacy / complication>",\n'
            '      "want_vs_need": "<protagonist WANT vs NEED>",\n'
            f'      "acts": [{{"act_number": 1, "act_title": "...", "start_scene": 1, "end_scene": {bounds[0][1]}, "dramatic_goal": "...", "key_beat": "..."}} ... exact {num_acts} acts]\n'
            "    }\n"
            "  ]\n"
            "}"
        )

        messages = [
            {"role": "system", "content": SCREENWRITER_BLUEPRINT_SYSTEM_PROMPT},
            {"role": "user", "content": prompt + ("\n\n" + _qc_feedback if _qc_feedback else "")},
        ]
        try:
            parsed = await self._call_llm(messages, retry_on_parse_error=True, phase="treatment")
        except Exception as exc:
            raise RuntimeError(f"Polya AI Screenwriter: Treatment variants failed due to LLM error: {exc}") from exc

        raw_variants = parsed.get("variants") if isinstance(parsed, dict) else None
        if not isinstance(raw_variants, list) or len(raw_variants) < 3:
            raise RuntimeError("Polya AI Screenwriter: Expected 3 Master Treatment variants; Strict LLM Mode refused mock fallback.")

        normalized_variants: list[dict[str, Any]] = []
        default_specs = [
            ("character_tragedy_redemption", "Character Tragedy / Redemption"),
            ("high_stakes_escalation_twist", "High-Stakes Escalation / Twist"),
            ("atmospheric_mythic_arc", "Atmospheric Mythic Arc"),
        ]
        for idx, raw_v in enumerate(raw_variants[:3]):
            if not isinstance(raw_v, dict):
                continue
            acts_in = raw_v.get("acts") or []
            normalized_acts = []
            for a_idx, bound in enumerate(bounds):
                src_act = acts_in[a_idx] if a_idx < len(acts_in) and isinstance(acts_in[a_idx], dict) else {}
                goal_txt = str(src_act.get("dramatic_goal") or f"Dramatic escalation for Act {a_idx + 1}.").strip()
                if a_idx == 0 and cold_open_enabled and contract is None and "Cold Open (Scenes 01-03)" not in goal_txt:
                    goal_txt = f"Cold Open (Scenes 01-03): High-stakes visual hook montage. Linear narrative starts at Scene 04: {goal_txt}"
                normalized_acts.append({
                    "act_number": a_idx + 1,
                    "act_title": str(src_act.get("act_title") or act_labels_list[a_idx]["title"]),
                    "start_scene": bound[0],
                    "end_scene": bound[1],
                    "dramatic_goal": goal_txt,
                    "key_beat": str(src_act.get("key_beat") or f"Act {a_idx + 1} Turning Point"),
                })
            vid_fb, lbl_fb = default_specs[idx]
            co_payload = (
                contract.screenwriter_config.cold_open.model_dump(mode="json")
                if contract is not None
                else (dict(cold_open_30s) if cold_open_30s else None)
            )
            if co_payload and raw_v.get("cold_open_hook"):
                co_payload["hook_preview"] = str(raw_v["cold_open_hook"]).strip()
            normalized_variants.append({
                "variant_id": str(raw_v.get("variant_id") or vid_fb),
                "pitch_label": str(raw_v.get("pitch_label") or lbl_fb),
                "pitch_hook": str(raw_v.get("pitch_hook") or raw_v.get("logline") or "").strip(),
                "title": str(raw_v.get("title") or film_title).strip(),
                "logline": str(raw_v.get("logline") or film_premise).strip(),
                "theme": str(raw_v.get("theme") or "Identity vs. Cost").strip(),
                "dramatic_premise": str(raw_v.get("dramatic_premise") or raw_v.get("logline") or film_premise).strip(),
                "total_scenes": total_scenes,
                "structure_type": structure_type,
                "structure_name": struct_label,
                "acts": normalized_acts,
                "act_summaries": {},
                "cold_open_30s": co_payload,
                "plant_and_payoff_map": list(raw_v.get("plant_and_payoff_map") or []),
                "fair_play_twist_plan": str(raw_v.get("fair_play_twist_plan") or ""),
                "micro_fluctuation_plan": str(raw_v.get("micro_fluctuation_plan") or ""),
                "want_vs_need": str(raw_v.get("want_vs_need") or ""),
                "used_fallback": False,
                "rag_telemetry": [],
            })
            normalized_variants[-1]["blueprint_quality"] = evaluate_master_blueprint_quality(normalized_variants[-1], contract)
        if len(normalized_variants) < 3:
            raise RuntimeError("Polya AI Screenwriter: Could not assemble 3 valid Master Treatment variants.")
        _best_qc = max(
            (v.get("blueprint_quality") or {} for v in normalized_variants),
            key=lambda e: int(e.get("score") or 0),
            default={},
        )
        _failing = _blueprint_qc_gate(_best_qc)
        if _failing:
            if not _qc_feedback:
                return await self.generate_treatment_variants(
                    project_context=project_context,
                    title=title,
                    total_scenes=total_scenes,
                    premise=premise,
                    characters=characters,
                    cold_open_30s=cold_open_30s,
                    project_title=project_title,
                    structure_type=structure_type,
                    blueprint_contract=blueprint_contract,
                    _qc_feedback=_blueprint_qc_feedback(_best_qc),
                )
            raise RuntimeError(
                f"Polya AI Screenwriter: Treatment variants failed the blueprint quality gate "
                f"(best score {_best_qc.get('score')}/100, minimum {BLUEPRINT_QC_MIN_SCORE}); "
                f"failing aspects: {', '.join(_failing)}. "
                f"Strict LLM Mode blocked non-compliant output. Please retry."
            )
        return normalized_variants

    # ==========================================================================
    # Phase B: Act-by-Act Screenplay Generation (Strict LLM Mode)
    # ==========================================================================

    async def generate_act_scenes(
        self,
        act_number: int,
        total_scenes: int,
        treatment: dict[str, Any] | None = None,
        project_context: ProjectNarrativeContext | dict[str, Any] | None = None,
        previous_act_summaries: dict[int, str] | None = None,
        characters: list[dict[str, Any]] | None = None,
        duration_mode: str = "flat_10s",
        cold_open_30s: dict[str, Any] | None = None,
        premise: str = "",
        structure_type: str = "4_act",
        blueprint_contract: Any = None,
        prior_scene_mechanics: dict[int, list[str]] | None = None,
        prior_scene_locations: dict[int, str] | None = None,
        previous_scenes_tail: str = "",
        _qc_feedback: str = "",
        **kwargs: Any,
    ) -> dict[str, Any]:
        """Phase B: Generate scenes for a single Act strictly via LLM with selected-blueprint injection, context chaining, and QC gate."""
        from backend.app.domain.blueprint_presets import BlueprintRuntimeContract

        if treatment is None:
            treatment = {}

        contract: BlueprintRuntimeContract | None = None
        if isinstance(blueprint_contract, BlueprintRuntimeContract):
            contract = blueprint_contract
        elif isinstance(blueprint_contract, dict) and blueprint_contract.get("preset_id"):
            contract = BlueprintRuntimeContract(**blueprint_contract)

        if contract is not None:
            st_type = contract.screenwriter_config.structure_type
            total_scenes = contract.screenwriter_config.total_scenes
            bounds = [(a.start_scene, a.end_scene) for a in contract.screenwriter_config.freytag_act_distribution]
            num_acts = len(bounds)
            if not (1 <= act_number <= num_acts):
                raise ValueError(f"Invalid act number {act_number} for blueprint contract (acts 1..{num_acts}).")
            act_dist = contract.screenwriter_config.freytag_act_distribution[act_number - 1]
            start_scene, end_scene = act_dist.start_scene, act_dist.end_scene
            # Phase B follows the approved Phase A treatment ranges when the
            # treatment supplies them (the beat sheet is the plan of record);
            # the contract distribution remains the fallback.
            _treat_act = next(
                (a for a in (treatment.get("acts") or []) if isinstance(a, dict) and a.get("act_number") == act_number),
                None,
            )
            if _treat_act is not None:
                try:
                    _t_start = int(_treat_act.get("start_scene"))
                    _t_end = int(_treat_act.get("end_scene"))
                    if 1 <= _t_start <= _t_end:
                        start_scene, end_scene = _t_start, _t_end
                except (TypeError, ValueError):
                    pass
            co_obj = contract.screenwriter_config.cold_open
            cold_open_cfg = co_obj.model_dump(mode="json")
            cold_open_active = bool(co_obj.enabled and not (co_obj.scene_range[1] < start_scene or co_obj.scene_range[0] > end_scene))
            scene_duration = _determine_scene_duration(act_number, duration_mode)
        else:
            st_type = treatment.get("structure_type") or structure_type or "4_act"
            bounds = get_act_bounds(total_scenes, structure_type=st_type)
            num_acts = len(bounds)
            if not (1 <= act_number <= num_acts):
                raise ValueError(
                    f"Invalid act number {act_number} for structure '{st_type}'. Expected 1 to {num_acts}."
                )
            start_scene, end_scene = bounds[act_number - 1]
            cold_open_cfg = (
                cold_open_30s
                or treatment.get("cold_open_30s")
                or treatment.get("preset_data", {}).get("storyboard_defaults", {}).get("cold_open_30s")
            )
            cold_open_active = bool(act_number == 1 and cold_open_cfg and cold_open_cfg.get("enabled"))
            scene_duration = _determine_scene_duration(act_number, duration_mode)

        # Phase 2: resolve the scene beat sheet (plan of record). LLM beats
        # from the treatment win; legacy treatments get a recorded scaffold.
        from backend.app.domain.scene_beat_sheet import (
            beats_for_range,
            beats_from_payload,
            derive_beat_scaffold,
        )

        _all_beats = beats_from_payload(treatment)
        _beat_sheet_source = "llm_treatment" if _all_beats else "derived_scaffold"
        if not _all_beats:
            _all_beats = derive_beat_scaffold(
                treatment or {},
                total_scenes=int(total_scenes),
                act_bounds=bounds,
                retention_blocks=list(contract.retention_blocks) if contract is not None else None,
                ledger=_extract_active_ledger(treatment or {}, blueprint_contract),
            )
            logger.warning(
                "act_beats_derived_scaffold act=%s scenes=%s-%s",
                act_number, start_scene, end_scene,
            )
        _act_beats = beats_for_range(_all_beats, start_scene, end_scene)
        _beats_by_number = {b.scene_number: b for b in _act_beats}

        # Extract act dramatic goal and title from treatment
        act_info = next((a for a in treatment.get("acts", []) if a.get("act_number") == act_number), None)
        act_title = act_info.get("act_title", f"Act {act_number}") if act_info else f"Act {act_number}"
        # Sanitize Act title to prevent duplication like "Act 5 — Act 5"
        if act_title.startswith(f"Act {act_number}") and act_title != f"Act {act_number}":
            act_title = act_title.replace(f"Act {act_number} — ", "").strip()
            act_title = f"Act {act_number} — {act_title}"
        elif f"Act {act_number}" not in act_title:
             act_title = f"Act {act_number} — {act_title}"
        act_goal = act_info.get("dramatic_goal", "") if act_info else ""
        key_beat = act_info.get("key_beat", "") if act_info else ""

        # Build persistent context from previous acts
        context_chain = []
        if previous_act_summaries:
            for prev_act in range(1, act_number):
                if prev_act in previous_act_summaries and previous_act_summaries[prev_act]:
                    context_chain.append(f"Summary of Act {prev_act}: {previous_act_summaries[prev_act]}")

        context_str = "\n".join(context_chain) if context_chain else "Beginning of story narrative."

        # Active cast formatting with Voice DNA & Act-mapped #State 01-05 continuity
        cast_str, char_names = self._format_cast_continuity_context(
            project_context=project_context,
            characters=characters,
            act_number=act_number,
            total_acts=num_acts,
        )

        # Intra-act chunking: 18 scenes per chunk to prevent token limits and timeouts
        CHUNK_SIZE = 6
        chunks: list[tuple[int, int]] = []
        curr = start_scene
        while curr <= end_scene:
            next_curr = min(curr + CHUNK_SIZE - 1, end_scene)
            chunks.append((curr, next_curr))
            curr = next_curr + 1

        all_generated_scenes: list[dict[str, Any]] = []
        _chunk_diagnostics: list[dict[str, Any]] = []
        act_summary = ""
        recent_scenes_handover: list[dict[str, Any]] = []

        if contract is not None:
            dlg_cfg = contract.screenwriter_config.dialogue_calibration
            spoken_allowed = dlg_cfg.spoken_dialogue_allowed
            wps_min = dlg_cfg.wps_min
            wps_max = dlg_cfg.wps_max
            subtext_ratio = dlg_cfg.subtext_ratio
            max_words = 0 if not spoken_allowed else max(4, int(round(scene_duration * wps_max)))
        else:
            spoken_allowed = True
            wps_min = 2.0
            wps_max = 2.8
            subtext_ratio = 0.70
            max_words = 14 if scene_duration <= 5.0 else 28

        if isinstance(project_context, dict):
            rag_genre = project_context.get("genre_tone") or project_context.get("genre")
            rag_style_code = (
                project_context.get("master_style_code")
                or project_context.get("target_style_code")
                or project_context.get("style_code")
            )
            rag_style_name = project_context.get("style_name") or ""
            rag_aesthetic_directives = project_context.get("aesthetic_directives") or ""
        elif project_context:
            rag_genre = getattr(project_context, "genre_tone", None)
            rag_style_code = getattr(project_context, "master_style_code", None)
            rag_style_name = getattr(project_context, "style_name", "")
            rag_aesthetic_directives = getattr(project_context, "aesthetic_directives", "")
        else:
            rag_genre = treatment.get("genre") if isinstance(treatment, dict) else None
            rag_style_code = treatment.get("style_code") if isinstance(treatment, dict) else None
            rag_style_name = ""
            rag_aesthetic_directives = ""

        if contract is not None:
            rag_style_code = contract.director_matrix_defaults.default_style_code or rag_style_code

        if rag_style_code and (not rag_style_name or not rag_aesthetic_directives):
            cat_entry = next((s for s in STYLE_CATALOG if s.get("code") == rag_style_code), None)
            if cat_entry:
                rag_style_name = rag_style_name or cat_entry.get("name", "")
                rag_aesthetic_directives = rag_aesthetic_directives or cat_entry.get("aesthetic_directives", "")

        rag_style_family = get_style_family(rag_style_code or "")
        duration_tier = f"{int(scene_duration)}s_max{max_words}"
        rag_scene_beat = f"{act_title}: {act_goal} {key_beat}".strip() or f"Act {act_number}"

        technique_slugs = _resolve_technique_slugs(project_context, kwargs.get("cinematic_techniques"))
        # Screenwriter/Director RAG removed: act prompts use only the
        # user-selected blueprint (verbatim) + contract/context blocks.
        sw_struct_res: dict[str, Any] = {}
        sw_act_res: dict[str, Any] = {}
        sw_dlg_res: dict[str, Any] = {}
        sw_voice_res: dict[str, Any] = {}
        rag_act_res: dict[str, Any] = {}
        rag_telemetry: list[dict[str, Any]] = []
        rag_act_block = ""
        sw_directives = sw_act_res.get("writing_directives") or {}
        sw_writing_summary = (
            " | ".join(
                str(sw_directives[k])
                for k in ("dialogue_density", "action_beat_grammar", "preferred_jl_cut_cadence")
                if sw_directives.get(k)
            )
            or STYLE_FAMILY_WRITING_DIRECTIVES.get(rag_style_family, "")
        )
        sw_combined_blocks = "\n".join(
            b
            for b in (
                str(sw_struct_res.get("prompt_block") or "").strip(),
                str(sw_act_res.get("prompt_block") or "").strip(),
                str(sw_dlg_res.get("prompt_block") or "").strip(),
                str(sw_voice_res.get("prompt_block") or "").strip(),
            )
            if b
        )

        # Contract retention blocks & editorial grammar for this Act
        act_retention_lines = ""
        transition_contract_block = ""
        dialogue_contract_block = ""
        blueprint_block = ""
        if contract is not None:
            from backend.app.domain.blueprint_domains import phase_blueprint_block
            _manifest = getattr(contract, "blueprint_manifest", None)
            _manifest = _manifest if isinstance(_manifest, dict) else {}
            _db_block = str(_manifest.get("prompt_block") or "").strip()
            if _manifest and not _db_block:
                raise RuntimeError(
                    "Selected screenwriter blueprint has no prompt_block; "
                    "refusing to generate acts without the selected blueprint."
                )
            if _db_block:
                # Phase 3: budgeted act profile (2.6k chars) replaces the
                # verbatim 31k block; per-scene beats carry the detail.
                _act_block_text = phase_blueprint_block(_manifest, phase="act")
                blueprint_block = f"\n[MASTER BLUEPRINT (ACTIVE DB)]\n{_act_block_text}\n"
            act_blocks = [
                b for b in contract.retention_blocks
                if b.enabled and (b.act_number == act_number or (start_scene <= b.scene_anchor <= end_scene))
            ]
            if act_blocks:
                act_retention_lines = "\n[CREATOR RETENTION SEQUENCER TARGETS FOR THIS ACT]\n" + "\n".join(
                    f"- Scene {b.scene_anchor} (order #{b.order_index + 1}, {b.hook_type}): {b.mechanic}"
                    for b in act_blocks
                )
            tr = contract.transition_rules
            transition_contract_block = (
                f"\n[INTER-SCENE TRANSITION GRAMMAR]\n"
                f"Primary: {tr.primary_transition} (J-Cut lead {tr.j_cut_offset_sec}s) | "
                f"Secondary: {tr.secondary_transition} (L-Cut carry {tr.l_cut_offset_sec}s)\n"
                f"Match Cut Policy: {tr.match_cut_policy}\n"
                f"Dialogue Carry-Over: {tr.dialogue_carry_over} | Recurring Motif: {tr.recurring_motif_mandate}\n"
            )
            dlg_cfg = contract.screenwriter_config.dialogue_calibration
            directives_str = " | ".join(dlg_cfg.directives)
            if not dlg_cfg.spoken_dialogue_allowed:
                dialogue_contract_block = (
                    "\n[NON-VERBAL PANTOMIME MANDATE]\n"
                    "spoken_dialogue_allowed=FALSE (0.0 WPS). Emit ZERO spoken words; write expressive [SFX: ...] or [VOCALIZATION: ...] cues only.\n"
                    f"Directives: {directives_str}\n"
                )
            else:
                dialogue_contract_block = (
                    f"\n[DIALOGUE & SUBTEXT ENVELOPE]\n"
                    f"Target WPS: {wps_min:.1f}-{wps_max:.1f} | Max Spoken Words per Scene: {max_words}w | "
                    f"Subtext Ratio: {subtext_ratio:.0%} | Tone Shift: {contract.user_overrides.tone_shift:+.2f}\n"
                    f"Directives: {directives_str}\n"
                )

        for chunk_idx, (c_start, c_end) in enumerate(chunks):
            chunk_scenes_needed = c_end - c_start + 1

            cold_open_instruction = ""
            if cold_open_active:
                if contract is not None:
                    co = contract.screenwriter_config.cold_open
                    co_start, co_end = co.scene_range
                    if not (co_end < c_start or co_start > c_end):
                        if co.mode == "extended_spectacle_180s":
                            cold_open_instruction = f"""
EXTENDED VISUAL SPECTACLE COLD OPEN ({co.duration_seconds:.0f}s | Scenes {co_start} to {co_end}):
- Scenes {max(co_start, c_start)} through {min(co_end, c_end)} MUST focus exclusively on high-impact visual spectacle, environmental scale, and sensory awe.
- STRICT SEPARATION RULE: {co.separation_rule}
- Linear dramatic escalation begins AFTER Scene {co_end}.
"""
                        else:
                            cold_open_instruction = f"""
COLD OPEN ARCHITECTURE ({co.mode} | {co.duration_seconds:.0f}s | Scenes {co_start} to {co_end}):
- STRICT SEPARATION RULE: {co.separation_rule}
- Scene {co_end + 1} onwards initiates/resumes linear Act progression.
"""
                elif c_start <= 3:
                    cold_open_instruction = """
COLD OPEN (30-SECOND VISUAL HOOK MONTAGE) MANDATE:
Scenes 1 through 3 MUST serve as a high-velocity 30-second Cold Open hook montage teasing peak conflict before transitioning to the linear timeline:
- Scene 1 (0-10s): In-Media-Res Shock Hook + Hero Prop Reveal
- Scene 2 (10-20s): Escalating Kinetic Obstacle + Main Threat/Rival
- Scene 3 (20-30s): Peak Climax Preview + Time-Cut Transition to Scene 04
- Scene 4 onwards: Linear narrative starts (Ordinary World Setup).
"""

            # Ledger lock + anti-repetition (deterministic, from treatment/contract + prior scenes)
            ledger_block = _build_ledger_prompt_block(
                ledger=_extract_active_ledger(treatment or {}, blueprint_contract),
                act_number=act_number,
                chunk_start=c_start,
                chunk_end=c_end,
                num_acts=num_acts,
            )
            _prior_mech: dict[int, list[str]] = {
                int(k): [str(x) for x in (v or [])]
                for k, v in (
                    prior_scene_mechanics
                    or kwargs.get("prior_scene_mechanics")
                    or {}
                ).items()
            }
            for _prev_sc in all_generated_scenes:
                _m = _prev_sc.get("scene_metadata") or {}
                _labs = _m.get("retention_mechanisms") if isinstance(_m, dict) else None
                if _labs:
                    _prior_mech[int(_prev_sc.get("scene_number") or 0)] = [str(x) for x in _labs]
            _prior_loc: dict[int, str] = {
                int(k): str(v or "")
                for k, v in (
                    prior_scene_locations
                    or kwargs.get("prior_scene_locations")
                    or {}
                ).items()
                if str(v or "").strip()
            }
            for _prev_sc2 in all_generated_scenes:
                _loc2 = _slugline_location(str(_prev_sc2.get("slugline") or ""))
                if _loc2:
                    _prior_loc[int(_prev_sc2.get("scene_number") or 0)] = _loc2
            anti_rep_block = _build_anti_repetition_block(
                prior_mechanics=_prior_mech,
                prior_locations=_prior_loc,
                chunk_start=c_start,
            )

            # Intra-act context handover: include last 3 scenes from previous chunk
            handover_str = ""
            if recent_scenes_handover:
                handover_lines = [f"Direct Narrative Handover from previous scenes (Scenes {c_start - len(recent_scenes_handover[-3:])} to {c_start - 1}):"]
                for h_sc in recent_scenes_handover[-3:]:
                    handover_lines.append(
                        f"- Scene {h_sc.get('scene_number')}: {h_sc.get('slugline')} | Goal: {h_sc.get('narrative_goal')} | Dialogue: '{h_sc.get('dialogue', '')}'"
                    )
                handover_str = "\n".join(handover_lines)

            # Phase 2/7: this chunk's beats + running continuity ledger.
            from backend.app.domain.dramatic_integrity import (
                build_continuity_ledger,
                render_continuity_ledger,
            )
            from backend.app.domain.scene_beat_sheet import render_beats_for_chunk

            _chunk_beats = beats_for_range(_act_beats, c_start, c_end)
            _beats_block = render_beats_for_chunk(_chunk_beats)
            _ledger_render = render_continuity_ledger(
                build_continuity_ledger(
                    all_generated_scenes, treatment=treatment, beats=_act_beats
                )
            )
            _locks_block = _build_state_lock_block(
                prior_beats=[b for b in _all_beats if b.scene_number < c_start],
                prior_scenes=list(all_generated_scenes),
                chunk_beats=_chunk_beats,
                chunk_start=c_start,
            )

            _qc_block = f"\n{_qc_feedback}\n" if _qc_feedback else ""
            prompt = f"""You are Polya AI — Master Hollywood Screenwriter.
Write scenes for {act_title} (Act {act_number} of {num_acts}) in an ongoing cinematic feature film.

Title: {treatment.get('title', 'Cinema Feature')}
Logline: {treatment.get('logline', '')}
Theme: {treatment.get('theme', '')}
Visual Style: {rag_style_code or 'Default'} ({rag_style_name or 'Hollywood Cinematic'})
Style Family: {rag_style_family}
Aesthetic Directives: {rag_aesthetic_directives or 'Cinematic visual storytelling'}
Style Writing Directives: {sw_writing_summary}

Current Act: {act_title}
Act Dramatic Goal: {act_goal}
Key Dramatic Beat: {key_beat}
Target Scene Duration: {scene_duration} seconds per scene ({duration_tier}).

Active Cast Ensemble & Act Continuity (preserve each speaker's Voice DNA cadence and active #State wear/wardrobe):
{cast_str}
{cold_open_instruction}{blueprint_block}{_beats_block}
{_ledger_render}
{_locks_block}{act_retention_lines}{transition_contract_block}{dialogue_contract_block}{ledger_block}{anti_rep_block}
PERSISTENT CONTEXT FROM PREVIOUS ACTS:
{context_str}
{previous_scenes_tail}

{handover_str}
"""
            # (RAG blocks removed: selected blueprint is the sole craft source.)

            dialogue_rule_line = (
                "- NON-VERBAL MODE: Emit ZERO spoken words. Provide vivid [SFX: ...] or [VOCALIZATION: ...] physical/audio cues only."
                if not spoken_allowed
                else f"- Spoken dialogue line MUST be strictly between 1 and {max_words} words ({wps_min:.1f}-{wps_max:.1f} WPS)."
            )

            prompt += f"""
ASSIGNMENT:
Write exactly {chunk_scenes_needed} scenes from Scene {c_start} to Scene {c_end}.
For each scene provide:
- scene_number (integer from {c_start} to {c_end})
- slugline (standard uppercase screenplay slugline, e.g. 'EXT. LOCATION - TIME')
- narrative_goal (STAGED present-tense action in one sentence: a named character ATTEMPTS a concrete action against a concrete obstacle and the situation CHANGES by scene end — show the attempt, never summarize feelings, themes, or outcomes; NEVER describe wardrobe, costume, or appearance — wardrobe is visual continuity for shot fields only, never story; follow the SCENE BEAT SHEET block above for this scene)
- action_lines (2-4 short present-tense staged action beats for this scene: visible physical actions in order, e.g. attempt, obstacle hit, counter-move, turn — filmable events, not narration)
- narrative_goal MUST be a natural dramatic action sentence. NEVER write mechanic/retention labels (e.g. "pattern interrupt", "oath cost", "intimacy beat", "surveillance reframe", "final suspense") inside narrative_goal; those belong only in the metadata fields below. Escape-token compliance: if any such label token appears anywhere in narrative_goal, the scene is invalid.
- retention_mechanisms (list of mechanic ids for this scene, e.g. ["pattern_interrupt"]; omit or [] if none — NEVER repeat the same mechanic in scenes within 3 scenes of each other)
- plant_phrases (literal object phrases planted or referenced, copied VERBATIM (exact words, same order) from the ACTIVE PLANT-AND-PAYOFF LEDGER block above — never a synonym, shortened variant, or generic single word like "seal")
- payoff_action (when this scene is in the payoff window: the literal action executing the payoff with the SAME canonical plant phrase + payoff verb from the ledger, e.g. "shatters the fractured obsidian seal bearing the crown insignia to free the dragon"; symbolic echoes do NOT count; otherwise "")
- speaking_character (name of character speaking from active cast, or 'None' for non-verbal/SFX)
- dialogue (pacing-calibrated spoken line reflecting speaker's Voice DNA, or [SFX: ...] atmospheric cue)
- dialogue_lines (REQUIRED when two or more characters speak in the scene: list of {{"speaker": name, "line": spoken line}} exchanges in speaking order, MINIMUM 3 lines, alternating/reacting speakers, each line within the word cap and in that speaker's Voice DNA with subtext; every party to the conflict speaks and reacts at least once. A confrontation, negotiation, or revelation scene MUST NOT be a single-speaker monologue — the other party answers. speaking_character/dialogue remain the first line for compatibility.)
- transition_intent (brief editorial transition cue: J_CUT / L_CUT / MATCH_CUT / HARD_CUT + audio/visual bridge)
- visual_motif_cue (recurring prop/sensory motif anchor if applicable)

BLUEPRINT FIDELITY: Follow the [MASTER BLUEPRINT (ACTIVE DB)] block above in full — it is the sole dramaturgy source for this generation.
{_qc_block}
- Scene target duration: {scene_duration}s.
{dialogue_rule_line}

Return valid JSON in this exact structure:
{{
  "act_summary": "2-3 sentences summarizing the major events and ending situation of this chunk to chain into subsequent scenes",
  "scenes": [
    {{
      "scene_number": {c_start},
      "slugline": "EXT. LOCATION - TIME",
      "narrative_goal": "Dramatic goal featuring character action",
      "retention_mechanisms": ["pattern_interrupt"],
      "plant_phrases": ["literal plant object phrase"],
      "payoff_action": "",
      "speaking_character": "{char_names[0]}",
      "dialogue": "{'[SFX: Physical pantomime foley]' if not spoken_allowed else f'First exchange line under {max_words} words'}",
      "dialogue_lines": [{{"speaker": "{char_names[0]}", "line": "opening line with subtext"}}, {{"speaker": "{char_names[1] if len(char_names) > 1 else 'Second Character'}", "line": "reacting line that changes power or knowledge"}}],
      "action_lines": ["staged action beat one", "obstacle intervenes", "counter-move changes the scene"],
      "transition_intent": "J_CUT -1.2s ambient pre-lap",
      "visual_motif_cue": "Recurring prop/motif cue"
    }}
  ]
}}"""

            messages = [
                {"role": "system", "content": SCREENWRITER_BLUEPRINT_SYSTEM_PROMPT},
                {"role": "user", "content": prompt},
            ]

            scenes_dict: dict[int, dict[str, Any]] = {}
            missing_scenes = list(range(c_start, c_end + 1))
            chunk_malformed = False
            for chunk_attempt in range(CHUNK_SCENE_RETRY_MAX + 1):
                try:
                    chunk_res = await self._call_llm(messages, retry_on_parse_error=True, phase="scene")
                except Exception as exc:
                    logger.error("Polya AI chunk LLM error (Scenes %d-%d): %s", c_start, c_end, exc)
                    raise RuntimeError(
                        f"Polya AI Screenwriter: Generation failed for Act {act_number} Chunk (Scenes {c_start}-{c_end}) "
                        f"due to LLM error: {exc}. Strict LLM Mode prevented mock data fallback. Please retry this act."
                    ) from exc

                if (
                    not chunk_res
                    or not isinstance(chunk_res, dict)
                    or "scenes" not in chunk_res
                    or not isinstance(chunk_res.get("scenes"), list)
                ):
                    chunk_malformed = True
                else:
                    chunk_malformed = False
                    if chunk_res.get("act_summary"):
                        act_summary = chunk_res["act_summary"]
                    scenes_dict.update(
                        _parse_chunk_scenes(
                            chunk_res.get("scenes"),
                            chunk_start=c_start,
                            chunk_end=c_end,
                            act_number=act_number,
                            fallback_character=char_names[0],
                        )
                    )
                missing_scenes = [num for num in range(c_start, c_end + 1) if num not in scenes_dict]
                if not missing_scenes:
                    break
                if chunk_attempt >= CHUNK_SCENE_RETRY_MAX:
                    break
                wanted_scenes = missing_scenes or list(range(c_start, c_end + 1))
                logger.warning(
                    "Polya AI chunk retry %d/%d Act %s Scenes %d-%d missing=%s malformed=%s",
                    chunk_attempt + 1,
                    CHUNK_SCENE_RETRY_MAX,
                    act_number,
                    c_start,
                    c_end,
                    missing_scenes,
                    chunk_malformed,
                )
                retry_prompt = prompt + (
                    f"\n\nCHUNK RETRY (attempt {chunk_attempt + 1} of {CHUNK_SCENE_RETRY_MAX}): "
                    f"the previous response was missing scene(s) {wanted_scenes} "
                    f"(missing scenes: {', '.join(str(num) for num in wanted_scenes)}). "
                    "Return valid JSON in the exact same structure as above, with a \"scenes\" list "
                    f"containing ONLY the missing scene(s) {wanted_scenes}. "
                    f"scene_number values must be exactly {wanted_scenes}. "
                    "Do not repeat scenes that were already returned."
                )
                messages = [
                    messages[0],
                    {"role": "user", "content": retry_prompt},
                ]

            if missing_scenes:
                if chunk_malformed and not scenes_dict:
                    raise RuntimeError(
                        f"Polya AI Screenwriter: Act {act_number} Chunk (Scenes {c_start}-{c_end}) returned malformed JSON. "
                        f"Strict LLM Mode prevented mock data fallback. Please retry this act."
                    )
                raise RuntimeError(
                    f"Polya AI Screenwriter: LLM omitted scene numbers {missing_scenes} in Act {act_number} "
                    f"(Scenes {c_start}-{c_end}). Strict LLM Mode prevented mock fallback injection. Please retry this act."
                )

            chunk_scenes_output = [scenes_dict[num] for num in range(c_start, c_end + 1)]
            # Phase 2: bind each generated scene to its planned beat.
            for _sc in chunk_scenes_output:
                _beat = _beats_by_number.get(int(_sc.get("scene_number") or 0))
                if _beat is not None:
                    _sc["scene_beat"] = _beat.model_dump(mode="json")
            _chunk_diagnostics.append(
                self._prompt_diagnostics("scene", prompt, contract, retry_count=chunk_idx)
            )
            all_generated_scenes.extend(chunk_scenes_output)
            recent_scenes_handover = list(chunk_scenes_output)
            # Deterministic anti-repetition backstop (prompt block prevents most;
            # this drops a mechanic reused within the previous 3 scenes, seeded
            # with mechanics from earlier acts so the Act 1->2 boundary is caught).
            all_generated_scenes = _apply_deterministic_anti_repetition(
                all_generated_scenes, prior_mechanics=_prior_mech
            )

        if not act_summary:
            act_summary = (
                f"Act {act_number} reaches its narrative progression with {char_names[0]} "
                f"advancing the core dramatic stakes through Scene {end_scene}."
            )

        qc_evaluation = evaluate_master_blueprint_quality(
            _act_qc_payload(all_generated_scenes, treatment),
            contract,
            act_number=act_number,
            num_acts=num_acts,
        )
        failing = _blueprint_qc_gate(qc_evaluation)
        if failing:
            if not _qc_feedback:
                return await self.generate_act_scenes(
                    act_number=act_number,
                    total_scenes=total_scenes,
                    treatment=treatment,
                    project_context=project_context,
                    previous_act_summaries=previous_act_summaries,
                    characters=characters,
                    duration_mode=duration_mode,
                    cold_open_30s=cold_open_30s,
                    premise=premise,
                    structure_type=structure_type,
                    blueprint_contract=blueprint_contract,
                    prior_scene_mechanics=prior_scene_mechanics,
                    prior_scene_locations=prior_scene_locations,
                    _qc_feedback=_blueprint_qc_feedback(qc_evaluation),
                )
            raise RuntimeError(
                f"Polya AI Screenwriter: Act {act_number} scenes failed the blueprint quality gate "
                f"(score {qc_evaluation.get('score')}/100, minimum {BLUEPRINT_QC_MIN_SCORE}); "
                f"failing aspects: {', '.join(failing)}. "
                f"Strict LLM Mode blocked non-compliant scenes. Please retry this act."
            )

        from backend.app.domain.dramatic_integrity import evaluate_dramatic_integrity

        return {
            "act_number": act_number,
            "start_scene": start_scene,
            "end_scene": end_scene,
            "scenes_count": len(all_generated_scenes),
            "act_summary": act_summary,
            "used_fallback": False,
            "scenes": all_generated_scenes,
            "rag_telemetry": rag_telemetry,
            "blueprint_quality": qc_evaluation,
            "scene_beat_sheet": [b.model_dump(mode="json") for b in _act_beats],
            "beat_sheet_source": _beat_sheet_source,
            "prompt_diagnostics": _chunk_diagnostics,
            "model_provenance": dict(self.last_call_provenance),
            "dramatic_integrity": evaluate_dramatic_integrity(
                all_generated_scenes,
                treatment=treatment,
                beats=_act_beats,
                cast_names=char_names,
            ),
        }

    async def generate_scene_range(
        self,
        start_scene: int,
        end_scene: int,
        total_scenes: int,
        treatment: dict[str, Any] | None = None,
        project_context: ProjectNarrativeContext | dict[str, Any] | None = None,
        characters: list[dict[str, Any]] | None = None,
        duration_mode: str = "flat_10s",
        structure_type: str = "4_act",
        blueprint_contract: Any = None,
        previous_scenes_tail: str = "",
        prior_scene_mechanics: dict[int, list[str]] | None = None,
        prior_scene_locations: dict[int, str] | None = None,
        **kwargs: Any,
    ) -> dict[str, Any]:
        """Generate an arbitrary scene range via the same chunked LLM path as acts.

        Sub-chunks at <=6 scenes per LLM call (mirroring generate_act_scenes:
        ledger lock, anti-repetition, cold-open mandate only on overlap,
        dialogue contract, phase blueprint block, beat sheet). A chunk that
        returns the wrong scene count gets one repair retry, then raises.
        Cross-batch continuity comes from previous_scenes_tail plus
        prior_scene_mechanics / prior_scene_locations of stored scenes.
        """
        from backend.app.domain.blueprint_presets import BlueprintRuntimeContract
        from backend.app.domain.scene_beat_sheet import (
            beats_for_range,
            beats_from_payload,
            derive_beat_scaffold,
            render_beats_for_chunk,
        )

        start_scene = int(start_scene)
        end_scene = int(end_scene)
        total_scenes = int(total_scenes)
        if not (1 <= start_scene <= end_scene <= total_scenes):
            raise ValueError(
                f"Invalid scene range {start_scene}-{end_scene} for total_scenes={total_scenes}. "
                "Expected 1 <= start_scene <= end_scene <= total_scenes."
            )
        if treatment is None:
            treatment = {}
        previous_scenes_tail = previous_scenes_tail or kwargs.get("previous_scenes_tail") or ""
        if prior_scene_mechanics is None:
            prior_scene_mechanics = kwargs.get("prior_scene_mechanics")
        if prior_scene_locations is None:
            prior_scene_locations = kwargs.get("prior_scene_locations")
        _cold_open_kw = kwargs.get("cold_open_30s")

        contract: BlueprintRuntimeContract | None = None
        if isinstance(blueprint_contract, BlueprintRuntimeContract):
            contract = blueprint_contract
        elif isinstance(blueprint_contract, dict) and blueprint_contract.get("preset_id"):
            contract = BlueprintRuntimeContract(**blueprint_contract)

        cold_open_range: tuple[int, int] | None = None
        if contract is not None:
            bounds = [(a.start_scene, a.end_scene) for a in contract.screenwriter_config.freytag_act_distribution]
            st_type = contract.screenwriter_config.structure_type
            _co_obj = contract.screenwriter_config.cold_open
            if _co_obj.enabled:
                cold_open_range = (int(_co_obj.scene_range[0]), int(_co_obj.scene_range[1]))
        else:
            st_type = treatment.get("structure_type") or structure_type or "4_act"
            bounds = get_act_bounds(total_scenes, structure_type=st_type)
            _co_cfg = _cold_open_kw or treatment.get("cold_open_30s") or {}
            if isinstance(_co_cfg, dict) and _co_cfg.get("enabled"):
                _co_range = _co_cfg.get("scene_range") or [1, 3]
                try:
                    cold_open_range = (int(_co_range[0]), int(_co_range[1]))
                except (TypeError, ValueError, IndexError):
                    cold_open_range = (1, 3)
        if not bounds:
            raise ValueError(f"Invalid scene range {start_scene}-{end_scene}: no act bounds for total_scenes={total_scenes}.")
        num_acts = len(bounds)

        def _act_for(scene_number: int) -> int:
            for _idx, (_bs, _be) in enumerate(bounds, start=1):
                if _bs <= scene_number <= _be:
                    return _idx
            return num_acts

        act_numbers = sorted(
            _idx for _idx, (_bs, _be) in enumerate(bounds, start=1) if _bs <= end_scene and start_scene <= _be
        )

        _all_beats = beats_from_payload(treatment)
        _beat_sheet_source = "llm_treatment" if _all_beats else "derived_scaffold"
        if not _all_beats:
            _all_beats = derive_beat_scaffold(
                treatment or {},
                total_scenes=int(total_scenes),
                act_bounds=bounds,
                retention_blocks=list(contract.retention_blocks) if contract is not None else None,
                ledger=_extract_active_ledger(treatment or {}, blueprint_contract),
            )
            logger.warning("range_beats_derived_scaffold scenes=%s-%s", start_scene, end_scene)
        _range_beats = beats_for_range(_all_beats, start_scene, end_scene)
        _beats_by_number = {b.scene_number: b for b in _range_beats}

        scene_duration = _determine_scene_duration(_act_for(start_scene), duration_mode)
        blueprint_block = ""
        transition_contract_block = ""
        dialogue_contract_block = ""
        act_retention_lines = ""
        if contract is not None:
            dlg_cfg = contract.screenwriter_config.dialogue_calibration
            spoken_allowed = dlg_cfg.spoken_dialogue_allowed
            wps_min = dlg_cfg.wps_min
            wps_max = dlg_cfg.wps_max
            subtext_ratio = dlg_cfg.subtext_ratio
            max_words = 0 if not spoken_allowed else max(4, int(round(scene_duration * wps_max)))
            from backend.app.domain.blueprint_domains import phase_blueprint_block

            _manifest = getattr(contract, "blueprint_manifest", None)
            _manifest = _manifest if isinstance(_manifest, dict) else {}
            _db_block = str(_manifest.get("prompt_block") or "").strip()
            if _manifest and not _db_block:
                raise RuntimeError(
                    "Selected screenwriter blueprint has no prompt_block; "
                    "refusing to generate scenes without the selected blueprint."
                )
            if _db_block:
                blueprint_block = f"\n[MASTER BLUEPRINT (ACTIVE DB)]\n{phase_blueprint_block(_manifest, phase='act')}\n"
            _range_blocks = [
                b for b in contract.retention_blocks
                if b.enabled and (b.act_number in act_numbers or start_scene <= b.scene_anchor <= end_scene)
            ]
            if _range_blocks:
                act_retention_lines = "\n[CREATOR RETENTION SEQUENCER TARGETS FOR THIS RANGE]\n" + "\n".join(
                    f"- Scene {b.scene_anchor} (order #{b.order_index + 1}, {b.hook_type}): {b.mechanic}"
                    for b in _range_blocks
                )
            tr = contract.transition_rules
            transition_contract_block = (
                f"\n[INTER-SCENE TRANSITION GRAMMAR]\n"
                f"Primary: {tr.primary_transition} (J-Cut lead {tr.j_cut_offset_sec}s) | "
                f"Secondary: {tr.secondary_transition} (L-Cut carry {tr.l_cut_offset_sec}s)\n"
                f"Match Cut Policy: {tr.match_cut_policy}\n"
                f"Dialogue Carry-Over: {tr.dialogue_carry_over} | Recurring Motif: {tr.recurring_motif_mandate}\n"
            )
            directives_str = " | ".join(dlg_cfg.directives)
            if not dlg_cfg.spoken_dialogue_allowed:
                dialogue_contract_block = (
                    "\n[NON-VERBAL PANTOMIME MANDATE]\n"
                    "spoken_dialogue_allowed=FALSE (0.0 WPS). Emit ZERO spoken words; write expressive [SFX: ...] or [VOCALIZATION: ...] cues only.\n"
                    f"Directives: {directives_str}\n"
                )
            else:
                dialogue_contract_block = (
                    f"\n[DIALOGUE & SUBTEXT ENVELOPE]\n"
                    f"Target WPS: {wps_min:.1f}-{wps_max:.1f} | Max Spoken Words per Scene: {max_words}w | "
                    f"Subtext Ratio: {subtext_ratio:.0%} | Tone Shift: {contract.user_overrides.tone_shift:+.2f}\n"
                    f"Directives: {directives_str}\n"
                )
        else:
            spoken_allowed = True
            wps_min = 2.0
            wps_max = 2.8
            subtext_ratio = 0.70
            max_words = 14 if scene_duration <= 5.0 else 28

        if isinstance(project_context, dict):
            rag_style_code = (
                project_context.get("master_style_code")
                or project_context.get("target_style_code")
                or project_context.get("style_code")
                or ""
            )
        elif project_context:
            rag_style_code = getattr(project_context, "master_style_code", "") or ""
        else:
            rag_style_code = treatment.get("style_code") or ""
        if contract is not None:
            rag_style_code = contract.director_matrix_defaults.default_style_code or rag_style_code
        CHUNK_SIZE = 6
        chunks: list[tuple[int, int]] = []
        _curr = start_scene
        while _curr <= end_scene:
            _next = min(_curr + CHUNK_SIZE - 1, end_scene)
            chunks.append((_curr, _next))
            _curr = _next + 1

        _initial_prior_mech: dict[int, list[str]] = {
            int(k): [str(x) for x in (v or [])]
            for k, v in (prior_scene_mechanics or {}).items()
        }
        _initial_prior_loc: dict[int, str] = {
            int(k): str(v or "")
            for k, v in (prior_scene_locations or {}).items()
            if str(v or "").strip()
        }
        all_generated_scenes: list[dict[str, Any]] = []
        _chunk_diagnostics: list[dict[str, Any]] = []
        _chunk_summaries: list[str] = []
        recent_scenes_handover: list[dict[str, Any]] = []

        for chunk_idx, (c_start, c_end) in enumerate(chunks):
            chunk_act = _act_for(c_start)
            chunk_duration = _determine_scene_duration(chunk_act, duration_mode)
            chunk_max_words = max_words
            if contract is not None and spoken_allowed:
                chunk_max_words = max(4, int(round(chunk_duration * wps_max)))
            cast_str, char_names = self._format_cast_continuity_context(
                project_context=project_context,
                characters=characters,
                act_number=chunk_act,
                total_acts=num_acts,
            )
            fallback_character = char_names[0] if char_names else "Protagonist"

            cold_open_instruction = ""
            if cold_open_range is not None and not (cold_open_range[1] < c_start or cold_open_range[0] > c_end):
                if contract is not None:
                    co = contract.screenwriter_config.cold_open
                    co_start, co_end = int(co.scene_range[0]), int(co.scene_range[1])
                    if co.mode == "extended_spectacle_180s":
                        cold_open_instruction = f"""
EXTENDED VISUAL SPECTACLE COLD OPEN ({co.duration_seconds:.0f}s | Scenes {co_start} to {co_end}):
- Scenes {max(co_start, c_start)} through {min(co_end, c_end)} MUST focus exclusively on high-impact visual spectacle, environmental scale, and sensory awe.
- STRICT SEPARATION RULE: {co.separation_rule}
- Linear dramatic escalation begins AFTER Scene {co_end}.
"""
                    else:
                        cold_open_instruction = f"""
COLD OPEN ARCHITECTURE ({co.mode} | {co.duration_seconds:.0f}s | Scenes {co_start} to {co_end}):
- STRICT SEPARATION RULE: {co.separation_rule}
- Scene {co_end + 1} onwards initiates/resumes linear Act progression.
"""
                else:
                    cold_open_instruction = """
COLD OPEN (30-SECOND VISUAL HOOK MONTAGE) MANDATE:
Scenes in the cold-open range MUST serve as a high-velocity 30-second Cold Open hook montage teasing peak conflict before transitioning to the linear timeline:
- Scene 1 (0-10s): In-Media-Res Shock Hook + Hero Prop Reveal
- Scene 2 (10-20s): Escalating Kinetic Obstacle + Main Threat/Rival
- Scene 3 (20-30s): Peak Climax Preview + Time-Cut Transition to Scene 04
- Scene 4 onwards: Linear narrative starts (Ordinary World Setup).
"""

            ledger_block = _build_ledger_prompt_block(
                ledger=_extract_active_ledger(treatment or {}, blueprint_contract),
                act_number=chunk_act,
                chunk_start=c_start,
                chunk_end=c_end,
                num_acts=num_acts,
            )
            _prior_mech = dict(_initial_prior_mech)
            for _prev_sc in all_generated_scenes:
                _m = _prev_sc.get("scene_metadata") or {}
                _labs = _m.get("retention_mechanisms") if isinstance(_m, dict) else None
                if _labs:
                    _prior_mech[int(_prev_sc.get("scene_number") or 0)] = [str(x) for x in _labs]
            _prior_loc = dict(_initial_prior_loc)
            for _prev_sc2 in all_generated_scenes:
                _loc2 = _slugline_location(str(_prev_sc2.get("slugline") or ""))
                if _loc2:
                    _prior_loc[int(_prev_sc2.get("scene_number") or 0)] = _loc2
            anti_rep_block = _build_anti_repetition_block(
                prior_mechanics=_prior_mech, prior_locations=_prior_loc, chunk_start=c_start,
            )

            handover_str = ""
            if recent_scenes_handover:
                _hand = recent_scenes_handover[-3:]
                handover_lines = [f"Direct Narrative Handover from previous scenes (Scenes {c_start - len(_hand)} to {c_start - 1}):"]
                for h_sc in _hand:
                    handover_lines.append(
                        f"- Scene {h_sc.get('scene_number')}: {h_sc.get('slugline')} | Goal: {h_sc.get('narrative_goal')} | Dialogue: '{h_sc.get('dialogue', '')}'"
                    )
                handover_str = "\n".join(handover_lines)

            from backend.app.domain.dramatic_integrity import build_continuity_ledger, render_continuity_ledger

            _chunk_beats = beats_for_range(_range_beats, c_start, c_end)
            _beats_block = render_beats_for_chunk(_chunk_beats)
            _ledger_render = render_continuity_ledger(
                build_continuity_ledger(all_generated_scenes, treatment=treatment, beats=_range_beats)
            )
            _locks_block = _build_state_lock_block(
                prior_beats=[b for b in _all_beats if b.scene_number < c_start],
                prior_scenes=list(all_generated_scenes),
                chunk_beats=_chunk_beats,
                chunk_start=c_start,
            )
            _beat_lines = "\n".join(
                f"- Scene {b.scene_number} beat: {b.narrative_goal} | Objective: {b.dramatic_objective} | Conflict: {b.conflict}"
                for b in _chunk_beats
            )
            dialogue_rule_line = (
                "- NON-VERBAL MODE: Emit ZERO spoken words. Provide vivid [SFX: ...] or [VOCALIZATION: ...] physical/audio cues only."
                if not spoken_allowed
                else f"- Spoken dialogue line MUST be strictly between 1 and {chunk_max_words} words ({wps_min:.1f}-{wps_max:.1f} WPS)."
            )
            _second_char = char_names[1] if len(char_names) > 1 else "Second Character"
            prompt = f"""You are Polya AI — Master Hollywood Screenwriter.
Write scenes for Scene {start_scene} to Scene {end_scene} of {total_scenes} total scenes in an ongoing cinematic feature film (Acts overlapped: {act_numbers}).

Title: {treatment.get('title', 'Cinema Feature')}
Logline: {treatment.get('logline', '')}
Theme: {treatment.get('theme', '')}
Visual Style: {rag_style_code or 'Default'}
Structure: {st_type}
Scene Range: Scene {c_start} to Scene {c_end} of {total_scenes} total scenes.
Target Scene Duration: {chunk_duration} seconds per scene.

Active Cast Ensemble & Act Continuity (preserve each speaker's Voice DNA cadence and active #State wear/wardrobe):
{cast_str}
{cold_open_instruction}{blueprint_block}{_beats_block}
Scene beats for this chunk (follow each beat exactly):
{_beat_lines}
{_ledger_render}
{_locks_block}{act_retention_lines}{transition_contract_block}{dialogue_contract_block}{ledger_block}{anti_rep_block}
PERSISTENT CONTEXT FROM PREVIOUS SCENES:
{previous_scenes_tail}

{handover_str}
"""
            prompt += f"""
ASSIGNMENT:
Write exactly {c_end - c_start + 1} scenes: Scene {c_start} to Scene {c_end} of {total_scenes} total scenes.
For each scene provide:
- scene_number (integer from {c_start} to {c_end})
- slugline (standard uppercase screenplay slugline, e.g. 'EXT. LOCATION - TIME')
- narrative_goal (STAGED present-tense action in one sentence: a named character ATTEMPTS a concrete action against a concrete obstacle and the situation CHANGES by scene end; follow the SCENE BEAT SHEET / scene beats above for this scene; NEVER describe wardrobe, costume, or appearance)
- action_lines (2-4 short present-tense staged action beats)
- retention_mechanisms (list of mechanic ids; NEVER repeat the same mechanic in scenes within 3 scenes of each other)
- plant_phrases (literal object phrases copied VERBATIM from the ACTIVE PLANT-AND-PAYOFF LEDGER block above)
- payoff_action (literal payoff action in the payoff window, else "")
- speaking_character (name from active cast, or 'None')
- dialogue (pacing-calibrated spoken line, or [SFX: ...] cue)
- dialogue_lines (REQUIRED when two or more characters speak: list of {{"speaker": name, "line": spoken line}} exchanges, MINIMUM 3 lines alternating speakers)
- transition_intent (J_CUT / L_CUT / MATCH_CUT / HARD_CUT + bridge)
- visual_motif_cue (recurring prop/sensory motif anchor if applicable)

BLUEPRINT FIDELITY: Follow the [MASTER BLUEPRINT (ACTIVE DB)] block above in full — it is the sole dramaturgy source for this generation.
- Scene target duration: {chunk_duration}s.
{dialogue_rule_line}

Return valid JSON in this exact structure:
{{
  "act_summary": "2-3 sentences summarizing the major events and ending situation of this chunk",
  "scenes": [
    {{
      "scene_number": {c_start},
      "slugline": "EXT. LOCATION - TIME",
      "narrative_goal": "Dramatic goal featuring character action",
      "retention_mechanisms": ["pattern_interrupt"],
      "plant_phrases": ["literal plant object phrase"],
      "payoff_action": "",
      "speaking_character": "{fallback_character}",
      "dialogue": "{'[SFX: Physical pantomime foley]' if not spoken_allowed else 'First exchange line'}",
      "dialogue_lines": [{{"speaker": "{fallback_character}", "line": "opening line with subtext"}}, {{"speaker": "{_second_char}", "line": "reacting line that changes power or knowledge"}}],
      "action_lines": ["staged action beat one", "obstacle intervenes", "counter-move changes the scene"],
      "transition_intent": "J_CUT -1.2s ambient pre-lap",
      "visual_motif_cue": "Recurring prop/motif cue"
    }}
  ]
}}"""
            messages = [
                {"role": "system", "content": SCREENWRITER_BLUEPRINT_SYSTEM_PROMPT},
                {"role": "user", "content": prompt},
            ]
            scenes_dict: dict[int, dict[str, Any]] = {}
            missing_scenes = list(range(c_start, c_end + 1))
            for attempt in range(2):
                try:
                    chunk_res = await self._call_llm(messages, retry_on_parse_error=True, phase="scene")
                except Exception as exc:
                    raise RuntimeError(
                        f"Polya AI Screenwriter: Generation failed for scene range chunk (Scenes {c_start}-{c_end} of {total_scenes} total scenes) "
                        f"due to LLM error: {exc}. Strict LLM Mode prevented mock data fallback."
                    ) from exc
                if isinstance(chunk_res, dict) and isinstance(chunk_res.get("scenes"), list):
                    if chunk_res.get("act_summary"):
                        _cs = str(chunk_res["act_summary"]).strip()
                        if _cs and _cs not in _chunk_summaries:
                            _chunk_summaries.append(_cs)
                    scenes_dict.update(
                        _parse_chunk_scenes(
                            chunk_res.get("scenes"),
                            chunk_start=c_start,
                            chunk_end=c_end,
                            act_number=chunk_act,
                            fallback_character=fallback_character,
                        )
                    )
                missing_scenes = [num for num in range(c_start, c_end + 1) if num not in scenes_dict]
                if not missing_scenes:
                    break
                if attempt == 0:
                    logger.warning(
                        "range_chunk_repair_retry scenes=%d-%d missing=%s", c_start, c_end, missing_scenes,
                    )
                    retry_prompt = prompt + (
                        f"\n\nREPAIR RETRY: the previous response was missing scene(s) {missing_scenes} "
                        f"for Scene {c_start} to Scene {c_end} of {total_scenes} total scenes. "
                        "Return valid JSON in the exact same structure as above, with a \"scenes\" list "
                        f"containing ONLY the missing scene(s) {missing_scenes}. "
                        f"scene_number values must be exactly {missing_scenes}. "
                        "Do not repeat scenes that were already returned."
                    )
                    messages = [messages[0], {"role": "user", "content": retry_prompt}]
            if missing_scenes:
                raise RuntimeError(
                    f"Polya AI Screenwriter: scene range chunk (Scenes {c_start}-{c_end} of {total_scenes} total scenes) "
                    f"returned {len(scenes_dict)} of {c_end - c_start + 1} scenes after repair retry (missing {missing_scenes}). "
                    "Strict LLM Mode blocked incomplete output. Please retry this range."
                )
            chunk_scenes_output = [scenes_dict[num] for num in range(c_start, c_end + 1)]
            for _sc in chunk_scenes_output:
                _num = int(_sc.get("scene_number") or 0)
                _sc["act_number"] = _act_for(_num)
                _beat = _beats_by_number.get(_num)
                if _beat is not None:
                    _sc["scene_beat"] = _beat.model_dump(mode="json")
            _chunk_diagnostics.append(self._prompt_diagnostics("scene", prompt, contract, retry_count=chunk_idx))
            all_generated_scenes.extend(chunk_scenes_output)
            recent_scenes_handover = list(chunk_scenes_output)
            all_generated_scenes = _apply_deterministic_anti_repetition(
                all_generated_scenes, prior_mechanics=_initial_prior_mech
            )

        act_summary = " ".join(_chunk_summaries).strip()
        if not act_summary:
            act_summary = (
                f"Scenes {start_scene}-{end_scene} of {total_scenes} total scenes advance the narrative "
                f"through acts {act_numbers}."
            )
        return {
            "scenes": all_generated_scenes,
            "start_scene": start_scene,
            "end_scene": end_scene,
            "total_scenes": total_scenes,
            "scenes_count": len(all_generated_scenes),
            "act_numbers": act_numbers,
            "act_summary": act_summary,
            "used_fallback": False,
            "beat_sheet_source": _beat_sheet_source,
            "scene_beat_sheet": [b.model_dump(mode="json") for b in _range_beats],
            "prompt_diagnostics": _chunk_diagnostics,
            "model_provenance": dict(self.last_call_provenance),
            "diagnostics": {
                "chunks": [{"start_scene": s, "end_scene": e} for s, e in chunks],
                "prompt_diagnostics": _chunk_diagnostics,
                "model_provenance": dict(self.last_call_provenance),
                "beat_sheet_source": _beat_sheet_source,
                "act_numbers": act_numbers,
            },
        }

    async def run_full_production(
        self,
        treatment: dict[str, Any],
        project_context: ProjectNarrativeContext,
        **kwargs: Any,
    ) -> list[dict[str, Any]]:
        """Orchestrate act-by-act generation for the treatment's act count."""
        results = []
        world_state = {"titan_core_stone": "intact"}
        _contract = kwargs.get("blueprint_contract")
        _dist = getattr(getattr(_contract, "screenwriter_config", None), "freytag_act_distribution", None)
        _num_acts = len(_dist) if _dist else len(treatment.get("acts") or []) or 4

        for current_act in range(1, _num_acts + 1):
            # Pass current_act to the generation logic
            logger.info("Generating Act %d...", current_act)

            # This is where the actual generation happens (likely calling generate_act_scenes or similar)
            # Since I don't have the exact call site, I will assume a method exists or add a wrapper.
            # Assuming generate_act_scenes exists.

            act_result = await self.generate_act_scenes(
                act_number=current_act,
                total_scenes=treatment.get("total_scenes", 50),
                treatment=treatment,
                project_context=project_context,
                **kwargs
            )

            # Logic to update world_state (e.g. if Act 4 shatters the core)
            if current_act == 4:
                world_state["titan_core_stone"] = "shattered"

            results.append(act_result)

        logger.info("Act 5 complete, resolution finalized.")
        return results

    @staticmethod
    def _compute_dialogue_pacing_metrics(
        dialogue_text: str,
        max_seconds: float = 10.0,
        *,
        wps: float = 2.8,
        spoken_dialogue_allowed: bool = True,
    ) -> dict[str, Any]:
        """Deterministically compute spoken word count, syllables, duration, and pacing pass flags.

        ``wps`` defaults to the historical 2.8 words/sec; blueprint dialogue
        calibration (``wps_max``) threads through callers when configured.
        Non-verbal contracts (``spoken_dialogue_allowed=False``) allow zero
        spoken words.
        """
        safe_wps = float(wps) if isinstance(wps, (int, float)) and not isinstance(wps, bool) and float(wps) > 0 else 2.8
        safe_max_seconds = min(10.0, max_seconds) if max_seconds > 0 else 10.0
        max_allowed_words = 0 if not spoken_dialogue_allowed else max(1, int(safe_max_seconds * safe_wps))

        # Strip bracketed/parenthetical non-spoken cues like [NON-VERBAL], [SILENT], (beat)
        spoken_only = re.sub(r"\[[^\]]*\]|\([^)]*\)", " ", dialogue_text or "").strip()
        words = re.findall(r"[A-Za-z0-9]+(?:['’-][A-Za-z0-9]+)*", spoken_only)
        word_count = len(words)

        if word_count == 0:
            syllable_count = 0
            estimated_duration = 0.0
        else:
            syllable_count = 0
            for w in words:
                cleaned_w = re.sub(r"[^a-z]", "", w.lower())
                if not cleaned_w:
                    syllable_count += 1
                elif len(cleaned_w) <= 3:
                    syllable_count += 1
                else:
                    groups = re.findall(r"[aeiouy]+", cleaned_w)
                    syl = len(groups)
                    if cleaned_w.endswith("e") and not cleaned_w.endswith(("le", "ye", "ee")) and syl > 1:
                        syl -= 1
                    syllable_count += max(1, syl)
            estimated_duration = round(word_count / safe_wps, 2)

        passes_duration_limit = word_count <= max_allowed_words
        ratio = estimated_duration / safe_max_seconds if safe_max_seconds > 0 else 0.0
        if ratio > 0.75:
            transition_type = "J_CUT"
            audio_lead_seconds = 1.0
        elif ratio < 0.40:
            transition_type = "HARD_CUT"
            audio_lead_seconds = 0.0
        else:
            transition_type = "L_CUT"
            audio_lead_seconds = 0.5

        return {
            "word_count": word_count,
            "syllable_count": syllable_count,
            "estimated_duration_seconds": estimated_duration,
            "max_allowed_words": max_allowed_words,
            "max_seconds": safe_max_seconds,
            "passes_duration_limit": passes_duration_limit,
            "passes_5s_limit": passes_duration_limit,
            "transition_type": transition_type,
            "audio_lead_seconds": audio_lead_seconds,
        }

    def _finalize_dialogue_alternatives(
        self,
        raw_alternatives: Any,
        dialogue_text: str,
        max_seconds: float,
        style_family: str,
        trimmed_hint: str | None = None,
        *,
        wps: float = 2.8,
        spoken_dialogue_allowed: bool = True,
    ) -> list[dict[str, Any]]:
        """Build 3 voice/style-aware dialogue takes with deterministic wps metrics attached to every take."""
        specs = [
            ("subtext_cut", "Subtext-Heavy", "Implies tension beneath calm phrasing; withholds overt exposition."),
            ("urgent_clipped", "Urgent / Clipped", "Staccato rhythm stripped to essentials for kinetic pacing."),
            ("emotional_poetic", "Emotional / Poetic", f"Sensory cadence tailored to {style_family} atmosphere."),
        ]
        by_id: dict[str, dict[str, Any]] = {}
        raw_list = raw_alternatives if isinstance(raw_alternatives, list) else []
        for idx, item in enumerate(raw_list):
            if not isinstance(item, dict):
                continue
            dlg_val = str(item.get("dialogue") or item.get("text") or "").strip()
            if not dlg_val:
                continue
            raw_id = str(item.get("id") or "").strip().lower()
            target_id = raw_id if raw_id in {s[0] for s in specs} else specs[min(idx, len(specs) - 1)][0]
            if target_id not in by_id:
                by_id[target_id] = item

        # Deterministic compression helpers when LLM omits or times out
        words = re.findall(r"\S+", re.sub(r"\[[^\]]*\]|\([^)]*\)", " ", dialogue_text or "").strip())
        safe_wps = float(wps) if isinstance(wps, (int, float)) and not isinstance(wps, bool) and float(wps) > 0 else 2.8
        max_words = 0 if not spoken_dialogue_allowed else max(1, int((min(10.0, max_seconds) if max_seconds > 0 else 10.0) * safe_wps))
        trimmed_base = (trimmed_hint or "").strip() or " ".join(words[:max_words]).rstrip(",;:")
        clipped_fallback = " ".join(words[: max(1, min(len(words), max(3, max_words - 4)))]).rstrip(",;:")
        if clipped_fallback and clipped_fallback[-1] not in ".!?":
            clipped_fallback += "."
        subtext_fallback = (trimmed_base + ("" if trimmed_base.endswith((".", "!", "?")) else ".")) if trimmed_base else "[SFX: Heavy silence]"
        poetic_fallback = (
            " ".join(words[: max(1, min(len(words), max_words - 1))]).rstrip(",;:") + "..."
            if words
            else "[SFX: Quiet ambient breath in room tone]"
        )
        fallback_texts = {
            "subtext_cut": subtext_fallback,
            "urgent_clipped": clipped_fallback or subtext_fallback,
            "emotional_poetic": poetic_fallback,
        }
        if not spoken_dialogue_allowed:
            fallback_texts = {
                "subtext_cut": "[SFX: Heavy silence]",
                "urgent_clipped": "[SFX: Sharp prop impact and kinetic footstep surge]",
                "emotional_poetic": "[SFX: Quiet ambient breath in room tone]",
            }

        alternatives: list[dict[str, Any]] = []
        for take_id, default_label, default_note in specs:
            src = by_id.get(take_id, {})
            take_dialogue = str(src.get("dialogue") or src.get("text") or fallback_texts[take_id]).strip()
            det_alt = self._compute_dialogue_pacing_metrics(
                take_dialogue, max_seconds, wps=safe_wps, spoken_dialogue_allowed=spoken_dialogue_allowed
            )
            alternatives.append({
                "id": take_id,
                "label": str(src.get("label") or default_label).strip(),
                "style_note": str(src.get("style_note") or src.get("rationale") or default_note).strip(),
                "dialogue": take_dialogue,
                "word_count": det_alt["word_count"],
                "syllable_count": det_alt["syllable_count"],
                "estimated_duration_seconds": det_alt["estimated_duration_seconds"],
                "passes_duration_limit": det_alt["passes_duration_limit"],
                "max_allowed_words": det_alt["max_allowed_words"],
                "transition_type": det_alt["transition_type"],
                "audio_lead_seconds": det_alt["audio_lead_seconds"],
            })
        return alternatives

    async def calibrate_dialogue_pacing(
        self,
        dialogue_text: str,
        max_seconds: float = 10.0,
        character_name: str | None = None,
        context: str | None = None,
        style_code: str | None = None,
        voice_dna_profile: str | None = None,
        active_state: dict[str, Any] | str | None = None,
        *,
        dialogue_calibration: Any = None,
    ) -> dict[str, Any]:
        """Analyze acoustic syllable pacing, cut bridge, and 3 voice-aligned alternative spoken takes.
        Uses blueprint dialogue-calibration WPS when supplied (default 2.8 words/sec)
        deterministically across primary line & all alternatives.
        """
        _cal = dialogue_calibration if isinstance(dialogue_calibration, dict) else {}
        _wps_raw = _cal.get("wps_max") if isinstance(dialogue_calibration, dict) else getattr(dialogue_calibration, "wps_max", None)
        _spoken_raw = _cal.get("spoken_dialogue_allowed", True) if isinstance(dialogue_calibration, dict) else getattr(dialogue_calibration, "spoken_dialogue_allowed", True)
        eff_wps = float(_wps_raw) if isinstance(_wps_raw, (int, float)) and not isinstance(_wps_raw, bool) and float(_wps_raw) > 0 else 2.8
        eff_spoken = bool(_spoken_raw)
        det = self._compute_dialogue_pacing_metrics(
            dialogue_text, max_seconds, wps=eff_wps, spoken_dialogue_allowed=eff_spoken
        )
        safe_max_seconds = det["max_seconds"]
        max_allowed_words = det["max_allowed_words"]

        resolved_family = get_style_family(style_code or "")  # Screenwriter RAG removed.
        style_directive = STYLE_FAMILY_WRITING_DIRECTIVES.get(resolved_family, "")
        speaker_continuity = self._format_speaker_continuity_line(
            character_name=character_name,
            voice_dna_profile=voice_dna_profile,
            active_state=active_state,
        )

        # Attempt LLM analysis + 3 spoken alternatives
        prompt = (
            "You are the Polya AI Hollywood Dialogue & Sound Continuity Director. "
            "Analyze the spoken line for acoustic pacing and sound bridge, AND write 3 distinct spoken rewrites under max_allowed_words honoring the speaker's Voice DNA and active physical/emotional State.\n\n"
            f"CHARACTER: {character_name or 'Unspecified'}\n"
            f"DIALOGUE LINE: \"{dialogue_text}\"\n"
            f"MAX DURATION TARGET: {safe_max_seconds:.1f} seconds (max {max_allowed_words} words @ {eff_wps:g} wps)\n"
            f"{'NON-VERBAL BLUEPRINT LOCK: spoken dialogue is FORBIDDEN — every alternative MUST be an [SFX: ...] or [VOCALIZATION: ...] cue with zero spoken words.' if not eff_spoken else ''}\n"
            f"STYLE: {style_code or 'Default'} ({resolved_family}) — {style_directive}\n"
            f"SCENE CONTEXT: {context or 'Standard dramatic pacing'}\n"
        )
        if speaker_continuity:
            prompt += f"\n[SPEAKER VOICE DNA & ACTIVE STATE]\n{speaker_continuity}\n"
        # (Screenwriter RAG block removed.)
        prompt += (
            "\nReturn ONLY a JSON object matching this exact schema (each alternative MUST be strictly <= max_allowed_words words):\n"
            "{\n"
            '  "word_count": <int>,\n'
            '  "syllable_count": <int>,\n'
            '  "estimated_duration_seconds": <float>,\n'
            '  "passes_duration_limit": <bool>,\n'
            '  "transition_type": "J_CUT" | "L_CUT" | "HARD_CUT",\n'
            '  "audio_lead_seconds": <float>,\n'
            '  "analysis": "<1-2 sentence directorial acoustic analysis>",\n'
            '  "trimmed_suggestion": "<optional tighter subtext-rich line under max_allowed_words, else null>",\n'
            '  "alternatives": [\n'
            '    {"id": "subtext_cut", "label": "Subtext-Heavy", "style_note": "<1 sentence why>", "dialogue": "<spoken line <= max_allowed_words>"},\n'
            '    {"id": "urgent_clipped", "label": "Urgent / Clipped", "style_note": "<1 sentence why>", "dialogue": "<spoken line <= max_allowed_words>"},\n'
            '    {"id": "emotional_poetic", "label": "Emotional / Poetic", "style_note": "<1 sentence why>", "dialogue": "<spoken line <= max_allowed_words>"}\n'
            "  ]\n"
            "}\n"
        )

        try:
            messages = [
                {"role": "system", "content": "You are an acoustic dialogue consultant and Polya AI sound director."},
                {"role": "user", "content": prompt},
            ]
            raw_resp = await asyncio.wait_for(
                self._call_llm(messages=messages),
                timeout=10.0,
            )
            parsed = raw_resp if isinstance(raw_resp, dict) else self._clean_and_parse_json(str(raw_resp))
            if isinstance(parsed, dict) and ("analysis" in parsed or "estimated_duration_seconds" in parsed):
                llm_lead = parsed.get("audio_lead_seconds")
                lead_val = float(llm_lead) if isinstance(llm_lead, (int, float)) else det["audio_lead_seconds"]
                alternatives = self._finalize_dialogue_alternatives(
                    parsed.get("alternatives"),
                    dialogue_text=dialogue_text,
                    max_seconds=safe_max_seconds,
                    style_family=resolved_family,
                    trimmed_hint=parsed.get("trimmed_suggestion"),
                    wps=eff_wps,
                    spoken_dialogue_allowed=eff_spoken,
                )
                return {
                    "word_count": det["word_count"],
                    "syllable_count": det["syllable_count"],
                    "estimated_duration_seconds": det["estimated_duration_seconds"],
                    "passes_duration_limit": det["passes_duration_limit"],
                    "passes_5s_limit": det["passes_5s_limit"],
                    "max_allowed_words": det["max_allowed_words"],
                    "max_seconds": safe_max_seconds,
                    "transition_type": det["transition_type"],
                    "audio_lead_seconds": lead_val,
                    "analysis": parsed.get("analysis") or "LLM-verified acoustic pacing.",
                    "trimmed_suggestion": parsed.get("trimmed_suggestion"),
                    "alternatives": alternatives,
                    "source": "llm",
                }
        except Exception as exc:
            logger.warning("llm_dialogue_calibration_fallback: %s. Using deterministic word_count / %.1fs fallback", exc, eff_wps)

        # Deterministic fallback calculation at the effective blueprint WPS.
        fallback_alts = self._finalize_dialogue_alternatives(
            None,
            dialogue_text=dialogue_text,
            max_seconds=safe_max_seconds,
            style_family=resolved_family,
            wps=eff_wps,
            spoken_dialogue_allowed=eff_spoken,
        )
        return {
            "word_count": det["word_count"],
            "syllable_count": det["syllable_count"],
            "estimated_duration_seconds": det["estimated_duration_seconds"],
            "passes_duration_limit": det["passes_duration_limit"],
            "passes_5s_limit": det["passes_5s_limit"],
            "max_allowed_words": det["max_allowed_words"],
            "max_seconds": safe_max_seconds,
            "transition_type": det["transition_type"],
            "audio_lead_seconds": det["audio_lead_seconds"],
            "analysis": (
                f"Deterministic pacing calculation ({det['word_count']} words @ {eff_wps:g} words/sec = {det['estimated_duration_seconds']}s). "
                f"{'Adheres to limit.' if det['passes_duration_limit'] else f'Exceeds {safe_max_seconds}s limit; consider trimming.'}"
            ),
            "trimmed_suggestion": fallback_alts[0]["dialogue"] if not det["passes_duration_limit"] else None,
            "alternatives": fallback_alts,
            "source": "deterministic_fallback",
        }

    def _finalize_polish_options(
        self,
        raw_options: Any,
        slugline: str,
        narrative_goal: str,
        dialogue: str | None,
        camera_code: str,
        lighting_code: str,
        style_family: str,
    ) -> list[dict[str, Any]]:
        """Normalize 3 selectable Polish Takes and attach deterministic pacing metrics to every take."""
        valid_cuts = {"J_CUT", "L_CUT", "HARD_CUT"}
        specs = [
            (
                "subtext_heavy",
                "Subtext-Heavy",
                "Highlights unspoken psychological tension beneath minimal gestures.",
                "#Cam 02",
                "#Light 03",
                "L_CUT",
            ),
            (
                "visceral_kinetic",
                "Visceral / Kinetic",
                "Pushes dynamic camera energy, tactile impact, and prop/environment urgency.",
                "#Cam 07",
                "#Light 01",
                "J_CUT",
            ),
            (
                "minimalist_poetic",
                "Minimalist / Poetic",
                f"Distills framing and stillness tailored to {style_family} atmosphere.",
                "#Cam 13",
                "#Light 04",
                "HARD_CUT",
            ),
        ]
        by_id: dict[str, dict[str, Any]] = {}
        if isinstance(raw_options, list):
            for idx, item in enumerate(raw_options):
                if not isinstance(item, dict) or not item.get("narrative_goal"):
                    continue
                tid = str(item.get("take_id") or "").strip().lower()
                resolved_id = tid if tid in {s[0] for s in specs} else specs[min(idx, len(specs) - 1)][0]
                if resolved_id not in by_id:
                    by_id[resolved_id] = item

        parsed_slug = parse_structured_slugline(slugline)
        if parsed_slug["setting"] and parsed_slug["location"]:
            base_slug = parsed_slug["normalized"]
        else:
            loc_fb = (parsed_slug["location"] or slugline).strip().upper()
            tod_fb = parsed_slug["time_of_day"] or "CONTINUOUS"
            base_slug = f"INT./EXT. {loc_fb} - {tod_fb}"
        base_goal = narrative_goal.strip().rstrip(".")

        options: list[dict[str, Any]] = []
        for idx, (take_id, default_label, default_rat, default_cam, default_light, default_cut) in enumerate(specs):
            src = by_id.get(take_id, {})
            if take_id == "subtext_heavy":
                fb_goal = f"{base_goal}. Charged silence and guarded eye-line reveal unspoken stakes beneath the surface."
                fb_dlg = dialogue or "[SFX: Measured breathing across tense room tone]"
            elif take_id == "visceral_kinetic":
                fb_goal = f"{base_goal}. Kinetic forward push compresses space and forces an immediate reactive turn."
                fb_dlg = dialogue or "[SFX: Sharp prop impact and kinetic footstep surge]"
            else:
                fb_goal = f"{base_goal}. Stark visual framing isolates emotional shift with restrained behavioral detail."
                fb_dlg = dialogue or "[SFX: Distant ambient sustain before decisive stillness]"

            t_dlg = str(src.get("dialogue") if src.get("dialogue") is not None else fb_dlg).strip()
            t_cut = str(src.get("transition_type") or default_cut).strip().upper()
            if t_cut not in valid_cuts:
                t_cut = default_cut
            t_cam = str(src.get("camera_code") or (default_cam if camera_code == "#Cam 01" or idx > 0 else camera_code)).strip()
            t_light = str(src.get("lighting_code") or (default_light if lighting_code == "#Light 01" or idx > 0 else lighting_code)).strip()
            t_slug = str(src.get("slugline") or base_slug).strip()
            t_goal = str(src.get("narrative_goal") or fb_goal).strip()
            t_notes = str(src.get("director_notes") or f"{default_label} polish aligns {t_cam}/{t_light} optics with {t_cut} rhythm.").strip()
            t_rat = str(src.get("angle_rationale") or default_rat).strip()

            det_take = self._compute_dialogue_pacing_metrics(t_dlg, 10.0)
            options.append({
                "take_id": take_id,
                "label": str(src.get("label") or default_label).strip(),
                "angle_rationale": t_rat,
                "slugline": t_slug,
                "narrative_goal": t_goal,
                "dialogue": t_dlg,
                "camera_code": t_cam,
                "lighting_code": t_light,
                "transition_type": t_cut,
                "director_notes": t_notes,
                "word_count": det_take["word_count"],
                "estimated_duration_seconds": det_take["estimated_duration_seconds"],
                "passes_duration_limit": det_take["passes_duration_limit"],
            })
        return options

    async def polish_scene_director_cut(
        self,
        scene_number: int,
        slugline: str,
        narrative_goal: str,
        dialogue: str | None = None,
        style_code: str = "#Style 01",
        camera_code: str = "#Cam 01",
        lighting_code: str = "#Light 01",
        project_context: ProjectNarrativeContext | dict[str, Any] | None = None,
        voice_dna_profile: str | None = None,
        active_state: dict[str, Any] | str | None = None,
        adjacent_scenes: dict[str, Any] | None = None,
        act_number: int | None = None,
        speaking_character: str | None = None,
        cinematic_techniques: list[str] | None = None,
    ) -> dict[str, Any]:
        """Polya AI Director Polish: 3 selectable creative takes + backward-compatible suggestions. RAG removed: context comes from the project/blueprint only."""
        sw_scene_block = ""
        sw_dlg_block = ""
        dir_block = ""
        style_family = get_style_family(style_code)
        style_directive = STYLE_FAMILY_WRITING_DIRECTIVES.get(style_family, "")

        continuity_sections: list[str] = []
        if isinstance(project_context, ProjectNarrativeContext):
            continuity_sections.append(
                f"Project: {project_context.title} ({project_context.genre_tone}) | Style Family: {style_family} ({style_directive})\n"
                f"Premise: {project_context.synopsis[:220]}"
            )
            cast_block, _ = self._format_cast_continuity_context(
                project_context=project_context,
                act_number=act_number,
                speaking_character=speaking_character,
            )
            continuity_sections.append(f"Cast Continuity:\n{cast_block}")
        elif isinstance(project_context, dict) and project_context:
            p_title = project_context.get("title") or "Production"
            p_genre = project_context.get("genre_tone") or project_context.get("genre") or ""
            p_syn = str(project_context.get("synopsis") or "")[:220]
            continuity_sections.append(
                f"Project: {p_title} ({p_genre}) | Style Family: {style_family} ({style_directive})"
                + (f"\nPremise: {p_syn}" if p_syn else "")
            )
            if project_context.get("cast_characters"):
                cast_block, _ = self._format_cast_continuity_context(
                    project_context=project_context,
                    act_number=act_number,
                    speaking_character=speaking_character,
                )
                continuity_sections.append(f"Cast Continuity:\n{cast_block}")

        speaker_line = self._format_speaker_continuity_line(
            character_name=speaking_character,
            voice_dna_profile=voice_dna_profile,
            active_state=active_state,
        )
        if speaker_line:
            continuity_sections.append(speaker_line)

        if adjacent_scenes:
            adj_lines: list[str] = []
            prev_sc = adjacent_scenes.get("prev")
            next_sc = adjacent_scenes.get("next")
            if isinstance(prev_sc, dict):
                adj_lines.append(
                    f"Previous Scene #{prev_sc.get('scene_number')}: {prev_sc.get('slugline')} — {prev_sc.get('narrative_goal', '')[:120]}"
                )
            if isinstance(next_sc, dict):
                adj_lines.append(
                    f"Next Scene #{next_sc.get('scene_number')}: {next_sc.get('slugline')} — {next_sc.get('narrative_goal', '')[:120]}"
                )
            if adj_lines:
                continuity_sections.append("Adjacent Scene Beats:\n" + "\n".join(adj_lines))

        prompt = (
            "You are the Polya AI Hollywood Executive Director & Master Screenwriter. "
            "Produce 3 genuinely distinct creative polish takes for this scene (subtext_heavy, visceral_kinetic, minimalist_poetic), "
            "elevating value shift, Voice DNA fidelity, optical staging (#Cam 01-34, #Light 01-14), and audio bridge cuts.\n\n"
            f"SCENE NUMBER: {scene_number}{f' (Act {act_number})' if act_number else ''}\n"
            f"CURRENT SLUGLINE: {slugline}\n"
            f"CURRENT NARRATIVE GOAL: {narrative_goal}\n"
            f"CURRENT DIALOGUE: {dialogue or 'None / Visual Staging'}\n"
            f"CURRENT CAMERA: {camera_code}\n"
            f"CURRENT LIGHTING: {lighting_code}\n"
            f"STYLE CODE: {style_code} (Family: {style_family})\n\n"
        )
        if continuity_sections:
            prompt += "[PROJECT & SCENE CONTINUITY]\n" + "\n".join(continuity_sections) + "\n\n"
        if sw_scene_block or sw_dlg_block:
            prompt += "[SCREENWRITER CRAFT & SUBTEXT]\n"
            if sw_scene_block:
                prompt += f"{sw_scene_block}\n"
            if sw_dlg_block:
                prompt += f"{sw_dlg_block}\n\n"
        if dir_block:
            prompt += f"[DIRECTOR VISUAL GRAMMAR]\n{dir_block}\n\n"

        prompt += (
            "INSTRUCTIONS:\n"
            "1. Output 3 selectable creative takes in 'options':\n"
            "   - take_id='subtext_heavy' (Label: 'Subtext-Heavy')\n"
            "   - take_id='visceral_kinetic' (Label: 'Visceral / Kinetic')\n"
            "   - take_id='minimalist_poetic' (Label: 'Minimalist / Poetic')\n"
            "2. Keep each dialogue strictly under 28 spoken words (10s @ 2.8 wps) honoring speaker Voice DNA (or atmospheric [SFX: ...] if non-verbal).\n"
            "3. Assign authentic #Cam 01-#Cam 34, #Light 01-#Light 14, and transition_type ('J_CUT' | 'L_CUT' | 'HARD_CUT') per take.\n\n"
            "Return ONLY a JSON object matching:\n"
            "{\n"
            '  "options": [\n'
            "    {\n"
            '      "take_id": "subtext_heavy",\n'
            '      "label": "Subtext-Heavy",\n'
            '      "angle_rationale": "<1 sentence focus>",\n'
            '      "slugline": "<polished slugline>",\n'
            '      "narrative_goal": "<elevated goal>",\n'
            '      "dialogue": "<calibrated line or [SFX: ...]>",\n'
            '      "camera_code": "#Cam 02",\n'
            '      "lighting_code": "#Light 03",\n'
            '      "transition_type": "L_CUT",\n'
            '      "director_notes": "<2 sentence artistic rationale>"\n'
            "    }\n"
            "  ]\n"
            "}\n"
        )

        try:
            messages = [
                {
                    "role": "system",
                    "content": "You are an award-winning cinematic director and Polya AI screenwriting maestro.",
                },
                {"role": "user", "content": prompt},
            ]
            parsed = await asyncio.wait_for(
                self._call_llm(messages, retry_on_parse_error=True),
                timeout=14.0,
            )
            if isinstance(parsed, dict) and (isinstance(parsed.get("options"), list) or parsed.get("narrative_goal")):
                raw_opts = parsed.get("options")
                if not isinstance(raw_opts, list) and parsed.get("narrative_goal"):
                    raw_opts = [{
                        "take_id": "subtext_heavy",
                        "slugline": parsed.get("slugline", slugline),
                        "narrative_goal": parsed.get("narrative_goal", narrative_goal),
                        "dialogue": parsed.get("dialogue", dialogue),
                        "camera_code": parsed.get("camera_code", camera_code),
                        "lighting_code": parsed.get("lighting_code", lighting_code),
                        "transition_type": parsed.get("transition_type", "L_CUT"),
                        "director_notes": parsed.get("director_notes", "Director polish elevates dramatic stakes and visual clarity."),
                    }]
                options = self._finalize_polish_options(
                    raw_opts,
                    slugline=slugline,
                    narrative_goal=narrative_goal,
                    dialogue=dialogue,
                    camera_code=camera_code,
                    lighting_code=lighting_code,
                    style_family=style_family,
                )
                primary = options[0]
                return {
                    "slugline": primary["slugline"],
                    "narrative_goal": primary["narrative_goal"],
                    "dialogue": primary["dialogue"],
                    "camera_code": primary["camera_code"],
                    "lighting_code": primary["lighting_code"],
                    "transition_type": primary["transition_type"],
                    "director_notes": primary["director_notes"],
                    "options": options,
                }
        except Exception as exc:
            logger.warning("llm_director_polish_procedural_fallback: %s", exc)

        options = self._finalize_polish_options(
            None,
            slugline=slugline,
            narrative_goal=narrative_goal,
            dialogue=dialogue,
            camera_code=camera_code,
            lighting_code=lighting_code,
            style_family=style_family,
        )
        primary = options[0]
        return {
            "slugline": primary["slugline"],
            "narrative_goal": primary["narrative_goal"],
            "dialogue": primary["dialogue"],
            "camera_code": primary["camera_code"],
            "lighting_code": primary["lighting_code"],
            "transition_type": primary["transition_type"],
            "director_notes": primary["director_notes"],
            "options": options,
        }

    # ==========================================================================
    # Dual-Brain Shot Coverage Planner (Screenwriter 8766 + Director 8765)
    # ==========================================================================


    async def plan_scene_shot_split(
        self,
        scene_number: int,
        slugline: str,
        narrative_goal: str,
        dialogue: str | None = None,
        target_duration: float = 10.0,
        coverage_style: str = "classic_coverage",
        style_code: str = "#Style 01",
        act_number: int = 1,
        voice_dna_profile: str | None = None,
        active_state: dict[str, Any] | str | None = None,
        speaking_character: str | None = None,
        cinematic_techniques: list[str] | None = None,
        scene_metadata: dict[str, Any] | None = None,
    ) -> list[dict[str, Any]]:
        """STEP 2 shot split: master cinematography directive drives the split.

        Fast subtext dialogue triggers blocking/framing/angle/dynamic movement:
        when the LLM returns camera movement, it is honored; otherwise a
        deterministic dynamic default (#Cam 18 tracking) supplies movement.
        Shot count stays neutral (1 <=5s / 2 >5s); all contract fields preserved.
        """
        safe_target = round(min(10.0, max(1.0, float(target_duration or 10.0))), 1)
        # STEP 1 neutral split: coverage_style is a label only and never
        # forces shot count (legacy rapid_montage 3-shot / visceral_oner
        # 1-shot locks were removed). 1 shot <=5s, 2 shots >5s.
        _style = str(coverage_style or "classic_coverage").strip().lower()
        needed_shots = 1 if safe_target <= 5.0 else 2
        if needed_shots == 1:
            shot_durations = [safe_target]
        else:
            per = round(safe_target / 2, 1)
            shot_durations = [per, round(safe_target - per, 1)]

        parsed_shots: list[dict[str, Any]] | None = None
        try:
            _meta_line = format_scene_metadata_for_downstream(scene_metadata or {})
            _shot_caps = [max_words_for_shot(d) for d in shot_durations]
            prompt = (
                f"Decompose Scene #{scene_number} ({safe_target:.1f}s) into EXACTLY {needed_shots} shot(s). "
                f"Return JSON with key 'shots'; each shot: shot_number, duration_seconds {shot_durations}, "
                "camera_code, lens_code, comp_code, light_code, act_code, speed_code, dialogue, transition_type, time_segments. "
                "MASTER CINEMATOGRAPHY (STEP 2): fast subtext dialogue must trigger blocking shifts, reframing, "
                "angle changes, and DYNAMIC camera movement. Prefer tracking/pan/tilt/handheld codes over static locked shots; "
                "consecutive shots must vary camera code. "
                f"WPS WORD CAPS PER SHOT @2.8wps (hard limit, floor(duration*2.8)): {_shot_caps} words for durations {shot_durations}s. "
                "Each shot dialogue MUST be <= its cap; split the scene line across shots, never exceed one shot's cap. "
                f"Slugline: {slugline}. Goal: {narrative_goal}. Dialogue: {dialogue or ''}"
                + (f" SCENE_METADATA (canonical plants/payoffs must stay literally visible/in action in the relevant shot): {_meta_line}" if _meta_line else "")
            )
            res = await asyncio.wait_for(
                self._call_llm(
                    messages=[
                        {"role": "system", "content": POLYA_SCREENWRITER_SYSTEM_PROMPT},
                        {"role": "user", "content": prompt},
                    ],
                    retry_on_parse_error=False,
                ),
                timeout=12.0,
            )
            if isinstance(res, dict) and isinstance(res.get("shots"), list) and len(res["shots"]) > 0:
                parsed_shots = [x for x in res["shots"] if isinstance(x, dict)]
        except Exception as exc:
            logger.info("plan_scene_shot_split_neutral_fallback: %s", exc)

        raw_dlg = (dialogue or "").strip()
        # Deterministic WPS-capped packing: each shot gets at most
        # floor(duration*2.8) spoken words (e.g. 14w on a 5s shot).
        dlg_chunks = split_dialogue_by_shot_caps(raw_dlg, shot_durations) if raw_dlg else []

        valid_cuts = {"NONE", "J_CUT", "L_CUT", "HARD_CUT"}
        # Style-family optics for deterministic fallbacks (anime_2d is not
        # blind #Light 01 — its look-dev default is neon cyberpunk #Light 06).
        _family_light_default = "#Light 06" if get_style_family(style_code or "") == "anime_2d" else "#Light 01"
        planned: list[dict[str, Any]] = []
        for idx in range(needed_shots):
            llm_shot = parsed_shots[idx] if (parsed_shots and idx < len(parsed_shots)) else {}
            fb_dlg = dlg_chunks[idx] if idx < len(dlg_chunks) and dlg_chunks[idx] else None
            if not fb_dlg and idx == needed_shots - 1 and raw_dlg == "":
                fb_dlg = "[SFX: Beat reaction & room tone hold]"
            cut = str(llm_shot.get("transition_type") or "NONE").strip().upper()
            if cut not in valid_cuts:
                cut = "NONE"
            shot_dialogue = llm_shot.get("dialogue") if llm_shot.get("dialogue") is not None else fb_dlg
            # Hard WPS cap per shot (floor(duration*2.8)); LLM overflow is
            # deterministically clamped so a 5s shot never ships >14 words.
            if shot_dialogue:
                shot_dialogue = clamp_shot_dialogue(str(shot_dialogue), shot_durations[idx])
            # Act 2-4 quality patch: never repeat a previous shot's dialogue chunk
            # verbatim inside the same scene; fall back to the deterministic
            # non-overlapping chunk (or None) instead of duplicating text.
            if idx > 0 and shot_dialogue:
                _prev_texts = [
                    str(x.get("dialogue") or "").strip().lower()
                    for x in planned
                    if str(x.get("dialogue") or "").strip()
                ]
                _cur_norm = str(shot_dialogue).strip().lower()
                if _cur_norm and (
                    _cur_norm in _prev_texts
                    or any(_cur_norm in pt or pt in _cur_norm for pt in _prev_texts if len(pt) >= 12)
                ):
                    shot_dialogue = fb_dlg if (fb_dlg and str(fb_dlg).strip().lower() not in _prev_texts) else None
            shot_segments = build_shot_time_segments(
                llm_shot.get("time_segments"),
                shot_durations[idx],
                is_oner=False,
                fallback_action=str(llm_shot.get("action") or narrative_goal or "").strip(),
                fallback_dialogue=str(shot_dialogue) if shot_dialogue else None,
            )
            # Consecutive shots must vary camera (dynamic default rotation when
            # the LLM returns a missing/repeated code).
            _cam_rotation = ["#Cam 18", "#Cam 24", "#Cam 04", "#Cam 19"]
            _camera_code = self._coerce_matrix_code(
                "cam", llm_shot.get("camera_code"), _cam_rotation[idx % len(_cam_rotation)]
            )
            if planned and _camera_code == planned[-1].get("camera_code"):
                _camera_code = next(
                    (c for c in _cam_rotation if c != planned[-1].get("camera_code")),
                    _camera_code,
                )
            planned.append({
                "shot_number": idx + 1,
                "duration_seconds": shot_durations[idx],
                "camera_code": _camera_code,
                "lens_code": self._coerce_matrix_code("lens", llm_shot.get("lens_code"), "#Lens 01"),
                "comp_code": self._coerce_matrix_code("comp", llm_shot.get("comp_code"), "#Comp 01"),
                "light_code": self._coerce_matrix_code("light", llm_shot.get("light_code"), _family_light_default),
                "act_code": self._coerce_matrix_code("act", llm_shot.get("act_code"), "#Act 01"),
                "speed_code": self._coerce_matrix_code("speed", llm_shot.get("speed_code"), "#Speed 01"),
                "dialogue": shot_dialogue,
                "transition_type": cut,
                "coverage_style": str(coverage_style or "classic_coverage"),
                "scene_metadata_summary": format_scene_metadata_for_downstream(scene_metadata or {}),
                "time_segments": shot_segments,
                "is_oner": False,
            })
        return planned

    # ==========================================================================
    # Polya AI Director Advisor (Non-Destructive Scene/Shot Optical Guidance)
    # ==========================================================================

    @staticmethod
    def _coerce_matrix_code(layer: str, candidate: Any, fallback: str) -> str:
        """Validate a matrix code against catalog.py, falling back cleanly if invalid."""
        raw = str(candidate or "").strip()
        if not raw:
            return fallback
        try:
            validated = validate_matrix_code(layer, raw)
            return validated or fallback
        except ValueError:
            return fallback

    async def advise_scene_direction(
        self,
        context: ProjectNarrativeContext,
        scene: dict[str, Any],
        shots: list[dict[str, Any]] | None = None,
        target_shot: dict[str, Any] | None = None,
        focus: str = "all",
        intent_notes: str | None = None,
        include_rag: bool = True,
    ) -> dict[str, Any]:
        """Generate 3 style-aligned, Bible-anchored directing recommendations per scene or shot.

        Never mutates DB. All returned #Cam/#Lens/#Comp/#Light/#Act/#Speed codes are
        verified against catalog.py, and RAG/LLM failures degrade cleanly to heuristic_rag.
        """
        style_code = context.master_style_code or "#Style 01"
        style_family = get_style_family(style_code)
        family_optics = _STYLE_FAMILY_OPTICS_DEFAULTS.get(
            style_family, _STYLE_FAMILY_OPTICS_DEFAULTS["photorealistic"]
        )
        slugline = str(scene.get("slugline") or "")
        narrative_goal = str(scene.get("narrative_goal") or "").strip()
        act_number = int(scene.get("act_number") or 1)
        scene_number = int(scene.get("scene_number") or 1)
        shots_list = list(shots or [])
        active_shot = target_shot or (shots_list[0] if shots_list else {})
        parsed_slug = parse_structured_slugline(slugline)

        # Resolve Bible anchors (character, state, environment, props, laws)
        scene_text = " ".join(
            [narrative_goal.lower()]
            + [str(sh.get("dialogue") or "").lower() for sh in shots_list]
        )
        matched_char = None
        for ch in context.cast_characters:
            cname = str(ch.get("name") or "").strip()
            if cname and cname.lower() in scene_text:
                matched_char = ch
                break
        if not matched_char and context.cast_characters:
            matched_char = context.cast_characters[0]

        active_state_code = None
        matched_char_name = None
        if matched_char:
            matched_char_name = matched_char.get("name")
            states = matched_char.get("states") or []
            total_acts = max(4, act_number)
            target_st_num = self._resolve_act_to_state_number(act_number, total_acts) or 1
            target_st_code = f"#State 0{target_st_num}"
            matched_st = next(
                (s for s in states if str(s.get("state_code", "")).upper() == target_st_code.upper()),
                states[0] if states else None,
            )
            active_state_code = matched_st.get("state_code") if matched_st else target_st_code

        matched_env = None
        loc_low = parsed_slug["location"].lower()
        for env in context.environments:
            ename = str(env.get("name") or "").strip().lower()
            if ename and loc_low and (ename in loc_low or loc_low in ename):
                matched_env = env.get("code") or env.get("name")
                break

        matched_props = [
            str(p.get("code") or p.get("name"))
            for p in context.props
            if str(p.get("name") or "").strip().lower() in scene_text
        ][:3]
        applicable_laws = [str(r) for r in context.continuity_rules[:3] if str(r).strip()]

        # Deterministic risk flags on current shots
        shot_risk_flags: list[dict[str, str]] = []
        shots_to_inspect = [active_shot] if target_shot else shots_list
        for sh in shots_to_inspect:
            if not sh:
                continue
            cam = str(sh.get("camera_code") or "").strip()
            spd = str(sh.get("speed_code") or "").strip()
            trans = str(sh.get("transition_type") or "NONE").upper().strip()
            dlg = str(sh.get("dialogue") or "").strip()
            if spd in ("#Speed 04", "#Speed 05") or cam in ("#Cam 22", "#Cam 25", "#Cam 26"):
                shot_risk_flags.append({
                    "code": "TEMPORAL_JITTER_RISK",
                    "severity": "WARNING",
                    "detail": f"Current setup ({cam} / {spd}) carries elevated optical flow temporal jitter.",
                })
            if cam in ("#Cam 08", "#Cam 09", "#Cam 16"):
                shot_risk_flags.append({
                    "code": "FACE_CONSISTENCY_RISK",
                    "severity": "WARNING",
                    "detail": f"Camera {cam} stresses facial landmark stability; ensure Card 1/Card 3 anchors are locked.",
                })
            if dlg and trans == "NONE":
                shot_risk_flags.append({
                    "code": "CUT_BRIDGE_MISSING",
                    "severity": "INFO",
                    "detail": "Dialogue present with transition_type='NONE'; recommend J_CUT or L_CUT audio bridge.",
                })

        # Director RAG removed from screenwriter prompts: the advisor uses
        # only project context and deterministic heuristics below.
        rag_result: dict[str, Any] = {"director_context": "", "shots": [], "grammars": []}
        rag_hits = 0
        rag_block = ""

        # Style-family heuristic baselines (3 distinct axes)
        env_light = None
        for env in context.environments:
            if (env.get("code") or env.get("name")) == matched_env:
                env_light = env.get("lighting_code")
                break
        base_light = self._coerce_matrix_code(
            "light",
            active_shot.get("light_code") or env_light or family_optics["light_code"],
            family_optics["light_code"],
        )

        heuristics: list[dict[str, Any]] = [
            {
                "recommendation_id": "rec_1",
                "axis": "optics" if focus == "all" else focus,
                "title": f"{context.style_name or style_code} Master Framing & Lens Depth",
                "rationale": (
                    f"Frames {parsed_slug['location'] or 'the scene'} cleanly for {style_family} while locking "
                    f"eyeline and spatial clarity{f' for {matched_char_name}' if matched_char_name else ''}."
                ),
                "camera_code": "#Cam 04" if style_family != "anime_2d" else "#Cam 03",
                "lens_code": "#Lens 01" if style_family == "photorealistic" else "#Lens 02",
                "comp_code": "#Comp 05",
                "light_code": base_light,
                "act_code": family_optics["act_code"],
                "speed_code": family_optics["speed_code"],
                "transition_type": "J_CUT",
                "continuity_warnings": [
                    f"Preserve {active_state_code or '#State 01'} wardrobe & eyeline axis across reverse cuts."
                ],
            },
            {
                "recommendation_id": "rec_2",
                "axis": "staging" if focus == "all" else focus,
                "title": "Character Subtext & Controlled Micro-Motion",
                "rationale": (
                    f"Isolates emotional turn in Scene #{scene_number} without high-jitter camera artifacts, "
                    f"reinforcing {matched_char_name or 'lead'} continuity."
                ),
                "camera_code": "#Cam 02",
                "lens_code": "#Lens 03",
                "comp_code": "#Comp 01",
                "light_code": base_light,
                "act_code": "#Act 04" if style_family == "photorealistic" else family_optics["act_code"],
                "speed_code": "#Speed 02",
                "transition_type": "L_CUT",
                "continuity_warnings": [
                    "Maintain Card 1/Card 3 facial proportions; avoid unmotivated 180-degree axis flips."
                ],
            },
            {
                "recommendation_id": "rec_3",
                "axis": "lighting" if focus == "all" else focus,
                "title": "Atmospheric Depth & Motivated Contrast",
                "rationale": (
                    f"Enhances spatial separation and tactile materiality in {parsed_slug['location'] or 'set'} "
                    f"anchored to {context.color_grade_emulation or style_code}."
                ),
                "camera_code": "#Cam 07",
                "lens_code": "#Lens 04",
                "comp_code": "#Comp 04",
                "light_code": family_optics["light_code"],
                "act_code": family_optics["act_code"],
                "speed_code": "#Speed 03",
                "transition_type": "HARD_CUT",
                "continuity_warnings": [
                    f"Match {parsed_slug['time_of_day'] or 'established'} key light temperature with adjacent scenes."
                ],
            },
        ]

        user_prompt = (
            "POLYA AI DIRECTOR ADVISOR BRIEF (Non-Destructive 7-Layer Optical & Continuity Guidance)\n"
            f"- Project: {context.title} ({context.genre_tone})\n"
            f"- Style: {style_code} ({context.style_name}, family={style_family})\n"
            f"- Scene #{scene_number} (Act {act_number}): {slugline}\n"
            f"- Narrative Goal: {narrative_goal or 'Cinematic progression'}\n"
            f"- Target Shot: {json.dumps(active_shot, ensure_ascii=False)[:500] if active_shot else 'Scene Primary'}\n"
            f"- Focus: {focus}\n"
            f"- Director Intent Notes: {intent_notes or 'None'}\n"
            f"- Bible Anchors: character={matched_char_name}, state={active_state_code}, env={matched_env}, props={matched_props}\n"
            f"- Continuity Laws: {applicable_laws}\n\n"
            f"{rag_block}\n\n"
            "Return STRICT valid JSON with key 'recommendations' (list of exactly 3 objects), each having:\n"
            "axis, title, rationale, camera_code (#Cam 01-#Cam 34), lens_code (#Lens 01-#Lens 06), "
            "comp_code (#Comp 01-#Comp 08), light_code (#Light 01-#Light 14), act_code (#Act 01-#Act 24), "
            "speed_code (#Speed 01-#Speed 05), transition_type ('J_CUT'|'L_CUT'|'HARD_CUT'|'NONE'), "
            "continuity_warnings (list of short strings)."
        )

        source = "heuristic_rag"
        raw_recs: list[dict[str, Any]] = []
        try:
            llm_res = await asyncio.wait_for(
                self._call_llm(
                    messages=[
                        {"role": "system", "content": POLYA_AI_DIRECTOR_SYSTEM_PROMPT},
                        {"role": "user", "content": user_prompt},
                    ],
                    retry_on_parse_error=False,
                ),
                timeout=10.0,
            )
            if isinstance(llm_res, dict) and isinstance(llm_res.get("recommendations"), list) and llm_res["recommendations"]:
                raw_recs = [r for r in llm_res["recommendations"] if isinstance(r, dict)]
                if raw_recs:
                    source = "llm_rag"
        except Exception as exc:
            logger.info("director_advisor_heuristic_fallback: %s", exc)

        valid_cuts = {"NONE", "J_CUT", "L_CUT", "HARD_CUT"}
        recommendations: list[dict[str, Any]] = []
        for idx, fb in enumerate(heuristics):
            item = raw_recs[idx] if idx < len(raw_recs) else {}
            cut = str(item.get("transition_type") or fb["transition_type"]).upper().strip()
            if cut not in valid_cuts:
                cut = fb["transition_type"]
            raw_warns = item.get("continuity_warnings")
            warns = (
                [str(w).strip() for w in raw_warns if str(w).strip()]
                if isinstance(raw_warns, list) and raw_warns
                else fb["continuity_warnings"]
            )
            recommendations.append({
                "recommendation_id": fb["recommendation_id"],
                "axis": str(item.get("axis") or fb["axis"]).strip() or fb["axis"],
                "title": str(item.get("title") or fb["title"]).strip() or fb["title"],
                "rationale": str(item.get("rationale") or fb["rationale"]).strip() or fb["rationale"],
                "camera_code": self._coerce_matrix_code("cam", item.get("camera_code"), fb["camera_code"]),
                "lens_code": self._coerce_matrix_code("lens", item.get("lens_code"), fb["lens_code"]),
                "comp_code": self._coerce_matrix_code("comp", item.get("comp_code"), fb["comp_code"]),
                "light_code": self._coerce_matrix_code("light", item.get("light_code"), fb["light_code"]),
                "act_code": self._coerce_matrix_code("act", item.get("act_code"), fb["act_code"]),
                "speed_code": self._coerce_matrix_code("speed", item.get("speed_code"), fb["speed_code"]),
                "transition_type": cut,
                "continuity_warnings": warns,
            })

        return {
            "project_id": context.project_id,
            "scene_id": str(scene.get("id") or ""),
            "shot_id": str(target_shot.get("id")) if target_shot and target_shot.get("id") else None,
            "style_code": style_code,
            "style_family": style_family,
            "source": source,
            "director_rag_hits": rag_hits,
            "bible_anchors": {
                "matched_character": matched_char_name,
                "active_state_code": active_state_code,
                "matched_environment": matched_env,
                "matched_props": matched_props,
                "applicable_laws": applicable_laws,
            },
            "recommendations": recommendations,
            "shot_risk_flags": shot_risk_flags,
        }
