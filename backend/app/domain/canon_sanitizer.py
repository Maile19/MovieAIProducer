"""Project Canon Sanitizer (Master Blueprint v6.1 isolation).

Presets are templates: when a preset is applied to (or copied into) a
project, only benign defaults (aspect, style, techniques) may travel.
Project-specific state from the preset's origin project — foreign
``treatment``, ``blueprint_contract``, ``gate_signoffs`` / ``gate_history``,
preview artifacts, sample logline/premise — must never be hydrated into
another project's settings, where it would leak into screenwriter runs
and exports as a second, stale canon next to the active treatment.

This module is the single deterministic enforcement point:

- ``sanitize_preset_data`` strips foreign blocks from a preset copy.
- ``detect_canon_drift`` reports every place a project's stored settings
  disagree with its active treatment canon (used by export + UI warning).
- ``sanitize_settings_for_export`` produces the export-safe settings view:
  sanitized preset copy, storyboard defaults reconciled to the active
  treatment, unmapped bible props quarantined (never silently shipped),
  and an authoritative ``canon`` block.
- ``apply_canon_sanitization`` mutates stored project settings in place
  (treatment-save hook + explicit user-initiated sanitize endpoint).

The active ``treatment`` is the ONLY canon authority for structure type,
total scene count, and act bounds. Everything else is reconciled to it.
"""

from __future__ import annotations

import copy
import json
import re
from typing import Any, Iterable

from backend.app.domain.scale_feasibility import clamp_cold_open_range

# Keys inside preset_data.project_defaults.settings that carry ORIGIN-project
# state. None of these may be hydrated into another project (unless the
# project is explicitly flagged as a template clone of that preset).
FOREIGN_PRESET_SETTINGS_KEYS: tuple[str, ...] = (
    "gate_signoffs",
    "gate_history",
    "treatment",
    "blueprint_contract",
    "preview_url",
    "preview_seed",
    "preview_model",
    "preview_provider",
    "logline",
    "premise",
)

# Top-level settings blocks that belong to a project's own QC-gate run.
# They are stripped from EXPORTS (an export must carry one canon), and
# from stored settings only via the explicit sanitize endpoint.
TOP_LEVEL_GATE_KEYS: tuple[str, ...] = ("gate_signoffs", "gate_history")


def sanitize_preset_data(
    preset_data: dict[str, Any] | None,
    *,
    template_clone: bool = False,
) -> tuple[dict[str, Any], list[str]]:
    """Deep-copy a preset payload, stripping foreign origin-project state.

    Returns ``(cleaned, stripped_paths)``. With ``template_clone=True`` the
    payload is returned untouched (explicit opt-in: this project IS a clone
    of the preset's project, so its canon travels with it).
    """
    cleaned = copy.deepcopy(preset_data or {})
    if template_clone:
        return cleaned, []
    stripped: list[str] = []
    defaults = cleaned.get("project_defaults")
    if isinstance(defaults, dict):
        inner = defaults.get("settings")
        if isinstance(inner, dict):
            for key in FOREIGN_PRESET_SETTINGS_KEYS:
                if key in inner:
                    del inner[key]
                    stripped.append(f"preset_data.project_defaults.settings.{key}")
    return cleaned, stripped


def treatment_cast_names(
    treatment: dict[str, Any] | None,
    db_character_names: Iterable[str] | None,
) -> set[str]:
    """Character names that belong to the ACTIVE treatment canon.

    A DB character counts as canon only if its name also appears in the
    active treatment payload (relationship matrix, story bible, act text).
    Names seeded into the characters table from a preset but absent from
    the active treatment are legacy contamination, not canon.
    """
    if not treatment or not db_character_names:
        return set()
    try:
        haystack = json.dumps(treatment, ensure_ascii=False).lower()
    except (TypeError, ValueError):
        return set()
    canon: set[str] = set()
    for name in db_character_names:
        clean = str(name or "").strip()
        if clean and clean.lower() in haystack:
            canon.add(clean)
    return canon


def quarantine_unmapped_props(
    props: Any,
    registry: set[str],
) -> tuple[list[Any], list[dict[str, Any]]]:
    """Split bible props into (kept, quarantined) by owner-in-registry.

    A prop whose owner_character/owner is not in the active cast registry
    references a legacy/foreign canon and is quarantined with a reason —
    it is never silently shipped in an active export.
    """
    if not isinstance(props, list):
        return [], []
    registry_lower = {n.lower() for n in registry}
    kept: list[Any] = []
    quarantined: list[dict[str, Any]] = []
    for prop in props:
        if not isinstance(prop, dict):
            kept.append(prop)
            continue
        owner = str(prop.get("owner_character") or prop.get("owner") or "").strip()
        if owner and owner.lower() not in registry_lower:
            quarantined.append(
                {
                    "prop": prop,
                    "reason": f"owner '{owner}' is not in the active project cast registry",
                }
            )
        else:
            kept.append(prop)
    return kept, quarantined


def _coerce_int(value: Any) -> int | None:
    try:
        if value is None or value == "":
            return None
        return int(value)
    except (TypeError, ValueError):
        return None


_SCENE_REF_RE = re.compile(
    r"(?:Sc|Scene)\s*(\d{1,4})(?:\s*[-–—]\s*(\d{1,4}))?", re.IGNORECASE
)


def coerce_payoff_scene(entry: dict[str, Any]) -> int | None:
    """Best-effort payoff scene number for a plant_and_payoff_map entry.

    Prefers explicit numeric fields; falls back to the largest scene
    number referenced in the payoff text (``Sc197-200`` -> 200), which is
    the bound that matters for ``target <= total_scenes`` validation.
    """
    for key in ("payoff_scene", "target_scene", "payoff_target", "payoff_at_scene"):
        n = _coerce_int(entry.get(key))
        if n is not None:
            return n
    text = " ".join(
        str(entry.get(k) or "")
        for k in ("payoff", "payoff_action", "payoff_window", "window")
    )
    found: list[int] = []
    for m in _SCENE_REF_RE.finditer(text):
        for g in m.groups():
            n = _coerce_int(g)
            if n is not None:
                found.append(n)
    return max(found) if found else None


def validate_plant_bounds(
    plant_map: Any,
    total_scenes: int | None,
    *,
    batch_end_scene: int | None = None,
) -> list[dict[str, Any]]:
    """Every payoff must resolve to a scene inside ``1..total_scenes``.

    On partial chunks, entries with ``payoff_scene > batch_end_scene``
    remain valid as long as ``1 <= payoff_scene <= total_scenes`` and
    carry ``deferred_to_next_batch: True`` when applicable.
    """
    violations: list[dict[str, Any]] = []
    if not isinstance(plant_map, list):
        return violations
    for idx, entry in enumerate(plant_map):
        if not isinstance(entry, dict):
            violations.append({"index": idx, "reason": "entry is not an object"})
            continue
        plant = str(entry.get("plant") or "")[:80]
        target = coerce_payoff_scene(entry)
        if target is None:
            violations.append(
                {"index": idx, "plant": plant, "reason": "payoff scene unparseable"}
            )
        elif total_scenes is not None and total_scenes > 0 and not (1 <= target <= total_scenes):
            violations.append(
                {
                    "index": idx,
                    "plant": plant,
                    "payoff_scene": target,
                    "reason": f"payoff scene {target} outside 1..{total_scenes}",
                }
            )
    return violations


def active_canon(treatment: dict[str, Any] | None) -> dict[str, Any]:
    """The single authoritative canon block derived from active treatment."""
    t = treatment or {}
    act_bounds: list[dict[str, Any]] = []
    for act in t.get("acts") or []:
        if not isinstance(act, dict):
            continue
        start = _coerce_int(act.get("start_scene"))
        end = _coerce_int(act.get("end_scene"))
        if start is not None and end is not None:
            act_bounds.append(
                {
                    "act_number": _coerce_int(act.get("act_number")),
                    "start_scene": start,
                    "end_scene": end,
                }
            )
    return {
        "structure_type": t.get("structure_type"),
        "total_scenes": _coerce_int(t.get("total_scenes")),
        "act_bounds": act_bounds,
    }


def _preset_block(settings: dict[str, Any]) -> dict[str, Any]:
    pd = settings.get("preset_data")
    return pd if isinstance(pd, dict) else {}


def detect_canon_drift(
    settings: dict[str, Any] | None,
    treatment: dict[str, Any] | None,
    db_character_names: Iterable[str] | None = None,
) -> list[dict[str, Any]]:
    """All places stored settings disagree with the active treatment canon.

    Each finding: ``{code, severity, detail}`` where severity is
    ``conflict`` (a second canon is present) or ``warning`` (stale but
    inert). Pure function — safe for export, UI warning, and tests.
    """
    findings: list[dict[str, Any]] = []
    s = settings or {}
    canon = active_canon(treatment)
    pd = _preset_block(s)

    inner_settings: dict[str, Any] = {}
    proj_defaults = pd.get("project_defaults")
    if isinstance(proj_defaults, dict) and isinstance(proj_defaults.get("settings"), dict):
        inner_settings = proj_defaults["settings"]

    foreign = [k for k in FOREIGN_PRESET_SETTINGS_KEYS if k in inner_settings]
    if foreign:
        findings.append(
            {
                "code": "preset_foreign_blocks",
                "severity": "conflict",
                "detail": (
                    "preset_data.project_defaults.settings carries origin-project "
                    f"state: {', '.join(foreign)}"
                ),
            }
        )

    inner_treatment = inner_settings.get("treatment")
    if isinstance(inner_treatment, dict):
        i_struct = inner_treatment.get("structure_type")
        i_total = _coerce_int(inner_treatment.get("total_scenes"))
        if (i_struct is not None and i_struct != canon["structure_type"]) or (
            i_total is not None and canon["total_scenes"] is not None and i_total != canon["total_scenes"]
        ):
            findings.append(
                {
                    "code": "preset_treatment_mismatch",
                    "severity": "conflict",
                    "detail": (
                        f"preset inner treatment is {i_struct}/{i_total} scenes but "
                        f"active treatment is {canon['structure_type']}/{canon['total_scenes']}"
                    ),
                }
            )

    sd = pd.get("storyboard_defaults")
    if isinstance(sd, dict) and canon["total_scenes"] is not None:
        sd_total = _coerce_int(sd.get("total_scenes"))
        if sd_total is not None and sd_total != canon["total_scenes"]:
            findings.append(
                {
                    "code": "storyboard_defaults_mismatch",
                    "severity": "conflict",
                    "detail": (
                        f"preset storyboard_defaults.total_scenes={sd_total} disagrees "
                        f"with active treatment total_scenes={canon['total_scenes']}"
                    ),
                }
            )
        # Cold-open span authored for another scale must not overlap Acts 2+.
        _co = sd.get("cold_open_30s")
        if isinstance(_co, dict):
            _rng = _co.get("scene_range") or _co.get("range")
            _act1_end = None
            if canon["act_bounds"]:
                _act1_end = canon["act_bounds"][0].get("end_scene")
            _co_end = None
            try:
                _co_end = int(_rng[1])  # type: ignore[index]
            except (TypeError, ValueError, IndexError, KeyError):
                _co_end = None
            if _co_end is not None and _act1_end is not None and _co_end > _act1_end:
                findings.append(
                    {
                        "code": "cold_open_span_mismatch",
                        "severity": "conflict",
                        "detail": (
                            "preset storyboard_defaults.cold_open_30s scene_range "
                            f"ends at {_co_end}, beyond Act 1 end {_act1_end} of the "
                            f"active {canon['total_scenes']}-scene treatment"
                        ),
                    }
                )

    top_gates = [k for k in TOP_LEVEL_GATE_KEYS if k in s]
    if top_gates:
        findings.append(
            {
                "code": "top_level_gate_blocks",
                "severity": "warning",
                "detail": (
                    "settings top level carries gate blocks "
                    f"({', '.join(top_gates)}); exports strip them so only the "
                    "active treatment canon ships"
                ),
            }
        )

    # Bible props owned by characters outside the active treatment cast.
    registry = treatment_cast_names(treatment, db_character_names)
    bb = pd.get("bible_blueprint")
    wr = bb.get("world_rules") if isinstance(bb, dict) else None
    props = wr.get("props") if isinstance(wr, dict) else None
    _, quarantined = quarantine_unmapped_props(props, registry)
    if quarantined:
        owners = sorted(
            {
                str(q["prop"].get("owner_character") or q["prop"].get("owner"))
                for q in quarantined
            }
        )
        findings.append(
            {
                "code": "unmapped_prop_owners",
                "severity": "conflict",
                "detail": (
                    "bible_blueprint props reference owners outside the active "
                    f"cast registry: {', '.join(owners)}"
                ),
            }
        )

    # DB characters with no presence in the active treatment are legacy
    # contamination (e.g. seeded from a preset's origin cast). Flagged,
    # never silently presented as active canon; rows are not deleted.
    if treatment and db_character_names:
        unmapped = [
            str(n).strip()
            for n in db_character_names
            if str(n or "").strip() and str(n).strip() not in registry
        ]
        if unmapped:
            findings.append(
                {
                    "code": "unmapped_db_characters",
                    "severity": "conflict",
                    "detail": (
                        "characters table carries names absent from the active "
                        f"treatment canon: {', '.join(sorted(unmapped)[:12])}"
                    ),
                }
            )

    for v in validate_plant_bounds(
        (treatment or {}).get("plant_and_payoff_map"), canon["total_scenes"]
    ):
        findings.append(
            {
                "code": "plant_payoff_out_of_bounds",
                "severity": "warning",
                "detail": v["reason"],
            }
        )

    return findings


def _sanitize_preset_block_inplace(
    settings: dict[str, Any],
    canon: dict[str, Any],
    registry: set[str],
    audit: dict[str, Any],
) -> None:
    """Sanitize ``settings['preset_data']`` in place, recording audit data."""
    pd = settings.get("preset_data")
    if not isinstance(pd, dict):
        return
    template_clone = bool(settings.get("preset_template_clone"))
    cleaned, stripped = sanitize_preset_data(pd, template_clone=template_clone)
    # sanitize_preset_data deep-copies; write the cleaned copy back so the
    # caller's dict (export copy or stored settings) is the sanitized one.
    settings["preset_data"] = cleaned
    audit["stripped_preset_keys"].extend(stripped)

    sd = cleaned.get("storyboard_defaults")
    if isinstance(sd, dict) and canon["total_scenes"] is not None:
        before = sd.get("total_scenes")
        if before != canon["total_scenes"]:
            sd["total_scenes"] = canon["total_scenes"]
            audit["reconciled"]["storyboard_defaults.total_scenes"] = {
                "from": before,
                "to": canon["total_scenes"],
            }
        # Reconcile a stale preset cold-open span into Act 1 of the canon
        # (equal-partition clamp, then the canon's own Act 1 end if known).
        _co = sd.get("cold_open_30s")
        if isinstance(_co, dict):
            _rng = _co.get("scene_range") or _co.get("range")
            if isinstance(_rng, (list, tuple)) and len(_rng) >= 2:
                _clamped = clamp_cold_open_range(
                    _rng,
                    int(canon["total_scenes"]),
                    str(canon.get("structure_type") or "4_act"),
                )
                if canon["act_bounds"]:
                    _act1_end = canon["act_bounds"][0].get("end_scene")
                    if _act1_end is not None:
                        _end = min(_clamped[1], int(_act1_end))
                        _start = max(1, min(_clamped[0], _end))
                        _clamped = (_start, _end)
                if list(_clamped) != list(_rng):
                    _key = "scene_range" if _co.get("scene_range") is not None else "range"
                    _co[_key] = list(_clamped)
                    audit["reconciled"][
                        "storyboard_defaults.cold_open_30s.scene_range"
                    ] = {"from": list(_rng), "to": list(_clamped)}

    bb = cleaned.get("bible_blueprint")
    wr = bb.get("world_rules") if isinstance(bb, dict) else None
    # Empty registry = cast names not loaded; judging owners then would
    # quarantine every prop. Skip quarantine until a registry exists.
    if registry and isinstance(wr, dict) and isinstance(wr.get("props"), list):
        kept, quarantined = quarantine_unmapped_props(wr["props"], registry)
        if quarantined:
            wr["props"] = kept
            wr["_quarantined_props"] = quarantined
            audit["quarantined_props"].extend(quarantined)


def sanitize_settings_for_export(
    settings: dict[str, Any] | None,
    treatment: dict[str, Any] | None,
    db_character_names: Iterable[str] | None = None,
) -> tuple[dict[str, Any], dict[str, Any]]:
    """Export-safe settings view: one canon (the active treatment).

    Deep-copies settings, sanitizes the embedded preset copy, reconciles
    storyboard defaults, quarantines unmapped props, strips top-level
    gate blocks, and stamps the authoritative ``canon`` block. Stored DB
    settings are never mutated by this function.
    """
    out = copy.deepcopy(settings or {})
    audit: dict[str, Any] = {
        "stripped_preset_keys": [],
        "stripped_top_level_keys": [],
        "quarantined_props": [],
        "reconciled": {},
    }
    canon = active_canon(treatment)
    registry = treatment_cast_names(treatment, db_character_names)
    _sanitize_preset_block_inplace(out, canon, registry, audit)
    for key in TOP_LEVEL_GATE_KEYS:
        if key in out:
            del out[key]
            audit["stripped_top_level_keys"].append(key)
    out["canon"] = canon
    return out, audit


def apply_canon_sanitization(
    settings: dict[str, Any],
    treatment: dict[str, Any] | None,
    db_character_names: Iterable[str] | None = None,
    *,
    include_top_level_gates: bool = False,
) -> dict[str, Any]:
    """Mutate stored project settings to the active treatment canon.

    Used at treatment save (preset copy + storyboard reconciliation) and
    by the explicit sanitize endpoint (additionally strips top-level gate
    blocks when ``include_top_level_gates=True``). Returns the audit dict.
    """
    audit: dict[str, Any] = {
        "stripped_preset_keys": [],
        "stripped_top_level_keys": [],
        "quarantined_props": [],
        "reconciled": {},
    }
    canon = active_canon(treatment)
    registry = treatment_cast_names(treatment, db_character_names)
    _sanitize_preset_block_inplace(settings, canon, registry, audit)
    if include_top_level_gates:
        for key in TOP_LEVEL_GATE_KEYS:
            if key in settings:
                del settings[key]
                audit["stripped_top_level_keys"].append(key)
    settings["canon"] = canon
    return audit


# ---------------------------------------------------------------------------
# Beat-sheet guardrails (post-generation audit, non-blocking)
# ---------------------------------------------------------------------------

_TOKEN_RE = re.compile(r"[a-z0-9']+")
_REPETITION_THRESHOLD = 0.8


def _beat_text(beat: dict[str, Any]) -> str:
    parts = [
        str(beat.get("narrative_goal") or ""),
        str(beat.get("decision_or_reversal") or ""),
        str(beat.get("goal") or ""),
    ]
    refs = beat.get("payoff_references") or beat.get("plant_phrases") or []
    if isinstance(refs, list):
        parts.extend(str(r) for r in refs)
    return " ".join(parts)


def _token_set(text: str) -> set[str]:
    return set(_TOKEN_RE.findall(text.lower()))


def detect_repetitive_beats(
    beats: Iterable[dict[str, Any]],
    *,
    threshold: float = _REPETITION_THRESHOLD,
    max_pairs: int = 20,
) -> dict[str, Any]:
    """Flag near-duplicate beat chains (one-way ratchet / anti-loop audit).

    Deterministic Jaccard similarity over normalized tokens of
    narrative_goal + decision_or_reversal (+ payoff references). Pairs at
    or above ``threshold`` are reported across acts AND within an act;
    this is an audit signal for regeneration review, never a hard fail.
    """
    items: list[dict[str, Any]] = []
    for beat in beats or []:
        if not isinstance(beat, dict):
            continue
        number = _coerce_int(beat.get("scene_number"))
        if number is None:
            continue
        tokens = _token_set(_beat_text(beat))
        if len(tokens) >= 4:
            items.append(
                {
                    "scene_number": number,
                    "act_number": _coerce_int(beat.get("act_number")),
                    "tokens": tokens,
                }
            )
    pairs: list[dict[str, Any]] = []
    for i in range(len(items)):
        for j in range(i + 1, len(items)):
            a, b = items[i]["tokens"], items[j]["tokens"]
            union = a | b
            if not union:
                continue
            sim = len(a & b) / len(union)
            if sim >= threshold:
                pairs.append(
                    {
                        "scene_a": items[i]["scene_number"],
                        "scene_b": items[j]["scene_number"],
                        "act_a": items[i]["act_number"],
                        "act_b": items[j]["act_number"],
                        "cross_act": items[i]["act_number"] != items[j]["act_number"],
                        "similarity": round(sim, 3),
                    }
                )
                if len(pairs) >= max_pairs:
                    return {"pairs": pairs, "count": len(pairs), "truncated": True}
    pairs.sort(key=lambda p: (-p["similarity"], p["scene_a"], p["scene_b"]))
    return {"pairs": pairs[:max_pairs], "count": len(pairs), "truncated": False}


def duration_sanity_report(
    scenes: Iterable[Any],
    treatment: dict[str, Any] | None,
) -> dict[str, Any]:
    """Total estimated runtime vs declared format (non-blocking warning).

    Scene rows may be dicts or ORM-like objects with ``duration_target``.
    """
    total_seconds = 0.0
    count = 0
    for sc in scenes or []:
        raw = sc.get("duration_target") if isinstance(sc, dict) else getattr(sc, "duration_target", None)
        try:
            value = float(raw or 0)
        except (TypeError, ValueError):
            value = 0.0
        if value > 0:
            total_seconds += value
            count += 1
    total_minutes = round(total_seconds / 60.0, 1)
    mode = str((treatment or {}).get("duration_mode") or "").lower()
    warnings: list[str] = []
    if mode == "feature" and count:
        if not (70.0 <= total_minutes <= 180.0):
            warnings.append(
                f"feature duration_mode but scenes total {total_minutes} min "
                "(theatrical feature target 70-180 min)"
            )
    elif mode in ("series", "limited_series", "limited series") and count:
        warnings.append(
            f"series-format project totals {total_minutes} min across {count} scenes; "
            "verify per-episode pacing at the act level"
        )
    return {
        "scene_count_with_duration": count,
        "total_seconds": round(total_seconds, 1),
        "total_minutes": total_minutes,
        "duration_mode": mode or None,
        "warnings": warnings,
    }


def cast_mismatch_report(
    scenes: Iterable[Any],
    db_character_names: Iterable[str] | None,
) -> dict[str, Any]:
    """Stage 2 cast-lock audit: speakers outside the project registry.

    A speaker counts as mapped only on an exact case-insensitive registry
    match (parse-time alias resolution already canonicalized legitimate
    aliases). Parse-quarantined names in ``unmapped_speakers`` metadata
    always count as mismatches. Empty/ensemble speakers are non-verbal
    scenes, never mismatches.
    """
    registry = {
        str(n).strip().lower()
        for n in (db_character_names or [])
        if str(n or "").strip()
    }
    unknown: set[str] = set()
    unmapped_scenes: list[int] = []
    quarantined: set[str] = set()
    for sc in scenes or []:
        if isinstance(sc, dict):
            number = _coerce_int(sc.get("scene_number"))
            speaker = str(sc.get("speaking_character") or "").strip()
            meta = sc.get("scene_metadata") if isinstance(sc.get("scene_metadata"), dict) else {}
            meta_unmapped = list(sc.get("unmapped_speakers") or meta.get("unmapped_speakers") or [])
            if not speaker:
                speaker = str(meta.get("speaking_character") or "").strip()
        else:
            number = _coerce_int(getattr(sc, "scene_number", None))
            meta = getattr(sc, "scene_metadata", None)
            meta = meta if isinstance(meta, dict) else {}
            speaker = str(meta.get("speaking_character") or "").strip()
            meta_unmapped = list(meta.get("unmapped_speakers") or [])
        for u in meta_unmapped:
            if str(u).strip():
                quarantined.add(str(u).strip())
        bad = bool(quarantined & {str(u).strip() for u in meta_unmapped if str(u).strip()})
        if speaker and speaker.lower() not in {
            "none", "ensemble", "ensemble / non-verbal", "narrator",
        } and speaker.lower() not in registry:
            unknown.add(speaker)
            bad = True
        if bad and number is not None:
            unmapped_scenes.append(number)
    return {
        "registry_size": len(registry),
        "unknown_speakers": sorted(unknown),
        "quarantined_speakers": sorted(quarantined),
        "unmapped_scenes": sorted(set(unmapped_scenes)),
    }


def _scene_to_beat_item(scene: Any) -> dict[str, Any]:
    if isinstance(scene, dict):
        return {
            "scene_number": _coerce_int(scene.get("scene_number")),
            "act_number": _coerce_int(scene.get("act_number")),
            "narrative_goal": str(scene.get("narrative_goal") or ""),
            "decision_or_reversal": str(scene.get("decision_or_reversal") or ""),
        }
    return {
        "scene_number": _coerce_int(getattr(scene, "scene_number", None)),
        "act_number": _coerce_int(getattr(scene, "act_number", None)),
        "narrative_goal": str(getattr(scene, "narrative_goal", "") or ""),
        "decision_or_reversal": str(getattr(scene, "decision_or_reversal", "") or ""),
    }


def generation_audit(
    settings: dict[str, Any] | None,
    treatment: dict[str, Any] | None,
    scenes: Iterable[Any] = (),
    db_character_names: Iterable[str] | None = None,
) -> dict[str, Any]:
    """Post-generation Blueprint v6.1 guardrail audit (non-blocking).

    Combines canon drift, plant/payoff bounds, cross-act beat repetition,
    and duration sanity into one payload attached to generation responses
    and exports. Repetition is measured over the planned beat sheet when
    present (the plan of record), falling back to generated scene goals.
    Flagging only: callers log/surface it; generation is never blocked.
    """
    canon = active_canon(treatment)
    scene_list = list(scenes or [])
    beat_items = [
        b
        for b in ((treatment or {}).get("scene_beat_sheet") or [])
        if isinstance(b, dict)
    ]
    if not beat_items:
        beat_items = [_scene_to_beat_item(s) for s in scene_list]
    return {
        "canon": canon,
        "canon_drift": detect_canon_drift(settings, treatment, db_character_names),
        "plant_violations": validate_plant_bounds(
            (treatment or {}).get("plant_and_payoff_map"), canon["total_scenes"]
        ),
        "repetitive_beats": detect_repetitive_beats(beat_items),
        "duration": duration_sanity_report(scene_list, treatment),
        "cast_mismatch": cast_mismatch_report(scene_list, db_character_names),
    }


# ---------------------------------------------------------------------------
# Imported Character Bank & Cross-Universe Lore-Drift Guard
# ---------------------------------------------------------------------------

_LORE_NON_NAME_WORDS: frozenset[str] = frozenset(
    {
        # Articles, pronouns, conjunctions, prepositions, auxiliaries
        "the", "a", "an", "and", "or", "but", "nor", "for", "yet", "so",
        "in", "on", "at", "to", "from", "by", "with", "of", "into", "onto",
        "upon", "through", "over", "under", "between", "among", "against",
        "before", "after", "during", "while", "since", "until", "without",
        "within", "across", "behind", "beside", "beyond", "around", "toward",
        "towards", "he", "she", "it", "they", "we", "you", "i", "his", "her",
        "hers", "its", "their", "theirs", "our", "your", "my", "him", "them",
        "who", "whom", "whose", "which", "that", "this", "these", "those",
        "what", "when", "where", "why", "how", "as", "if", "than", "then",
        "not", "no", "yes", "all", "each", "every", "both", "few", "more",
        "most", "other", "some", "such", "only", "own", "same", "too", "very",
        "just", "now", "here", "there", "still", "even", "also", "already",
        "never", "always", "once", "twice", "must", "can", "could", "will",
        "would", "shall", "should", "may", "might", "do", "does", "did",
        "is", "are", "was", "were", "be", "been", "being", "have", "has",
        "had", "having",
        # Cinematic / production / structural terms
        "act", "scene", "scenes", "state", "sfx", "vocalization", "int", "ext",
        "day", "night", "dawn", "dusk", "morning", "evening", "afternoon",
        "continuous", "fade", "cut", "dissolve", "pan", "tilt", "zoom", "close",
        "wide", "medium", "shot", "frame", "camera", "lens", "style", "voice",
        "dna", "non", "verbal", "mode", "none", "protagonist", "antagonist",
        "supporting", "cast", "roster", "ensemble", "character", "characters",
        "wardrobe", "lighting", "palette", "shadow", "shadows", "light",
        # Common capitalized roles / titles / descriptors
        "master", "high", "inquisitor", "lord", "lady", "king", "queen",
        "prince", "princess", "duke", "duchess", "knight", "captain",
        "general", "commander", "warden", "elder", "oracle", "archon",
        "emperor", "empress", "chancellor", "minister", "bishop", "priest",
        "priestess", "monk", "scholar", "guard", "sentinel", "scribe",
        "iron", "bound", "order", "council", "empire", "kingdom", "republic",
        "house", "clan", "guild", "citadel", "sanctum", "temple", "cathedral",
        "tower", "fortress", "keep", "hall", "chamber", "throne", "vault",
        "crown", "seal", "oath", "trial", "edict", "archive", "codex",
        "north", "south", "east", "west", "northern", "southern", "eastern",
        "western", "ancient", "old", "new", "first", "second", "third", "final",
        "former", "deceased", "fallen", "broken", "sacred", "dark", "black",
        "white", "red", "gold", "silver", "crimson", "obsidian", "ash",
        "directorate", "academy", "flight", "division", "corps", "squadron",
        "regiment", "battalion", "brigade", "fleet", "command", "headquarters",
        "institute", "ministry", "bureau", "agency", "federation", "alliance",
        "coalition", "syndicate", "consortium", "corporation", "authority",
        "commission", "foundation", "union", "legion", "vanguard", "garrison",
        "unit", "squad", "team", "wing", "sector", "district", "ward",
        "station", "base", "outpost", "hangar", "bunker", "facility",
        "complex", "center", "centre", "lab", "laboratory", "observatory",
        "terminal", "dock", "port", "harbor", "harbour", "city", "town",
        "village", "prefecture", "province", "region", "zone", "island",
        "valley", "ridge", "peak", "bay", "bridge", "gate", "plaza", "square",
        "street", "avenue", "road", "alley", "market", "shrine", "hospital",
        "clinic", "school", "university", "college", "campus", "mech",
        "frame", "rig", "suit", "armor", "armour", "core", "reactor",
        "system", "network", "protocol", "program", "project", "initiative",
        "operation", "orbital", "skyline", "let",
        "monday", "tuesday", "wednesday", "thursday", "friday", "saturday",
        "sunday", "january", "february", "march", "april", "june", "july",
        "august", "september", "october", "november", "december",
    }
)

_POSSESSIVE_NAME_RE = re.compile(r"\b([A-Z][a-z]{2,})(?:'s|’s)\b")
_PAIRED_NAMES_RE = re.compile(r"\b([A-Z][a-z]{2,})\s+and\s+([A-Z][a-z]{2,})\b")
_PROPER_NAME_RE = re.compile(r"\b([A-Z][a-z]{2,})\b")
_UNIT_SUFFIX_RE = re.compile(r"-(?:\d+|[IVX]+)\b")
_CONTRACTION_SUFFIX_RE = re.compile(r"['’](?:t|ll|ve|re|d|m|s)\b", re.IGNORECASE)
_DETERMINER_WORDS: frozenset[str] = frozenset(
    {
        "the", "a", "an", "this", "that", "these", "those", "his", "her",
        "its", "their", "our", "your", "my", "some", "any", "each", "every",
        "no", "another",
    }
)
_ORG_PLACE_SUFFIX_WORDS: frozenset[str] = frozenset(
    {
        "academy", "directorate", "division", "corps", "squadron", "regiment",
        "battalion", "brigade", "fleet", "command", "headquarters", "institute",
        "ministry", "bureau", "agency", "federation", "alliance", "coalition",
        "syndicate", "consortium", "corporation", "authority", "commission",
        "foundation", "union", "legion", "vanguard", "garrison", "unit",
        "squad", "team", "wing", "sector", "district", "ward", "station",
        "base", "outpost", "hangar", "bunker", "facility", "complex", "center",
        "centre", "lab", "laboratory", "observatory", "terminal", "dock",
        "port", "harbor", "harbour", "city", "town", "village", "prefecture",
        "province", "region", "zone", "island", "valley", "ridge", "peak",
        "bay", "bridge", "gate", "plaza", "square", "street", "avenue",
        "road", "alley", "market", "shrine", "hospital", "clinic", "school",
        "university", "college", "campus", "mech", "frame", "rig", "core",
        "reactor", "system", "network", "protocol", "program", "project",
        "initiative", "operation", "citadel", "sanctum", "temple", "cathedral",
        "tower", "fortress", "keep", "hall", "chamber", "order", "council",
        "empire", "kingdom", "republic", "house", "clan", "guild", "skyline",
        "vault", "heist", "raid", "incident", "border", "perimeter", "corridor",
        "tunnel", "underground", "quarter", "docks", "heights", "coast", "shore",
        "airspace", "orbit", "ruins", "streets", "slums", "suburbs", "outskirts",
        "metro", "subway", "rail", "line", "checkpoint", "alleyway", "warehouse",
    }
)
_LOCATION_PREPOSITIONS: frozenset[str] = frozenset(
    {
        "in", "at", "from", "into", "onto", "across", "throughout", "inside",
        "outside", "around", "near", "above", "below", "over", "under",
        "within", "beyond", "toward", "towards", "through", "behind",
        "beside", "between", "along", "past", "via",
    }
)
_TRUST_NOUNS: frozenset[str] = frozenset(
    {
        "faith", "trust", "belief", "confidence", "confide", "confided",
        "invest", "invested", "interest", "interested",
    }
)
_PERSON_RELATION_NOUNS: frozenset[str] = _TRUST_NOUNS | frozenset(
    {
        "protector", "guardian", "mentor", "friend", "ally", "enemy", "rival",
        "master", "servant", "killer", "assassin", "betrayer", "brother",
        "sister", "father", "mother", "son", "daughter", "wife", "husband",
        "partner", "leader", "captain", "member", "fear", "hatred", "love",
        "murder", "death", "execution", "betrayal", "portrait",
    }
)
_NON_VERB_AFTER_WORDS: frozenset[str] = frozenset(
    {
        "and", "or", "but", "nor", "yet", "so", "when", "while", "before",
        "until", "with", "in", "at", "on", "to", "for", "from", "by", "as",
        "that", "which", "where", "into", "near", "over", "under", "through",
        "during", "since", "without", "within", "across", "toward", "towards",
    }
)
_WORLD_RULES_SKIP_KEYS: frozenset[str] = frozenset(
    {"generation_meta", "_quarantined_props", "context_ingested"}
)
_PLACEHOLDER_LEAK_RE = re.compile(r"\ban outsider(?:[-_]\w+)?\b", re.IGNORECASE)


def _extract_lore_terms_from_prose(text: Any, out: list[str]) -> None:
    if not isinstance(text, str) or not text.strip():
        return
    for m in re.finditer(r"\b([A-Z][A-Za-z]+-(?:\d+|[IVX]+))\b", text):
        out.append(m.group(1))
    for m in _PROPER_NAME_RE.finditer(text):
        cand = m.group(1)
        if cand.lower() in _LORE_NON_NAME_WORDS:
            continue
        after_match = re.match(r"[ \t]+([A-Za-z][a-z]{2,})\b", text[m.end():])
        if after_match and after_match.group(1).lower() in _ORG_PLACE_SUFFIX_WORDS:
            out.append(cand)
            out.append(f"{cand} {after_match.group(1)}")
            continue
        before = text[: m.start()].rstrip()
        prev_match = re.search(r"([A-Za-z']+)$", before)
        if prev_match and prev_match.group(1).lower() in _LOCATION_PREPOSITIONS:
            earlier = before[: prev_match.start()].rstrip()
            earlier_match = re.search(r"([A-Za-z']+)$", earlier)
            if not (earlier_match and earlier_match.group(1).lower() in _TRUST_NOUNS):
                out.append(cand)


def _extract_terms_from_value(value: Any, out: list[str]) -> None:
    if isinstance(value, str):
        clean = value.strip()
        if clean:
            out.append(clean)
        return
    if isinstance(value, dict):
        for key, sub in value.items():
            if isinstance(key, str) and key.strip() and key not in (
                "name", "title", "term", "label", "value", "description", "notes", "summary", "type"
            ):
                out.append(key.strip())
            if key in ("name", "title", "term", "label", "value") or isinstance(sub, (dict, list, str)):
                _extract_terms_from_value(sub, out)
        return
    if isinstance(value, (list, tuple, set)):
        for item in value:
            _extract_terms_from_value(item, out)


def collect_project_lore_terms(
    *,
    project: dict[str, Any] | None = None,
    storyline: dict[str, Any] | None = None,
    treatment: dict[str, Any] | None = None,
    bible: dict[str, Any] | None = None,
    scenes: Iterable[dict[str, Any]] | None = None,
    characters: Iterable[dict[str, Any]] | None = None,
    plant_and_payoff_map: Iterable[dict[str, Any]] | None = None,
    extra_terms: Iterable[str] | None = None,
) -> list[str]:
    terms: list[str] = []
    scalar_keys = (
        "title", "premise", "synopsis", "logline", "setting", "world_setting",
        "genre", "lore", "rules",
    )
    list_keys = (
        "glossary", "lore_allowlist", "allowed_terms", "factions", "locations",
        "entities", "units", "organizations", "mechs", "character_roster",
    )
    sources: list[dict[str, Any]] = []
    world_rules_dicts: list[dict[str, Any]] = []
    plant_sources: list[Any] = [plant_and_payoff_map]
    for obj in (project, storyline, treatment, bible):
        if isinstance(obj, dict):
            sources.append(obj)
            if obj.get("plant_and_payoff_map"):
                plant_sources.append(obj.get("plant_and_payoff_map"))
            if isinstance(obj.get("settings"), dict):
                sources.append(obj["settings"])
                if isinstance(obj["settings"].get("treatment"), dict):
                    sources.append(obj["settings"]["treatment"])
                    if obj["settings"]["treatment"].get("plant_and_payoff_map"):
                        plant_sources.append(obj["settings"]["treatment"].get("plant_and_payoff_map"))
                if isinstance(obj["settings"].get("bible"), dict):
                    sources.append(obj["settings"]["bible"])
                    if isinstance(obj["settings"]["bible"].get("world_rules"), dict):
                        world_rules_dicts.append(obj["settings"]["bible"]["world_rules"])
            if isinstance(obj.get("world_rules"), dict):
                sources.append(obj["world_rules"])
                world_rules_dicts.append(obj["world_rules"])
    for src in sources:
        for key in scalar_keys:
            _extract_terms_from_value(src.get(key), terms)
        for key in list_keys:
            _extract_terms_from_value(src.get(key), terms)
        props = src.get("props")
        if isinstance(props, list):
            for prop in props:
                if isinstance(prop, dict):
                    _extract_terms_from_value(prop.get("name") or prop.get("title"), terms)
    for wr in world_rules_dicts:
        for key, val in wr.items():
            if key not in _WORLD_RULES_SKIP_KEYS:
                _extract_terms_from_value(val, terms)
    for sc in scenes or ():
        if isinstance(sc, dict):
            for key in ("location", "title", "slugline"):
                _extract_terms_from_value(sc.get(key), terms)
    for ch in characters or ():
        if isinstance(ch, dict):
            for key in ("name", "faction", "affiliation", "unit", "designation", "origin", "title"):
                _extract_terms_from_value(ch.get(key), terms)
            for prose_key in ("narrative_summary", "narrative_profile"):
                _extract_lore_terms_from_prose(ch.get(prose_key), terms)
    for pmap in plant_sources:
        if isinstance(pmap, (list, tuple)):
            for item in pmap:
                if isinstance(item, dict):
                    for p_key in ("plant", "payoff"):
                        _extract_lore_terms_from_prose(item.get(p_key), terms)
    for term in extra_terms or ():
        _extract_terms_from_value(term, terms)
    return list(dict.fromkeys(terms))


def find_pre_existing_lore_damage(text: str | None, *, is_label: bool = False) -> str | None:
    if not isinstance(text, str) or not text.strip():
        return None
    matches = _PLACEHOLDER_LEAK_RE.findall(text)
    if not matches:
        return None
    if is_label:
        return "scrub_placeholder_in_state_label"
    if len(matches) > 1:
        return "duplicate_scrub_placeholder"
    return "scrub_placeholder_leak"


def _build_allowed_lore_tokens(
    official_roster: Iterable[str] | None,
    active_premise: str = "",
    extra_allowed_terms: Iterable[str] | None = None,
) -> set[str]:
    """Collect lowercase tokens permitted in character summaries & scene prose."""
    allowed: set[str] = set(_LORE_NON_NAME_WORDS)
    for name in official_roster or []:
        clean = str(name or "").strip()
        if not clean:
            continue
        allowed.add(clean.lower())
        for tok in re.split(r"[\s\-_]+", clean):
            if tok:
                allowed.add(tok.lower())
    for source_text in [active_premise, *(extra_allowed_terms or [])]:
        txt = str(source_text or "")
        if not txt:
            continue
        for match in _PROPER_NAME_RE.finditer(txt):
            allowed.add(match.group(1).lower())
        for tok in re.split(r"[\s\-_.,;:!?()\"']+", txt):
            if tok and tok[0].isupper():
                allowed.add(tok.lower())
    return allowed


def extract_foreign_character_references(
    text: str | None,
    official_roster: Iterable[str] | None,
    *,
    active_premise: str = "",
    extra_allowed_terms: Iterable[str] | None = None,
    include_standalone: bool = True,
    include_paired: bool = True,
    known_foreign_names: Iterable[str] | None = None,
) -> list[str]:
    """Return proper-name references in ``text`` not grounded in roster or premise.

    High-confidence references (possessives and paired names) are always
    detected. Free-standing capitalized words are only scanned when
    ``include_standalone`` is true, and even then determiners such as "the"
    protect ordinary title-cased concepts ("the Awakening") from being
    mistaken for people. Structured fields such as state labels pass
    ``include_standalone=False`` and ``known_foreign_names`` gathered from
    prose fields so ordinary title-case label words are never rewritten.
    """
    src = str(text or "")
    if not src.strip() or not official_roster:
        return []
    allowed = _build_allowed_lore_tokens(
        official_roster,
        active_premise=active_premise,
        extra_allowed_terms=extra_allowed_terms,
    )
    found: list[str] = []

    def _record(cand: str) -> None:
        if cand.lower() in allowed:
            return
        if cand not in found:
            found.append(cand)

    for known in known_foreign_names or ():
        clean = str(known or "").strip()
        if not clean or clean.lower() in allowed:
            continue
        if re.search(rf"(?<!\w){re.escape(clean)}(?!\w)", src):
            _record(clean)

    for m in _POSSESSIVE_NAME_RE.finditer(src):
        if _UNIT_SUFFIX_RE.match(src[m.end():]):
            continue
        _record(m.group(1))

    if include_paired:
        for m in _PAIRED_NAMES_RE.finditer(src):
            if _UNIT_SUFFIX_RE.match(src[m.end(1):]) or _UNIT_SUFFIX_RE.match(src[m.end(2):]):
                continue
            if _CONTRACTION_SUFFIX_RE.match(src[m.end(1):]) or _CONTRACTION_SUFFIX_RE.match(src[m.end(2):]):
                continue
            _record(m.group(1))
            _record(m.group(2))

    if include_standalone:
        for m in _PROPER_NAME_RE.finditer(src):
            cand = m.group(1)
            if cand.lower() in allowed:
                continue
            if _UNIT_SUFFIX_RE.match(src[m.end():]):
                continue
            if _CONTRACTION_SUFFIX_RE.match(src[m.end():]):
                continue
            before = src[: m.start()].rstrip()
            if not before or before[-1] in ".!?:[\n":
                continue
            prev_match = re.search(r"([A-Za-z']+)$", before)
            if prev_match:
                prev_word = prev_match.group(1).lower()
                if prev_word in _DETERMINER_WORDS:
                    continue
                if prev_word in _LOCATION_PREPOSITIONS:
                    earlier = before[: prev_match.start()].rstrip()
                    earlier_match = re.search(r"([A-Za-z']+)$", earlier)
                    if not (earlier_match and earlier_match.group(1).lower() in _TRUST_NOUNS):
                        continue
                if prev_word == "of":
                    earlier = before[: prev_match.start()].rstrip()
                    earlier_match = re.search(r"([A-Za-z']+)$", earlier)
                    if not (earlier_match and earlier_match.group(1).lower() in _PERSON_RELATION_NOUNS):
                        continue
                if prev_word == "after":
                    tail = src[m.end():]
                    tail_stripped = tail.lstrip(" \t")
                    next_word_match = re.match(r"([A-Za-z']+)", tail_stripped)
                    if (
                        not tail_stripped
                        or tail_stripped[0] in ".,;!?:)-—\n"
                        or (
                            next_word_match
                            and (
                                next_word_match.group(1).lower() in _NON_VERB_AFTER_WORDS
                                or next_word_match.group(1)[0].isupper()
                            )
                        )
                    ):
                        continue
            after_match = re.match(r"[ \t]+([A-Za-z][a-z]{2,})\b", src[m.end():])
            if after_match and after_match.group(1).lower() in _ORG_PLACE_SUFFIX_WORDS:
                continue
            _record(cand)

    return found


def collect_foreign_character_references(
    texts: Iterable[str | None],
    official_roster: Iterable[str] | None,
    *,
    active_premise: str = "",
    extra_allowed_terms: Iterable[str] | None = None,
    include_standalone: bool = False,
    include_paired: bool = True,
    prose_texts: Iterable[str | None] | None = None,
) -> list[str]:
    """Union high-confidence foreign names across a group of text fields.

    ``prose_texts`` are scanned with standalone detection ON so a name that
    only appears bare in prose/damage text ("shield for Kaelen.") becomes
    known, then propagated via ``known_foreign_names`` to structured fields.
    Label-only callers omit it, keeping title-case labels untouched.
    """
    found: list[str] = []
    for text in texts:
        for name in extract_foreign_character_references(
            text,
            official_roster,
            active_premise=active_premise,
            extra_allowed_terms=extra_allowed_terms,
            include_standalone=include_standalone,
            include_paired=include_paired,
        ):
            if name not in found:
                found.append(name)
    for text in prose_texts or ():
        for name in extract_foreign_character_references(
            text,
            official_roster,
            active_premise=active_premise,
            extra_allowed_terms=extra_allowed_terms,
            include_standalone=True,
            include_paired=include_paired,
        ):
            if name not in found:
                found.append(name)
    return found


def _at_sentence_start(text: str, position: int) -> bool:
    prefix = text[:position].rstrip()
    return not prefix or prefix[-1] in ".!?"


def ensure_sentence_casing(text: str) -> str:
    """Capitalize the first alphabetic char of each sentence.

    Repairs the lowercase start left when a sentence-initial possessive
    foreign name was replaced mid-word history (``a deceased master``),
    without touching acronyms/proper nouns later in the sentence.
    """
    out: list[str] = []
    at_start = True
    for ch in str(text or ""):
        if at_start and ch.isalpha():
            out.append(ch.upper())
            at_start = False
        else:
            out.append(ch)
            if ch in ".!?":
                at_start = True
            elif not ch.isspace():
                at_start = False
    return "".join(out)


def scrub_foreign_lore_text(
    text: str | None,
    official_roster: Iterable[str] | None,
    *,
    active_premise: str = "",
    extra_allowed_terms: Iterable[str] | None = None,
    include_standalone: bool = True,
    include_paired: bool = True,
    known_foreign_names: Iterable[str] | None = None,
) -> tuple[str, list[str]]:
    """Deterministically scrub foreign character names from narrative/scene text.

    Preserves non-foreign traits and grammar while removing cross-universe
    proper names that are absent from ``official_roster`` and ``active_premise``.
    Returns ``(cleaned_text, foreign_names_removed)``.
    """
    src = str(text or "")
    foreign = extract_foreign_character_references(
        src,
        official_roster,
        active_premise=active_premise,
        extra_allowed_terms=extra_allowed_terms,
        include_standalone=include_standalone,
        include_paired=include_paired,
        known_foreign_names=known_foreign_names,
    )
    if not foreign:
        return src, []

    cleaned = src
    foreign_alt = "|".join(re.escape(n) for n in sorted(foreign, key=len, reverse=True))

    # 1. Paired foreign names: "Kaelen and Seraphine" -> "former companions"
    def _paired_replacement(match: re.Match[str]) -> str:
        if _at_sentence_start(cleaned, match.start()):
            return "Former companions"
        return "former companions"

    cleaned = re.sub(
        rf"\b(?:{foreign_alt})\s+and\s+(?:{foreign_alt})\b",
        _paired_replacement,
        cleaned,
    )

    # 2. Possessives: "Kaelen's deceased master" -> "A deceased master"
    def _possessive_replacement(match: re.Match[str]) -> str:
        return "A" if _at_sentence_start(cleaned, match.start()) else "a"

    cleaned = re.sub(
        rf"\b(?:{foreign_alt})(?:'s|’s)\b",
        _possessive_replacement,
        cleaned,
    )

    # 3. Remaining standalone foreign names
    def _standalone_replacement(match: re.Match[str]) -> str:
        return "An outsider" if _at_sentence_start(cleaned, match.start()) else "an outsider"

    cleaned = re.sub(
        rf"\b(?:{foreign_alt})\b(?!['’][a-z]+\b)",
        _standalone_replacement,
        cleaned,
    )

    # Tidy spacing and duplicate placeholders ("a an outsider" -> "an outsider").
    cleaned = re.sub(r"\b(?:a|the)\s+an outsider\b", "an outsider", cleaned, flags=re.IGNORECASE)
    cleaned = re.sub(
        r"\b(an outsider)(?:\s+\1\b)+",
        r"\1",
        cleaned,
        flags=re.IGNORECASE,
    )
    cleaned = ensure_sentence_casing(re.sub(r"[ \t]{2,}", " ", cleaned).strip())
    return cleaned, foreign


def sanitize_imported_character_payload(
    char_dict: dict[str, Any],
    official_roster: Iterable[str] | None,
    *,
    active_premise: str = "",
    extra_allowed_terms: Iterable[str] | None = None,
    force: bool = False,
) -> tuple[dict[str, Any], list[str]]:
    """Scrub foreign lore from an imported character dict without touching IDs or Voice DNA."""
    if not isinstance(char_dict, dict):
        return char_dict, []
    is_imported = bool(char_dict.get("imported_from_bank_id"))
    if not is_imported and not force:
        return char_dict, []

    removed: list[str] = []
    states = char_dict.get("states")
    state_fields = (
        "state_label", "label", "wardrobe", "injuries_and_wear", "physical_damage",
        "wear", "expression_anchor", "emotional_anchor", "expression",
    )
    state_entries = [st for st in states if isinstance(st, dict)] if isinstance(states, list) else []
    state_texts = [
        st.get(field)
        for st in state_entries
        for field in state_fields
        if isinstance(st.get(field), str) and st.get(field).strip()
    ]
    prose_fields = (
        "wardrobe", "injuries_and_wear", "physical_damage", "wear",
        "expression_anchor", "emotional_anchor", "expression",
    )
    prose_texts = [
        st.get(field)
        for st in state_entries
        for field in prose_fields
        if isinstance(st.get(field), str) and str(st.get(field)).strip()
    ]
    known_names = collect_foreign_character_references(
        state_texts,
        official_roster,
        active_premise=active_premise,
        extra_allowed_terms=extra_allowed_terms,
        include_standalone=False,
        include_paired=False,
        prose_texts=[*prose_texts, char_dict.get("narrative_summary"), char_dict.get("narrative_profile")],
    )

    for field in ("narrative_summary", "narrative_profile"):
        val = char_dict.get(field)
        if isinstance(val, str) and val.strip():
            cleaned, found = scrub_foreign_lore_text(
                val,
                official_roster,
                active_premise=active_premise,
                extra_allowed_terms=extra_allowed_terms,
                known_foreign_names=known_names,
            )
            recased = ensure_sentence_casing(cleaned)
            if found or recased != val:
                char_dict[field] = recased
                for name in found:
                    if name not in removed:
                        removed.append(name)
                    if name not in known_names:
                        known_names.append(name)

    for st in state_entries:
        for st_field in state_fields:
            st_val = st.get(st_field)
            if isinstance(st_val, str) and st_val.strip():
                cleaned_st, found_st = scrub_foreign_lore_text(
                    st_val,
                    official_roster,
                    active_premise=active_premise,
                    extra_allowed_terms=extra_allowed_terms,
                    include_standalone=False,
                    include_paired=False,
                    known_foreign_names=known_names,
                )
                if found_st:
                    st[st_field] = cleaned_st
                    for name in found_st:
                        if name not in removed:
                            removed.append(name)
    return char_dict, removed
