"""Pre-Generation Scale & Duration Feasibility Gate ("Scale First, Story Second").

Deterministic, scale-agnostic evaluator invoked BEFORE any treatment,
act-map, or scene-batch generation. Given a requested scene count, a
duration contract, the registered cast depth, and premise/subplot/faction
signals, it estimates runtime, classifies the format tier, scores
feasibility (0-100), and rates padding risk (LOW/MEDIUM/HIGH/CRITICAL).

Design rules:
- Pure domain logic: no DB, no FastAPI, no LLM. Same inputs -> same report.
- Narrative capacity is counted in "threads" (cast members, complexity
  markers, subplots, factions). Each thread sustains ~50 scenes before
  beats must repeat mechanically; demand grows linearly with total scenes.
- A missing cast (``cast_count == 0``) means "not yet locked / unknown",
  not "zero-capacity story": two assumed threads (lead + counterpart) are
  credited and flagged, so story-first flows at canonical scales are not
  hard-blocked by absent data. Positively thin signals (e.g. a named
  two-hander escort premise) DO block at large scales.
- The gate never mutates user-authored cast rows; it only stamps a
  ``scale_contract`` / ``feasibility_audit`` artifact on the treatment.
"""

from __future__ import annotations

import math
import re
from typing import Any

from pydantic import BaseModel, Field

SCHEMA_VERSION = 1

# One narrative thread (lead, subplot, faction arc) sustains roughly this
# many scenes with a distinct delta per scene before padding sets in.
SCENES_PER_THREAD = 50
# EPISODE_SCENES: explicit arc/episode manifest chunk size for saga scales.
EPISODE_SCENES = 50
ARC_MANIFEST_MIN_SCENES = 400
# QC / beat-fill budgets mirror scene_beat_sheet (single-call ceiling 60,
# per-act fill windows of 25) so the contract and the generator agree.
BEAT_SHEET_SINGLE_CALL_MAX = 60
BEAT_SHEET_FILL_CHUNK_SCENES = 25

# Dynamic v6.1 pacing: per-act scene-duration bases, always strictly <10s
# (mirrors screenwriter._determine_scene_duration).
_ACT_DURATION_BASES = {1: 7.0, 2: 8.0, 3: 8.5, 4: 9.0, 5: 9.0}

# Complexity markers mirror blueprint_presets._COMPLEXITY_MARKERS (kept
# local so this module needs no imports from heavier domain modules).
_COMPLEXITY_MARKERS = (
    "kingdom", "empire", "war", "battle", "family", "dynasty", "romance",
    "mystery", "conspiracy", "ensemble", "generations", "rival", "faction",
    "court", "guild", "prophecy", "journey", "quest", "revenge", "betrayal",
)
_EPIC_MARKERS = ("epic", "war", "kingdom", "empire", "dragon", "invasion")

_TIER_ORDER = (
    "short_feature",
    "standard_feature",
    "extended_cut",
    "limited_series",
    "multi_arc_saga",
)


class ScaleFeasibilityReport(BaseModel):
    """Shared schema for the scale gate (API, treatment artifact, export)."""

    schema_version: int = SCHEMA_VERSION
    total_scenes: int
    requested_total_scenes: int | None = None
    preset_total_scenes: int | None = None
    structure_type: str = "4_act"
    num_acts: int = 4
    duration_mode: str = "dynamic"
    requested_duration_mode: str = "dynamic"
    generation_duration_mode: str = "dynamic"
    duration_seconds_per_scene: float = 8.0
    duration_basis: str = "dynamic_act_weighted"
    estimated_runtime_sec: float = 0.0
    estimated_runtime_min: float = 0.0
    format_tier: str = "short_feature"
    feasibility_score: int = 100
    padding_risk: str = "LOW"
    capacity_threads: float = 0.0
    required_threads: float = 0.0
    capacity_ratio: float = 0.0
    cast_count: int = 0
    cast_threads_assumed: bool = False
    premise_marker_count: int = 0
    subplot_count: int = 0
    faction_count: int = 0
    scenes_per_thread: float = 0.0
    act_bounds: list[tuple[int, int]] = Field(default_factory=list)
    cold_open_scene_range: tuple[int, int] = (1, 3)
    beat_sheet_budget: dict[str, Any] = Field(default_factory=dict)
    warnings: list[dict[str, str]] = Field(default_factory=list)
    recommended_adjustments: list[str] = Field(default_factory=list)
    recommended_total_scenes: int | None = None
    requires_arc_manifest: bool = False
    has_explicit_arc_manifest: bool = False
    arc_manifest: list[dict[str, Any]] | None = None
    acknowledged_scale_stretch: bool = False
    is_blocked: bool = False

    def to_scale_contract(self) -> dict[str, Any]:
        """Persistable ``scale_contract`` / ``feasibility_audit`` artifact."""
        contract = self.model_dump(mode="json")
        contract["preset_scale_overridden"] = bool(
            self.preset_total_scenes is not None
            and int(self.preset_total_scenes) != int(self.total_scenes)
        )
        return contract


def _coerce_int(value: Any, default: int = 0) -> int:
    if isinstance(value, bool) or value is None:
        return default
    try:
        return int(value)
    except (TypeError, ValueError):
        return default


def _coerce_nonneg(value: Any) -> int:
    return max(0, _coerce_int(value, 0))


def num_acts_for_structure(structure_type: str | None) -> int:
    st = str(structure_type or "4_act").lower().strip()
    if st.startswith("3"):
        return 3
    if st.startswith("5") or st == "five_act":
        return 5
    return 4


def equal_act_bounds(total_scenes: int, structure_type: str = "4_act") -> list[tuple[int, int]]:
    """Equal partition mirroring screenwriter.get_act_bounds (exact sum)."""
    num_acts = num_acts_for_structure(structure_type)
    safe_total = max(num_acts, _coerce_int(total_scenes, 50) or num_acts)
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


def clamp_cold_open_range(
    scene_range: Any,
    total_scenes: int,
    structure_type: str = "4_act",
) -> tuple[int, int]:
    """Clamp a (possibly stale/preset) cold-open span into Act 1.

    A span authored for a small contract (e.g. scenes 1-60 at 200 scenes,
    or 1-40 at 50) must never overlap Act 2 at the requested total.
    """
    bounds = equal_act_bounds(total_scenes, structure_type)
    act1_end = bounds[0][1] if bounds else max(1, _coerce_int(total_scenes, 50))
    start, end = 1, 3
    try:
        start = int(scene_range[0])  # type: ignore[index]
        end = int(scene_range[1])  # type: ignore[index]
    except (TypeError, ValueError, IndexError, KeyError):
        start, end = 1, 3
    end = max(1, min(end, act1_end, max(1, _coerce_int(total_scenes, 50))))
    start = max(1, min(start, end))
    return (start, end)


def remap_anchor(anchor: int, old_total: int, new_total: int) -> int:
    """Proportionally remap a scene anchor from an old total to a new one."""
    old_safe = max(1, _coerce_int(old_total, 0))
    new_safe = max(1, _coerce_int(new_total, 0))
    if old_safe == new_safe:
        return _coerce_int(anchor, 1)
    return max(1, int(round(_coerce_int(anchor, 1) * new_safe / old_safe)))


def propose_arc_manifest(
    total_scenes: int, structure_type: str = "4_act"
) -> list[dict[str, Any]]:
    """Deterministic multi-episode split (50-scene episodes) for saga scale."""
    total = max(1, _coerce_int(total_scenes, 50))
    bounds = equal_act_bounds(total, structure_type)
    manifest: list[dict[str, Any]] = []
    episode = 1
    start = 1
    while start <= total:
        end = min(start + EPISODE_SCENES - 1, total)
        arc_number = next(
            (idx for idx, (bs, be) in enumerate(bounds, start=1) if bs <= start <= be),
            len(bounds) or 1,
        )
        manifest.append(
            {
                "episode_number": episode,
                "arc_number": arc_number,
                "start_scene": start,
                "end_scene": end,
                "title_hint": f"Episode {episode} (Scenes {start}-{end})",
            }
        )
        episode += 1
        start = end + 1
    return manifest


def _marker_present(marker: str, text_lower: str) -> bool:
    return re.search(r"\b" + re.escape(marker) + r"(?:s|es)?\b", text_lower) is not None


def _parse_premise_signals(premise_signals: Any) -> dict[str, Any]:
    """Normalize str | list | dict premise signals into capacity inputs."""
    parsed: dict[str, Any] = {
        "text": "",
        "subplot_count": 0,
        "faction_count": 0,
        "location_count": 0,
        "explicit_cast_count": None,
        "capacity_threads": None,
        "extra_markers": [],
    }
    if premise_signals is None:
        return parsed
    if isinstance(premise_signals, str):
        parsed["text"] = premise_signals
        return parsed
    if isinstance(premise_signals, (list, tuple)):
        parsed["text"] = " ".join(str(item) for item in premise_signals)
        return parsed
    if isinstance(premise_signals, dict):
        parsed["text"] = str(
            premise_signals.get("premise") or premise_signals.get("text") or ""
        )
        parsed["subplot_count"] = _coerce_nonneg(
            premise_signals.get("subplot_count", premise_signals.get("subplots"))
        )
        parsed["faction_count"] = _coerce_nonneg(
            premise_signals.get("faction_count", premise_signals.get("factions"))
        )
        parsed["location_count"] = _coerce_nonneg(
            premise_signals.get("location_count", premise_signals.get("locations"))
        )
        if "cast_count" in premise_signals:
            parsed["explicit_cast_count"] = _coerce_nonneg(
                premise_signals.get("cast_count")
            )
        if premise_signals.get("capacity_threads") is not None:
            try:
                parsed["capacity_threads"] = max(
                    0.0, float(premise_signals["capacity_threads"])
                )
            except (TypeError, ValueError):
                parsed["capacity_threads"] = None
        raw_markers = premise_signals.get("complexity_markers") or []
        if isinstance(raw_markers, (list, tuple)):
            parsed["extra_markers"] = [str(m).lower() for m in raw_markers if str(m).strip()]
        return parsed
    parsed["text"] = str(premise_signals)
    return parsed


def _scene_tier(total_scenes: int) -> str:
    if total_scenes >= 400:
        return "multi_arc_saga"
    if total_scenes >= 301:
        return "limited_series"
    if total_scenes >= 176:
        return "extended_cut"
    if total_scenes >= 76:
        return "standard_feature"
    return "short_feature"


def _runtime_tier(runtime_sec: float) -> str:
    if runtime_sec >= 10800:
        return "multi_arc_saga"
    if runtime_sec >= 5400:
        return "limited_series"
    if runtime_sec >= 3000:
        return "extended_cut"
    if runtime_sec >= 1500:
        return "standard_feature"
    return "short_feature"


def _max_tier(a: str, b: str) -> str:
    return a if _TIER_ORDER.index(a) >= _TIER_ORDER.index(b) else b


def _risk_band(score: int) -> str:
    if score >= 75:
        return "LOW"
    if score >= 55:
        return "MEDIUM"
    if score >= 35:
        return "HIGH"
    return "CRITICAL"


def evaluate_scale_feasibility(
    total_scenes: int,
    duration_mode: str = "dynamic",
    duration_seconds: float | None = None,
    cast_count: int = 0,
    premise_signals: Any = None,
    structure_type: str = "4_act",
    *,
    preset_total_scenes: int | None = None,
    arc_manifest: Any = None,
    acknowledge_scale_stretch: bool = False,
    requested_total_scenes: int | None = None,
) -> ScaleFeasibilityReport:
    """Evaluate scale/duration feasibility for a pre-generation request.

    ``premise_signals`` accepts a premise string, a list of signal strings,
    or a dict with ``premise``, ``subplot_count``, ``faction_count``,
    ``location_count``, ``complexity_markers``, ``cast_count`` and/or a
    direct ``capacity_threads`` override.
    """
    total = max(1, min(500, _coerce_int(total_scenes, 50) or 50))
    requested = (
        max(1, min(500, _coerce_int(requested_total_scenes, total)))
        if requested_total_scenes is not None
        else total
    )
    preset_total = (
        max(1, min(500, _coerce_int(preset_total_scenes, 0)) or None)
        if preset_total_scenes is not None
        else None
    )
    num_acts = num_acts_for_structure(structure_type)
    bounds = equal_act_bounds(total, structure_type)
    signals = _parse_premise_signals(premise_signals)

    # --- narrative capacity (threads) -------------------------------------
    if signals["explicit_cast_count"] is not None:
        effective_cast = int(signals["explicit_cast_count"])
        cast_assumed = False
    else:
        effective_cast = _coerce_nonneg(cast_count)
        cast_assumed = effective_cast == 0
    text = str(signals["text"] or "")
    text_lower = text.lower()
    found_markers = {m for m in _COMPLEXITY_MARKERS if _marker_present(m, text_lower)}
    found_markers.update(signals["extra_markers"])
    marker_count = len(found_markers)
    epic = any(_marker_present(m, text_lower) for m in _EPIC_MARKERS) or any(
        _marker_present(m, " ".join(signals["extra_markers"])) for m in _EPIC_MARKERS
    )
    word_count = len(text.split())
    length_bonus = 2 if word_count >= 120 else 1 if word_count >= 60 else 0
    premise_contribution = min(6, marker_count) + (2 if epic else 0) + length_bonus

    if signals["capacity_threads"] is not None:
        capacity = float(signals["capacity_threads"])
        cast_assumed = False
    else:
        cast_threads = 2.0 if cast_assumed else float(effective_cast)
        capacity = (
            cast_threads
            + premise_contribution
            + min(8, int(signals["subplot_count"]))
            + min(6, int(signals["faction_count"]))
            + min(4, int(signals["location_count"]) // 5)
            + (1 if num_acts == 5 else 0)
        )

    required = total / SCENES_PER_THREAD
    capacity_ratio = capacity / required if required > 0 else 0.0
    if capacity >= required:
        deduction = (total / 500.0) * 10.0  # inherent large-scale strain
    else:
        deficit_ratio = 1.0 - (capacity / required if required > 0 else 0.0)
        # Larger absolute scales amplify the same relative deficit: a
        # one-lead 100-scene feature warns, a thin 200-scene stretch blocks.
        deduction = deficit_ratio * 55.0 * (1.0 + total / 250.0)
    score = int(round(max(0.0, min(100.0, 100.0 - deduction))))
    risk = _risk_band(score)
    scenes_per_thread = total / max(capacity, 1.0)

    # --- duration contract / runtime --------------------------------------
    raw_mode = str(duration_mode or "dynamic").strip().lower()
    flat_match = re.fullmatch(r"flat_?(\d+(?:\.\d+)?)s?", raw_mode)
    warnings: list[dict[str, str]] = []
    if duration_seconds is not None and not isinstance(duration_seconds, bool):
        try:
            per_scene = float(duration_seconds)
        except (TypeError, ValueError):
            per_scene = 0.0
        if per_scene > 0 and math.isfinite(per_scene):
            duration_basis = "explicit_duration_seconds"
            effective_mode = raw_mode or "dynamic"
            if per_scene >= 10.0:
                warnings.append(
                    {
                        "code": "duration_seconds_above_dynamic_ceiling",
                        "message": (
                            f"Requested per-scene duration {per_scene:g}s exceeds the "
                            "dynamic <10s generation ceiling; the runtime estimate uses "
                            "the requested contract duration."
                        ),
                    }
                )
        else:
            per_scene = 0.0
            duration_basis = "dynamic_act_weighted"
            effective_mode = "dynamic"
    else:
        per_scene = 0.0
        duration_basis = "dynamic_act_weighted"
        effective_mode = "dynamic"
    if per_scene <= 0 and flat_match:
        per_scene = float(flat_match.group(1))
        duration_basis = "flat_mode"
        effective_mode = f"flat_{per_scene:g}s"
        warnings.append(
            {
                "code": "legacy_flat_duration_mode",
                "message": (
                    f"Legacy flat duration mode '{raw_mode}' normalizes to dynamic "
                    "(strictly <10s/scene) in generation; this estimate uses the "
                    "requested flat pacing."
                ),
            }
        )
    if per_scene <= 0:
        weighted = sum(
            _ACT_DURATION_BASES.get(idx, 8.0) * (end - start + 1)
            for idx, (start, end) in enumerate(bounds, start=1)
        )
        per_scene = weighted / max(1, total)
        duration_basis = "dynamic_act_weighted"
        effective_mode = "dynamic"
    runtime_sec = round(per_scene * total, 1)
    format_tier = _max_tier(_scene_tier(total), _runtime_tier(runtime_sec))

    # --- warnings / recommendations ---------------------------------------
    if cast_assumed and signals["capacity_threads"] is None:
        warnings.append(
            {
                "code": "capacity_assumed_from_missing_cast",
                "message": (
                    "No registered cast supplied; capacity assumes 2 threads "
                    "(lead + counterpart). Register the cast or pass explicit "
                    "premise signals for an exact feasibility score."
                ),
            }
        )
    if capacity < required:
        warnings.append(
            {
                "code": "thin_narrative_capacity",
                "message": (
                    f"Narrative capacity ~{capacity:g} thread(s) sustains about "
                    f"{int(capacity * SCENES_PER_THREAD)} scenes at one distinct "
                    f"delta per scene, below the requested {total}."
                ),
            }
        )
    if required > 0 and capacity < required * 0.75:
        warnings.append(
            {
                "code": "escalation_budget_shortfall",
                "message": (
                    "Escalation/midpoint budget is short for this scale: add cast "
                    "depth, subplots, or factions, or compress the scene count."
                ),
            }
        )
    if scenes_per_thread > SCENES_PER_THREAD:
        warnings.append(
            {
                "code": "repetition_budget_risk",
                "message": (
                    f"~{scenes_per_thread:.0f} scenes per narrative thread exceeds "
                    f"the {SCENES_PER_THREAD}-scene anti-repetition budget; expect "
                    "mechanical looping without new subplots or turns."
                ),
            }
        )
    if risk in ("HIGH", "CRITICAL"):
        warnings.append(
            {
                "code": f"padding_risk_{risk.lower()}",
                "message": (
                    f"Padding risk is {risk} (feasibility score {score}/100): "
                    "stretching this story material to the requested scale will "
                    "force repeated beats unless acknowledged or re-scoped."
                ),
            }
        )
    if preset_total is not None and preset_total != total:
        warnings.append(
            {
                "code": "preset_scale_mismatch",
                "message": (
                    f"Stale preset scale {preset_total} scenes differs from the "
                    f"requested {total}; act bounds, retention anchors, cold-open "
                    "span, and beat budgets are recalibrated to the requested total."
                ),
            }
        )

    provided_manifest: list[dict[str, Any]] | None = None
    if isinstance(arc_manifest, (list, tuple)) and arc_manifest:
        provided_manifest = [
            dict(item) for item in arc_manifest if isinstance(item, dict)
        ] or None
    has_explicit_manifest = provided_manifest is not None
    requires_manifest = total >= ARC_MANIFEST_MIN_SCENES
    if requires_manifest and not has_explicit_manifest:
        warnings.append(
            {
                "code": "arc_manifest_required",
                "message": (
                    f"{total} scenes is saga scale: supply an explicit "
                    "arc/episode manifest or acknowledge the scale stretch."
                ),
            }
        )
    manifest_out = provided_manifest
    if manifest_out is None and total >= 200:
        manifest_out = propose_arc_manifest(total, structure_type)

    recommended_total: int | None = None
    adjustments: list[str] = []
    if capacity < required:
        recommended_total = max(
            12, min(int(capacity * SCENES_PER_THREAD), total - 1)
        ) if total > 12 else total
        adjustments.append(
            f"Compress from {total} to ~{recommended_total} scenes "
            f"(~{capacity:g} narrative thread(s) x {SCENES_PER_THREAD} scenes/thread), "
            "or add subplots/factions/cast depth to sustain the requested scale."
        )
    if requires_manifest:
        adjustments.append(
            "Split into an explicit multi-episode/arc manifest "
            "(proposed 50-scene episodes in scale_contract.arc_manifest) "
            "or acknowledge the scale stretch."
        )
    elif total >= 200 and not has_explicit_manifest:
        adjustments.append(
            "Attach an explicit arc/episode manifest for this extended scale, "
            "or keep the single-arc contract with anti-looping directives."
        )
    if flat_match and duration_basis == "flat_mode":
        adjustments.append(
            "Legacy flat duration mode normalizes to dynamic (<10s/scene) in "
            "generation; re-estimate runtime on the dynamic contract."
        )

    is_blocked = bool(
        (risk in ("HIGH", "CRITICAL") and not acknowledge_scale_stretch)
        or (requires_manifest and not acknowledge_scale_stretch and not has_explicit_manifest)
    )

    chunk_count = sum(
        math.ceil((end - start + 1) / BEAT_SHEET_FILL_CHUNK_SCENES)
        for start, end in bounds
    )
    return ScaleFeasibilityReport(
        total_scenes=total,
        requested_total_scenes=requested,
        preset_total_scenes=preset_total,
        structure_type=str(structure_type or "4_act"),
        num_acts=num_acts,
        duration_mode=effective_mode,
        requested_duration_mode=raw_mode or "dynamic",
        generation_duration_mode="dynamic",
        duration_seconds_per_scene=round(float(per_scene), 2),
        duration_basis=duration_basis,
        estimated_runtime_sec=runtime_sec,
        estimated_runtime_min=round(runtime_sec / 60.0, 1),
        format_tier=format_tier,
        feasibility_score=score,
        padding_risk=risk,
        capacity_threads=round(float(capacity), 1),
        required_threads=round(float(required), 2),
        capacity_ratio=round(float(capacity_ratio), 2),
        cast_count=effective_cast,
        cast_threads_assumed=cast_assumed,
        premise_marker_count=marker_count,
        subplot_count=int(signals["subplot_count"]),
        faction_count=int(signals["faction_count"]),
        scenes_per_thread=round(float(scenes_per_thread), 1),
        act_bounds=list(bounds),
        cold_open_scene_range=clamp_cold_open_range((1, 3), total, structure_type),
        beat_sheet_budget={
            "mode": "single_call" if total <= BEAT_SHEET_SINGLE_CALL_MAX else "per_act_fill",
            "single_call_max_scenes": BEAT_SHEET_SINGLE_CALL_MAX,
            "fill_chunk_scenes": BEAT_SHEET_FILL_CHUNK_SCENES,
            "chunk_count": int(chunk_count),
            "scenes_per_act": [end - start + 1 for start, end in bounds],
        },
        warnings=warnings,
        recommended_adjustments=adjustments,
        recommended_total_scenes=recommended_total,
        requires_arc_manifest=requires_manifest,
        has_explicit_arc_manifest=has_explicit_manifest,
        arc_manifest=manifest_out,
        acknowledged_scale_stretch=bool(acknowledge_scale_stretch),
        is_blocked=is_blocked,
    )


def anti_looping_directives(report_or_contract: Any = None) -> list[str]:
    """Anti-padding / anti-looping directives for treatment + chunk prompts."""
    directives = [
        "Every scene MUST produce a distinct narrative delta — a state change, "
        "an information reveal, a relationship shift, or a consequence that "
        "irreversibly alters what happens next; a scene that merely restates "
        "or re-debates the previous scene is a defect.",
        "Never repeat the same mechanical loop (e.g. separation/reunion or "
        "route-debate cycles) in consecutive scenes: cap any recurring loop "
        "pattern at 2 consecutive scenes, and each return to a motif or "
        "location must escalate stakes or change its meaning.",
        "Require escalating stakes per act: stakes must escalate act over act (personal -> relational -> "
        "public/irreversible); every act needs a distinct midpoint/escalation "
        "turn and a concrete price paid.",
    ]
    return directives


def build_anti_padding_prompt_block(report_or_contract: Any = None) -> str:
    """Prompt block injected into treatment, beat-fill, and chunk prompts."""
    contract: dict[str, Any] = {}
    if isinstance(report_or_contract, ScaleFeasibilityReport):
        contract = report_or_contract.to_scale_contract()
    elif isinstance(report_or_contract, dict):
        contract = report_or_contract
    directives = "\n".join(f"- {line}" for line in anti_looping_directives(contract))
    if not contract:
        return (
            "SCALE FEASIBILITY CONTRACT (ANTI-PADDING / ANTI-LOOPING — mandatory):\n"
            f"{directives}\n"
        )
    return (
        "SCALE FEASIBILITY CONTRACT (ANTI-PADDING / ANTI-LOOPING — mandatory):\n"
        f"- Scale: {contract.get('total_scenes')} scenes | format tier: "
        f"{contract.get('format_tier')} | estimated runtime "
        f"~{contract.get('estimated_runtime_sec')}s | feasibility score "
        f"{contract.get('feasibility_score')}/100 "
        f"({contract.get('padding_risk')} padding risk).\n"
        f"{directives}\n"
        "- If the scale contract recommends compression, honor the "
        "anti-padding rules above instead of padding with repeated beats.\n"
    )

