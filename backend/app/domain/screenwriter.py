"""Polya AI (Skill: Screenwriter) Character & State Architecture Engine.

Provides cinematic ensemble cast generation, isolated single-character generation,
and isolated per-character re-generation adhering to the Hollywood Screenwriter persona.
Operates strictly text-only with zero automatic image rendering.
"""

from __future__ import annotations

from collections import deque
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
import uuid
from urllib.parse import urlsplit, urlunsplit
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
from backend.app.domain.scale_feasibility import (  # Scale & Duration Feasibility Gate
    build_anti_padding_prompt_block,
    evaluate_scale_feasibility,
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


def _safe_llm_base_url(value: str) -> str:
    """Remove userinfo/query/fragment from URLs before diagnostics."""
    try:
        parts = urlsplit(value)
        host = parts.hostname or ""
        if parts.port:
            host = f"{host}:{parts.port}"
        return urlunsplit((parts.scheme, host, parts.path or "/", "", ""))
    except Exception:
        return "<invalid-url>"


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
    r"SAME\s+TIME|PRESENT|DREAM|STORMY|RAINY|OVERCAST|ECLIPSE|WHITEOUT)\b",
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
        "PLANT REGISTRY (always-on): every ledger plant is listed below with live status. Use canonical phrases VERBATIM in plant_phrases; never respawn a renamed variant of a registered plant.",
    ]
    any_active = False
    for entry in ledger:
        plant_raw = str(entry.get("plant") or "").strip()
        payoff_raw = str(entry.get("payoff") or "").strip()
        target = _coerce_payoff_scene(entry)
        window = [n for n in (target - 1, target, target + 1) if n >= 1] if target else []
        in_chunk = bool(window) and any(chunk_start <= n <= chunk_end for n in window)
        is_final_act = act_number >= num_acts
        any_active = True
        if target and chunk_end > window[-1]:
            _status = "paid — do not respawn; echo only transformed if the beat demands it"
        elif in_chunk:
            _status = "IN WINDOW — mandatory payoff execution below"
        elif target and chunk_start <= window[0]:
            _status = "planted — establish/echo with canonical phrase, do not pay off yet"
        else:
            _status = "open"
        lines.append(
            f"- REGISTRY: \"{normalize_plant_phrase(plant_raw)}\" target Scene {target or '?'} [{_status}]"
        )
        if not (in_chunk or is_final_act):
            continue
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


def build_rolling_story_state_block(
    *,
    prior_beats: list[Any],
    prior_scenes: list[dict[str, Any]],
    ledger: list[dict[str, Any]] | None = None,
) -> str:
    """Persistent rolling story-state for chunk prompts (Phase 2).

    Carries what summaries lose: last exchange verbatim, recent information
    reveals (who-knows-what), open plant deadlines, and the latest scene's
    condition. Bounded (~1200 chars), deterministic.
    """
    lines: list[str] = ["\n[ROLLING STORY STATE — CARRY FORWARD, DO NOT RESET]"]
    scenes = [s for s in (prior_scenes or []) if isinstance(s, dict)]
    if scenes:
        last = scenes[-1]
        last_lines = last.get("dialogue_lines") or []
        if last_lines and isinstance(last_lines[-1], dict):
            lines.append(
                f"Last exchange (Scene {last.get('scene_number')}): "
                f"{last_lines[-1].get('speaker')}: {str(last_lines[-1].get('line') or '')[:160]}"
            )
        lines.append(
            f"Latest scene situation (Scene {last.get('scene_number')}): {str(last.get('narrative_goal') or '')[:220]}"
        )
    reveals = [
        f"Sc{b.scene_number}: {b.information_revealed}"
        for b in (prior_beats or [])
        if str(getattr(b, "information_revealed", "") or "").strip()
    ]
    if reveals:
        lines.append("Established revelations (who knows what): " + "; ".join(reveals[-3:])[:500])
    open_plants = []
    for entry in ledger or []:
        if isinstance(entry, dict) and str(entry.get("plant") or "").strip():
            open_plants.append(f"'{normalize_plant_phrase(str(entry['plant']))}' payoff Sc{entry.get('payoff_scene') or '?'}")
    if open_plants:
        lines.append("Open plant deadlines: " + "; ".join(open_plants[:6]))
    return "\n".join(lines) + "\n" if len(lines) > 1 else ""


def build_relationship_block(matrix: list[Any] | None, *, chunk_text: str) -> str:
    """Relationship-matrix rows touching this chunk's beats (cap 8, Phase 2)."""
    if not matrix:
        return ""
    haystack = str(chunk_text or "").lower()
    rows: list[str] = []
    for entry in matrix:
        if not isinstance(entry, dict):
            continue
        pair = str(entry.get("pair") or "")
        if not pair:
            continue
        names = [tok.strip().lower() for tok in pair.replace("/", "-").split("-") if tok.strip()]
        if names and not any(n and n in haystack for n in names):
            continue
        rows.append(
            f"- {pair}: shared={entry.get('shared_want', '')} | competing={entry.get('competing_want', '')} | "
            f"debt/promise={entry.get('debt_or_promise', '')} | secret={entry.get('secret_held', '')} | fracture={entry.get('fracture_condition', '')}"
        )
    if not rows:
        return ""
    return "\n[RELATIONSHIP STATE — FOCAL PAIRS IN THIS CHUNK]\n" + "\n".join(rows[:8]) + "\n"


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


def _build_scale_contract_prompt_block(
    *,
    treatment: dict[str, Any] | None = None,
    total_scenes: int | None = None,
    cast_names: list[str] | None = None,
    premise: str = "",
) -> str:
    """Anti-padding/anti-looping prompt block from the stored scale contract.

    Prefers the treatment's persisted ``scale_contract`` (stamped by the
    API pre-generation gate); otherwise evaluates deterministically from
    total/cast/premise so direct engine callers get the same directives.
    """
    stored = (treatment or {}).get("scale_contract") if isinstance(treatment, dict) else None
    if isinstance(stored, dict) and stored.get("format_tier"):
        return build_anti_padding_prompt_block(stored)
    try:
        total = int(total_scenes or (treatment or {}).get("total_scenes") or 50)
    except (TypeError, ValueError):
        total = 50
    report = evaluate_scale_feasibility(
        total,
        cast_count=len([n for n in (cast_names or []) if str(n or "").strip()]),
        premise_signals=premise
        or str((treatment or {}).get("logline") or "")
        or str((treatment or {}).get("premise") or ""),
    )
    return build_anti_padding_prompt_block(report)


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


def normalize_speaker_name(
    raw: Any, cast_names: list[str] | None
) -> tuple[str, bool]:
    """Resolve an LLM-supplied speaker name to the cast registry (Stage 2).

    Conservative alias resolution ONLY: exact match, case-folded exact
    match, unique token-set equality, or a single-token alias that matches
    exactly one registry name's first token. No stemming, no prefix or
    fuzzy matching — near-variant siblings (``Sojourn`` vs ``Sojourner``)
    are never auto-merged; ambiguous or unknown names return
    ``(original, False)`` for quarantine by the caller.
    """
    text = str(raw or "").strip()
    if not text:
        return "", False
    cast = [str(c).strip() for c in (cast_names or []) if str(c or "").strip()]
    if not cast:
        return text, False
    if text in cast:
        return text, True
    folded = {c.casefold(): c for c in cast}
    hit = folded.get(text.casefold())
    if hit:
        return hit, True

    def _tokens(s: str) -> list[str]:
        return re.findall(r"[a-z0-9]+", s.casefold())

    raw_tokens = _tokens(text)
    if raw_tokens:
        raw_set = frozenset(raw_tokens)
        matches = [c for c in cast if frozenset(_tokens(c)) == raw_set]
        if len(matches) == 1:
            return matches[0], True
        if len(raw_tokens) == 1:
            firsts = [
                c for c in cast if _tokens(c) and _tokens(c)[0] == raw_tokens[0]
            ]
            if len(firsts) == 1:
                return firsts[0], True
    return text, False


CHUNK_SCENE_RETRY_MAX = 2


class TruncatedLLMOutputError(RuntimeError):
    """Raised when an LLM output is truncated (finish_reason='length') and incomplete."""


def _halve_missing_ranges(missing: list[int]) -> list[tuple[int, int]]:
    """Split sorted missing scene numbers into smaller contiguous halves (down to 1 scene)."""
    if not missing:
        return []
    ordered = sorted(set(int(n) for n in missing))
    ranges: list[tuple[int, int]] = []
    run_start = run_end = ordered[0]
    for num in ordered[1:]:
        if num == run_end + 1:
            run_end = num
        else:
            ranges.append((run_start, run_end))
            run_start = run_end = num
    ranges.append((run_start, run_end))
    out: list[tuple[int, int]] = []
    for r_start, r_end in ranges:
        if r_end > r_start:
            mid = (r_start + r_end) // 2
            out.append((r_start, mid))
            out.append((mid + 1, r_end))
        else:
            out.append((r_start, r_end))
    return out


def _parse_chunk_scenes(
    raw_scenes: Any,
    *,
    chunk_start: int,
    chunk_end: int,
    act_number: int,
    fallback_character: str,
    cast_names: list[str] | None = None,
) -> dict[int, dict[str, Any]]:
    """Parse one LLM chunk response into scenes keyed by scene_number (in-range only).

    Stage 2 cast lock: when ``cast_names`` (the project registry) is
    supplied, speakers are resolved via :func:`normalize_speaker_name`;
    unknown/ambiguous speakers are quarantined into
    ``scene_metadata["unmapped_speakers"]`` with an empty resolved
    speaker — never silently replaced by a fallback lead. Without a
    registry the legacy fallback behaviour is preserved verbatim.
    """
    scenes_dict: dict[int, dict[str, Any]] = {}
    _cast_list = [str(c).strip() for c in (cast_names or []) if str(c or "").strip()]
    _has_registry = bool(_cast_list)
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
                _unmapped_speakers: list[str] = []

                def _resolve_speaker(raw_name: str) -> str:
                    resolved, registered = normalize_speaker_name(raw_name, _cast_list)
                    if raw_name and not registered:
                        _unmapped_speakers.append(raw_name)
                        return ""
                    return resolved

                _raw_speaker = str(sc.get("speaking_character", "")).strip()
                if _has_registry:
                    _speaker = _resolve_speaker(_raw_speaker)
                else:
                    # No registry (engine-direct/story-first): honor the
                    # scene's own primary_character before the caller's
                    # fallback — never fabricate a generic lead name.
                    _speaker = (
                        _raw_speaker
                        or str(sc.get("primary_character") or "").strip()
                        or fallback_character
                    )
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
                            _line_speaker = _resolve_speaker(_spk) if _has_registry else _spk
                            _dialogue_lines.append({"speaker": _line_speaker or _speaker, "line": _txt[:400]})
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
                _unmapped_sorted = sorted(set(_unmapped_speakers))
                if _unmapped_sorted:
                    _meta["unmapped_speakers"] = _unmapped_sorted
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
                    "unmapped_speakers": _unmapped_sorted,
                    "retention_mechanisms": list(_meta.get("retention_mechanisms") or []),
                }
        except (ValueError, TypeError):
            continue
    return scenes_dict


def _raw_scene_contract_errors(sc: Any) -> list[str]:
    """Content-contract errors for one raw scene entry (before synthesis).

    Required core fields must be present, correctly typed, and non-empty:
    slugline, narrative_goal, and dialogue content (``dialogue`` text or at
    least one non-empty ``dialogue_lines`` entry). Optional fields are only
    type-checked when present. ``speaking_character`` stays optional because
    the parser legitimately falls back to the chunk cast for SFX scenes.
    """
    if not isinstance(sc, dict):
        return ["scene entry is not an object"]
    errors: list[str] = []
    for field in ("slugline", "narrative_goal"):
        value = sc.get(field)
        if value is None or (isinstance(value, str) and not value.strip()):
            errors.append(f"missing or empty {field}")
        elif not isinstance(value, str):
            errors.append(f"{field} must be a string")
    _dialogue = sc.get("dialogue")
    if _dialogue is not None and not isinstance(_dialogue, str):
        errors.append("dialogue must be a string")
    _lines = sc.get("dialogue_lines")
    _has_line = bool(isinstance(_dialogue, str) and _dialogue.strip())
    if _lines is not None:
        if not isinstance(_lines, list):
            errors.append("dialogue_lines must be a list")
        else:
            for _item in _lines:
                if isinstance(_item, dict):
                    _txt = _item.get("line") or _item.get("dialogue") or _item.get("text") or ""
                elif isinstance(_item, str):
                    _txt = _item
                else:
                    _txt = ""
                if str(_txt).strip():
                    _has_line = True
                    break
    if not _has_line:
        errors.append("missing or empty dialogue (dialogue or dialogue_lines)")
    for field in ("action_lines", "retention_mechanisms", "plant_phrases"):
        value = sc.get(field)
        if value is not None and not isinstance(value, list):
            errors.append(f"{field} must be a list")
    for field in ("speaking_character", "transition_intent", "visual_motif_cue", "payoff_action"):
        value = sc.get(field)
        if value is not None and not isinstance(value, str):
            errors.append(f"{field} must be a string")
    return errors


def _parse_chunk_scenes_validated(
    raw_scenes: Any,
    *,
    chunk_start: int,
    chunk_end: int,
    act_number: int,
    fallback_character: str,
    cast_names: list[str] | None = None,
) -> tuple[dict[int, dict[str, Any]], dict[int, str]]:
    """Parse a chunk and split scenes into contract-valid vs per-scene errors.

    Returns (valid_scenes, errors_by_scene_number). Invalid entries never
    enter ``valid_scenes`` (so they cannot overwrite a scene that was valid
    in an earlier attempt); duplicates after the first valid occurrence are
    ignored. Scenes absent from the response are reported by the caller.
    """
    errors: dict[int, str] = {}
    if not isinstance(raw_scenes, list):
        return {}, {
            n: "scenes is not a list" for n in range(chunk_start, chunk_end + 1)
        }
    valid_raw: list[Any] = []
    seen: set[int] = set()
    for sc in raw_scenes:
        if not isinstance(sc, dict):
            continue
        try:
            s_num = int(sc.get("scene_number", 0))
        except (ValueError, TypeError):
            continue
        if not (chunk_start <= s_num <= chunk_end) or s_num in seen:
            continue
        seen.add(s_num)
        contract_errors = _raw_scene_contract_errors(sc)
        if contract_errors:
            errors[s_num] = "; ".join(contract_errors)
            continue
        valid_raw.append(sc)
    valid = _parse_chunk_scenes(
        valid_raw,
        chunk_start=chunk_start,
        chunk_end=chunk_end,
        act_number=act_number,
        fallback_character=fallback_character,
        cast_names=cast_names,
    )
    for s_num in list(errors):
        if s_num in valid:
            del errors[s_num]
    return valid, errors


def _merge_valid_scenes(
    target: dict[int, dict[str, Any]],
    validated: dict[int, dict[str, Any]],
) -> None:
    """Merge contract-valid scenes without overwriting an existing valid one."""
    for s_num, scene in validated.items():
        target.setdefault(s_num, scene)


def _scene_failure_records(
    expected: list[int],
    per_scene_errors: dict[int, str],
    fallback_error: str,
) -> list[dict[str, Any]]:
    """One specific failure record per expected scene that is still missing."""
    return [
        {
            "scene_number": n,
            "error": per_scene_errors.get(n) or fallback_error,
        }
        for n in expected
    ]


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
# --- Storyboard scale + dynamic duration (Screenwriter v6.1 Blue Screen) ----
# Scale is selected BEFORE Blueprint Config opens; downstream stages honor the
# exact selected count with contiguous 1..total numbering (get_act_bounds).
STORYBOARD_SCALES: tuple[int, ...] = (50, 100, 200, 300, 400, 450)
DEFAULT_STORYBOARD_SCALE = 50

# Dynamic durations are ALWAYS strictly < 10s. A valid LLM-provided duration
# (positive, < 10s) is preserved verbatim; missing/invalid/>=10s values are
# clamped to a safe sub-10s value and flagged via logging.
SCENE_DURATION_MAX_SECONDS = 9.5
SCENE_DURATION_MIN_SECONDS = 6.0  # >5s floor: director splits >5s scenes into 2 shots (Q1 shot splitting)
SCENE_DURATION_STRICT_MAX_SECONDS = 10.0  # exclusive upper bound
SCENE_DURATION_CLAMP_SECONDS = 9.0  # deterministic fallback when LLM value is >=10s/invalid

# Legacy flat modes (flat_5s/flat_10s/flat_15s) are deprecated: every mode
# normalizes to "dynamic" so no caller can reintroduce a flat override.
def normalize_duration_mode(duration_mode: Any = None) -> str:
    """Normalize any duration mode to the sole supported mode: ``dynamic``."""
    mode = str(duration_mode or "dynamic").strip().lower()
    if mode != "dynamic":
        logger.info("duration_mode_normalized_dynamic requested=%r", duration_mode)
    return "dynamic"


def normalize_storyboard_scale(value: Any, default: int = DEFAULT_STORYBOARD_SCALE) -> int:
    """Snap ``value`` to the nearest supported storyboard scale.

    Exact scale values pass through unchanged. Non-numeric or out-of-range
    values fall back to ``default`` (itself snapped); in-range non-scale
    values (legacy drama-derived counts) snap to the nearest scale so a
    pre-Blueprint scale selection never leaks a stale 50-scene assumption.
    """
    def _snap(candidate: int) -> int:
        return min(STORYBOARD_SCALES, key=lambda s: (abs(s - candidate), s))

    try:
        total = int(value)  # type: ignore[arg-type]
    except (TypeError, ValueError):
        try:
            total = int(default)
        except (TypeError, ValueError):
            total = DEFAULT_STORYBOARD_SCALE
    if total in STORYBOARD_SCALES:
        return total
    return _snap(total)


def is_treatment_stale_for_total(treatment: Any, total_scenes: Any) -> bool:
    """True when a saved treatment was built for a different scene total.

    Range/act generation reuses the saved treatment for beats and act
    ranges; when the caller now requests a different total (e.g. resume
    at 450 under a treatment built for 50), the stale treatment's beat
    sheet covers only the old range. Callers regenerate the treatment
    in that case. A non-empty treatment with a missing/unparseable total
    is also stale for any explicit request: its act bounds were planned
    for an unknown scale, and reusing it silently falls back to derived
    scaffolds. Only an absent/empty treatment is not "stale".
    """
    if not isinstance(treatment, dict) or not treatment:
        return False
    try:
        requested = int(total_scenes)  # type: ignore[arg-type]
    except (TypeError, ValueError):
        return False
    try:
        saved = int(treatment.get("total_scenes"))  # type: ignore[arg-type]
    except (TypeError, ValueError):
        return True
    return saved != requested


BEAT_FILL_CHUNK_SCENES = 25


def beat_fill_windows(
    bounds: list[tuple[int, int]], chunk_size: int = BEAT_FILL_CHUNK_SCENES
) -> list[tuple[int, int, int]]:
    """Split act bounds into <=chunk_size scene windows (act, start, end).

    One LLM call per act at 200-450 scenes asks for 50-112 beats at once
    and routinely truncates (observed: 10-30 beats returned). Capping
    each fill call at 25 beats keeps output within budget and localizes
    retries to the affected window instead of the whole act.
    """
    size = max(1, int(chunk_size or BEAT_FILL_CHUNK_SCENES))
    windows: list[tuple[int, int, int]] = []
    for act_idx, (start, end) in enumerate(bounds, start=1):
        cursor = int(start)
        act_end = int(end)
        while cursor <= act_end:
            window_end = min(cursor + size - 1, act_end)
            windows.append((act_idx, cursor, window_end))
            cursor = window_end + 1
    return windows


def resolve_dynamic_duration(
    raw_value: Any,
    *,
    fallback_seconds: float = SCENE_DURATION_CLAMP_SECONDS,
) -> tuple[float, bool]:
    """Resolve one LLM-provided dynamic duration to a strict ``< 10s`` value.

    Returns ``(seconds, clamped)``. A positive value ``< 10`` is preserved
    (rounded to 2dp, ``clamped=False``). Values ``>= 10``, missing, invalid,
    or non-positive resolve to the clamped fallback (``9.0`` by default,
    itself forced ``< 10``) with ``clamped=True`` so callers can log/flag.
    """
    fallback = round(min(max(float(fallback_seconds or SCENE_DURATION_CLAMP_SECONDS), 1.0), 9.9), 2)
    if isinstance(raw_value, bool) or raw_value is None:
        return fallback, True
    try:
        value = float(raw_value)  # type: ignore[arg-type]
    except (TypeError, ValueError):
        return fallback, True
    if math.isnan(value) or math.isinf(value) or value <= 0:
        return fallback, True
    if value >= SCENE_DURATION_STRICT_MAX_SECONDS:
        logger.warning(
            "scene_duration_clamped raw=%s resolved=%s reason=>=10s",
            raw_value, fallback,
        )
        return fallback, True
    return round(value, 2), False


def _determine_scene_duration(act: int, duration_mode: Any = "dynamic") -> float:
    """Dynamic per-act scene duration base, always strictly ``< 10s``.

    Later acts carry slightly longer pacing bases (7.0s -> 9.0s) so dialogue
    depth scales with act tension while every scene stays under 10s. Legacy
    flat modes (``flat_5s``/``flat_10s``/``flat_15s``) and unknown modes
    normalize to dynamic — no flat override is honored anymore.
    """
    normalize_duration_mode(duration_mode)
    base = {1: 7.0, 2: 8.0, 3: 8.5, 4: 9.0, 5: 9.0}.get(int(act or 1), 8.0)
    resolved, _clamped = resolve_dynamic_duration(base)
    return resolved


def derive_scene_duration_seconds(
    *,
    dialogue_lines: list[dict[str, Any]] | None = None,
    action_lines: list[str] | None = None,
    narrative_goal: str = "",
    dialogue: str = "",
    beat: Any = None,
    duration_mode: Any = "dynamic",
    llm_duration_seconds: Any = None,
) -> float:
    """Dynamic scene duration from Screenwriter v6.1 output, always ``< 10s``.

    Priority: an explicit LLM-provided duration (``llm_duration_seconds``)
    that is positive and ``< 10s`` is preserved verbatim; values ``>= 10s``
    clamp to ``9.0s`` (logged). A beat's ``estimated_duration_seconds``
    informs only the content floor (capped ``< 10s``). When no LLM duration
    is supplied, size from actual
    dialogue/action load at ~2.5 words/sec for speech and ~1.2
    actions/sec, clamped to [6.0, 9.5]. Legacy flat modes normalize to
    dynamic. Never returns a flat constant for non-empty scenes and never
    returns ``>= 10.0``.
    """
    normalize_duration_mode(duration_mode)

    # 1) Explicit LLM-provided duration (Screenwriter v6.1 Blue Screen scene
    # output): preserve a positive <10s value verbatim; >=10s deterministically
    # clamps to 9.0s (logged in resolve_dynamic_duration).
    if llm_duration_seconds is not None and not isinstance(llm_duration_seconds, bool):
        resolved, clamped = resolve_dynamic_duration(llm_duration_seconds)
        if not clamped:
            return resolved
        try:
            numeric = float(llm_duration_seconds)  # type: ignore[arg-type]
        except (TypeError, ValueError):
            numeric = 0.0
        if numeric >= SCENE_DURATION_STRICT_MAX_SECONDS:
            return resolved
        # Missing/invalid/non-positive: fall through to content sizing.

    # 2) Content-sized fallback from generated dialogue/action load.
    spoken_words = 0
    for item in dialogue_lines or []:
        if isinstance(item, dict):
            spoken_words += len(str(item.get("line") or "").split())
    if not spoken_words and dialogue:
        spoken_words = len(str(dialogue).split())
    action_count = len([a for a in (action_lines or []) if str(a).strip()])
    goal_words = len(str(narrative_goal or "").split())
    seconds = spoken_words / 2.5 + action_count * 0.8
    if seconds <= 0:
        seconds = max(2.0, goal_words / 8.0)
    # Beat pacing (treatment plan) informs the floor only, capped <10s so
    # long planned beats split via shots instead of exceeding the bound.
    if beat is not None:
        try:
            if isinstance(beat, dict):
                beat_seconds = float(beat.get("estimated_duration_seconds") or 0)
            else:
                beat_seconds = float(getattr(beat, "estimated_duration_seconds", 0) or 0)
        except (TypeError, ValueError):
            beat_seconds = 0.0
        if beat_seconds >= SCENE_DURATION_STRICT_MAX_SECONDS:
            logger.warning(
                "beat_duration_clamped raw=%s resolved=<10s via content sizing",
                beat_seconds,
            )
        if beat_seconds > 0:
            seconds = max(seconds, min(beat_seconds, SCENE_DURATION_MAX_SECONDS) * 0.6)
    cap = SCENE_DURATION_MAX_SECONDS
    floor = SCENE_DURATION_MIN_SECONDS
    return round(max(floor, min(cap, seconds)), 2)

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
    """Character identity, narrative function, biometric prompt, and 5-state matrix.

    Naming derivation fields (role_in_story -> personality_traits ->
    origin_or_setting/cultural_context -> name_rationale -> name) are
    generated BEFORE the name so the name is derived from the character's
    lakon, traits, and world context instead of anchored first.
    """

    name: str
    role: str
    role_in_story: str = ""
    personality_traits: str = ""
    origin_or_setting: str = ""
    cultural_context: str = ""
    name_rationale: str = ""
    narrative_summary: str = ""
    base_visual_prompt: str
    voice_dna_profile: str = ""
    # Psychology card (Phase 2, additive): belief-level identity the v6.1
    # pillars demand but the legacy schema had nowhere to store. Persisted
    # via characters.sheet_metadata["psychology"] by the bible handlers;
    # injected into chunk prompts by _format_cast_continuity_context.
    want: str = ""
    need: str = ""
    misbelief: str = ""
    wound_origin: str = ""
    fear: str = ""
    mask_vs_private_truth: str = ""
    breaking_point: str = ""
    cost_if_refuses: str = ""
    moral_dilemma_seed: str = ""
    voice_example_lines: list[str] = Field(default_factory=list)
    states: list[CharacterStateData] = Field(min_length=5, max_length=5)

    def psychology_card(self) -> dict[str, Any]:
        """Compact psychology payload for persistence/prompt injection."""
        return {
            "want": self.want, "need": self.need, "misbelief": self.misbelief,
            "wound_origin": self.wound_origin, "fear": self.fear,
            "mask_vs_private_truth": self.mask_vs_private_truth,
            "breaking_point": self.breaking_point,
            "cost_if_refuses": self.cost_if_refuses,
            "moral_dilemma_seed": self.moral_dilemma_seed,
            "voice_example_lines": list(self.voice_example_lines or []),
        }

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


PSYCHOLOGY_CARD_FIELDS = (
    "want", "need", "misbelief", "wound_origin", "fear",
    "mask_vs_private_truth", "breaking_point", "cost_if_refuses",
)


def validate_psychology_cards(characters: list[dict[str, Any] | CharacterData]) -> dict[str, Any]:
    """Deterministic psychology-card audit: completeness + distinctness.

    Reports per-character missing fields and shared misbelief+strategy
    collisions between protagonist/antagonist-class roles. Never raises —
    callers surface warnings and let the human gate decide (cast
    regeneration is human-gated per Q6).
    """
    rows: list[dict[str, Any]] = []
    seen_beliefs: dict[str, str] = {}
    collisions: list[str] = []
    for char in characters or []:
        if isinstance(char, CharacterData):
            data = char.model_dump()
            name = char.name
        elif isinstance(char, dict):
            data = char
            name = str(char.get("name") or "")
            psych = char.get("psychology") if isinstance(char.get("psychology"), dict) else {}
            data = {**char, **{k: psych.get(k, char.get(k)) for k in PSYCHOLOGY_CARD_FIELDS}}
        else:
            data, name = {}, ""
        missing = [f for f in PSYCHOLOGY_CARD_FIELDS if not str(data.get(f) or "").strip()]
        rows.append({"name": name, "missing": missing, "complete": not missing})
        belief = str(data.get("misbelief") or "").strip().lower()
        if belief:
            if belief in seen_beliefs and seen_beliefs[belief] != name:
                collisions.append(f"{seen_beliefs[belief]} and {name} share misbelief")
            seen_beliefs.setdefault(belief, name)
    complete_count = sum(1 for r in rows if r["complete"])
    return {
        "characters": rows,
        "complete_characters": complete_count,
        "total_characters": len(rows),
        "collisions": collisions,
        "valid": complete_count == len(rows) and not collisions if rows else False,
    }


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
# Dynamic Character Naming Helpers (cross-project deduplication)
# ==============================================================================

_CHARACTER_NAME_HONORIFICS = {
    "dr", "doctor", "mr", "mrs", "ms", "miss", "lord", "lady", "sir",
    "dame", "prof", "professor", "rev", "reverend",
}


def character_name_key(name: str | None) -> str:
    """Collision key for a character name.

    Case-insensitive, whitespace/punctuation-insensitive, honorific-prefix
    stripped, parenthetical suffixes dropped, token order ignored — so
    ``"Dr. Jane Doe"``, ``"jane doe"``, ``"Doe, Jane"``, and ``"jane-doe"``
    all collide as intended for duplicate detection.
    """
    cleaned = re.sub(r"\([^)]*\)", " ", str(name or ""))
    tokens = re.findall(r"[a-z0-9]+", cleaned.casefold())
    while tokens and tokens[0] in _CHARACTER_NAME_HONORIFICS:
        tokens.pop(0)
    return " ".join(sorted(tokens))


def _character_name_keys(names: list[str] | None) -> set[str]:
    return {character_name_key(n) for n in (names or []) if character_name_key(n)}


def _already_used_names_block(names: list[str] | None, *, cap: int = 200) -> str:
    """User-prompt block listing names the model must not reuse."""
    seen: set[str] = set()
    unique: list[str] = []
    for raw in names or []:
        display = " ".join(str(raw or "").split())
        key = character_name_key(display)
        if not display or not key or key in seen:
            continue
        seen.add(key)
        unique.append(display)
        if len(unique) >= cap:
            break
    if not unique:
        return ""
    listed = "\n".join(f"- {n}" for n in unique)
    return (
        "ALREADY-USED CHARACTER NAMES — DO NOT REUSE (cross-project registry; "
        "any reuse, honorific change, or word-order variant counts as reuse):\n"
        f"{listed}"
    )


def _find_colliding_characters(
    names: list[str], forbidden_keys: set[str]
) -> list[int]:
    """Indices whose name key is forbidden or duplicates an earlier ensemble name."""
    colliding: list[int] = []
    seen: set[str] = set()
    for idx, name in enumerate(names):
        key = character_name_key(name)
        if not key or key in forbidden_keys or key in seen:
            colliding.append(idx)
        elif key:
            seen.add(key)
    return colliding


_FALLBACK_FIRST_NAMES = [
    "Amara", "Baskara", "Citra", "Damar", "Elena", "Farhan", "Gita", "Hendra",
    "Ines", "Jatmika", "Kirana", "Laras", "Milan", "Nadia", "Orlando", "Prameswari",
    "Raka", "Salsabila", "Tomas", "Umi", "Vera", "Wulan", "Yusuf", "Zora",
]
_FALLBACK_LAST_NAMES = [
    "Anindya", "Barus", "Cahyono", "Darmawan", "Erawati", "Firmansyah", "Gunawan",
    "Hartanto", "Indrawan", "Juwita", "Kartika", "Lubis", "Mahesa", "Nugroho",
    "Oktaviani", "Pratama", "Rahayu", "Saputra", "Tanuwijaya", "Utami",
]


def _fresh_fallback_character_name(
    context: ProjectNarrativeContext | None,
    forbidden_keys: set[str],
) -> str:
    """Deterministic-but-varied fallback name that avoids every forbidden key."""
    seed_text = f"{getattr(context, 'title', '')}_{getattr(context, 'genre_tone', '')}"
    base_hash = int(
        hashlib.sha256(f"{seed_text}|{time.time_ns()}".encode()).hexdigest()[:8], 16
    )
    for attempt in range(2000):
        mixed = base_hash + attempt * 7919
        first = _FALLBACK_FIRST_NAMES[mixed % len(_FALLBACK_FIRST_NAMES)]
        last = _FALLBACK_LAST_NAMES[(mixed >> 5) % len(_FALLBACK_LAST_NAMES)]
        candidate = f"{first} {last}"
        if character_name_key(candidate) not in forbidden_keys:
            return candidate
    return f"{_FALLBACK_FIRST_NAMES[base_hash % len(_FALLBACK_FIRST_NAMES)]} {_FALLBACK_LAST_NAMES[base_hash % len(_FALLBACK_LAST_NAMES)]}"


def _rename_character_in_place(char: CharacterData, new_name: str) -> None:
    """Rename a character and rewrite textual mentions of the old name."""
    old_name = char.name
    char.name = new_name
    if old_name and old_name.casefold() != new_name.casefold():
        for field_name in ("base_visual_prompt", "narrative_summary", "role_in_story"):
            value = getattr(char, field_name, "") or ""
            if old_name.casefold() in value.casefold():
                replaced = re.sub(
                    re.escape(old_name), new_name, value, flags=re.IGNORECASE
                )
                setattr(char, field_name, replaced)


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
8. Authentic & Contextual Naming: Character names, personas, and costumes MUST be 100% unique, freshly conceived, and culturally and aesthetically authentic to the specific universe and synopsis. Strictly avoid generic stock/trope names, and never reuse any name listed as already-used in the user prompt.

NEGATIVE CONSTRAINTS (STRICT):
1. Character MUST NOT address themselves by their own name in dialogue (a speaker must never say their own name as a vocative).
2. Do NOT use meta-tokens or referential tokens like #RAG, 'segment X', 'handoff', 'previous scene', 'end-pose'.

DEAD AIR HANDLING:
- If a dialogue gap exceeds 4 seconds, you MUST insert a descriptive cue in brackets: [ACTION: <short physical camera action/camera movement> | SFX: <dominant environmental sound/effect>].
- SFX/ACTION cues must be active, short (15-20 words), and contain active verbs.

CAST & ROLE LOCKING (DYNAMIC, STRICT):
1. Speaker names, roles, factions, and traits MUST come from the assigned cast provided in the prompt (which is loaded from the project's generated cast records). Never invent or substitute cast names outside that assigned ensemble when a cast is provided.
2. NO ROLE DRIFT: Characters strictly forbidden from expressing traits or goals opposite to their assigned role/faction in the provided cast registry.
3. SELF-REFERENCE BLOCKLIST: Absolutely NO character may use their own name, title, nickname, or profession as a vocative when speaking about themselves.

CONTINUITY & ANTI-LOOPING (STRICT):
1. PERSISTENT STATE TRACKING: Track object states (e.g., 'key_artifact'). If 'shattered' or 'destroyed', all references to breaking/activating it are forbidden.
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


# --- Provider rate-limit hardening (shared across engine instances) ---
# A 200-450 scene run fires dozens of back-to-back calls through one
# 9Router credential. Pacing + cooldown state lives at module level so
# parallel generations in this process cannot burst the same upstream
# key, and the provider's own reset window is honoured in full: capped
# retries past a 429 are what escalate a throttle into a suspension.
_MODEL_LAST_CALL_AT: dict[str, float] = {}
_MODEL_COOLDOWN_UNTIL: dict[str, float] = {}
_MODEL_PACING_LOCKS: dict[int, asyncio.Lock] = {}


def _model_pacing_lock() -> asyncio.Lock:
    # One lock per running event loop (tests drive several loops).
    loop = asyncio.get_running_loop()
    key = id(loop)
    lock = _MODEL_PACING_LOCKS.get(key)
    if lock is None:
        lock = asyncio.Lock()
        _MODEL_PACING_LOCKS[key] = lock
    return lock


def _llm_min_interval_s() -> float:
    try:
        return max(0.0, float(os.environ.get("POLYA_LLM_MIN_INTERVAL_S", "2.0")))
    except ValueError:
        return 2.0


def _llm_max_cooldown_s() -> float:
    try:
        return max(60.0, float(os.environ.get("POLYA_LLM_MAX_COOLDOWN_S", "1800")))
    except ValueError:
        return 1800.0


def _parse_provider_retry_delay(resp: Any) -> float | None:
    """Provider-dictated wait: Retry-After header first, then body hints."""
    headers = getattr(resp, "headers", {}) or {}
    retry_after = headers.get("retry-after") or headers.get("Retry-After")
    if retry_after:
        retry_after = str(retry_after).strip()
        try:
            return max(0.0, float(retry_after))
        except ValueError:
            try:
                from email.utils import parsedate_to_datetime

                when = parsedate_to_datetime(retry_after)
                if when is not None:
                    if when.tzinfo is None:
                        when = when.replace(tzinfo=timezone.utc)
                    return max(0.0, (when - datetime.now(timezone.utc)).total_seconds())
            except Exception:
                pass
    body = str(getattr(resp, "text", "") or "")
    match = re.search(r"(?:reset after|try again in|retry after)\s+(\d+(?:\.\d+)?)\s*s", body, re.I)
    if match:
        return float(match.group(1))
    return None


_MODEL_FAILURE_LOG: Any = None  # Path override for tests; resolved lazily


def _model_failure_log_path():
    global _MODEL_FAILURE_LOG
    if _MODEL_FAILURE_LOG is None:
        from pathlib import Path

        _MODEL_FAILURE_LOG = (
            Path(__file__).resolve().parents[3] / "logs" / "llm-model-failures.log"
        )
    return _MODEL_FAILURE_LOG


def _record_model_failure(phase: str, model: str, kind: str, detail: str, action: str) -> None:
    """Append-only record of AI model/combo failures (best-effort)."""
    try:
        path = _model_failure_log_path()
        path.parent.mkdir(parents=True, exist_ok=True)
        stamp = datetime.now(timezone.utc).isoformat(timespec="seconds")
        line = (
            f"{stamp} phase={phase} model={model} error={kind} "
            f"action={action} detail={str(detail)[:200]!r}\n"
        )
        with open(path, "a", encoding="utf-8") as fh:
            fh.write(line)
    except Exception:
        pass  # telemetry must never break generation


class _StreamedResponse:
    """Minimal response stand-in for streamed completions."""

    def __init__(
        self,
        status_code: int,
        data: dict[str, Any],
        text: str,
        headers: dict[str, Any] | None = None,
    ):
        self.status_code = status_code
        self._data = data
        self.text = text
        self.headers = headers or {}

    def json(self) -> dict[str, Any]:
        return self._data


# Per-attempt HTTP timeout caps by phase: a hanging member must surface
# fast enough for fallback rotation to fit inside the batch deadline.
# Override per phase with POLYA_LLM_TIMEOUT_<PHASE>_S.
_PHASE_ATTEMPT_TIMEOUT_CAPS: dict[str, float] = {
    "treatment": 600.0,
    "beat_sheet": 240.0,
    "scene": 300.0,
    "act": 300.0,
    "dialogue": 240.0,
    "director": 240.0,
}


def _phase_attempt_timeout_cap(phase: str) -> float:
    env = os.environ.get(f"POLYA_LLM_TIMEOUT_{phase.upper()}_S")
    if env:
        try:
            return max(10.0, float(env))
        except ValueError:
            pass
    return _PHASE_ATTEMPT_TIMEOUT_CAPS.get(phase, 0.0) or float("inf")


def compute_scene_scaled_batch_timeout(
    scene_count: int | None = None,
    *,
    base_seconds: float | None = None,
    per_scene_seconds: float | None = None,
    min_seconds: float | None = None,
    max_seconds: float | None = None,
) -> float:
    """Compute treatment/batch deadline scaled by scene count and clamped to [min, max]."""
    settings = get_settings()

    def _resolve(override: float | None, env_name: str, attr_name: str, fallback: float) -> float:
        if override is not None:
            return float(override)
        raw_env = os.environ.get(env_name)
        if raw_env:
            try:
                return float(raw_env)
            except ValueError:
                pass
        try:
            return float(getattr(settings, attr_name, fallback))
        except (TypeError, ValueError):
            return fallback

    base_s = _resolve(base_seconds, "LLM_TREATMENT_TIMEOUT_BASE_SECONDS", "llm_treatment_timeout_base_seconds", 120.0)
    per_scene_s = _resolve(per_scene_seconds, "LLM_TREATMENT_TIMEOUT_PER_SCENE_SECONDS", "llm_treatment_timeout_per_scene_seconds", 10.0)
    min_s = _resolve(min_seconds, "LLM_TREATMENT_TIMEOUT_MIN_SECONDS", "llm_treatment_timeout_min_seconds", 180.0)
    max_s = _resolve(max_seconds, "LLM_TREATMENT_TIMEOUT_MAX_SECONDS", "llm_treatment_timeout_max_seconds", 900.0)
    if max_s < min_s:
        max_s = min_s
    if scene_count is None or int(scene_count) <= 0:
        return max_s
    raw_total = base_s + per_scene_s * int(scene_count)
    return max(min_s, min(max_s, raw_total))


class PolyaScreenwriterEngine:
    """Domain service executing Polya AI Screenwriter LLM requests with resilient parsing."""

    def __init__(
        self,
        base_url: str | None = None,
        api_key: str | None = None,
        model: str | None = None,
        provider_name: str | None = None,
        timeout: float | None = None,
        batch_timeout: float | None = None,
        cancel_event: asyncio.Event | None = None,
    ):
        settings = get_settings()
        # Per-request overrides: empty/blank strings mean "use .env defaults".
        self.base_url = (base_url or "").strip() or settings.effective_llm_base_url
        self.api_key = (api_key or "").strip() or settings.effective_llm_api_key
        _override_model = (model or "").strip()
        self.provider_name = (provider_name or "").strip() or "default"
        # Explicit card/request routing (model and/or provider chosen by the
        # caller): client/auth errors stay on this route (see _call_llm);
        # only transient failures may rotate to fallbacks.
        self._explicit_route = bool(_override_model) or bool((api_key or "").strip()) or bool((provider_name or "").strip())
        self.model = _override_model or getattr(settings, "screenwriter_llm_model", None) or settings.llm_model
        # An explicit per-request model overrides phase routing for this
        # request (see _phase_model); provenance still records the phase.
        self._explicit_model_override = bool(_override_model)
        self.model_fallbacks = str(
            getattr(settings, "screenwriter_model_fallbacks", "") or ""
        )
        # Explicit generate-page card pointing at a non-9Router endpoint
        # (e.g. direct Meta/Muse API): candidate 0 uses the card endpoint,
        # fallbacks rotate to the configured 9Router combos instead.
        _configured_base = (settings.effective_llm_base_url or "").strip().rstrip("/")
        _own_base = (self.base_url or "").strip().rstrip("/")
        self._explicit_offrouter = bool(
            self._explicit_model_override
            and _own_base
            and _configured_base
            and _own_base != _configured_base
        )
        self._explicit_card_credentials = bool((api_key or "").strip())
        self._configured_base_url = _configured_base
        self._configured_api_key = settings.effective_llm_api_key
        env_timeout = os.environ.get("LLM_TIMEOUT_SECONDS")
        if timeout is not None:
            self.timeout = timeout
            self._explicit_timeout = True
        elif env_timeout:
            try:
                self.timeout = float(env_timeout)
                self._explicit_timeout = True
            except ValueError:
                self.timeout = getattr(settings, "llm_timeout_seconds", 120.0)
                self._explicit_timeout = False
        else:
            self.timeout = getattr(settings, "llm_timeout_seconds", 120.0)
            self._explicit_timeout = False
        # Batch deadline + cooperative cancellation (Agent 2): explicit
        # arg wins, then LLM_BATCH_TIMEOUT_SECONDS, then settings.
        if batch_timeout is not None:
            self.batch_timeout = float(batch_timeout)
        else:
            _env_batch = os.environ.get("LLM_BATCH_TIMEOUT_SECONDS")
            try:
                self.batch_timeout = (
                    float(_env_batch)
                    if _env_batch
                    else float(getattr(settings, "llm_batch_timeout_seconds", 900.0))
                )
            except (TypeError, ValueError):
                self.batch_timeout = 900.0
        self.cancel_event = cancel_event
        try:
            self.scene_chunk_size = max(
                1, int(getattr(settings, "screenwriter_scene_chunk_size", 3) or 3)
            )
        except (TypeError, ValueError):
            self.scene_chunk_size = 3
        self.last_call_provenance: dict[str, Any] = {
            "phase": "default",
            "model": self.model,
            "provider_name": self.provider_name,
            "temperature": 0.3,
            "attempts": 0,
        }
        # Phase 1 token-budget ledger: one persisted row per successful
        # LLM call (phase/model/prompt size/attempts). Callers copy it
        # into treatment settings so generation cost is auditable.
        self.token_ledger: list[dict[str, Any]] = []

    # Phase routing (recovery Phase 5): creative phases run pro-class models
    # at divergent temperatures; continuity checking and the independent
    # judge run low-temperature. Character/cast generation runs on the
    # dedicated "character_cast" phase (temperature 0.88, NineRouter combo
    # routing via screenwriter_model_character_cast or the explicit
    # 50-Scene provider-card override). Failures raise with phase+model in
    # the message and in last_call_provenance — a lower-capability model is
    # never substituted (the single exception: flash-lite is forbidden for
    # character naming by product rule, guarded in _phase_model below).
    PHASE_TEMPERATURES: dict[str, float] = {
        "treatment": 0.7,
        # Per-act beat-sheet fill is strict structured planning: cooler
        # than free treatment prose for tighter schema obedience.
        "beat_sheet": 0.4,
        "act": 0.6,
        "scene": 0.5,
        "dialogue": 0.7,
        "continuity": 0.2,
        "judge": 0.15,
        "director": 0.3,
        "character_cast": 0.88,
        "default": 0.3,
    }

    _PHASE_MODEL_FIELDS: dict[str, str] = {
        "treatment": "screenwriter_model_treatment",
        "beat_sheet": "screenwriter_model_beat_sheet",
        "act": "screenwriter_model_act",
        "scene": "screenwriter_model_scene",
        "dialogue": "screenwriter_model_dialogue",
        "continuity": "screenwriter_model_continuity",
        "judge": "screenwriter_model_judge",
        "director": "screenwriter_model_director",
        "character_cast": "screenwriter_model_character_cast",
    }

    def _phase_model(self, phase: str) -> str:
        # Explicit per-request llm_config.model (the 50-Scene provider card)
        # wins over phase routing for every phase of this request; otherwise
        # route per phase as before.
        settings = get_settings()
        if getattr(self, "_explicit_model_override", False):
            candidate = self.model
        else:
            field = self._PHASE_MODEL_FIELDS.get(phase)
            if not field:
                return self.model
            candidate = str(getattr(settings, field, "") or "").strip()
            if not candidate:
                # beat_sheet defaults to empty = inherit treatment routing
                # (preserves pre-audit behavior); configuring
                # SCREENWRITER_MODEL_BEAT_SHEET (e.g. "muse") routes
                # per-act fill independently.
                if phase == "beat_sheet":
                    candidate = str(
                        getattr(settings, "screenwriter_model_treatment", "") or self.model
                    )
                else:
                    candidate = self.model
        # Product rule: character naming must never run on the flash-lite
        # default. Redirect to the character_cast combo routing instead.
        if phase == "character_cast" and "flash-lite" in (candidate or "").lower():
            fallback = str(
                getattr(settings, "screenwriter_model_character_cast", "") or ""
            ).strip()
            routed = fallback if fallback and "flash-lite" not in fallback.lower() else "geminis"
            logger.warning(
                "character_cast_flash_lite_guard candidate=%s routed=%s",
                candidate,
                routed,
            )
            return routed
        return candidate

    def _genlog(self, stage: str, message: str, level: str = "info") -> None:
        """Emit a live-generation-log entry when a project_id was attached by the handler."""
        project_id = getattr(self, "generation_project_id", None)
        if not project_id:
            return
        try:
            from backend.app.domain.generation_log import emit

            emit(str(project_id), stage, message, level=level)
        except Exception:
            pass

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

    async def _resolve_required_beats(
        self,
        treatment: dict[str, Any] | None,
        *,
        bounds: list[tuple[int, int]],
        start_scene: int,
        end_scene: int,
        total_scenes: int,
        contract: Any = None,
        project_context: Any = None,
        characters: list[dict[str, Any]] | None = None,
        act_number: int | None = None,
        label: str = "scene generation",
    ) -> tuple[list[Any], str]:
        """Resolve beats covering ``start_scene..end_scene`` or hard-fail.

        Production scale (``total_scenes > BEAT_SHEET_LLM_MAX_SINGLE_CALL``)
        must never fall back to ``derive_beat_scaffold``: a legacy/missing
        beat sheet there would turn a 100/200-scene run into repeated
        template beats. Missing/defective coverage triggers per-act LLM
        fill for only the intersecting windows; if fill is unavailable or
        fails, raise ``ValueError`` (handlers map it to 422). At/below the
        single-call threshold the recorded deterministic scaffold remains
        available for legacy treatments and small fixtures.
        """
        from backend.app.domain.scene_beat_sheet import (
            BEAT_SHEET_LLM_MAX_SINGLE_CALL,
            beats_for_range,
            beats_from_payload,
            derive_beat_scaffold,
            validate_beats_for_range,
        )

        treatment_dict = treatment or {}
        start_scene = int(start_scene)
        end_scene = int(end_scene)
        total_scenes = int(total_scenes)
        all_beats = beats_from_payload(treatment_dict)
        needed = beats_for_range(all_beats, start_scene, end_scene)
        errors = validate_beats_for_range(
            needed,
            start=start_scene,
            end=end_scene,
            act_number=act_number,
            total_scenes=total_scenes,
            extracted_scene_numbers=[b.scene_number for b in all_beats],
        )
        if not errors:
            return all_beats, "llm_treatment"

        if total_scenes <= BEAT_SHEET_LLM_MAX_SINGLE_CALL:
            scaffold = derive_beat_scaffold(
                treatment_dict,
                total_scenes=total_scenes,
                act_bounds=bounds,
                retention_blocks=list(contract.retention_blocks)
                if contract is not None and getattr(contract, "retention_blocks", None) is not None
                else None,
                ledger=_extract_active_ledger(treatment_dict, contract),
            )
            logger.warning(
                "required_beats_derived_scaffold label=%s scenes=%s-%s total_scenes=%s errors=%s",
                label,
                start_scene,
                end_scene,
                total_scenes,
                errors[:3],
            )
            return scaffold, "derived_scaffold"

        cast_str, _names = self._format_cast_continuity_context(
            project_context=project_context,
            characters=characters,
            act_number=act_number,
            total_acts=len(bounds) or None,
        )
        try:
            filled = await self._generate_beat_sheet_per_act(
                treatment_dict,
                bounds=bounds,
                contract=contract,
                cast_str=cast_str,
                window_filter=(start_scene, end_scene),
            )
        except Exception as exc:
            raise ValueError(
                f"Scene beat sheet unavailable for {label} "
                f"(total_scenes={total_scenes} > {BEAT_SHEET_LLM_MAX_SINGLE_CALL}): "
                f"treatment has no valid LLM beats for scenes {start_scene}-{end_scene} "
                f"({'; '.join(errors[:2])}) and per-act fill failed: {exc}. "
                "Regenerate the master treatment instead of generating "
                "template/scaffold scenes."
            ) from exc

        merged: dict[int, Any] = {b.scene_number: b for b in all_beats}
        for beat in filled:
            merged[int(beat.scene_number)] = beat
        merged_beats = [merged[k] for k in sorted(merged)]
        merged_needed = beats_for_range(merged_beats, start_scene, end_scene)
        fill_errors = validate_beats_for_range(
            merged_needed,
            start=start_scene,
            end=end_scene,
            act_number=act_number,
            total_scenes=total_scenes,
            extracted_scene_numbers=[b.scene_number for b in merged_beats],
        )
        if fill_errors:
            raise ValueError(
                f"Scene beat sheet unavailable for {label} "
                f"(total_scenes={total_scenes} > {BEAT_SHEET_LLM_MAX_SINGLE_CALL}): "
                f"per-act fill did not cover scenes {start_scene}-{end_scene}: "
                f"{'; '.join(fill_errors[:3])}. "
                "Regenerate the master treatment instead of generating "
                "template/scaffold scenes."
            )
        self._genlog(
            "beat_sheet",
            f"Beat sheet per-act fill selesai untuk scenes {start_scene}–{end_scene} "
            f"({len(merged_needed)} beat, total {total_scenes} scene)",
            level="success",
        )
        return merged_beats, "llm_per_act_fill"

    async def _generate_beat_sheet_per_act(
        self,
        treatment: dict[str, Any],
        *,
        bounds: list[tuple[int, int]],
        contract: Any = None,
        cast_str: str = "",
        window_filter: tuple[int, int] | None = None,
    ) -> list[Any]:
        """Per-act LLM beat fill for large films (Phase 2 strict path).

        Called only when the treatment response omitted/truncated beats for
        a film above the single-call beat limit. Fill runs per <=25-scene
        window (not per whole act) with one merge-retry per window:
        individually valid beats are kept across attempts and only
        missing/defective scenes are re-requested. Persistent failure
        raises — beats are never silently replaced with a scaffold at
        production scale.
        """
        from backend.app.domain.scene_beat_sheet import (
            SceneBeat,
            beats_from_payload,
            capture_failed_beat_payload,
            repair_beat_emotional_equality,
            summarize_beat_payload,
            validate_beats_for_range,
        )

        collected: list[SceneBeat] = []
        _film_total = max((e for _s, e in bounds), default=0)
        _windows = beat_fill_windows(bounds)
        if window_filter is not None:
            _lo, _hi = int(window_filter[0]), int(window_filter[1])
            _windows = [
                w for w in _windows if not (w[2] < _lo or w[1] > _hi)
            ]
        # Anti-padding/anti-looping scale contract for every fill window.
        _scale_beat_block = _build_scale_contract_prompt_block(
            treatment=treatment, total_scenes=_film_total
        )
        self._genlog(
            "beat_sheet",
            f"Beat sheet per-act fill dimulai untuk {len(_windows)} window "
            f"(total {_film_total} scene, model {self._phase_model('beat_sheet')})…",
        )
        for act_idx, start, end in _windows:
            act_info = next(
                (a for a in (treatment.get("acts") or []) if isinstance(a, dict) and int(a.get("act_number") or 0) == act_idx),
                {},
            )
            feedback = ""
            act_beats: list[SceneBeat] = []
            _valid_by_number: dict[int, SceneBeat] = {}
            payload: dict[str, Any] = {}
            errors: list[str] = []
            for attempt in range(2):
                self._genlog(
                    "beat_sheet",
                    f"Beat sheet Act {act_idx} (Scene {start}–{end}) — LLM call "
                    f"attempt {attempt + 1}/2 (model {self._phase_model('beat_sheet')})…",
                    level="warn" if attempt else "info",
                )
                prompt = (
                    f"Plan the scene beat sheet for Act {act_idx} (Scenes {start}-{end}) of '{treatment.get('title', 'Feature Film')}'.\n"
                    f"Logline: {treatment.get('logline', '')}\nTheme: {treatment.get('theme', '')}\n"
                    f"Act goal: {act_info.get('dramatic_goal', '')}\nKey beat: {act_info.get('key_beat', '')}\n"
                    f"Plant/payoff ledger: {treatment.get('plant_and_payoff_map') or []}\n"
                    f"Cast:\n{cast_str[:1800]}\n"
                    f"{_scale_beat_block}\n"
                    + (f"{feedback}\n" if feedback else "")
                    + f"Return STRICT JSON exactly in this shape: "
                    f'{{"scene_beat_sheet": [{{"scene_number": {start}, "act_number": {act_idx}, …}}]}} '
                    f"with exactly Scenes {start}-{end} (one beat per scene, in order). "
                    "scene_number MUST be a plain integer (not \"Scene N\" text). "
                    "Each beat needs scene_number, act_number, slugline, narrative_goal, dramatic_objective, "
                    "character_objective, conflict, obstacle, emotional_state_before, emotional_state_after "
                    "(different from before), information_revealed, decision_or_reversal, setup_references, "
                    "payoff_references (scenes inside the film range only), continuity_requirements, "
                    "transition_to_next_scene, estimated_duration_seconds, previous_condition, new_condition, causal_parent_scene (scene_number-1 unless a setup scene truly causes it), status_change, misbelief_challenged, fear_triggered, price_paid, relationship_before, relationship_after, emotion_subject, tension_level (0-10), is_turning_point, micro_beat. Every scene must change the situation. "
                    "Keep EVERY text field to ONE short sentence (max ~25 words): concise beats, no essays, "
                    "no repeated prose — output budget goes to coverage, not verbosity."
                )
                payload = await self._call_llm(
                    [
                        {"role": "system", "content": SCREENWRITER_BLUEPRINT_SYSTEM_PROMPT},
                        {"role": "user", "content": prompt},
                    ],
                    retry_on_parse_error=True,
                    phase="beat_sheet",
                    response_format={"type": "json_object"},
                )
                all_beats = beats_from_payload(payload)
                _repaired = sum(
                    1 for _b in all_beats
                    if start <= _b.scene_number <= end and repair_beat_emotional_equality(_b)
                )
                if _repaired:
                    logger.warning(
                        "beat_emotional_repaired act=%s scenes=%d-%d count=%s",
                        act_idx, start, end, _repaired,
                    )
                # Merge-retry partition: keep every individually valid beat
                # across attempts; only missing/defective scenes remain for
                # the bounded retry instead of regenerating the window.
                _defect_errors: list[str] = []
                for _b in all_beats:
                    if not (start <= _b.scene_number <= end):
                        continue
                    _berrs = validate_beats_for_range(
                        [_b],
                        start=_b.scene_number,
                        end=_b.scene_number,
                        act_number=act_idx,
                        total_scenes=_film_total or None,
                    )
                    if _berrs:
                        _defect_errors.extend(_berrs)
                    elif _b.scene_number not in _valid_by_number:
                        _valid_by_number[_b.scene_number] = _b
                act_beats = [
                    _valid_by_number[s]
                    for s in sorted(_valid_by_number)
                    if start <= s <= end
                ]
                _missing = [
                    s for s in range(start, end + 1) if s not in _valid_by_number
                ]
                errors = (
                    ([f"beats missing scenes: {_missing[:20]}"] if _missing else [])
                    + _defect_errors
                )
                if not act_beats and not all_beats:
                    # Zero-extraction diagnostic (mirrors
                    # validate_beats_for_range): the retry prompt and the
                    # final failure must say WHY nothing was extracted, not
                    # only which scenes are missing.
                    errors.append(
                        "no valid beats extracted from payload for this act "
                        "(see beats_from_payload_empty / beat_sheet_postmortem diagnostics)"
                    )
                coverage = not errors
                if coverage:
                    self._genlog(
                        "validation",
                        f"Beat sheet Act {act_idx} (Scene {start}–{end}) lolos validasi "
                        f"({len(act_beats)} beat, attempt {attempt + 1}/2)",
                        level="success",
                    )
                    break
                summary = summarize_beat_payload(payload)
                self._genlog(
                    "validation",
                    f"Validasi beat sheet Act {act_idx} gagal attempt {attempt + 1}/2: "
                    + "; ".join(errors[:2])
                    + f" (extracted scenes={summary['extracted_scene_numbers'][:10]}, "
                    f"raw={summary['raw_candidate_count']}, dropped={summary['dropped_count']})",
                    level="warn",
                )
                if attempt == 1:
                    capture_failed_beat_payload(
                        payload, act_number=act_idx, attempt=attempt + 1, errors=errors
                    )
                    logger.error(
                        "beat_sheet_per_act_failed act=%s scenes=%d-%d attempts=2 model=%s "
                        "errors=%s extracted_scenes=%s payload_summary=%s",
                        act_idx, start, end, self._phase_model("beat_sheet"),
                        errors[:4], summary["extracted_scene_numbers"][:20], summary,
                    )
                    self._genlog(
                        "beat_sheet",
                        f"Beat sheet Act {act_idx} gagal setelah retry: {'; '.join(errors[:2])}",
                        level="error",
                    )
                    raise RuntimeError(
                        f"Polya AI Screenwriter: beat sheet generation failed for Act {act_idx} "
                        f"after retry: {'; '.join(errors[:4])}"
                    )
                feedback = "VALIDATION FAILED — fix every item:\n" + "\n".join(f"- {e}" for e in errors[:10])
                logger.warning(
                    "beat_sheet_fill_retry act=%s attempt=%s errors=%s extracted_scenes=%s",
                    act_idx, attempt + 1, errors[:4], summary["extracted_scene_numbers"][:20],
                )
                self._genlog(
                    "beat_sheet",
                    f"Retry beat sheet Act {act_idx} — mengirim ulang dengan feedback validasi…",
                    level="warn",
                )
            collected.extend(act_beats)
        self._genlog(
            "beat_sheet",
            f"Beat sheet per-act fill selesai ({len(collected)} beat untuk {_film_total} scene)",
            level="success",
        )
        return collected

    def _batch_deadline(self, batch_timeout: float | None = None) -> float | None:
        """Monotonic deadline for a whole batch, or None when disabled."""
        timeout = self.batch_timeout if batch_timeout is None else float(batch_timeout)
        return time.monotonic() + timeout if timeout and timeout > 0 else None

    def _deadline_credits(self) -> dict[float, float]:
        credits = getattr(self, "_deadline_credit_s", None)
        if credits is None:
            credits = {}
            self._deadline_credit_s = credits
        return credits

    def _effective_deadline(self, deadline: float | None) -> float | None:
        # Provider-mandated pauses earn deadline credit per shared batch
        # deadline, so idling out a cooldown never burns the batch budget.
        if deadline is None:
            return None
        return deadline + self._deadline_credits().get(deadline, 0.0)

    async def _provider_pause(
        self, seconds: float, deadline: float | None, phase: str, model: str
    ) -> None:
        """Sleep for a provider-dictated pause, extending the batch deadline."""
        seconds = max(0.0, float(seconds))
        if seconds <= 0:
            return
        if deadline is not None:
            credits = self._deadline_credits()
            credits[deadline] = credits.get(deadline, 0.0) + seconds
        await self._interruptible_sleep(seconds, deadline, phase, model)

    def _fallback_candidates(self, primary: str) -> list[str]:
        """Ordered combo/API candidates for one logical LLM call.

        Primary routed model first, then the configured 9Router fallback
        combos. A candidate sitting in a long provider cooldown (>60s) is
        deprioritised behind cooled-down candidates (stable order), so
        successive calls rotate across combos instead of queueing behind
        one throttled pool; hot candidates are still tried last.
        """
        fallbacks = [
            m.strip()
            for m in str(getattr(self, "model_fallbacks", "") or "").split(",")
            if m.strip()
        ]
        ordered: list[str] = []
        for m in [primary, *fallbacks]:
            if m and m not in ordered:
                ordered.append(m)
        now = time.monotonic()
        cooled = [m for m in ordered if _MODEL_COOLDOWN_UNTIL.get(m, 0.0) - now <= 60.0]
        hot = [m for m in ordered if _MODEL_COOLDOWN_UNTIL.get(m, 0.0) - now > 60.0]
        return cooled + hot

    async def _respect_provider_pacing(
        self, model: str, phase: str, deadline: float | None
    ) -> None:
        """Wait out the per-model cooldown and enforce the inter-call interval.

        Module-level state paces across engine instances, so concurrent
        generations cannot burst the same upstream credential. The wait
        earns deadline credit via _provider_pause.
        """
        interval = _llm_min_interval_s()
        async with _model_pacing_lock():
            now = time.monotonic()
            wait = 0.0
            cooldown_until = _MODEL_COOLDOWN_UNTIL.get(model, 0.0)
            if cooldown_until > now:
                wait = max(wait, cooldown_until - now)
            last_at = _MODEL_LAST_CALL_AT.get(model)
            if last_at is not None and interval > 0:
                wait = max(wait, last_at + interval - now)
            if wait > 0:
                logger.warning(
                    "Polya AI provider pacing phase=%s model=%s: waiting %.1fs "
                    "(cooldown/interval).",
                    phase,
                    model,
                    wait,
                )
                await self._provider_pause(wait, deadline, phase, model)
            _MODEL_LAST_CALL_AT[model] = time.monotonic()

    def _scene_chunk_size(self) -> int:
        raw = getattr(self, "scene_chunk_size", None)
        if raw is None:
            try:
                raw = getattr(get_settings(), "screenwriter_scene_chunk_size", 3)
            except Exception:
                raw = 3
        try:
            return max(1, int(raw or 3))
        except (TypeError, ValueError):
            return 3

    def _last_call_was_truncated(self) -> bool:
        prov = getattr(self, "last_call_provenance", None)
        return isinstance(prov, dict) and prov.get("finish_reason") == "length"

    def _check_cancelled(self, phase: str, model: str, deadline: float | None = None) -> None:
        if self.cancel_event is not None and self.cancel_event.is_set():
            raise asyncio.CancelledError(f"LLM generation cancelled (phase={phase}, model={model})")
        if deadline is not None and time.monotonic() >= self._effective_deadline(deadline):
            raise TimeoutError(
                f"LLM batch deadline exceeded (phase={phase}, model={model}): "
                f"batch_timeout={self.batch_timeout:.0f}s"
            )

    async def _interruptible_sleep(
        self, seconds: float, deadline: float | None, phase: str, model: str
    ) -> None:
        """Sleep that wakes immediately on cancel or batch-deadline expiry."""
        wait_for = max(0.0, float(seconds))
        eff_deadline = self._effective_deadline(deadline)
        if eff_deadline is not None:
            wait_for = min(wait_for, max(0.0, eff_deadline - time.monotonic()))
        if self.cancel_event is not None:
            try:
                await asyncio.wait_for(self.cancel_event.wait(), timeout=wait_for)
            except asyncio.TimeoutError:
                pass
            else:
                raise asyncio.CancelledError(f"LLM generation cancelled (phase={phase}, model={model})")
        elif wait_for > 0:
            await asyncio.sleep(wait_for)
        self._check_cancelled(phase, model, deadline)

    async def _post_streaming(
        self, url, headers, payload, timeout_s, deadline, phase, model
    ) -> _StreamedResponse:
        """Stream one chat completion, assembling delta content.

        Returns a response-like object (.status_code/.text/.json()) so the
        caller's handling matches the buffered path. Emits throttled genlog
        heartbeats while tokens arrive. Endpoints ignoring stream=true get
        a plain-JSON fallback parse. Transport errors propagate unchanged.
        """
        started = time.monotonic()
        parts: list[str] = []
        raw_parts: list[str] = []
        total_chars = 0
        finish_reason = None
        last_emit = 0.0
        next_mark = 4000
        request = httpx.Request("POST", url)
        stream_payload = {**payload, "stream": True}
        async with httpx.AsyncClient(
            timeout=httpx.Timeout(timeout_s, connect=10.0)
        ) as client:
            async with client.stream(
                "POST", url, headers=headers, json=stream_payload
            ) as resp:
                if resp.status_code != 200:
                    body = await resp.aread()
                    return _StreamedResponse(
                        resp.status_code,
                        {},
                        body.decode("utf-8", "replace"),
                        headers=dict(resp.headers),
                    )
                async for line in resp.aiter_lines():
                    self._check_cancelled(phase, model, deadline)
                    if time.monotonic() - started > timeout_s:
                        raise httpx.ReadTimeout(
                            f"LLM stream exceeded attempt cap {timeout_s:.0f}s",
                            request=request,
                        )
                    raw_parts.append(line)
                    if not line.startswith("data:"):
                        continue
                    data = line[5:].strip()
                    if data == "[DONE]":
                        break
                    try:
                        obj = json.loads(data)
                        choice = (obj.get("choices") or [{}])[0]
                        delta = choice.get("delta") or {}
                        content = delta.get("content") or ""
                        if content:
                            parts.append(content)
                            total_chars += len(content)
                        if choice.get("finish_reason"):
                            finish_reason = choice["finish_reason"]
                    except Exception:
                        continue
                    now = time.monotonic()
                    if parts and (now - last_emit >= 2.0 or total_chars >= next_mark):
                        last_emit = now
                        while total_chars >= next_mark:
                            next_mark += 4000
                        self._genlog(
                            "stream",
                            f"LLM {phase} streaming ({model}): {total_chars} karakter diterima…",
                        )
        content = "".join(parts)
        if not content:
            try:
                envelope = json.loads("\n".join(raw_parts))
                choice = (envelope.get("choices") or [{}])[0]
                content = ((choice.get("message") or {}).get("content") or "")
                finish_reason = choice.get("finish_reason") or finish_reason
            except Exception:
                # Empty/unparseable stream: return an empty-content envelope
                # so the caller takes the same repair-retry path as a
                # buffered empty response.
                content = ""
        data = {
            "choices": [
                {"message": {"content": content}, "finish_reason": finish_reason}
            ]
        }
        return _StreamedResponse(200, data, "")

    async def _call_llm(
        self,
        messages: list[dict[str, str]],
        retry_on_parse_error: bool = True,
        phase: str = "default",
        *,
        _deadline: float | None = None,
        batch_timeout: float | None = None,
        response_format: dict[str, Any] | None = None,
        scene_count: int | None = None,
    ) -> dict[str, Any]:
        """Execute chat completion request with JSON syntax enforcement.

        This layer validates SYNTAX only: the response must parse to a JSON
        object (``_clean_and_parse_json``). Content contract (required
        fields, types, scene/beat coverage) is the caller's job, so a
        parseable but schema-wrong payload returns here and fails there.

        Failure handling rotates across 9Router combos: the routed model
        is tried first (2 attempts, provider cooldown honoured in full),
        then each configured fallback combo (see _fallback_candidates).
        A long provider reset (>30s) breaks to the next candidate instead
        of idling on a throttled pool. Cancel/deadline always propagate.
        """
        url = f"{self.base_url.rstrip('/')}/chat/completions"
        headers = {
            "Authorization": f"Bearer {self.api_key}",
            "Content-Type": "application/json",
        }
        routed_model = self._phase_model(phase)
        temperature = self.PHASE_TEMPERATURES.get(phase, 0.3)
        _request_id = str(uuid.uuid4())
        self.last_call_provenance = {
            "request_id": _request_id,
            "phase": phase,
            "provider_name": self.provider_name,
            "model": routed_model,
            "model_requested": self.model,
            "model_resolved": routed_model,
            "temperature": temperature,
            "attempts": 0,
        }
        payload = {
            "model": routed_model,
            "messages": messages,
            # Structured-output format is caller-selectable; the safe
            # default stays json_object because 9Router providers are
            # heterogeneous (strict json_schema is rejected by some
            # flash-lite channels). Per-act beat fill passes json_object
            # explicitly and relies on prompt-shape + validation instead.
            "response_format": response_format or {"type": "json_object"},
            "temperature": temperature,
            "max_tokens": 32768,
            "stream": False,
        }

        # Batch deadline spans attempts AND the parse-repair recursion
        # below, so retries can never multiply past it (Agent 2). Callers
        # that loop over chunks pass one shared _deadline; a direct call
        # gets its own deadline from batch_timeout/settings.
        deadline = _deadline
        if deadline is None and batch_timeout is None and self.batch_timeout and self.batch_timeout > 0:
            # Only auto-deadline direct calls (no caller-supplied deadline):
            # chunk loops pass _deadline explicitly for the whole batch.
            deadline = self._batch_deadline()
        elif deadline is None and batch_timeout is not None:
            deadline = self._batch_deadline(batch_timeout)

        _prompt_chars = sum(len(str(m.get("content") or "")) for m in (messages or []))
        _prompt_tokens_est = max(1, _prompt_chars // 4) if _prompt_chars > 0 else 0
        _computed_deadline_s = (
            round(max(0.0, deadline - time.monotonic()), 2)
            if deadline is not None
            else None
        )
        self.last_call_provenance["prompt_chars"] = _prompt_chars
        self.last_call_provenance["prompt_tokens_est"] = _prompt_tokens_est
        if scene_count is not None:
            self.last_call_provenance["scene_count"] = int(scene_count)
        if _computed_deadline_s is not None:
            self.last_call_provenance["computed_deadline_s"] = _computed_deadline_s

        candidates = self._fallback_candidates(routed_model)
        # Explicit card routing is authoritative for client/auth errors:
        # a 400/401/403/404 must surface immediately (below) instead of
        # being masked by rotation. Transient failures (429/5xx/timeout/
        # transport) may still rotate across SCREENWRITER_MODEL_FALLBACKS
        # with real LLM inference only — never mock data. Off-router
        # cards (card endpoint differs from the configured 9Router base)
        # keep their designed rotation onto the configured combos.
        _explicit_card = bool(
            getattr(self, "_explicit_card_credentials", False)
            or getattr(self, "_explicit_route", False)
        )
        _explicit_route = _explicit_card and not bool(
            getattr(self, "_explicit_offrouter", False)
        )
        attempts_per_candidate = 2
        active_model = candidates[0]
        raw_content = ""
        last_exc: Exception | None = None
        candidate_error: Exception | None = None
        last_http_error: tuple[int, str, str] | None = None
        succeeded = False
        for candidate_idx, active_model in enumerate(candidates):
            if candidate_idx > 0:
                logger.warning(
                    "Polya AI LLM fallback phase=%s: %s -> %s (previous combo failed).",
                    phase,
                    candidates[candidate_idx - 1],
                    active_model,
                )
            payload["model"] = active_model
            # Off-router explicit card: candidate 0 hits the card endpoint;
            # fallbacks hit the configured 9Router endpoint/key.
            if getattr(self, "_explicit_offrouter", False) and candidate_idx > 0:
                url = f"{self._configured_base_url}/chat/completions"
                headers = {
                    "Authorization": f"Bearer {self._configured_api_key}",
                    "Content-Type": "application/json",
                }
            self.last_call_provenance["base_url"] = _safe_llm_base_url(url)
            self.last_call_provenance["model_actual"] = active_model
            self.last_call_provenance["fallback_used"] = candidate_idx > 0
            self.last_call_provenance["candidates_tried"] = candidates[: candidate_idx + 1]
            if active_model != routed_model:
                self.last_call_provenance["fallback_from"] = routed_model
            for attempt in range(1, attempts_per_candidate + 1):
                self._check_cancelled(phase, active_model, deadline)
                await self._respect_provider_pacing(active_model, phase, deadline)
                self.last_call_provenance["model"] = active_model
                self.last_call_provenance["attempts"] = int(
                    self.last_call_provenance.get("attempts") or 0
                ) + 1
                # Per-attempt HTTP timeout precedence (P0-1):
                # 1) explicit constructor/LLM_TIMEOUT_SECONDS override,
                # 2) finite phase cap (treatment 600s, scene/act 300s, ...),
                # 3) llm_timeout_seconds default — always bounded by the
                # remaining batch deadline. Previously min(180, cap, ...)
                # silently clamped treatment to 180s and 600s never applied.
                _phase_cap = _phase_attempt_timeout_cap(phase)
                if getattr(self, "_explicit_timeout", False):
                    request_timeout = float(self.timeout)
                elif _phase_cap != float("inf"):
                    request_timeout = float(_phase_cap)
                else:
                    request_timeout = float(self.timeout)
                if deadline is not None:
                    remaining_budget = max(0.001, self._effective_deadline(deadline) - time.monotonic())
                    request_timeout = min(request_timeout, remaining_budget)
                    has_retry_budget = (attempt < attempts_per_candidate) or (
                        candidate_idx < len(candidates) - 1
                    )
                    if has_retry_budget and remaining_budget > 45.0 and request_timeout >= remaining_budget * 0.85:
                        request_timeout = min(request_timeout, max(30.0, remaining_budget * 0.65))
                _attempt_started = time.monotonic()
                try:
                    if phase == "scene":
                        _stream_task = asyncio.ensure_future(
                            self._post_streaming(
                                url, headers, payload, request_timeout, deadline, phase, active_model
                            )
                        )
                        _waiters = {_stream_task}
                        _cancel_waiter = None
                        if self.cancel_event is not None:
                            _cancel_waiter = asyncio.ensure_future(self.cancel_event.wait())
                            _waiters.add(_cancel_waiter)
                        try:
                            _done, _pending = await asyncio.wait(
                                _waiters, timeout=request_timeout, return_when=asyncio.FIRST_COMPLETED
                            )
                        except asyncio.CancelledError:
                            _stream_task.cancel()
                            raise
                        finally:
                            if _cancel_waiter is not None:
                                _cancel_waiter.cancel()
                        if _cancel_waiter is not None and _cancel_waiter in _done and _stream_task not in _done:
                            _stream_task.cancel()
                            raise asyncio.CancelledError(
                                f"LLM generation cancelled (phase={phase}, model={active_model})"
                            )
                        if _stream_task not in _done:
                            _stream_task.cancel()
                            if deadline is not None and time.monotonic() >= deadline:
                                raise TimeoutError(
                                    f"LLM batch deadline exceeded (phase={phase}, model={active_model}): "
                                    f"attempt timeout {request_timeout:.1f}s"
                                )
                            raise httpx.ReadTimeout(
                                f"LLM call timed out after {request_timeout:.1f}s",
                                request=httpx.Request("POST", url),
                            )
                        resp = _stream_task.result()
                    else:
                        async with httpx.AsyncClient(timeout=request_timeout) as client:
                            post_task = asyncio.ensure_future(client.post(url, headers=headers, json=payload))
                            waiters = {post_task}
                            cancel_waiter = None
                            if self.cancel_event is not None:
                                cancel_waiter = asyncio.ensure_future(self.cancel_event.wait())
                                waiters.add(cancel_waiter)
                            try:
                                done, _pending = await asyncio.wait(
                                    waiters, timeout=request_timeout, return_when=asyncio.FIRST_COMPLETED
                                )
                            except asyncio.CancelledError:
                                post_task.cancel()
                                raise
                            finally:
                                if cancel_waiter is not None:
                                    cancel_waiter.cancel()
                            if cancel_waiter is not None and cancel_waiter in done and post_task not in done:
                                post_task.cancel()
                                raise asyncio.CancelledError(
                                    f"LLM generation cancelled (phase={phase}, model={active_model})"
                                )
                            if post_task not in done:
                                post_task.cancel()
                                if deadline is not None and time.monotonic() >= deadline:
                                    raise TimeoutError(
                                        f"LLM batch deadline exceeded (phase={phase}, model={active_model}): "
                                        f"attempt timeout {request_timeout:.1f}s"
                                    )
                                # Plain per-attempt timeout: keep the pre-existing
                                # transport-timeout retry behaviour below.
                                raise httpx.ReadTimeout(
                                    f"LLM call timed out after {request_timeout:.1f}s",
                                    request=httpx.Request("POST", url),
                                )
                            resp = post_task.result()
                    self.last_call_provenance["http_status"] = int(resp.status_code)
                    _elapsed_s = round(time.monotonic() - _attempt_started, 2)
                    logger.info(
                        "llm_attempt request_id=%s phase=%s provider_name=%s base_url=%s model_requested=%s model_resolved=%s model_actual=%s attempt=%s http_status=%s fallback_used=%s scene_count=%s prompt_chars=%s prompt_tokens_est=%s computed_deadline_s=%s request_timeout_s=%.1f elapsed_s=%.2f",
                        _request_id, phase, self.provider_name, _safe_llm_base_url(url),
                        self.model, routed_model, active_model, attempt, int(resp.status_code), candidate_idx > 0,
                        scene_count, _prompt_chars, _prompt_tokens_est, _computed_deadline_s, request_timeout, _elapsed_s,
                    )
                except asyncio.CancelledError:
                    raise
                except TimeoutError:
                    # Batch deadline hit inside the wait above: never retry past it.
                    self._check_cancelled(phase, active_model, deadline)
                    raise
                except (httpx.TimeoutException, httpx.TransportError) as exc:
                    last_exc = exc
                    _elapsed_s = round(time.monotonic() - _attempt_started, 2)
                    logger.warning(
                        "Polya AI completion transport error request_id=%s phase=%s model=%s (attempt %s/%s) scene_count=%s prompt_chars=%s prompt_tokens_est=%s computed_deadline_s=%s request_timeout_s=%.1f elapsed_s=%.2f: %r",
                        _request_id, phase, active_model, attempt, attempts_per_candidate,
                        scene_count, _prompt_chars, _prompt_tokens_est, _computed_deadline_s, request_timeout, _elapsed_s, exc,
                    )
                    # Any transport failure rotates to the next combo when
                    # fallbacks remain: retrying a failed/hanging combo
                    # burns the batch deadline before fallback gets a
                    # chance. The failed combo also earns a cooldown so
                    # later calls deprioritise it behind healthy combos.
                    _is_timeout = isinstance(exc, httpx.TimeoutException)
                    _next = (
                        candidates[candidate_idx + 1]
                        if candidate_idx < len(candidates) - 1
                        else None
                    )
                    if _next is not None:
                        _MODEL_COOLDOWN_UNTIL[active_model] = time.monotonic() + (
                            300.0 if _is_timeout else 60.0
                        )
                        _record_model_failure(
                            phase, active_model,
                            "timeout" if _is_timeout else "transport",
                            repr(exc), f"fallback:{_next}",
                        )
                        candidate_error = exc
                        break
                    if attempt < attempts_per_candidate:
                        await self._interruptible_sleep(2.0, deadline, phase, active_model)
                        continue
                    _record_model_failure(
                        phase, active_model,
                        "timeout" if _is_timeout else "transport",
                        repr(exc), "abort",
                    )
                    candidate_error = exc
                    break

                if resp.status_code != 200:
                    if resp.status_code in (429, 500, 502, 503, 504):
                        # Honour the provider's own reset window in full (never
                        # hammer past a 429: capped sleeps are what escalate a
                        # throttle into a key suspension). The pause earns batch
                        # deadline credit and is remembered as a per-model
                        # cooldown for every later call in this process.
                        _provider_delay = _parse_provider_retry_delay(resp)
                        if _provider_delay is not None:
                            _sleep = _provider_delay + 1.0 + random.uniform(0.0, 1.0)
                        else:
                            _sleep = min(45.0, 2.0 * (3.0 ** (attempt - 1))) + random.uniform(0.0, 1.0)
                        _sleep = min(_sleep, _llm_max_cooldown_s())
                        last_http_error = (resp.status_code, active_model, resp.text[:300])
                        _MODEL_COOLDOWN_UNTIL[active_model] = time.monotonic() + _sleep
                        self.last_call_provenance["provider_cooldown_s"] = round(_sleep, 1)
                        logger.warning(
                            "Polya AI LLM transient HTTP %s phase=%s model=%s (attempt %s/%s); provider cooldown %.0fs.",
                            resp.status_code, phase, active_model, attempt, attempts_per_candidate, _sleep,
                        )
                        # Long reset with fallbacks remaining: rotate now
                        # instead of idling; the cooldown still applies to
                        # later calls that come back to this combo.
                        _next = (
                            candidates[candidate_idx + 1]
                            if candidate_idx < len(candidates) - 1
                            else None
                        )
                        if _next is not None:
                            _record_model_failure(
                                phase, active_model, f"http_{resp.status_code}",
                                resp.text[:200], f"fallback:{_next}",
                            )
                            break
                        if attempt < attempts_per_candidate:
                            await self._provider_pause(_sleep, deadline, phase, active_model)
                            continue
                        _record_model_failure(
                            phase, active_model, f"http_{resp.status_code}",
                            resp.text[:200], "abort",
                        )
                        break
                    # 400/401/403/404 etc: this combo/API is unusable for
                    # this payload (dead member, no credentials, strict
                    # schema rejection). Non-explicit and off-router routes
                    # rotate to the next combo; an explicit on-router card
                    # must abort here so the operator/auth error is never
                    # masked by rotation.
                    last_http_error = (resp.status_code, active_model, resp.text[:300])
                    _has_next = candidate_idx < len(candidates) - 1 and not _explicit_route
                    logger.warning(
                        "Polya AI LLM HTTP %s phase=%s model=%s; %s.",
                        resp.status_code, phase, active_model,
                        "rotating to next fallback combo" if _has_next
                        else "explicit route locked (client/auth error), aborting"
                        if _explicit_route
                        else "no fallback configured for this explicit route, aborting",
                    )
                    _record_model_failure(
                        phase, active_model, f"http_{resp.status_code}",
                        resp.text[:200],
                        f"fallback:{candidates[candidate_idx + 1]}"
                        if _has_next
                        else "abort",
                    )
                    if _explicit_route:
                        # Surface the requested model's own error now:
                        # exactly one outbound call happened for this card.
                        raise RuntimeError(
                            f"Polya AI LLM returned HTTP {resp.status_code} (phase={phase}, model={active_model}): {resp.text[:300]}"
                        )
                    break

                try:
                    data = resp.json()
                    raw_content = data["choices"][0]["message"]["content"]
                    _finish_reason = data["choices"][0].get("finish_reason")
                    self.last_call_provenance["finish_reason"] = _finish_reason
                    self.last_call_provenance["truncated"] = _finish_reason == "length"
                    if _finish_reason == "length":
                        logger.warning(
                            "Polya AI LLM output truncated phase=%s model=%s (finish_reason=length)",
                            phase, active_model,
                        )
                        _record_model_failure(
                            phase, active_model, "truncated",
                            "finish_reason=length", "chunk_retry",
                        )
                except Exception as exc:
                    last_exc = exc
                    raise RuntimeError(
                        f"Polya AI Screenwriter call failed (phase={phase}, model={active_model}): {exc}"
                    ) from exc
                succeeded = True
                break
            if succeeded:
                break

        if not succeeded:
            if last_http_error is not None:
                _status, _failed_model, _text = last_http_error
                raise RuntimeError(
                    f"Polya AI LLM returned HTTP {_status} (phase={phase}, model={_failed_model}): {_text}"
                )
            if candidate_error is not None:
                raise RuntimeError(
                    f"Polya AI Screenwriter call failed (phase={phase}, model={active_model}): {type(candidate_error).__name__}: {candidate_error}"
                ) from candidate_error
            if last_exc is not None:
                raise RuntimeError(
                    f"Polya AI Screenwriter call failed (phase={phase}, model={active_model}): {last_exc}"
                ) from last_exc

        parsed = self._clean_and_parse_json(raw_content)
        if parsed is not None:
            try:
                from backend.app.domain.blueprint_domains import estimate_tokens as _est_tokens

                _prompt_chars = sum(len(str(m.get("content") or "")) for m in messages if isinstance(m, dict))
                self.token_ledger.append(
                    {
                        "phase": phase,
                        "model": active_model,
                        "prompt_chars": _prompt_chars,
                        "estimated_tokens": _est_tokens("x" * _prompt_chars),
                        "response_chars": len(raw_content or ""),
                        "attempts": int(self.last_call_provenance.get("attempts") or 1),
                    }
                )
            except Exception:
                pass  # telemetry must never break generation
            return parsed

        _was_truncated = bool(self.last_call_provenance.get("finish_reason") == "length")
        # For scene chunk calls, unparseable truncated output must trigger
        # immediate chunk-halving/retry in the caller instead of burning a
        # full repair call on the same oversized chunk.
        if _was_truncated and phase == "scene":
            raise TruncatedLLMOutputError(
                f"Polya AI LLM output truncated (phase={phase}, model={active_model}, "
                "finish_reason=length): incomplete JSON"
            )

        # Auto-retry 1x if JSON syntax parse failed. The repair prompt names
        # the specific syntax failure so the model fixes that, not a guess.
        if retry_on_parse_error:
            _syntax_reason = (
                "the response was truncated (finish_reason=length)"
                if _was_truncated
                else (
                    "the response was empty"
                    if not raw_content or not raw_content.strip()
                    else "the response was not parseable JSON"
                )
            )
            logger.warning("Polya AI returned invalid JSON (%s). Attempting 1x structured repair retry.", _syntax_reason)
            repair_messages = list(messages)
            repair_messages.append({"role": "assistant", "content": raw_content})
            repair_messages.append({
                "role": "user",
                "content": (
                    f"Your previous output failed JSON syntax validation: {_syntax_reason}. "
                    + (
                        "Be significantly more concise so the entire JSON object closes cleanly within output limits. "
                        if _was_truncated
                        else ""
                    )
                    + "Fix formatting immediately and output STRICT valid JSON only with no trailing commas or commentary."
                ),
            })
            return await self._call_llm(
                repair_messages, retry_on_parse_error=False, phase=phase, _deadline=deadline,
                response_format=response_format,
            )

        if _was_truncated:
            raise TruncatedLLMOutputError(
                f"Polya AI LLM output truncated (phase={phase}, model={active_model}, "
                f"finish_reason=length): {raw_content[:400]}"
            )

        raise ValueError(
            f"Could not parse valid JSON from Polya AI response (phase={phase}, model={active_model}): {raw_content[:400]}"
        )

    def _clean_and_parse_json(self, raw_str: str) -> dict[str, Any] | None:
        """JSON SYNTAX check only: strip fences/trailing commas, parse, require dict.

        A non-None result means "parseable", never "content-valid" — callers
        must still run their scene/beat content contract over the payload.
        """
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
        forbidden_names: list[str] | None = None,
    ) -> CastEnsembleData:
        """Generate a complete ensemble of 5 to 8 characters with 5 dynamic states per character.

        Characterization fields (role_in_story, personality_traits,
        origin_or_setting, cultural_context, name_rationale) are generated
        BEFORE ``name`` so each name is derived from the character's lakon,
        traits, and world/cultural context. ``forbidden_names`` carries the
        cross-project already-used registry; collisions trigger at most one
        targeted retry, then a fresh fallback rename.
        """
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
        forbidden_keys = _character_name_keys(forbidden_names)
        used_names_block = _already_used_names_block(forbidden_names)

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
{used_names_block}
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
7. CHARACTERIZATION BEFORE NAMING (STRICT FIELD ORDER): For every character, first establish who they are, in this order: role + role_in_story (dramatic function and arc), personality_traits (core desire, flaw, secret, temperament), character_summary, origin_or_setting (culture/origin/faction/era/class inside this world), cultural_context (the naming tradition, language, phonology, and honorific rules of that origin). ONLY THEN write name_rationale (one sentence explaining why the name you are about to choose fits this role, these traits, and this cultural context), and ONLY AFTER name_rationale write name.
8. DYNAMIC NAMING: Each name must be freshly derived from its own characterization and cultural_context — never copied from a stock list, archetype template, or the already-used names above. Names inside one ensemble must be phonetically distinct (no shared distinctive first or last element). Honorifics (titles) only when origin/role warrants them. A name already established INSIDE the synopsis itself may be kept for continuity; all other names must be newly coined for this production.
9. If the already-used block above is empty, still coin every name fresh for this production's world and era; do not fall back to generic fantasy-stock naming.
10. PSYCHOLOGY CARD (every character, before states): want (external goal), need (internal truth they resist), misbelief (the lie they believe), wound_origin (one concrete past event), fear (what the misbelief protects), mask_vs_private_truth (public mask vs private truth that produces contradictory choices), breaking_point (specific condition that breaks them), cost_if_refuses, moral_dilemma_seed, and voice_example_lines (exactly 2 short canonical lines in this character's voice — diction/tactics, not acoustic description). Protagonist and antagonist misbeliefs MUST differ.

OUTPUT SCHEMA (Return strictly this JSON structure, fields in exactly this order per character):
{{
  "cast_rationale": "2-3 sentences explaining why this ensemble creates peak narrative tension for this film.",
  "characters": [
    {{
      "role": "PROTAGONIST | ANTAGONIST | DEUTERAGONIST | MENTOR | ALLY | FOIL | CATALYST",
      "role_in_story": "Specific dramatic function and arc of this character in the synopsis",
      "personality_traits": "Core desire, flaw, secret, and temperament in one concise sentence",
      "character_summary": "1-2 sentences summarizing who this character is in the story.",
      "origin_or_setting": "Culture/origin/faction/era/class of this character inside the world",
      "cultural_context": "Naming tradition: language, phonology, and honorific rules for that origin",
      "name_rationale": "One sentence: why the name chosen next fits this role, these traits, and this cultural context",
      "name": "Freshly derived character name matching role, traits, and cultural context",
      "narrative_summary": "1-2 sentences on their specific narrative function in the synopsis.",
      "base_visual_prompt": "Continuous single paragraph biometric prompt ending with studio gray backdrop.",
      "voice_dna_profile": "Vocal timbre, pitch, cadence, and acoustic texture tailored to this character persona.",
      "want": "External goal this character pursues",
      "need": "Internal truth/need they resist",
      "misbelief": "The lie they believe drives their choices",
      "wound_origin": "One concrete past event that formed the misbelief",
      "fear": "What the misbelief protects them from",
      "mask_vs_private_truth": "Public mask vs private truth",
      "breaking_point": "Specific condition that breaks them",
      "cost_if_refuses": "What refusing the arc costs them",
      "moral_dilemma_seed": "Recurring moral dilemma for this character",
      "voice_example_lines": ["canonical line one in this voice", "canonical line two in this voice"],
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

        raw_json = await self._call_llm(messages, phase="character_cast")
        ensemble = self._normalize_cast_ensemble(
            raw_json, context, forbidden_keys=forbidden_keys
        )
        colliding = _find_colliding_characters(
            [c.name for c in ensemble.characters], forbidden_keys
        )
        if colliding:
            # At most ONE targeted retry naming the conflicting names.
            conflicting = [ensemble.characters[i].name for i in colliding]
            correction = (
                "NAME COLLISION CORRECTION: the previous attempt reused "
                f"already-used name(s): {', '.join(conflicting)}. "
                "Regenerate the full ensemble JSON in the same schema and "
                "field order, keeping each character's role, traits, and "
                "origin, but coin completely fresh names for the colliding "
                "characters (and do not reuse any already-used name anywhere)."
            )
            retry_messages = messages + [{"role": "user", "content": correction}]
            retry_json = await self._call_llm(
                retry_messages, phase="character_cast"
            )
            ensemble = self._normalize_cast_ensemble(
                retry_json, context, forbidden_keys=forbidden_keys
            )
            colliding = _find_colliding_characters(
                [c.name for c in ensemble.characters], forbidden_keys
            )
            if colliding:
                taken = forbidden_keys | {
                    character_name_key(c.name)
                    for idx, c in enumerate(ensemble.characters)
                    if idx not in colliding
                }
                for idx in colliding:
                    fresh = _fresh_fallback_character_name(context, taken)
                    _rename_character_in_place(ensemble.characters[idx], fresh)
                    taken.add(character_name_key(fresh))
        return ensemble

    async def generate_one_character(
        self,
        context: ProjectNarrativeContext,
        sibling_characters: list[dict[str, Any]],
        preferred_role: str | None = None,
        custom_directive: str | None = None,
        forbidden_names: list[str] | None = None,
    ) -> CharacterData:
        """Generate exactly 1 new complementary ensemble character adhering to sibling anti-duplication.

        Effective forbidden set = sibling names (this project) union
        ``forbidden_names`` (cross-project registry); collisions trigger at
        most one targeted retry, then a fresh fallback rename.
        """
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
        sibling_names = [str(c.get("name") or "") for c in sibling_characters]
        forbidden_keys = _character_name_keys(sibling_names) | _character_name_keys(forbidden_names)
        used_names_block = _already_used_names_block(
            [n for n in (forbidden_names or []) if character_name_key(n) not in _character_name_keys(sibling_names)]
        )

        user_prompt = f"""PROJECT PRODUCTION BIBLE & NARRATIVE CONTEXT:
- Film Title: {context.title}
- Core Synopsis & Premise:
{context.synopsis}
- Master Genre & Tone: {context.genre_tone}
- Master Visual Style Code: {context.master_style_code} ({context.style_name}){dna_str}
- World Setting: {context.world_setting}{env_str}{prop_str}
{voice_rag_block}
{used_names_block}
EXISTING SIBLING CAST IN ENSEMBLE (ANTI-DUPLICATION REGISTRY):
{siblings_summary}

MANDATE FOR THIS SINGLE CHARACTER:
1. Create exactly 1 brand new, distinct character that complements the existing cast.
2. STRICT ANTI-DUPLICATION: DO NOT reuse any sibling character names or any already-used name above (honorific/word-order variants count as reuse), do not duplicate existing roles, and ensure strong visual contrast (contrasting age, silhouette, face structure, wardrobe palette).
3. Preferred Role: {preferred_role or 'A vital supporting role (DEUTERAGONIST, MENTOR, ALLY, FOIL, or CATALYST) needed by the synopsis'}.
4. Additional Showrunner Directive: {custom_directive or 'None'}.
5. Must include base_visual_prompt ending with '#D4D4D4' studio backdrop directive and exactly 5 dynamic states (#State 01 to #State 05).
6. CHARACTERIZATION BEFORE NAMING (STRICT FIELD ORDER): Establish role_in_story, personality_traits (desire/flaw/secret/temperament), character_summary, origin_or_setting, and cultural_context (naming tradition of that origin) FIRST; then name_rationale explaining why the name chosen next fits them; ONLY THEN write name, freshly derived from that characterization.

OUTPUT SCHEMA (Return strictly this JSON object, fields in exactly this order):
{{
  "role": "PROTAGONIST | ANTAGONIST | DEUTERAGONIST | MENTOR | ALLY | FOIL | CATALYST",
  "role_in_story": "Specific dramatic function and arc of this character in the synopsis",
  "personality_traits": "Core desire, flaw, secret, and temperament in one concise sentence",
  "character_summary": "1-2 sentences summarizing who this character is in the story.",
  "origin_or_setting": "Culture/origin/faction/era/class of this character inside the world",
  "cultural_context": "Naming tradition: language, phonology, and honorific rules for that origin",
  "name_rationale": "One sentence: why the name chosen next fits this role, these traits, and this cultural context",
  "name": "Freshly derived unique name matching role, traits, and cultural context",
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

        raw_json = await self._call_llm(messages, phase="character_cast")
        char_data = self._normalize_single_character(
            raw_json, context, default_role=preferred_role or "SUPPORTING",
            forbidden_keys=forbidden_keys,
        )
        if character_name_key(char_data.name) in forbidden_keys:
            # At most ONE targeted retry naming the conflicting name.
            correction = (
                "NAME COLLISION CORRECTION: the previous attempt reused "
                f"already-used name '{char_data.name}'. Regenerate the same "
                "character JSON in the same schema and field order, keeping "
                "the role, traits, and origin, but coin a completely fresh "
                "name derived from name_rationale and cultural_context."
            )
            retry_json = await self._call_llm(
                messages + [{"role": "user", "content": correction}],
                phase="character_cast",
            )
            char_data = self._normalize_single_character(
                retry_json, context, default_role=preferred_role or "SUPPORTING",
                forbidden_keys=forbidden_keys,
            )
            if character_name_key(char_data.name) in forbidden_keys:
                fresh = _fresh_fallback_character_name(context, forbidden_keys)
                _rename_character_in_place(char_data, fresh)
        return char_data

    async def regenerate_single_character(
        self,
        context: ProjectNarrativeContext,
        target_character: dict[str, Any],
        sibling_characters: list[dict[str, Any]],
        preserve_role: bool = True,
        custom_directive: str | None = None,
        forbidden_names: list[str] | None = None,
    ) -> CharacterData:
        """Regenerate an existing character with anti-duplication against siblings and avoidance of old version.

        Effective forbidden set = sibling names + the replaced name's key +
        ``forbidden_names`` (cross-project registry); collisions trigger at
        most one targeted retry, then a fresh fallback rename.
        """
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
        sibling_names = [
            str(c.get("name") or "")
            for c in sibling_characters
            if str(c.get("id")) != str(target_character.get("id"))
        ]
        forbidden_keys = (
            _character_name_keys(sibling_names)
            | _character_name_keys(forbidden_names)
            | _character_name_keys([current_name])
        )
        used_names_block = _already_used_names_block(
            [n for n in (forbidden_names or []) if character_name_key(n) not in _character_name_keys(sibling_names + [current_name])]
        )

        user_prompt = f"""PROJECT PRODUCTION BIBLE & NARRATIVE CONTEXT:
- Film Title: {context.title}
- Core Synopsis & Premise:
{context.synopsis}
- Master Genre & Tone: {context.genre_tone}
- Master Visual Style Code: {context.master_style_code} ({context.style_name}){dna_str}
- World Setting: {context.world_setting}{env_str}{prop_str}
{voice_rag_block}
{used_names_block}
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
3. STRICT ANTI-DUPLICATION: DO NOT collide with sibling characters in name, role, or biometric traits, and do not reuse any already-used name above (honorific/word-order variants count as reuse).
4. Additional Showrunner Directive: {custom_directive or 'None'}.
5. Must include base_visual_prompt ending with '#D4D4D4' studio backdrop directive and exactly 5 dynamic states (#State 01 to #State 05).
6. CHARACTERIZATION BEFORE NAMING (STRICT FIELD ORDER): Establish role_in_story, personality_traits (desire/flaw/secret/temperament), character_summary, origin_or_setting, and cultural_context (naming tradition of that origin) FIRST; then name_rationale explaining why the brand-new name chosen next fits them; ONLY THEN write name, freshly derived from that characterization.

OUTPUT SCHEMA (Return strictly this JSON object, fields in exactly this order):
{{
  "role": "{current_role if preserve_role else 'PROTAGONIST | ANTAGONIST | DEUTERAGONIST | MENTOR | ALLY | FOIL | CATALYST'}",
  "role_in_story": "Specific dramatic function and arc of this character in the synopsis",
  "personality_traits": "Core desire, flaw, secret, and temperament in one concise sentence",
  "character_summary": "1-2 sentences summarizing who this character is in the story.",
  "origin_or_setting": "Culture/origin/faction/era/class of this character inside the world",
  "cultural_context": "Naming tradition: language, phonology, and honorific rules for that origin",
  "name_rationale": "One sentence: why the brand-new name chosen next fits this role, these traits, and this cultural context",
  "name": "Brand-new fresh name derived from role, traits, and cultural context (never the replaced name)",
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

        raw_json = await self._call_llm(messages, phase="character_cast")
        expected_role = current_role if preserve_role else "SUPPORTING"
        char_data = self._normalize_single_character(
            raw_json, context, default_role=expected_role,
            forbidden_keys=forbidden_keys,
        )
        if character_name_key(char_data.name) in forbidden_keys:
            # At most ONE targeted retry naming the conflicting name.
            correction = (
                "NAME COLLISION CORRECTION: the previous attempt reused "
                f"already-used name '{char_data.name}'. Regenerate the same "
                "character JSON in the same schema and field order, keeping "
                "the role, traits, and origin, but coin a completely fresh "
                "name derived from name_rationale and cultural_context."
            )
            retry_json = await self._call_llm(
                messages + [{"role": "user", "content": correction}],
                phase="character_cast",
            )
            char_data = self._normalize_single_character(
                retry_json, context, default_role=expected_role,
                forbidden_keys=forbidden_keys,
            )
            if character_name_key(char_data.name) in forbidden_keys:
                fresh = _fresh_fallback_character_name(context, forbidden_keys)
                _rename_character_in_place(char_data, fresh)
        return char_data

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
        forbidden_keys: set[str] | None = None,
    ) -> CastEnsembleData:
        """Validate, sanitize, and enforce 5 to 8 characters with 5 states each.

        Intra-ensemble name duplicates are renamed here via the fresh
        fallback (avoiding ``forbidden_keys`` + already-assigned names);
        collisions against the cross-project forbidden set are detected by
        the caller, which owns the single targeted LLM retry.
        """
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
                forbidden_keys=forbidden_keys,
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

        # Enforce intra-ensemble name uniqueness (normalized keys): later
        # duplicates of an already-assigned name get a fresh fallback name.
        taken_keys = set(forbidden_keys or set())
        assigned_keys: set[str] = set()
        for char in normalized_chars:
            key = character_name_key(char.name)
            if key and key in assigned_keys:
                fresh = _fresh_fallback_character_name(
                    context, taken_keys | assigned_keys
                )
                _rename_character_in_place(char, fresh)
                key = character_name_key(fresh)
            if key:
                assigned_keys.add(key)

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
        forbidden_keys: set[str] | None = None,
    ) -> CharacterData:
        """Sanitize a single character object and guarantee 5 states.

        A missing/placeholder name is replaced by a fresh fallback that
        avoids ``forbidden_keys``. An LLM-provided name that collides with
        the forbidden set is kept here so the caller can run its single
        targeted retry (renaming silently would hide the collision).
        """
        name = " ".join(str(item.get("name") or "").split())
        if not name or name.casefold().startswith("character ") or name.casefold() == "character":
            name = _fresh_fallback_character_name(context, forbidden_keys or set())

        role = str(item.get("role") or default_role).strip().upper()
        role_in_story = str(item.get("role_in_story") or "").strip()
        personality_traits = str(item.get("personality_traits") or "").strip()
        origin_or_setting = str(item.get("origin_or_setting") or "").strip()
        cultural_context = str(item.get("cultural_context") or "").strip()
        name_rationale = str(item.get("name_rationale") or "").strip()
        narrative_summary = str(
            item.get("character_summary")
            or item.get("narrative_summary")
            or role_in_story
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
            role_in_story=role_in_story,
            personality_traits=personality_traits,
            origin_or_setting=origin_or_setting,
            cultural_context=cultural_context,
            name_rationale=name_rationale,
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
                _cid = c.get("character_id") or c.get("id") or existing.get("character_id")
                if _cid:
                    existing["character_id"] = str(_cid).strip()
                _bank_id = c.get("imported_from_bank_id") or existing.get("imported_from_bank_id")
                if _bank_id:
                    existing["imported_from_bank_id"] = str(_bank_id).strip()
                _dlg_mode = c.get("dialogue_mode") or existing.get("dialogue_mode")
                if _dlg_mode:
                    existing["dialogue_mode"] = str(_dlg_mode).strip()
                existing["role"] = c.get("role") or existing.get("role") or "Cast"
                existing["narrative_summary"] = (
                    c.get("narrative_summary")
                    or c.get("narrative_profile")
                    or existing.get("narrative_summary")
                    or ""
                )
                existing["voice_dna_profile"] = c.get("voice_dna_profile") or existing.get("voice_dna_profile") or ""
                _psych = c.get("psychology") if isinstance(c.get("psychology"), dict) else {}
                for _pk in ("want", "need", "misbelief", "wound_origin", "fear", "mask_vs_private_truth", "breaking_point", "cost_if_refuses", "moral_dilemma_seed", "voice_example_lines"):
                    _pv = _psych.get(_pk, c.get(_pk))
                    if _pv:
                        existing[_pk] = _pv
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
            # Check-first rule: never fabricate generic leads for an empty
            # registry. Callers that require a cast guard upstream
            # (CAST_REGISTRY_EMPTY); story-first flows get an honest empty
            # register instead of pinned fake protagonists.
            return "", []

        # Scrub foreign cross-universe lore on bank-imported characters against
        # the active roster + premise before prompt injection.
        from backend.app.domain.canon_sanitizer import (
            collect_project_lore_terms,
            sanitize_imported_character_payload,
        )
        from backend.app.domain.storyline_template import dialogue_mode_for_name

        _active_roster = [e["name"] for e in entries]
        _ctx_premise = ""
        _ctx_extra_terms: list[str] = []
        if isinstance(project_context, ProjectNarrativeContext):
            _ctx_premise = f"{project_context.synopsis} {project_context.world_setting}".strip()
            _ctx_extra_terms = collect_project_lore_terms(
                project={
                    "title": project_context.title,
                    "premise": project_context.synopsis,
                    "world_setting": project_context.world_setting,
                    "props": project_context.props,
                },
                scenes=project_context.storyboard_scenes,
                characters=entries,
                extra_terms=[
                    str(project_context.title or ""),
                    str(project_context.world_setting or ""),
                    *[str(loc[0]) for loc in (project_context.ranked_locations or []) if loc],
                ],
            )
        elif isinstance(project_context, dict):
            _ctx_premise = f"{project_context.get('synopsis') or ''} {project_context.get('world_setting') or ''}".strip()
            _ctx_extra_terms = collect_project_lore_terms(
                project=project_context,
                treatment=project_context.get("treatment") if isinstance(project_context.get("treatment"), dict) else None,
                bible=project_context.get("bible") if isinstance(project_context.get("bible"), dict) else None,
                scenes=project_context.get("scenes") if isinstance(project_context.get("scenes"), list) else None,
                characters=entries,
            )
        for entry in entries:
            if entry.get("imported_from_bank_id"):
                sanitize_imported_character_payload(
                    entry,
                    _active_roster,
                    active_premise=_ctx_premise,
                    extra_allowed_terms=_ctx_extra_terms,
                )
            if not entry.get("dialogue_mode"):
                entry["dialogue_mode"] = dialogue_mode_for_name(
                    entry["name"],
                    None,
                    voice_dna_profile=entry.get("voice_dna_profile"),
                    narrative_summary=entry.get("narrative_summary"),
                )

        sp_lower = (speaking_character or "").strip().lower()
        if sp_lower:
            entries.sort(key=lambda item: (0 if item["name"].lower() == sp_lower else 1))

        target_state_num = cls._resolve_act_to_state_number(act_number, total_acts)
        target_code = f"#State 0{target_state_num}" if target_state_num else None

        has_bank_imports = any(bool(e.get("imported_from_bank_id")) for e in entries)
        lines: list[str] = []
        # Add pinned header + locked roster source-of-truth contract
        lines.append("PINNED CHARACTER IDENTITY REGISTER (ROLE LOCK):")
        for entry in entries:
            lines.append(f"[{entry['name'].upper()}: {entry.get('role', 'Cast')}]")
        lines.append("")
        lines.append(
            "LOCKED IMPORTED CHARACTER ROSTER (HARD SOURCE OF TRUTH):"
            if has_bank_imports
            else "LOCKED CHARACTER ROSTER (HARD SOURCE OF TRUTH):"
        )
        for entry in entries:
            _cid_tag = f"character_id={entry['character_id']}" if entry.get("character_id") else "character_id=unassigned"
            _src_tag = "CHARACTER_BANK" if entry.get("imported_from_bank_id") else "PROJECT_CAST"
            _dlg_tag = entry.get("dialogue_mode") or "VERBAL_ALLOWED"
            lines.append(
                f"- {entry['name']} | {_cid_tag} | role={entry.get('role', 'Cast')} | "
                f"dialogue_mode={_dlg_tag} | source={_src_tag}"
            )
        lines.append(
            "ROSTER GROUNDING RULES: ONLY characters listed in this locked roster may appear, "
            "speak, or be referenced by name. NEVER invent new named characters or import names, "
            "relationships, or lore from outside the active premise. Every character physically "
            "present, reacting, or referenced by pronoun (e.g. his/her/their) in scene prose "
            "MUST be named from this roster and listed in characters_present."
        )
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
            _psych_bits = [
                f"{k}={str(entry.get(k) or '')[:110]}"
                for k in ("want", "need", "misbelief")
                if str(entry.get(k) or "").strip()
            ]
            if _psych_bits:
                parts.append("Psychology card: " + "; ".join(_psych_bits))
            _examples = entry.get("voice_example_lines") or []
            if _examples:
                parts.append("Voice examples (match diction/tactics, do not copy verbatim): " + " / ".join(str(x)[:110] for x in list(_examples)[:2]))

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
            "Do NOT reuse generic stock/trope names or any name listed as already-used in the user prompt.\n"
            "Establish role, traits, and origin BEFORE naming; derive the name from name_rationale + cultural_context.\n"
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
        used_names_block = _already_used_names_block(existing_names)
        if used_names_block:
            user_prompt += f"\n{used_names_block}\n"
        user_prompt += (
            "\nRequirements (characterization BEFORE naming, in this order):\n"
            "1. 'role_in_story': Dramatic function and arc of this character in the story.\n"
            "2. 'personality_traits': Core desire, flaw, secret, and temperament in one concise sentence.\n"
            "3. 'origin_or_setting': Culture/origin/faction/era/class of this character inside the world; reuse the draft's origin when the draft already defines one.\n"
            "4. 'cultural_context': Naming tradition (language, phonology, honorific rules) of that origin.\n"
            "5. 'name_rationale': One sentence explaining why the name chosen next fits the role, traits, and cultural context.\n"
            "6. 'name': Freshly derived character name generated AFTER the fields above; never reuse an already-used name (honorific/word-order variants count as reuse).\n"
            "7. 'role_suggestion': One of 'Protagonist', 'Antagonist', 'Deuteragonist', 'Mentor', or 'Supporting'.\n"
            "8. 'archetype_and_bio': 2-3 sentences detailing dramatic role, core flaw/desire, psychological subtext, and narrative function.\n"
            "9. 'voice_dna_profile': Concise vocal & speech fingerprint (speaking tempo/wps, lexical register, emotional tell, verbal tic or silence habit).\n"
            "10. 'base_visual_prompt': Detailed biometric visual prompt (exact age, ethnicity, facial bone structure, eyes, skin texture, hair, posture, signature costume) ending with 'isolated on a flat seamless Neutral Matte Light-Medium Studio Gray (#D4D4D4) studio background, even softbox lighting, zero environment props or color cast' in one continuous paragraph without raw newlines.\n"
            "11. Output strictly valid flat JSON with keys in this order: 'role_in_story', 'personality_traits', 'origin_or_setting', 'cultural_context', 'name_rationale', 'name', 'role_suggestion', 'archetype_and_bio', 'voice_dna_profile', 'base_visual_prompt'."
        )

        messages = [
            {"role": "system", "content": system_prompt},
            {"role": "user", "content": user_prompt},
        ]
        result = await self._call_llm(
            messages, retry_on_parse_error=True, phase="character_cast"
        )
        # Cross-project dedup: at most ONE targeted retry on collision;
        # a still-colliding name is dropped so the endpoint's collision-
        # avoiding procedural fallback supplies a fresh one.
        forbidden_keys = _character_name_keys(existing_names)
        result_name = str((result or {}).get("name") or "").strip()
        if result_name and character_name_key(result_name) in forbidden_keys:
            correction = (
                "NAME COLLISION CORRECTION: the previous attempt reused "
                f"already-used name '{result_name}'. Regenerate the same JSON "
                "in the same key order, keeping role, traits, and origin, but "
                "coin a completely fresh name derived from name_rationale "
                "and cultural_context."
            )
            retry_result = await self._call_llm(
                messages + [{"role": "user", "content": correction}],
                retry_on_parse_error=True,
                phase="character_cast",
            )
            retry_name = str((retry_result or {}).get("name") or "").strip()
            if retry_name and character_name_key(retry_name) not in forbidden_keys:
                result = retry_result
            elif isinstance(result, dict):
                result = {k: v for k, v in result.items() if k != "name"}
        return result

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
        cast_str, _cast_names_t = self._format_cast_continuity_context(
            project_context=project_context,
            characters=characters,
            act_number=None,
            total_acts=num_acts,
        )

        # Q6 premise authority: deterministic reconciliation BEFORE treatment.
        # Premise is authoritative for core identity; a missing protagonist
        # blocks treatment with requires_human_review (full cast regeneration
        # is human-gated, never automatic). Ghost/place mismatches are
        # recorded in the report without blocking.
        from backend.app.domain.blueprint_presets import reconcile_premise_cast

        _cast_summaries_t: dict[str, str] = {}
        _raw_cast_t: list[dict[str, Any]] = []
        if isinstance(project_context, dict):
            _raw_cast_t = list(project_context.get("cast_characters") or [])
        elif project_context is not None:
            _raw_cast_t = list(getattr(project_context, "cast_characters", []) or [])
        _raw_cast_t += [c for c in (characters or []) if isinstance(c, dict)]
        for _c in _raw_cast_t:
            if str(_c.get("name") or "").strip():
                _cast_summaries_t[str(_c["name"])] = str(
                    _c.get("narrative_summary") or _c.get("narrative_profile") or ""
                )
        _premise_cast_report = reconcile_premise_cast(
            film_premise, list(_cast_names_t or []), _cast_summaries_t
        )
        _protagonist = _premise_cast_report.get("premise_protagonist") or ""
        if (
            _premise_cast_report.get("requires_human_review")
            and _protagonist
            and _protagonist in (_premise_cast_report.get("missing_from_cast") or [])
        ):
            raise RuntimeError(
                "Polya AI Screenwriter: premise-cast reconciliation failed — premise "
                f"protagonist '{_protagonist}' is missing from the cast "
                f"(missing={_premise_cast_report.get('missing_from_cast')}, "
                f"ghosts={_premise_cast_report.get('ghost_names')}). "
                "Full cast regeneration is human-gated (Q6): regenerate or repair "
                "the cast against the premise, then retry treatment."
            )
        if _premise_cast_report.get("requires_human_review"):
            logger.warning(
                "premise_cast_reconciliation_review missing=%s ghosts=%s",
                _premise_cast_report.get("missing_from_cast"),
                _premise_cast_report.get("ghost_names"),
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

        # Scale & Duration Feasibility: anti-padding/anti-looping contract
        # block for the treatment prompt (distinct delta per scene, loop
        # caps, escalating stakes per act). The API gate stamps the
        # authoritative scale_contract on save; the engine stamps its own
        # evaluation here so direct callers persist the same artifact.
        _scale_report = evaluate_scale_feasibility(
            total_scenes,
            cast_count=len(_cast_names_t or []),
            premise_signals=film_premise,
            structure_type=structure_type,
        )
        _scale_prompt_block = build_anti_padding_prompt_block(_scale_report)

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
{blueprint_craft_block}
{_scale_prompt_block}"""

        # Screenwriter/Director RAG removed: the treatment prompt uses only
        # the selected blueprint craft block + project context above.
        rag_telemetry: list[dict[str, Any]] = []

        # Payload economics (2026-12-17 audit): above the single-call beat
        # threshold a full beat sheet cannot fit one treatment response
        # (observed: 1,724 completion tokens for a >60-scene film), so the
        # treatment call must NOT demand it — beats are filled per act by
        # _generate_beat_sheet_per_act. At/below the threshold the single
        # call still carries the beat sheet, with concise-field guidance.
        from backend.app.domain.scene_beat_sheet import BEAT_SHEET_LLM_MAX_SINGLE_CALL

        _large_film = total_scenes > BEAT_SHEET_LLM_MAX_SINGLE_CALL
        if _large_film:
            _beat_requirement = (
                f"SCENE BEAT SHEET REQUIREMENT: do NOT include scene_beat_sheet beats in this response — "
                f"return \"scene_beat_sheet\": [] (empty). For this {total_scenes}-scene film the beat "
                f"sheet is generated per act in a follow-up step; spend your output budget on title, "
                f"logline, theme, dramatic_premise, acts, plant_and_payoff_map and the plan fields."
            )
            _beat_example = "[]"
        else:
            _beat_requirement = (
                f"SCENE BEAT SHEET REQUIREMENT: scene_beat_sheet MUST contain exactly one beat per scene "
                f"from 1 to {total_scenes}, in order, each with every field filled. Every scene must have a "
                f"distinct dramatic objective, conflict, obstacle, emotional shift (before != after), "
                f"information revealed, and decision or reversal. Payoff references must point at scenes "
                f"inside 1..{total_scenes}. Scenes that merely restate the previous scene are a defect. "
                f"Keep EVERY beat text field to ONE short sentence (max ~25 words) — concise beats, no essays."
            )
            _beat_example = """[
    {"scene_number": 1, "act_number": 1, "slugline": "INT. LOCATION - NIGHT", "narrative_goal": "One-sentence dramatic action for this scene (no wardrobe description)", "dramatic_objective": "What must change because this scene happens", "character_objective": "What the lead character wants in this scene", "conflict": "Opposing force in this scene", "obstacle": "Concrete obstacle preventing success", "emotional_state_before": "Start emotion", "emotional_state_after": "End emotion (must differ)", "information_revealed": "New information for the audience", "decision_or_reversal": "Decision or reversal ending the scene", "setup_references": [], "payoff_references": [], "continuity_requirements": [], "transition_to_next_scene": "How consequence carries into the next scene", "estimated_duration_seconds": 8, "previous_condition": "Situation at scene start", "new_condition": "Changed situation at scene end", "causal_parent_scene": 0, "status_change": "What irreversibly changed", "misbelief_challenged": "Belief tested this scene", "dilemma_options": ["Option A and its cost", "Option B and its cost"], "dilemma_chosen": "Option A and its cost", "price_paid": "Concrete price paid", "tension_level": 5, "micro_beat": "Smallest turn beat"}
  ]"""

        prompt += f"""
{_beat_requirement}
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
  "scene_beat_sheet": {_beat_example},
  "fair_play_twist_plan": "Fair-play twist: planted re-readable clues (Acts 1-2) converging in Act 3, resolved by protagonist active choice",
  "micro_fluctuation_plan": "Micro-rhythm variation every 2-4 scenes: tension / organic comedy-irony / intimacy / complication",
  "want_vs_need": "Protagonist WANT vs NEED tension driving the arc",
  "relationship_matrix": [
    {{"pair": "CharacterA-CharacterB", "shared_want": "what they jointly pursue", "competing_want": "where they collide", "debt_or_promise": "owed/proised", "secret_held": "secret between them", "fracture_condition": "what would break the bond"}}
  ]
}}"""

        qc_evaluation: dict[str, Any] = {}
        parsed: dict[str, Any] = {}
        _contract_feedback = ""
        _explicit_t_timeout = kwargs.get("batch_timeout_seconds", kwargs.get("timeout_seconds"))
        if _explicit_t_timeout is not None:
            _treatment_batch_timeout = float(_explicit_t_timeout)
        elif self.batch_timeout is not None and self.batch_timeout <= 0:
            _treatment_batch_timeout = 0.0
        else:
            _scaled_t_timeout = compute_scene_scaled_batch_timeout(total_scenes)
            _treatment_batch_timeout = (
                min(float(self.batch_timeout), _scaled_t_timeout)
                if (self.batch_timeout and self.batch_timeout > 0)
                else _scaled_t_timeout
            )
        _treatment_deadline = self._batch_deadline(_treatment_batch_timeout)
        for attempt in range(2):
            attempt_prompt = prompt
            if _blueprint_qc_gate(qc_evaluation):
                attempt_prompt = prompt + "\n\n" + _blueprint_qc_feedback(qc_evaluation)
            if _contract_feedback:
                attempt_prompt = prompt + "\n\n" + _contract_feedback
            messages = [
                {"role": "system", "content": SCREENWRITER_BLUEPRINT_SYSTEM_PROMPT},
                {"role": "user", "content": attempt_prompt},
            ]
            self._genlog(
                "treatment",
                f"Memulai panggilan LLM treatment utama (attempt {attempt + 1}/2, "
                f"model {self._phase_model('treatment')}, {total_scenes} scene, "
                f"deadline={_treatment_batch_timeout:.0f}s)…",
                level="warn" if attempt else "info",
            )
            _prev_batch_timeout = self.batch_timeout
            if _treatment_batch_timeout and _treatment_batch_timeout > 0:
                self.batch_timeout = _treatment_batch_timeout
            try:
                parsed = await self._call_llm(
                    messages,
                    retry_on_parse_error=True,
                    phase="treatment",
                    _deadline=_treatment_deadline,
                    scene_count=total_scenes,
                )
            except (asyncio.CancelledError, TimeoutError):
                raise
            except Exception as exc:
                logger.error("Polya AI Master Treatment LLM execution error: %s", exc, exc_info=True)
                self._genlog(
                    "treatment",
                    f"LLM treatment gagal attempt {attempt + 1}/2: {exc}",
                    level="error",
                )
                raise RuntimeError(
                    f"Polya AI Screenwriter: Master Story Treatment generation failed due to LLM error: {exc}. "
                    f"Strict LLM Mode prevented mock data fallback."
                ) from exc
            finally:
                self.batch_timeout = _prev_batch_timeout

            # Content contract (syntax already passed in _call_llm): acts
            # must be a list of exactly num_acts objects, each with non-empty
            # dramatic_goal and key_beat. Violations get ONE bounded retry
            # with the specific errors in the prompt, then fail Strict.
            _contract_errors: list[str] = []
            if not parsed or not isinstance(parsed, dict):
                _contract_errors.append("treatment response is not a JSON object")
                parsed_acts = []
            elif "acts" not in parsed:
                _contract_errors.append("treatment missing 'acts'")
                parsed_acts = []
            elif not isinstance(parsed.get("acts"), list):
                _contract_errors.append("'acts' must be a list")
                parsed_acts = []
            else:
                parsed_acts = parsed.get("acts", [])
                if len(parsed_acts) != num_acts:
                    _contract_errors.append(
                        f"LLM returned {len(parsed_acts)} acts but {num_acts} acts were required for {struct_label}"
                    )
                for _idx, _item in enumerate(parsed_acts, start=1):
                    if not isinstance(_item, dict):
                        _contract_errors.append(f"act {_idx} is not an object")
                        continue
                    for _field in ("dramatic_goal", "key_beat"):
                        _val = _item.get(_field)
                        if not isinstance(_val, str) or not _val.strip():
                            _contract_errors.append(f"act {_idx} missing or empty {_field}")
            if _contract_errors:
                self._genlog(
                    "validation",
                    f"Validasi kontrak treatment gagal attempt {attempt + 1}/2: "
                    + "; ".join(_contract_errors[:3]),
                    level="warn",
                )
                if attempt == 1:
                    logger.error(
                        "treatment_contract_failed attempt=%s errors=%s",
                        attempt + 1, _contract_errors[:6],
                    )
                    raise RuntimeError(
                        "Polya AI Screenwriter: LLM returned invalid treatment content "
                        f"after retry: {'; '.join(_contract_errors[:6])}. "
                        "Strict LLM Mode prevented mock data fallback. Please retry."
                    )
                _contract_feedback = (
                    "VALIDATION FAILED — fix every item:\n"
                    + "\n".join(f"- {e}" for e in _contract_errors[:10])
                )
                logger.warning(
                    "treatment_contract_retry attempt=%s errors=%s",
                    attempt + 1, _contract_errors[:4],
                )
                continue

            # Normalize act boundaries to exact contract bounds
            for idx, act_item in enumerate(parsed_acts):
                if isinstance(act_item, dict) and idx < len(bounds):
                    act_item["act_number"] = idx + 1
                    act_item["start_scene"] = bounds[idx][0]
                    act_item["end_scene"] = bounds[idx][1]

            qc_evaluation = evaluate_master_blueprint_quality(parsed, contract)
            failing = _blueprint_qc_gate(qc_evaluation)
            if not failing:
                self._genlog(
                    "validation",
                    f"Treatment lolos kontrak + blueprint QC gate "
                    f"(score {qc_evaluation.get('score')}/100, attempt {attempt + 1}/2)",
                    level="success",
                )
                break
            self._genlog(
                "validation",
                f"Blueprint QC gate gagal attempt {attempt + 1}/2 "
                f"(score {qc_evaluation.get('score')}/100): {', '.join(failing)}",
                level="warn",
            )
            if attempt == 1:
                logger.error(
                    "treatment_qc_failed score=%s failing=%s",
                    qc_evaluation.get("score"), failing,
                )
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
            causal_chain_audit,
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
                self._genlog(
                    "beat_sheet",
                    f"Treatment tidak membawa beat sheet lengkap ({'; '.join(_beat_errors[:2])}) "
                    f"— lanjut per-act fill untuk {total_scenes} scene…",
                    level="warn",
                )
                _beats = await self._generate_beat_sheet_per_act(
                    parsed, bounds=bounds, contract=contract, cast_str=cast_str
                )
                _beat_source = "llm_per_act_fill"
                _beat_errors = validate_beat_sheet(
                    _beats, total_scenes=total_scenes, act_bounds=bounds
                )
                if _beat_errors:
                    logger.error(
                        "beat_sheet_final_validation_failed total_scenes=%s errors=%s",
                        total_scenes, _beat_errors[:4],
                    )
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
                self._genlog(
                    "beat_sheet",
                    f"Beat sheet diturunkan via scaffold deterministik "
                    f"(total {total_scenes} scene): {'; '.join(_beat_errors[:2])}",
                    level="warn",
                )
        from backend.app.domain.scene_beat_sheet import (
            backfill_v61_psychological_fields,
            reconcile_setup_payoff_graph,
        )
        reconcile_setup_payoff_graph(_beats)
        backfill_v61_psychological_fields(_beats)
        parsed["scene_beat_sheet"] = [b.model_dump(mode="json") for b in _beats]
        parsed["beat_sheet_source"] = _beat_source
        _causal_audit = causal_chain_audit(
            _beats,
            act_bounds=bounds,
            ledger=list(parsed.get("plant_and_payoff_map") or []),
        )
        parsed["causal_chain_audit"] = _causal_audit
        if _causal_audit.get("strict_errors"):
            raise RuntimeError(
                "Polya AI Screenwriter: causal chain validation failed: "
                + "; ".join(_causal_audit["strict_errors"][:4])
            )
        parsed["premise_cast_reconciliation"] = _premise_cast_report
        _rel_matrix = parsed.get("relationship_matrix") if isinstance(parsed.get("relationship_matrix"), list) else []
        parsed["relationship_matrix"] = [r for r in _rel_matrix if isinstance(r, dict)][:8]
        parsed["token_ledger"] = list(self.token_ledger)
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
        # Engine-evaluated scale artifact (the API gate re-stamps its own
        # authoritative contract, incl. preset-mismatch audit, on save).
        _scale_contract_engine = _scale_report.to_scale_contract()
        parsed["scale_contract"] = _scale_contract_engine
        parsed["feasibility_audit"] = dict(_scale_contract_engine)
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

        cast_str, _cast_names_v = self._format_cast_continuity_context(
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
            "\n" + _build_scale_contract_prompt_block(
                total_scenes=total_scenes,
                cast_names=list(_cast_names_v or []),
                premise=film_premise,
            ) + "\n"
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
        except (asyncio.CancelledError, TimeoutError):
            raise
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

    async def _rewrite_one_scene(
        self,
        scene: dict[str, Any],
        beat: Any,
        feedback: str,
        *,
        fallback_character: str,
        deadline: float | None = None,
        cast_names: list[str] | None = None,
    ) -> dict[str, Any] | None:
        """Bounded targeted rewrite for ONE defective scene (Q2: max 2
        attempts per scene, never whole-act regeneration). Returns the
        replacement scene dict, or None when the rewrite is still invalid
        (caller keeps the original and records the defect)."""
        number = int(scene.get("scene_number") or 0)
        prompt = (
            f"Rewrite exactly ONE scene: Scene {number}.\n"
            f"Beat: goal={getattr(beat, 'narrative_goal', '')} | objective={getattr(beat, 'dramatic_objective', '')} | "
            f"decision={getattr(beat, 'decision_or_reversal', '')} | condition {getattr(beat, 'previous_condition', '')} -> {getattr(beat, 'new_condition', '')}\n"
            f"Current defective scene: slugline={scene.get('slugline')} goal={scene.get('narrative_goal')} dialogue={scene.get('dialogue')}\n"
            f"Defect to fix: {feedback}\n"
            "Keep the scene number, slugline location, and cast. Fix ONLY the defect: keep spoken dialogue within the word cap, "
            "stage the beat's decision visibly, never recite theme or plant phrases aloud. "
            'Return STRICT JSON: {"scenes": [<one scene object with scene_number, slugline, narrative_goal, speaking_character, dialogue, dialogue_lines, action_lines>]}'
        )
        for _attempt in range(2):
            try:
                res = await self._call_llm(
                    [
                        {"role": "system", "content": SCREENWRITER_BLUEPRINT_SYSTEM_PROMPT},
                        {"role": "user", "content": prompt},
                    ],
                    retry_on_parse_error=True,
                    phase="scene",
                    _deadline=deadline,
                )
            except (asyncio.CancelledError, TimeoutError):
                raise
            except Exception:
                return None
            if not isinstance(res, dict):
                return None
            validated, errors = _parse_chunk_scenes_validated(
                res.get("scenes"),
                chunk_start=number,
                chunk_end=number,
                act_number=int(scene.get("act_number") or getattr(beat, "act_number", 1) or 1),
                fallback_character=fallback_character,
                cast_names=cast_names,
            )
            if number in validated and number not in errors:
                return validated[number]
            prompt += "\nPrevious rewrite still invalid — fix and return the same one-scene JSON."
        return None

    async def generate_act_scenes(
        self,
        act_number: int,
        total_scenes: int,
        treatment: dict[str, Any] | None = None,
        project_context: ProjectNarrativeContext | dict[str, Any] | None = None,
        previous_act_summaries: dict[int, str] | None = None,
        characters: list[dict[str, Any]] | None = None,
        duration_mode: str = "dynamic",
        cold_open_30s: dict[str, Any] | None = None,
        premise: str = "",
        structure_type: str = "4_act",
        blueprint_contract: Any = None,
        prior_scene_mechanics: dict[int, list[str]] | None = None,
        prior_scene_locations: dict[int, str] | None = None,
        previous_scenes_tail: str = "",
        _qc_feedback: str = "",
        batch_timeout_seconds: float | None = None,
        cancel_event: asyncio.Event | None = None,
        prior_scenes: list[dict[str, Any]] | None = None,
        **kwargs: Any,
    ) -> dict[str, Any]:
        """Phase B: Generate scenes for a single Act strictly via LLM with selected-blueprint injection, context chaining, and QC gate."""
        from backend.app.domain.blueprint_presets import BlueprintRuntimeContract

        if treatment is None:
            treatment = {}
        # Batch deadline + cancellation (Agent 2), same contract as
        # generate_scene_range: explicit args, then kwargs aliases, then
        # the engine-level cancel_event/batch_timeout.
        if cancel_event is None:
            cancel_event = kwargs.get("cancel_event") or self.cancel_event
        if cancel_event is not None:
            self.cancel_event = cancel_event
        _act_batch_timeout = batch_timeout_seconds
        if _act_batch_timeout is None:
            _act_batch_timeout = kwargs.get("batch_timeout_seconds", kwargs.get("timeout_seconds"))
        _act_batch_deadline = self._batch_deadline(
            float(_act_batch_timeout) if _act_batch_timeout is not None else None
        )
        self._check_cancelled("scene", self._phase_model("scene"), _act_batch_deadline)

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
            scene_duration = min(_determine_scene_duration(act_number, duration_mode), SCENE_DURATION_MAX_SECONDS)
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
            scene_duration = min(_determine_scene_duration(act_number, duration_mode), SCENE_DURATION_MAX_SECONDS)

        # Phase 2: resolve the scene beat sheet (plan of record). LLM beats
        # from the treatment win; production scale (>60) hard-fails (or
        # per-act-fills only this act's windows) instead of scaffolding.
        from backend.app.domain.scene_beat_sheet import (
            beats_for_range,
            causal_chain_audit,
            normalize_plant_phrases,
        )

        _all_beats, _beat_sheet_source = await self._resolve_required_beats(
            treatment,
            bounds=bounds,
            start_scene=start_scene,
            end_scene=end_scene,
            total_scenes=int(total_scenes),
            contract=contract,
            project_context=project_context,
            characters=characters,
            act_number=act_number,
            label=f"Act {act_number} scenes",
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
        _lead_name = char_names[0] if char_names else "the protagonist"
        _second_name = char_names[1] if len(char_names) > 1 else _lead_name

        # Intra-act chunking uses shared Settings.screenwriter_scene_chunk_size
        # (default 3) so act and range stay aligned and avoid finish_reason=length.
        CHUNK_SIZE = self._scene_chunk_size()
        chunks: list[tuple[int, int]] = []
        curr = start_scene
        while curr <= end_scene:
            next_curr = min(curr + CHUNK_SIZE - 1, end_scene)
            chunks.append((curr, next_curr))
            curr = next_curr + 1
        pending_chunks: deque[tuple[int, int]] = deque(chunks)
        processed_chunks: list[tuple[int, int]] = []

        all_generated_scenes: list[dict[str, Any]] = []
        # Cross-act ledger seed (Phase 0): stored prior-act scenes feed the
        # continuity ledger even though they are not part of this act output.
        _ledger_seed_scenes: list[dict[str, Any]] = [
            s for s in (prior_scenes or kwargs.get("prior_scenes") or []) if isinstance(s, dict)
        ]
        _chunk_diagnostics: list[dict[str, Any]] = []
        _scene_failures: dict[int, str] = {}
        act_summary = ""
        _chunk_summaries: list[str] = []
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
                _act_block_text = phase_blueprint_block(_manifest, phase="act", act_number=act_number)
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

        chunk_idx = 0
        while pending_chunks:
            c_start, c_end = pending_chunks.popleft()
            processed_chunks.append((c_start, c_end))
            self._check_cancelled("scene", self._phase_model("scene"), _act_batch_deadline)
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
            # Anti-padding/anti-looping scale contract (stored treatment
            # artifact wins; otherwise evaluated from total/cast/premise).
            anti_rep_block += _build_scale_contract_prompt_block(
                treatment=treatment,
                total_scenes=total_scenes,
                cast_names=[
                    str(c.get("name") or "")
                    for c in (characters or [])
                    if isinstance(c, dict) and str(c.get("name") or "").strip()
                ],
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
                    _ledger_seed_scenes + all_generated_scenes, treatment=treatment, beats=_act_beats
                )
            )
            # Rolling story-state (Phase 2): who-knows-what + last exchange
            # verbatim + open plants, replacing summaries-only handover.
            _story_state_block = build_rolling_story_state_block(
                prior_beats=[b for b in _all_beats if b.scene_number < c_start],
                prior_scenes=_ledger_seed_scenes + all_generated_scenes,
                ledger=_extract_active_ledger(treatment or {}, blueprint_contract),
            )
            _rel_block = build_relationship_block(
                treatment.get("relationship_matrix") or [],
                chunk_text=" ".join(
                    f"{b.narrative_goal} {b.character_objective} {b.conflict}" for b in _chunk_beats
                ),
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
Target Scene Duration: under 10 seconds per scene, sized to each scene's dialogue/action load ({duration_tier}); split action across shots, never stretch a thin beat.

Active Cast Ensemble & Act Continuity (preserve each speaker's Voice DNA cadence and active #State wear/wardrobe):
{cast_str}
{cold_open_instruction}{blueprint_block}{_beats_block}
{_ledger_render}
{_story_state_block}{_rel_block}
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
- dialogue (pacing-calibrated spoken line reflecting speaker's Voice DNA, or [SFX: ...] atmospheric cue). NEVER speak canonical plant phrases or theme statements aloud unless the line is a literal in-world speech act (reading an inscription aloud); subtext carries theme, characters do not recite it.
- dialogue_lines (REQUIRED when two or more characters speak in the scene: list of {{"speaker": name, "line": spoken line}} exchanges in speaking order, MINIMUM 3 lines, alternating/reacting speakers, each line within the word cap and in that speaker's Voice DNA with subtext; every party to the conflict speaks and reacts at least once. A confrontation, negotiation, or revelation scene MUST NOT be a single-speaker monologue — the other party answers. speaking_character/dialogue remain the first line for compatibility.)
- transition_intent (brief editorial transition cue: J_CUT / L_CUT / MATCH_CUT / HARD_CUT + audio/visual bridge)
- visual_motif_cue (recurring prop/sensory motif anchor if applicable)

BLUEPRINT FIDELITY: Follow the [MASTER BLUEPRINT (ACTIVE DB)] block above in full — it is the sole dramaturgy source for this generation.
{_qc_block}
- Scene target duration: under 10s, sized to content (short dialogue = short scene).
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
      "speaking_character": "{_lead_name}",
      "dialogue": "{'[SFX: Physical pantomime foley]' if not spoken_allowed else f'First exchange line under {max_words} words'}",
      "dialogue_lines": [{{"speaker": "{_lead_name}", "line": "opening line with subtext"}}, {{"speaker": "{_second_name}", "line": "reacting line that changes power or knowledge"}}],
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
            chunk_errors: dict[int, str] = {}
            chunk_fallback_error = (
                f"scene not returned in Act {act_number} chunk Scenes {c_start}-{c_end}"
            )
            split_triggered = False
            for chunk_attempt in range(CHUNK_SCENE_RETRY_MAX + 1):
                self._check_cancelled("scene", self._phase_model("scene"), _act_batch_deadline)
                was_truncated = False
                try:
                    chunk_res = await self._call_llm(
                        messages, retry_on_parse_error=True, phase="scene", _deadline=_act_batch_deadline
                    )
                    was_truncated = self._last_call_was_truncated()
                except (asyncio.CancelledError, TimeoutError):
                    raise
                except TruncatedLLMOutputError as exc:
                    was_truncated = True
                    chunk_fallback_error = f"LLM output truncated (finish_reason=length): {exc}"
                    missing_scenes = [num for num in range(c_start, c_end + 1) if num not in scenes_dict]
                    logger.warning(
                        "Polya AI act chunk truncated Act %s Scenes %d-%d attempt %d/%d missing=%s: %s",
                        act_number, c_start, c_end, chunk_attempt + 1, CHUNK_SCENE_RETRY_MAX + 1,
                        missing_scenes, exc,
                    )
                    if c_end > c_start and missing_scenes:
                        _halves = _halve_missing_ranges(missing_scenes)
                        _record_model_failure(
                            "scene", self._phase_model("scene"), "truncated_split",
                            f"act={act_number} chunk={c_start}-{c_end} -> {_halves}",
                            "chunk_halve",
                        )
                        for _sub in reversed(_halves):
                            pending_chunks.appendleft(_sub)
                        split_triggered = True
                        break
                    if not missing_scenes or chunk_attempt >= CHUNK_SCENE_RETRY_MAX:
                        for _num in missing_scenes:
                            chunk_errors[_num] = chunk_fallback_error
                        break
                    retry_prompt = prompt + (
                        f"\n\nCHUNK RETRY (attempt {chunk_attempt + 1} of {CHUNK_SCENE_RETRY_MAX}): "
                        "the previous response was truncated (finish_reason=length). "
                        "Be significantly more concise so the entire JSON object completes cleanly. "
                        f"Return valid JSON in the exact same structure as above, with a \"scenes\" list "
                        f"containing ONLY the missing scene(s) {missing_scenes} "
                        f"(scene_number values must be exactly {missing_scenes}). "
                        "Do not repeat scenes that were already returned."
                    )
                    messages = [messages[0], {"role": "user", "content": retry_prompt}]
                    continue
                except Exception as exc:
                    # Transient/transport failure after _call_llm's own
                    # retries: bounded directed retry with backoff, then a
                    # per-scene failure record — valid scenes already in
                    # scenes_dict (and earlier chunks) are kept.
                    chunk_fallback_error = f"LLM error: {exc}"
                    logger.warning(
                        "Polya AI chunk LLM error (Scenes %d-%d attempt %d/%d): %s",
                        c_start, c_end, chunk_attempt + 1, CHUNK_SCENE_RETRY_MAX + 1, exc,
                    )
                    missing_scenes = [num for num in range(c_start, c_end + 1) if num not in scenes_dict]
                    if not missing_scenes or chunk_attempt >= CHUNK_SCENE_RETRY_MAX:
                        break
                    await self._interruptible_sleep(
                        1.0 * (chunk_attempt + 1), _act_batch_deadline, "scene", self._phase_model("scene")
                    )
                    retry_prompt = prompt + (
                        f"\n\nCHUNK RETRY (attempt {chunk_attempt + 1} of {CHUNK_SCENE_RETRY_MAX}): "
                        f"the previous LLM call failed with: {exc}. "
                        f"Return valid JSON in the exact same structure as above, with a \"scenes\" list "
                        f"containing ONLY the missing scene(s) {missing_scenes} "
                        f"(scene_number values must be exactly {missing_scenes}). "
                        "Do not repeat scenes that were already returned."
                    )
                    messages = [messages[0], {"role": "user", "content": retry_prompt}]
                    continue

                if (
                    not chunk_res
                    or not isinstance(chunk_res, dict)
                    or "scenes" not in chunk_res
                    or not isinstance(chunk_res.get("scenes"), list)
                ):
                    chunk_malformed = True
                    _base_err = (
                        "response missing 'scenes' list"
                        if isinstance(chunk_res, dict)
                        else "response is not a JSON object"
                    )
                    chunk_fallback_error = (
                        f"LLM output truncated (finish_reason=length): {_base_err}"
                        if was_truncated
                        else _base_err
                    )
                else:
                    chunk_malformed = False
                    if chunk_res.get("act_summary"):
                        _cs_text = str(chunk_res["act_summary"]).strip()
                        if _cs_text and _cs_text not in _chunk_summaries:
                            _chunk_summaries.append(_cs_text)
                        act_summary = " ".join(_chunk_summaries)
                    _validated, _attempt_errors = _parse_chunk_scenes_validated(
                        chunk_res.get("scenes"),
                        chunk_start=c_start,
                        chunk_end=c_end,
                        act_number=act_number,
                        fallback_character=char_names[0] if char_names else "",
                        cast_names=char_names or None,
                    )
                    # Only contract-valid scenes merge; an invalid retry
                    # entry can never overwrite a valid earlier scene.
                    _merge_valid_scenes(scenes_dict, _validated)
                    for _num, _err in _attempt_errors.items():
                        chunk_errors[_num] = _err
                    if was_truncated:
                        # Never accept a truncated finish_reason="length" output as
                        # silent success: if every scene parsed minimally, drop the
                        # trailing scene (most likely cut mid-field) to re-request.
                        if len(scenes_dict) == chunk_scenes_needed and scenes_dict:
                            _tail_num = max(scenes_dict)
                            scenes_dict.pop(_tail_num, None)
                            chunk_errors[_tail_num] = "LLM output truncated (finish_reason=length)"
                        chunk_fallback_error = "LLM output truncated (finish_reason=length)"
                    else:
                        chunk_fallback_error = (
                            f"scene not returned in Act {act_number} chunk Scenes {c_start}-{c_end}"
                        )
                missing_scenes = [num for num in range(c_start, c_end + 1) if num not in scenes_dict]
                if not missing_scenes:
                    break
                if was_truncated and c_end > c_start:
                    _halves = _halve_missing_ranges(missing_scenes)
                    logger.warning(
                        "Polya AI act chunk truncated split Act %s Scenes %d-%d kept=%s -> %s",
                        act_number, c_start, c_end, sorted(scenes_dict), _halves,
                    )
                    _record_model_failure(
                        "scene", self._phase_model("scene"), "truncated_split",
                        f"act={act_number} chunk={c_start}-{c_end} kept={sorted(scenes_dict)} -> {_halves}",
                        "chunk_halve",
                    )
                    for _sub in reversed(_halves):
                        pending_chunks.appendleft(_sub)
                    split_triggered = True
                    break
                if chunk_attempt >= CHUNK_SCENE_RETRY_MAX:
                    break
                wanted_scenes = missing_scenes or list(range(c_start, c_end + 1))
                _feedback_lines = "\n".join(
                    f"- scene {_num}: {chunk_errors.get(_num, chunk_fallback_error)}"
                    for _num in wanted_scenes
                )
                logger.warning(
                    "Polya AI chunk retry %d/%d Act %s Scenes %d-%d missing=%s malformed=%s truncated=%s",
                    chunk_attempt + 1,
                    CHUNK_SCENE_RETRY_MAX,
                    act_number,
                    c_start,
                    c_end,
                    missing_scenes,
                    chunk_malformed,
                    was_truncated,
                )
                retry_prompt = prompt + (
                    f"\n\nCHUNK RETRY (attempt {chunk_attempt + 1} of {CHUNK_SCENE_RETRY_MAX}): "
                    + (
                        "TRUNCATED OUTPUT (finish_reason=length) — be significantly more concise so the JSON finishes cleanly. "
                        if was_truncated
                        else ""
                    )
                    + "VALIDATION FAILED — fix every item:\n"
                    f"{_feedback_lines}\n"
                    "Return valid JSON in the exact same structure as above, with a \"scenes\" list "
                    f"containing ONLY the missing scene(s) {wanted_scenes}. "
                    f"scene_number values must be exactly {wanted_scenes}. "
                    "Each scene needs a non-empty slugline, narrative_goal, and dialogue/dialogue_lines. "
                    "Do not repeat scenes that were already returned."
                )
                messages = [
                    messages[0],
                    {"role": "user", "content": retry_prompt},
                ]

            if missing_scenes and not split_triggered:
                # Partial chunk: keep the valid scenes, record each failed
                # scene with its specific error, and continue with the next
                # chunk instead of discarding the whole act. Callers persist
                # the successes and can retry only the failed scene numbers
                # via generate-range. Strict mode still forbids mock data:
                # failed scenes are absent, never fabricated.
                for _record in _scene_failure_records(missing_scenes, chunk_errors, chunk_fallback_error):
                    _scene_failures[int(_record["scene_number"])] = str(_record["error"])
                logger.error(
                    "Polya AI act chunk partial Act %s Scenes %d-%d kept=%s failed=%s",
                    act_number, c_start, c_end, sorted(scenes_dict), missing_scenes,
                )

            chunk_scenes_output = [scenes_dict[num] for num in sorted(scenes_dict)]
            # Phase 2: bind each generated scene to its planned beat.
            for _sc in chunk_scenes_output:
                _beat = _beats_by_number.get(int(_sc.get("scene_number") or 0))
                if _beat is not None:
                    _sc["scene_beat"] = _beat.model_dump(mode="json")
                    _sc["micro_beat"] = str(_beat.micro_beat or _beat.transition_to_next_scene or "")
            # Phase 0/1: canonicalize plant phrases against the ledger, flag
            # variants and plant-phrase leakage into goal/dialogue (warn-grade
            # metadata; text is never silently rewritten here).
            _active_ledger = _extract_active_ledger(treatment or {}, blueprint_contract)
            for _sc in chunk_scenes_output:
                _meta0 = _sc.get("scene_metadata") if isinstance(_sc.get("scene_metadata"), dict) else {}
                _canon, _variants = normalize_plant_phrases(_meta0.get("plant_phrases") or [], _active_ledger)
                if _canon != list(_meta0.get("plant_phrases") or []):
                    _meta0 = dict(_meta0)
                    _meta0["plant_phrases"] = _canon
                    _sc["scene_metadata"] = _meta0
                if _variants:
                    _meta0 = dict(_sc.get("scene_metadata") or {})
                    _meta0["plant_phrase_variants"] = _variants
                    _sc["scene_metadata"] = _meta0
                _canon_set = {c.lower() for c in _canon}
                _goal_low = str(_sc.get("narrative_goal") or "").lower()
                _dlg_low = str(_sc.get("dialogue") or "").lower()
                if any(c and (c in _goal_low or c in _dlg_low) for c in _canon_set):
                    _meta1 = dict(_sc.get("scene_metadata") or {})
                    _meta1["plant_phrase_leakage"] = True
                    _sc["scene_metadata"] = _meta1
            # Phase 1 targeted rewrite (Q2): word-cap or missing-payoff
            # defects are rewritten per scene (max 2 attempts inside the
            # helper) instead of regenerating the whole act.
            if spoken_allowed and max_words > 0:
                for _r_idx, _sc in enumerate(chunk_scenes_output):
                    _spoken = sum(len(str(x.get("line") or "").split()) for x in (_sc.get("dialogue_lines") or []) if isinstance(x, dict))
                    if not _spoken and str(_sc.get("dialogue") or "").strip():
                        _spoken = len(str(_sc.get("dialogue") or "").split())
                    _r_beat = _beats_by_number.get(int(_sc.get("scene_number") or 0))
                    _r_feedback = ""
                    if _spoken > max_words:
                        _r_feedback = f"spoken dialogue is {_spoken} words, exceeding the {max_words}-word cap for this scene duration; shorten lines while keeping subtext and alternating speakers"
                    elif _r_beat is not None and _r_beat.payoff_references and not (_sc.get("scene_metadata") or {}).get("payoff_targets"):
                        _r_feedback = "this is a payoff-window scene but no payoff_action was staged; stage the payoff verb on the canonical plant object"
                    if _r_feedback and _r_beat is not None:
                        _fixed = await self._rewrite_one_scene(
                            _sc, _r_beat, _r_feedback,
                            fallback_character=char_names[0] if char_names else "",
                            deadline=_act_batch_deadline,
                            cast_names=char_names or None,
                        )
                        if _fixed is not None:
                            _fixed["scene_beat"] = _r_beat.model_dump(mode="json")
                            _fixed["micro_beat"] = str(_r_beat.micro_beat or "")
                            chunk_scenes_output[_r_idx] = _fixed
                            scenes_dict[int(_fixed.get("scene_number") or 0)] = _fixed
            _chunk_diagnostics.append(
                self._prompt_diagnostics("scene", prompt, contract, retry_count=chunk_idx)
            )
            chunk_idx += 1
            if chunk_scenes_output:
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
                f"Act {act_number} reaches its narrative progression with {_lead_name} "
                f"advancing the core dramatic stakes through Scene {end_scene}."
            )

        qc_evaluation = evaluate_master_blueprint_quality(
            _act_qc_payload(all_generated_scenes, treatment),
            contract,
            act_number=act_number,
            num_acts=num_acts,
        )
        # Partial act: the QC regeneration below would discard kept valid
        # scenes, so it only runs on a complete act. Partial results are
        # returned with per-scene failures for targeted retry instead.
        _is_partial_act = bool(_scene_failures)
        failing = [] if _is_partial_act else _blueprint_qc_gate(qc_evaluation)
        if _is_partial_act:
            logger.warning(
                "act_partial_result act=%s kept=%d failed=%s",
                act_number, len(all_generated_scenes), sorted(_scene_failures),
            )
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
            "partial": _is_partial_act,
            "complete": not _is_partial_act,
            "scene_failures": [
                {"scene_number": n, "error": _scene_failures[n]}
                for n in sorted(_scene_failures)
            ],
            "failed_scenes": sorted(_scene_failures),
            "scenes": all_generated_scenes,
            "rag_telemetry": rag_telemetry,
            "blueprint_quality": qc_evaluation,
            "scene_beat_sheet": [b.model_dump(mode="json") for b in _act_beats],
            "beat_sheet_source": _beat_sheet_source,
            "prompt_diagnostics": _chunk_diagnostics,
            "token_ledger": list(self.token_ledger),
            "causal_chain_audit": causal_chain_audit(
                _all_beats,
                act_bounds=bounds,
                ledger=_extract_active_ledger(treatment or {}, blueprint_contract),
            ),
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
        duration_mode: str = "dynamic",
        structure_type: str = "4_act",
        blueprint_contract: Any = None,
        previous_scenes_tail: str = "",
        prior_scene_mechanics: dict[int, list[str]] | None = None,
        prior_scene_locations: dict[int, str] | None = None,
        batch_timeout_seconds: float | None = None,
        cancel_event: asyncio.Event | None = None,
        **kwargs: Any,
    ) -> dict[str, Any]:
        """Generate an arbitrary scene range via the same chunked LLM path as acts.

        Sub-chunks at Settings.screenwriter_scene_chunk_size (default 3) scenes per
        LLM call (mirroring generate_act_scenes: ledger lock, anti-repetition,
        cold-open mandate only on overlap, dialogue contract, phase blueprint
        block, beat sheet). A chunk that fails its content contract gets bounded directed retries with the
        specific validation errors in the prompt; scenes still missing
        after that are returned as per-scene failures (partial result)
        while valid scenes are kept.
        Cross-batch continuity comes from previous_scenes_tail plus
        prior_scene_mechanics / prior_scene_locations of stored scenes.
        """
        from backend.app.domain.blueprint_presets import BlueprintRuntimeContract
        from backend.app.domain.scene_beat_sheet import (
            beats_for_range,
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
        # Batch deadline + cancellation (Agent 2): explicit args win, then
        # kwargs aliases, then the engine-level cancel_event/batch_timeout.
        if cancel_event is None:
            cancel_event = kwargs.get("cancel_event") or self.cancel_event
        if cancel_event is not None:
            self.cancel_event = cancel_event
        _batch_timeout = batch_timeout_seconds
        if _batch_timeout is None:
            _batch_timeout = kwargs.get("batch_timeout_seconds", kwargs.get("timeout_seconds"))
        _batch_deadline = self._batch_deadline(
            float(_batch_timeout) if _batch_timeout is not None else None
        )
        self._check_cancelled("scene", self._phase_model("scene"), _batch_deadline)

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

        from backend.app.domain.scene_beat_sheet import causal_chain_audit

        _all_beats, _beat_sheet_source = await self._resolve_required_beats(
            treatment,
            bounds=bounds,
            start_scene=start_scene,
            end_scene=end_scene,
            total_scenes=int(total_scenes),
            contract=contract,
            project_context=project_context,
            characters=characters,
            label=f"scene range {start_scene}-{end_scene}",
        )
        _range_beats = beats_for_range(_all_beats, start_scene, end_scene)
        if _range_beats:
            from backend.app.domain.scene_beat_sheet import reconcile_setup_payoff_graph

            reconcile_setup_payoff_graph(
                _range_beats,
                known_scene_numbers=set(range(1, total_scenes + 1)),
            )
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
                blueprint_block = f"\n[MASTER BLUEPRINT (ACTIVE DB)]\n{phase_blueprint_block(_manifest, phase='act', act_number=_act_for(start_scene))}\n"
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
        # Shared chunk size across act and range (default 3): direct-reasoning
        # models truncate larger JSON outputs (finish_reason=length), wasting
        # full repair-retry rounds; smaller chunks complete in one call.
        CHUNK_SIZE = self._scene_chunk_size()
        chunks: list[tuple[int, int]] = []
        _curr = start_scene
        while _curr <= end_scene:
            _next = min(_curr + CHUNK_SIZE - 1, end_scene)
            chunks.append((_curr, _next))
            _curr = _next + 1
        pending_chunks: deque[tuple[int, int]] = deque(chunks)
        processed_chunks: list[tuple[int, int]] = []
        _split_occurred = False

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
        _scene_failures: dict[int, str] = {}
        recent_scenes_handover: list[dict[str, Any]] = []

        chunk_idx = 0
        while pending_chunks:
            c_start, c_end = pending_chunks.popleft()
            processed_chunks.append((c_start, c_end))
            self._check_cancelled("scene", self._phase_model("scene"), _batch_deadline)
            chunk_act = _act_for(c_start)
            chunk_duration = min(_determine_scene_duration(chunk_act, duration_mode), SCENE_DURATION_MAX_SECONDS)
            chunk_max_words = max_words
            if contract is not None and spoken_allowed:
                chunk_max_words = max(4, int(round(chunk_duration * wps_max)))
            cast_str, char_names = self._format_cast_continuity_context(
                project_context=project_context,
                characters=characters,
                act_number=chunk_act,
                total_acts=num_acts,
            )
            fallback_character = char_names[0] if char_names else ""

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
            # Anti-padding/anti-looping scale contract (stored treatment
            # artifact wins; otherwise evaluated from total/cast/premise).
            anti_rep_block += _build_scale_contract_prompt_block(
                treatment=treatment,
                total_scenes=total_scenes,
                cast_names=[
                    str(c.get("name") or "")
                    for c in (characters or [])
                    if isinstance(c, dict) and str(c.get("name") or "").strip()
                ],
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
            _story_state_block = build_rolling_story_state_block(
                prior_beats=[b for b in _range_beats if b.scene_number < c_start],
                prior_scenes=list(all_generated_scenes),
                ledger=_extract_active_ledger(treatment or {}, blueprint_contract),
            )
            _rel_block = build_relationship_block(
                treatment.get("relationship_matrix") or [],
                chunk_text=" ".join(
                    f"{b.narrative_goal} {b.character_objective} {b.conflict}" for b in _chunk_beats
                ),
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
{_story_state_block}{_rel_block}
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
            chunk_errors: dict[int, str] = {}
            chunk_fallback_error = (
                f"scene not returned in range chunk Scenes {c_start}-{c_end}"
            )
            split_triggered = False
            self._genlog(
                "screenwriter",
                f"LLM call chunk Scene {c_start}–{c_end} (attempt 1/{CHUNK_SCENE_RETRY_MAX + 1})…",
            )
            for attempt in range(CHUNK_SCENE_RETRY_MAX + 1):
                self._check_cancelled("scene", self._phase_model("scene"), _batch_deadline)
                if attempt > 0:
                    self._genlog(
                        "screenwriter",
                        f"Repair-retry LLM call chunk Scene {c_start}–{c_end} "
                        f"(attempt {attempt + 1}/{CHUNK_SCENE_RETRY_MAX + 1})…",
                        level="warn",
                    )
                was_truncated = False
                try:
                    chunk_res = await self._call_llm(
                        messages, retry_on_parse_error=True, phase="scene", _deadline=_batch_deadline
                    )
                    was_truncated = self._last_call_was_truncated()
                except (asyncio.CancelledError, TimeoutError):
                    raise
                except TruncatedLLMOutputError as exc:
                    was_truncated = True
                    chunk_fallback_error = f"LLM output truncated (finish_reason=length): {exc}"
                    missing_scenes = [num for num in range(c_start, c_end + 1) if num not in scenes_dict]
                    logger.warning(
                        "range chunk truncated scenes=%d-%d attempt=%d/%d missing=%s: %s",
                        c_start, c_end, attempt + 1, CHUNK_SCENE_RETRY_MAX + 1,
                        missing_scenes, exc,
                    )
                    if c_end > c_start and missing_scenes:
                        _halves = _halve_missing_ranges(missing_scenes)
                        _record_model_failure(
                            "scene_range", self._phase_model("scene"), "truncated_split",
                            f"scenes={c_start}-{c_end} -> {_halves}",
                            "chunk_halve",
                        )
                        for _sub in reversed(_halves):
                            pending_chunks.appendleft(_sub)
                        split_triggered = True
                        _split_occurred = True
                        self._genlog(
                            "screenwriter",
                            f"Output terpotong (finish_reason=length) chunk Scene {c_start}–{c_end} — "
                            f"memecah menjadi {_halves}",
                            level="warn",
                        )
                        break
                    if not missing_scenes or attempt >= CHUNK_SCENE_RETRY_MAX:
                        for _num in missing_scenes:
                            chunk_errors[_num] = chunk_fallback_error
                        break
                    retry_prompt = prompt + (
                        f"\n\nREPAIR RETRY (attempt {attempt + 1} of {CHUNK_SCENE_RETRY_MAX}): "
                        "the previous response was truncated (finish_reason=length). "
                        "Be significantly more concise so the entire JSON object completes cleanly. "
                        f"Return valid JSON in the exact same structure as above, with a \"scenes\" list "
                        f"containing ONLY the missing scene(s) {missing_scenes} "
                        f"for Scene {c_start} to Scene {c_end} of {total_scenes} total scenes "
                        f"(scene_number values must be exactly {missing_scenes}). "
                        "Do not repeat scenes that were already returned."
                    )
                    messages = [messages[0], {"role": "user", "content": retry_prompt}]
                    continue
                except Exception as exc:
                    # Bounded directed retry with backoff (same contract as
                    # generate_act_scenes); exhausted failures become
                    # per-scene records below, valid scenes are kept.
                    chunk_fallback_error = f"LLM error: {exc}"
                    logger.warning(
                        "range chunk LLM error scenes=%d-%d attempt=%d/%d: %s",
                        c_start, c_end, attempt + 1, CHUNK_SCENE_RETRY_MAX + 1, exc,
                    )
                    self._genlog(
                        "screenwriter",
                        f"LLM error chunk Scene {c_start}–{c_end} attempt {attempt + 1}: {exc}",
                        level="warn",
                    )
                    missing_scenes = [num for num in range(c_start, c_end + 1) if num not in scenes_dict]
                    if not missing_scenes or attempt >= CHUNK_SCENE_RETRY_MAX:
                        break
                    await self._interruptible_sleep(
                        1.0 * (attempt + 1), _batch_deadline, "scene", self._phase_model("scene")
                    )
                    retry_prompt = prompt + (
                        f"\n\nREPAIR RETRY (attempt {attempt + 1} of {CHUNK_SCENE_RETRY_MAX}): "
                        f"the previous LLM call failed with: {exc}. "
                        f"Return valid JSON in the exact same structure as above, with a \"scenes\" list "
                        f"containing ONLY the missing scene(s) {missing_scenes} "
                        f"for Scene {c_start} to Scene {c_end} of {total_scenes} total scenes "
                        f"(scene_number values must be exactly {missing_scenes}). "
                        "Do not repeat scenes that were already returned."
                    )
                    messages = [messages[0], {"role": "user", "content": retry_prompt}]
                    continue
                if isinstance(chunk_res, dict) and isinstance(chunk_res.get("scenes"), list):
                    if chunk_res.get("act_summary"):
                        _cs = str(chunk_res["act_summary"]).strip()
                        if _cs and _cs not in _chunk_summaries:
                            _chunk_summaries.append(_cs)
                    _validated, _attempt_errors = _parse_chunk_scenes_validated(
                        chunk_res.get("scenes"),
                        chunk_start=c_start,
                        chunk_end=c_end,
                        act_number=chunk_act,
                        fallback_character=fallback_character,
                        cast_names=char_names or None,
                    )
                    _merge_valid_scenes(scenes_dict, _validated)
                    for _num, _err in _attempt_errors.items():
                        chunk_errors[_num] = _err
                        logger.warning(
                            "range chunk contract validation failed scene=%d chunk=%d-%d "
                            "attempt=%d field_errors=%s",
                            _num, c_start, c_end, attempt + 1, _err,
                        )
                    if was_truncated:
                        if len(scenes_dict) == (c_end - c_start + 1) and scenes_dict:
                            _tail_num = max(scenes_dict)
                            scenes_dict.pop(_tail_num, None)
                            chunk_errors[_tail_num] = "LLM output truncated (finish_reason=length)"
                        chunk_fallback_error = "LLM output truncated (finish_reason=length)"
                    else:
                        chunk_fallback_error = (
                            f"scene not returned in range chunk Scenes {c_start}-{c_end}"
                        )
                elif isinstance(chunk_res, dict):
                    _base_err = "response missing 'scenes' list"
                    chunk_fallback_error = (
                        f"LLM output truncated (finish_reason=length): {_base_err}"
                        if was_truncated
                        else _base_err
                    )
                else:
                    _base_err = "response is not a JSON object"
                    chunk_fallback_error = (
                        f"LLM output truncated (finish_reason=length): {_base_err}"
                        if was_truncated
                        else _base_err
                    )
                missing_scenes = [num for num in range(c_start, c_end + 1) if num not in scenes_dict]
                if not missing_scenes:
                    break
                if was_truncated and c_end > c_start:
                    _halves = _halve_missing_ranges(missing_scenes)
                    logger.warning(
                        "range_chunk_truncated_split scenes=%d-%d kept=%s -> %s",
                        c_start, c_end, sorted(scenes_dict), _halves,
                    )
                    _record_model_failure(
                        "scene_range", self._phase_model("scene"), "truncated_split",
                        f"scenes={c_start}-{c_end} kept={sorted(scenes_dict)} -> {_halves}",
                        "chunk_halve",
                    )
                    for _sub in reversed(_halves):
                        pending_chunks.appendleft(_sub)
                    split_triggered = True
                    _split_occurred = True
                    self._genlog(
                        "screenwriter",
                        f"Output terpotong (finish_reason=length) chunk Scene {c_start}–{c_end} — "
                        f"menyimpan {sorted(scenes_dict)}, memecah sisa menjadi {_halves}",
                        level="warn",
                    )
                    break
                if attempt >= CHUNK_SCENE_RETRY_MAX:
                    break
                _feedback_lines = "\n".join(
                    f"- scene {_num}: {chunk_errors.get(_num, chunk_fallback_error)}"
                    for _num in missing_scenes
                )
                _field_errors = {
                    _num: chunk_errors.get(_num, chunk_fallback_error)
                    for _num in missing_scenes
                }
                logger.warning(
                    "range_chunk_repair_retry scenes=%d-%d missing=%s field_errors=%s truncated=%s",
                    c_start, c_end, missing_scenes, _field_errors, was_truncated,
                )
                self._genlog(
                    "validation",
                    f"Validasi kontrak gagal chunk Scene {c_start}–{c_end}: "
                    + "; ".join(
                        f"Scene {_num}: {_err}" for _num, _err in _field_errors.items()
                    )
                    + f" — repair-retry attempt {attempt + 1}",
                    level="warn",
                )
                retry_prompt = prompt + (
                    f"\n\nREPAIR RETRY (attempt {attempt + 1} of {CHUNK_SCENE_RETRY_MAX}): "
                    + (
                        "TRUNCATED OUTPUT (finish_reason=length) — be significantly more concise so the JSON finishes cleanly. "
                        if was_truncated
                        else ""
                    )
                    + "VALIDATION FAILED — fix every item:\n"
                    f"{_feedback_lines}\n"
                    f"Return valid JSON in the exact same structure as above, with a \"scenes\" list "
                    f"containing ONLY the missing scene(s) {missing_scenes} "
                    f"for Scene {c_start} to Scene {c_end} of {total_scenes} total scenes. "
                    f"scene_number values must be exactly {missing_scenes}. "
                    "Each scene needs a non-empty slugline, narrative_goal, and dialogue/dialogue_lines. "
                    "Do not repeat scenes that were already returned."
                )
                messages = [messages[0], {"role": "user", "content": retry_prompt}]
            if missing_scenes and not split_triggered:
                # Partial chunk: valid scenes are kept and returned for
                # persistence; failed scenes carry specific errors and can
                # be retried alone via a single-scene generate-range call.
                # Strict mode still forbids mock data for failed scenes.
                for _record in _scene_failure_records(missing_scenes, chunk_errors, chunk_fallback_error):
                    _scene_failures[int(_record["scene_number"])] = str(_record["error"])
                _record_model_failure(
                    "scene_range", self.model, "chunk_partial",
                    f"scenes={c_start}-{c_end} kept={sorted(scenes_dict)} failed={missing_scenes} errors={chunk_errors}",
                    "partial_keep",
                )
                logger.error(
                    "range chunk partial scenes=%d-%d kept=%s failed=%s",
                    c_start, c_end, sorted(scenes_dict), missing_scenes,
                )
            if missing_scenes and not split_triggered:
                self._genlog(
                    "validation",
                    f"Chunk Scene {c_start}–{c_end} sebagian: lolos {sorted(scenes_dict)}, "
                    f"gagal {missing_scenes}",
                    level="warn",
                )
            elif not split_triggered:
                self._genlog(
                    "validation",
                    f"Chunk Scene {c_start}–{c_end} lolos validasi kontrak "
                    f"({len(scenes_dict)} scene)",
                    level="success",
                )
            chunk_scenes_output = [scenes_dict[num] for num in sorted(scenes_dict)]
            for _sc in chunk_scenes_output:
                _num = int(_sc.get("scene_number") or 0)
                _sc["act_number"] = _act_for(_num)
                _beat = _beats_by_number.get(_num)
                if _beat is not None:
                    _sc["scene_beat"] = _beat.model_dump(mode="json")
                    _sc["micro_beat"] = str(_beat.micro_beat or _beat.transition_to_next_scene or "")
            _chunk_diagnostics.append(self._prompt_diagnostics("scene", prompt, contract, retry_count=chunk_idx))
            chunk_idx += 1
            if chunk_scenes_output:
                all_generated_scenes.extend(chunk_scenes_output)
                recent_scenes_handover = list(chunk_scenes_output)
            all_generated_scenes = _apply_deterministic_anti_repetition(
                all_generated_scenes, prior_mechanics=_initial_prior_mech
            )
            _chunk_cb = getattr(self, "_on_chunk_scenes", None)
            if _chunk_cb is not None and chunk_scenes_output:
                try:
                    await _chunk_cb(list(chunk_scenes_output))
                except Exception as _cb_exc:  # snapshot best-effort; final commit retries
                    logger.warning(
                        "chunk snapshot commit failed scenes=%d-%d: %r",
                        c_start, c_end, _cb_exc,
                    )

        act_summary = " ".join(_chunk_summaries).strip()
        if not act_summary:
            act_summary = (
                f"Scenes {start_scene}-{end_scene} of {total_scenes} total scenes advance the narrative "
                f"through acts {act_numbers}."
            )
        from backend.app.domain.dramatic_integrity import evaluate_dramatic_integrity

        return {
            "scenes": all_generated_scenes,
            "start_scene": start_scene,
            "end_scene": end_scene,
            "total_scenes": total_scenes,
            "scenes_count": len(all_generated_scenes),
            "act_numbers": act_numbers,
            "act_summary": act_summary,
            "used_fallback": False,
            "partial": bool(_scene_failures),
            "complete": not _scene_failures,
            "scene_failures": [
                {"scene_number": n, "error": _scene_failures[n]}
                for n in sorted(_scene_failures)
            ],
            "failed_scenes": sorted(_scene_failures),
            "beat_sheet_source": _beat_sheet_source,
            "scene_beat_sheet": [b.model_dump(mode="json") for b in _range_beats],
            "prompt_diagnostics": _chunk_diagnostics,
            "token_ledger": list(self.token_ledger),
            "causal_chain_audit": causal_chain_audit(
                _all_beats,
                act_bounds=bounds,
                ledger=_extract_active_ledger(treatment or {}, blueprint_contract),
            ),
            "dramatic_integrity": evaluate_dramatic_integrity(
                all_generated_scenes,
                treatment=treatment or {},
                beats=_range_beats,
                cast_names=char_names or None,
            ),
            "model_provenance": dict(self.last_call_provenance),
            "diagnostics": {
                "chunks": [
                    {"start_scene": s, "end_scene": e}
                    for s, e in (processed_chunks if _split_occurred else chunks)
                ],
                "prompt_diagnostics": _chunk_diagnostics,
                "model_provenance": dict(self.last_call_provenance),
                "beat_sheet_source": _beat_sheet_source,
                "act_numbers": act_numbers,
                "partial": bool(_scene_failures),
                "scene_failures": [
                    {"scene_number": n, "error": _scene_failures[n]}
                    for n in sorted(_scene_failures)
                ],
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
        _contract = kwargs.get("blueprint_contract")
        _dist = getattr(getattr(_contract, "screenwriter_config", None), "freytag_act_distribution", None)
        _num_acts = len(_dist) if _dist else len(treatment.get("acts") or []) or 4

        for current_act in range(1, _num_acts + 1):
            logger.info("Generating Act %d...", current_act)

            act_result = await self.generate_act_scenes(
                act_number=current_act,
                total_scenes=treatment.get("total_scenes", 50),
                treatment=treatment,
                project_context=project_context,
                **kwargs
            )

            results.append(act_result)

        logger.info("Full production generation complete (%d acts).", _num_acts)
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
