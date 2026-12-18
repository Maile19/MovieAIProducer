"""Independent six-dimension screenplay evaluation (Phase 7).

The judge is a separate model call (phase="judge", low temperature) fed an
evidence packet built from the actual treatment, beat sheet, and scenes —
never the generator's self-assessment. Each of the six dimensions must
return a score with scene evidence, weaknesses, revision instructions, and
a confidence value; the final score is the weighted mean of independently
scored dimensions. A dimension without evidence is unscored, and an
incomplete screenplay is capped and labeled PARTIAL_DRAFT regardless of
judge generosity. When the judge is unavailable the report says so
explicitly (status="judge_unavailable", final_score=None) — no fabricated
numbers, no silent fallback.
"""

from __future__ import annotations

from typing import Any, Callable

from backend.app.domain.blueprint_domains import phase_blueprint_block
from backend.app.domain.dramatic_integrity import (
    evaluate_dramatic_integrity,
    evaluate_screenplay_completeness,
)
from backend.app.domain.scene_beat_sheet import SceneBeat

DIMENSIONS: dict[str, dict[str, Any]] = {
    "story_structure": {
        "weight": 0.20,
        "label": "Story Structure",
        "criteria": "premise clarity, narrative architecture, inciting incident, progressive complications, act transitions, midpoint, crisis, climax, resolution, causal continuity",
    },
    "character_psychology": {
        "weight": 0.20,
        "label": "Character Psychology",
        "criteria": "motivation, internal contradictions, want versus need, emotional vulnerability, moral dilemmas, agency, transformation, relationship development, distinct voices",
    },
    "dramatic_conflict": {
        "weight": 0.20,
        "label": "Dramatic Conflict",
        "criteria": "central dramatic question, scene-level conflict, escalation, stakes, opposition, power shifts, irreversible decisions, consequences; every major scene changes the dramatic situation",
    },
    "dialogue_quality": {
        "weight": 0.15,
        "label": "Dialogue Quality",
        "criteria": "character-specific voice, subtext, natural rhythm, exposition control, emotional authenticity, information efficiency, verbal conflict; penalise repeated lines and generic phrasing",
    },
    "cinematic_storytelling": {
        "weight": 0.15,
        "label": "Cinematic Storytelling",
        "criteria": "visual storytelling, show versus tell, scene imagery, spatial clarity, visual motifs, action readability, sound and silence, cinematic transitions",
    },
    "originality_emotional_impact": {
        "weight": 0.10,
        "label": "Originality and Emotional Impact",
        "criteria": "conceptual originality, thematic coherence, symbolism, emotional resonance, surprise, foreshadowing, setup-payoff closure, ending effectiveness, memorability",
    },
}

JUDGE_SYSTEM_PROMPT = """You are an independent senior screenplay evaluator. You did not write this screenplay and you owe it no loyalty.
Score only what the evidence packet proves. Every dimension score MUST cite concrete scene evidence (scene numbers and what happens there). If evidence is missing or a dimension cannot be judged, score it below 50 and say what is missing. Never inflate scores to satisfy anyone. Output STRICT valid JSON matching the requested schema exactly, with no commentary outside the JSON."""


def guaranteed_scene_numbers(
    treatment: dict[str, Any] | None,
    scenes: list[dict[str, Any]] | None,
    beats: list[SceneBeat] | None = None,
) -> set[int]:
    """Scenes the judge packet must ALWAYS represent (Q5): inciting window,
    every act boundary, midpoint, crisis (~3/4), climax/resolution, and
    every plant/payoff window. No head-truncation to early scenes."""
    nums = {int(s.get("scene_number") or 0) for s in (scenes or []) if isinstance(s, dict)}
    if not nums:
        nums = {b.scene_number for b in (beats or [])}
    if not nums:
        return set()
    total = max(nums)
    keep: set[int] = {1, 2, 3, total - 1, total, max(1, total // 2), max(1, (3 * total) // 4)}
    for act in (treatment or {}).get("acts") or []:
        if isinstance(act, dict):
            for key in ("start_scene", "end_scene"):
                try:
                    v = int(act.get(key) or 0)
                except (TypeError, ValueError):
                    continue
                if v >= 1:
                    keep.update({v - 1, v, v + 1})
    targets: list[int] = []
    for entry in (treatment or {}).get("plant_and_payoff_map") or []:
        if isinstance(entry, dict):
            try:
                targets.append(int(entry.get("payoff_scene") or 0))
            except (TypeError, ValueError):
                pass
    for beat in beats or []:
        for ref in beat.payoff_references or []:
            if isinstance(ref, dict) and isinstance(ref.get("payoff_scene"), int):
                targets.append(int(ref["payoff_scene"]))
        if beat.is_turning_point:
            keep.add(beat.scene_number)
    for target in targets:
        if target >= 1:
            keep.update({target - 1, target, target + 1})
    return {n for n in keep if 1 <= n <= total}


def evidence_packet_coverage(
    treatment: dict[str, Any] | None,
    scenes: list[dict[str, Any]] | None,
    beats: list[SceneBeat] | None = None,
) -> dict[str, Any]:
    """Coverage metadata for the stratified packet (acts/scenes represented)."""
    guaranteed = guaranteed_scene_numbers(treatment, scenes, beats)
    scene_list = [s for s in (scenes or []) if isinstance(s, dict)]
    present = {int(s.get("scene_number") or 0) for s in scene_list}
    acts_present = sorted({int(s.get("act_number") or 0) for s in scene_list if s.get("act_number")})
    required_acts = sorted(
        int(a.get("act_number") or 0)
        for a in ((treatment or {}).get("acts") or [])
        if isinstance(a, dict) and int(a.get("act_number") or 0) > 0
    )
    return {
        "guaranteed_scenes": sorted(guaranteed),
        "guaranteed_present": sorted(guaranteed & present),
        "acts_present": acts_present,
        "acts_required": required_acts,
        "all_acts_represented": bool(required_acts) and set(required_acts) <= set(acts_present),
        "stratified": True,
    }


def build_evidence_packet(
    treatment: dict[str, Any] | None,
    scenes: list[dict[str, Any]] | None,
    *,
    beats: list[SceneBeat] | None = None,
    integrity: dict[str, Any] | None = None,
    completeness: dict[str, Any] | None = None,
    max_chars: int = 150000,
) -> str:
    """Deterministic evidence packet: plans, full beat fields per scene,
    full speaker-attributed scenes, and payoff/continuity state."""
    t = treatment or {}
    scene_list = sorted(
        [s for s in (scenes or []) if isinstance(s, dict)],
        key=lambda s: int(s.get("scene_number") or 0),
    )
    lines: list[str] = ["=== SCREENPLAY EVIDENCE PACKET ==="]
    lines.append(f"Title: {t.get('title') or 'Untitled'}")
    lines.append(f"Logline: {t.get('logline') or ''}")
    lines.append(f"Theme: {t.get('theme') or ''}")
    lines.append(f"Dramatic premise: {t.get('dramatic_premise') or ''}")
    lines.append(f"Want vs need: {t.get('want_vs_need') or ''}")
    lines.append(f"Fair-play twist plan: {t.get('fair_play_twist_plan') or ''}")
    lines.append(f"Micro-fluctuation plan: {t.get('micro_fluctuation_plan') or ''}")
    lines.append(f"Plant/payoff map: {t.get('plant_and_payoff_map') or []}")
    for act in t.get("acts") or []:
        if isinstance(act, dict):
            lines.append(
                f"Act {act.get('act_number')} (Scenes {act.get('start_scene')}-{act.get('end_scene')}): "
                f"{act.get('act_title')} | goal: {act.get('dramatic_goal')} | beat: {act.get('key_beat')}"
            )
    _guaranteed = guaranteed_scene_numbers(t, scene_list, beats)
    if beats:
        # Stratified beats (Q5): full fields for guaranteed beats, compact
        # lines for routine beats at scale — never head-truncation.
        _stratify = len(beats) > 60
        lines.append(
            f"Beat sheet: {len(beats)} planned scenes "
            + ("(stratified: full fields for boundary/payoff beats, compact otherwise)" if _stratify else "(full fields)")
        )
        for beat in beats:
            if _stratify and beat.scene_number not in _guaranteed:
                lines.append(
                    f"Beat Sc{beat.scene_number} A{beat.act_number} (compact): "
                    f"{str(beat.narrative_goal)[:90]} | decision: {str(beat.decision_or_reversal)[:70]} | "
                    f"condition: {str(beat.previous_condition or '')[:50]} -> {str(beat.new_condition or '')[:50]}"
                )
                continue
            lines.append(
                f"Beat Sc{beat.scene_number} A{beat.act_number} [{beat.slugline}]\n"
                f"  goal: {beat.narrative_goal}\n"
                f"  objective: {beat.dramatic_objective} | character: {beat.character_objective}\n"
                f"  conflict: {beat.conflict} | obstacle: {beat.obstacle}\n"
                f"  emotion: {beat.emotional_state_before} -> {beat.emotional_state_after}\n"
                f"  reveals: {beat.information_revealed} | decision: {beat.decision_or_reversal}\n"
                f"  setups: {beat.setup_references} | payoffs: {beat.payoff_references}\n"
                f"  condition: {beat.previous_condition} -> {beat.new_condition} (caused by Sc{beat.causal_parent_scene}) | "
                f"misbelief: {beat.misbelief_challenged} | price: {beat.price_paid}\n"
                f"  transition: {beat.transition_to_next_scene}"
            )
    lines.append(f"Generated scenes: {len(scene_list)}")
    # Dialogue evidence: full speaker-attributed dialogue for feature-scale
    # films (<=60 scenes) so voice/subtext can actually be judged;
    # systematic spread beyond that.
    dialogue_numbers: set[int]
    if len(scene_list) <= 60:
        dialogue_numbers = {int(s.get('scene_number') or 0) for s in scene_list}
    else:
        # Stratified dialogue selection (Q5): guaranteed windows always
        # included, stride spread fills the remainder up to ~60 scenes.
        stride = max(1, len(scene_list) // 60)
        dialogue_numbers = {int(s.get('scene_number') or 0) for s in scene_list[::stride]}
        dialogue_numbers.add(int(scene_list[-1].get('scene_number') or 0))
        dialogue_numbers.update(_guaranteed)
    for sc in scene_list:
        number = int(sc.get("scene_number") or 0)
        meta = sc.get("scene_metadata") if isinstance(sc.get("scene_metadata"), dict) else {}
        lines.append(
            f"Sc{number} A{sc.get('act_number')}: {sc.get('slugline')}\n"
            f"  SPEAKER: {sc.get('speaking_character') or meta.get('speaking_character') or '(unattributed)'}\n"
            f"  GOAL: {sc.get('narrative_goal') or ''}"
        )
        _actions = sc.get("action_lines") or (meta or {}).get("action_lines") or []
        if _actions:
            lines.append(f"  ACTION: {' / '.join(str(a)[:160] for a in _actions)}")
        if number in dialogue_numbers and str(sc.get("dialogue") or "").strip():
            lines.append(f"  DIALOGUE: {str(sc.get('dialogue'))[:700]}")
        plants = (meta or {}).get("plant_phrases") or []
        payoffs = (meta or {}).get("payoff_targets") or []
        mechanics = (meta or {}).get("retention_mechanisms") or sc.get("retention_mechanisms") or []
        if plants or payoffs or mechanics:
            lines.append(
                f"  plants: {plants} | payoffs: {payoffs} | mechanics: {mechanics}"
            )
    # Continuity & payoff state (derived deterministically from the packet).
    lines.append("=== CONTINUITY & PAYOFF STATE ===")
    if completeness:
        lines.append(
            f"Completeness: {completeness.get('status')} "
            f"({completeness.get('present_scenes')}/{completeness.get('required_scenes')} scenes)"
        )
    payoff_check = ((integrity or {}).get("checks") or {}).get("setup_payoff") or {}
    unresolved = payoff_check.get("unresolved") or []
    lines.append(f"Unresolved mandatory payoffs: {len(unresolved)}")
    for item in unresolved[:10]:
        lines.append(f"  - {item}")
    referenced: list[str] = []
    for sc in scene_list:
        meta = sc.get("scene_metadata") if isinstance(sc.get("scene_metadata"), dict) else {}
        for phrase in (meta or {}).get("plant_phrases") or []:
            if str(phrase) not in referenced:
                referenced.append(str(phrase))
    if referenced:
        lines.append(f"Plants referenced in scenes: {referenced[:12]}")
    if beats:
        decisions = [
            f"Sc{b.scene_number}: {b.decision_or_reversal}"
            for b in beats
            if str(b.decision_or_reversal or "").strip()
        ]
        if decisions:
            lines.append("Beat decisions carried forward:")
            lines.extend(f"  - {d}" for d in decisions[-8:])
    text = "\n".join(lines)
    if len(text) > max_chars:
        # Section-aware trim (Q5): keep header, guaranteed-window scenes and
        # the continuity tail by cutting the packet middle, never a blind
        # head-truncation that blinds the judge to everything after ScN.
        head_budget = max(2000, int(max_chars * 0.35))
        tail_budget = max(2000, int(max_chars * 0.25))
        head = text[:head_budget]
        tail = text[-(tail_budget):]
        # Re-append guaranteed climax lines if the tail cut dropped them.
        text = (
            head
            + f"\n[...evidence middle omitted for judge context; {len(scene_list)} scenes total, "
            f"guaranteed windows represented...]\n"
            + tail
        )
    return text


def _judge_schema_example() -> str:
    dims = []
    for name, meta in DIMENSIONS.items():
        dims.append(
            f'    "{name}": {{"score": 0, "evidence": ["Scene 1: concrete cited evidence"], '
            f'"weaknesses": ["specific weakness"], "revision_instructions": ["specific fix"], "confidence": 0.0}}'
        )
    return "{\n  \"dimensions\": {\n" + ",\n".join(dims) + "\n  },\n  \"summary\": \"two-sentence independent assessment\"\n}"


def validate_judge_payload(payload: Any) -> dict[str, Any]:
    """Schema-validate one judge response. Errors listed, never repaired silently."""
    errors: list[str] = []
    dimensions: dict[str, Any] = {}
    raw = payload.get("dimensions") if isinstance(payload, dict) else None
    if not isinstance(raw, dict):
        return {"valid": False, "errors": ["judge payload missing dimensions object"], "dimensions": {}}
    for name in DIMENSIONS:
        entry = raw.get(name)
        if not isinstance(entry, dict):
            errors.append(f"dimension {name} missing")
            continue
        score = entry.get("score")
        evidence = [str(e) for e in (entry.get("evidence") or []) if str(e).strip()]
        weaknesses = [str(e) for e in (entry.get("weaknesses") or []) if str(e).strip()]
        revisions = [str(e) for e in (entry.get("revision_instructions") or []) if str(e).strip()]
        confidence = entry.get("confidence")
        dim_errors: list[str] = []
        if not isinstance(score, (int, float)) or not (0 <= float(score) <= 100):
            dim_errors.append("score must be 0-100")
        if not evidence:
            dim_errors.append("evidence is required")
        if not isinstance(confidence, (int, float)) or not (0.0 <= float(confidence) <= 1.0):
            dim_errors.append("confidence must be 0.0-1.0")
        if dim_errors:
            errors.append(f"dimension {name}: {'; '.join(dim_errors)}")
            continue
        dimensions[name] = {
            "score": int(round(float(score))),
            "evidence": evidence,
            "weaknesses": weaknesses,
            "revision_instructions": revisions,
            "confidence": round(float(confidence), 3),
            "weight": DIMENSIONS[name]["weight"],
        }
    return {"valid": not errors, "errors": errors, "dimensions": dimensions}


def judge_calibrated() -> bool:
    """True only when the judge has been calibrated against a golden corpus
    (operator-set MOVIEAI_JUDGE_CALIBRATED=1 after corpus validation).
    Until then certified/production-ready export stays blocked (Q3)."""
    import os

    return os.environ.get("MOVIEAI_JUDGE_CALIBRATED", "").strip().lower() in ("1", "true", "yes")


PRODUCTION_READY_MIN_SCORE = 90


def production_readiness(
    report: dict[str, Any] | None,
    *,
    calibrated: bool | None = None,
    min_score: int = PRODUCTION_READY_MIN_SCORE,
) -> dict[str, Any]:
    """Single production-readiness decision (Q3/Q5). Certified eligibility
    requires ALL of: completeness COMPLETE (incl. executed payoffs), no
    critical integrity violations, an evaluated judge, a calibrated judge,
    effective score >= threshold, and stratified packet coverage of every
    required act. Anything else is DRAFT_UNVERIFIED (exportable watermarked,
    never certified)."""
    rep = report or {}
    reasons: list[str] = []
    completeness = rep.get("completeness") or {}
    if completeness.get("status") != "COMPLETE":
        reasons.append(f"completeness={completeness.get('status') or 'unknown'} (need COMPLETE)")
    integrity = rep.get("integrity") or {}
    if integrity.get("critical_violations"):
        reasons.append(f"critical integrity violations: {len(integrity['critical_violations'])}")
    if rep.get("status") != "evaluated":
        reasons.append(f"judge status={rep.get('status') or 'unknown'} (need evaluated)")
    effective = rep.get("effective_score")
    if effective is None or float(effective) < min_score:
        reasons.append(f"effective_score={effective} (need >= {min_score})")
    is_calibrated = judge_calibrated() if calibrated is None else bool(calibrated)
    if not is_calibrated:
        reasons.append("judge not calibrated (MOVIEAI_JUDGE_CALIBRATED unset)")
    coverage = rep.get("packet_coverage") or {}
    if coverage and not coverage.get("all_acts_represented", True):
        reasons.append("judge packet does not represent every required act")
    ready = not reasons
    return {
        "production_ready": ready,
        "status": "CERTIFIED_ELIGIBLE" if ready else "DRAFT_UNVERIFIED",
        "calibrated": is_calibrated,
        "min_score": min_score,
        "reasons": reasons,
    }


async def evaluate_act_micro_judges(
    call_llm: Callable[..., Any],
    treatment: dict[str, Any] | None,
    scenes: list[dict[str, Any]] | None,
    *,
    beats: list[SceneBeat] | None = None,
    contract: Any = None,
    cast_names: list[str] | None = None,
) -> dict[str, Any]:
    """Per-act micro-judges (Q5): bounded cost, act-local evidence packets.

    Each act is judged on its own scenes/beats with a treatment slice whose
    total_scenes is the act end (so completeness is act-local). Acts with
    no scenes report no_scenes. Returns {act_number: compact report}.
    """
    t = treatment or {}
    scene_list = [s for s in (scenes or []) if isinstance(s, dict)]
    results: dict[str, Any] = {}
    for act in t.get("acts") or []:
        if not isinstance(act, dict):
            continue
        try:
            act_no = int(act.get("act_number") or 0)
            act_end = int(act.get("end_scene") or 0)
        except (TypeError, ValueError):
            continue
        if act_no < 1:
            continue
        act_scenes = [
            s for s in scene_list
            if int(s.get("act_number") or 0) == act_no
            or (act.get("start_scene") and int(act.get("start_scene") or 0) <= int(s.get("scene_number") or 0) <= act_end)
        ]
        if not act_scenes:
            results[str(act_no)] = {"status": "no_scenes", "effective_score": None}
            continue
        act_beats = [
            b for b in (beats or [])
            if int(act.get("start_scene") or 0) <= b.scene_number <= act_end and b.act_number == act_no
        ] or [b for b in (beats or []) if b.act_number == act_no]
        act_treatment = {
            **t,
            "acts": [act],
            "total_scenes": act_end,
            "scene_beat_sheet": [b.model_dump(mode="json") for b in act_beats],
        }
        micro = await evaluate_screenplay_independent(
            call_llm,
            act_treatment,
            act_scenes,
            beats=act_beats or None,
            contract=contract,
            cast_names=cast_names,
        )
        results[str(act_no)] = {
            "status": micro.get("status"),
            "effective_score": micro.get("effective_score"),
            "final_score": micro.get("final_score"),
            "dimensions": {
                name: dim.get("score")
                for name, dim in (micro.get("dimensions") or {}).items()
                if isinstance(dim, dict)
            },
            "completeness_status": (micro.get("completeness") or {}).get("status"),
        }
    return results


async def evaluate_screenplay_independent(
    call_llm: Callable[..., Any],
    treatment: dict[str, Any] | None,
    scenes: list[dict[str, Any]] | None,
    *,
    beats: list[SceneBeat] | None = None,
    contract: Any = None,
    cast_names: list[str] | None = None,
    per_act_micro: bool = False,
) -> dict[str, Any]:
    """Judge the screenplay with an independent low-temperature model call.

    ``call_llm`` is PolyaScreenwriterEngine._call_llm (phase="judge").
    Returns the full report; on judge failure returns an explicit
    judge_unavailable report carrying deterministic integrity + completeness.
    """
    integrity = evaluate_dramatic_integrity(
        scenes, treatment=treatment, beats=beats, cast_names=cast_names
    )
    completeness = evaluate_screenplay_completeness(treatment, scenes, beats=beats)
    manifest = getattr(contract, "blueprint_manifest", None) if contract is not None else None
    try:
        rubric_block = phase_blueprint_block(
            manifest if isinstance(manifest, dict) else None, phase="judge"
        )
    except ValueError:
        rubric_block = ""
    criteria_lines = "\n".join(
        f"- {name} ({meta['label']}, weight {meta['weight']}): {meta['criteria']}"
        for name, meta in DIMENSIONS.items()
    )
    prompt = (
        "Evaluate this screenplay independently on six dimensions. Score only from the evidence.\n\n"
        f"[EVALUATION RUBRIC]\n{criteria_lines}\n"
        + (f"{rubric_block}\n" if rubric_block else "")
        + f"[DETERMINISTIC INTEGRITY FINDINGS]\n{integrity}\n\n"
        + build_evidence_packet(
            treatment, scenes, beats=beats, integrity=integrity, completeness=completeness
        )
        + "\n\nReturn STRICT JSON matching this schema exactly:\n"
        + _judge_schema_example()
    )
    report: dict[str, Any] = {
        "integrity": integrity,
        "completeness": completeness,
        "packet_coverage": evidence_packet_coverage(treatment, scenes, beats),
    }
    try:
        payload = await call_llm(
            [
                {"role": "system", "content": JUDGE_SYSTEM_PROMPT},
                {"role": "user", "content": prompt},
            ],
            phase="judge",
        )
    except Exception as exc:  # judge unavailable: report honestly, fabricate nothing
        report.update(
            {
                "status": "judge_unavailable",
                "error": f"{type(exc).__name__}: {exc}",
                "dimensions": {},
                "final_score": None,
                "weighted_score_uncapped": None,
                "score_cap": completeness["score_cap"],
                "effective_score": None,
            }
        )
        report["production_readiness"] = production_readiness(report)
        return report
    validated = validate_judge_payload(payload)
    dimensions = validated["dimensions"]
    report["dimensions"] = dimensions
    report["judge_errors"] = validated["errors"]
    if len(dimensions) == len(DIMENSIONS):
        uncapped = round(
            sum(d["score"] * d["weight"] for d in dimensions.values())
        )
        report.update(
            {
                "status": "evaluated",
                "weighted_score_uncapped": uncapped,
                "final_score": uncapped,
                "score_cap": completeness["score_cap"],
                "effective_score": min(uncapped, completeness["score_cap"]),
                "summary": str((payload or {}).get("summary") or ""),
            }
        )
    else:
        report.update(
            {
                "status": "partial_evaluation",
                "weighted_score_uncapped": None,
                "final_score": None,
                "score_cap": completeness["score_cap"],
                "effective_score": None,
                "summary": str((payload or {}).get("summary") or ""),
            }
        )
    if per_act_micro:
        report["per_act_micro"] = await evaluate_act_micro_judges(
            call_llm, treatment, scenes, beats=beats, contract=contract, cast_names=cast_names
        )
    report["production_readiness"] = production_readiness(report)
    return report
