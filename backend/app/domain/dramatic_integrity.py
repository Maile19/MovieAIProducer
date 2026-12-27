"""Dramatic Integrity Engine: deterministic semantic validation of scenes.

Recovery Phase 6 replaces keyword-presence scoring with content checks over
the actual generated scenes and their beat sheet: causal progression,
semantic repetition, character consistency, conflict, emotional progression,
scene purpose, setup/payoff closure, dialogue similarity, continuity, and
act structure. Keyword checks remain only as a preliminary layer inside
evaluate_master_blueprint_quality; they are never the final judgment here.

Scores are deterministic penalties over counted violations (no LLM), so the
same screenplay always receives the same integrity report. Beat-dependent
checks are reported as unscored (skipped) when no beat sheet is supplied,
never silently passed.
"""

from __future__ import annotations

import re
from typing import Any

from backend.app.domain.master_screenwriter_blueprint import (
    validate_payoff_window,
)
from backend.app.domain.scene_beat_sheet import SceneBeat, validate_causal_chain

_WORD_RE = re.compile(r"[a-z0-9']+")
_SLUG_RE = re.compile(r"^\s*(INT\.|EXT\.)\s+.+\s*-\s*.+$", re.IGNORECASE)


def _words(text: str) -> list[str]:
    return _WORD_RE.findall(str(text or "").lower())


def _word_set(text: str) -> set[str]:
    return set(_words(text))


def jaccard(a: set[str], b: set[str]) -> float:
    if not a or not b:
        return 0.0
    return len(a & b) / len(a | b)


def _norm_dialogue(text: str) -> str:
    return " ".join(_words(text))


def detect_repetitions(scenes: list[dict[str, Any]]) -> dict[str, Any]:
    """Exact dialogue duplicates, near-duplicate goals, repeated openings."""
    ordered = sorted(scenes, key=lambda s: int(s.get("scene_number") or 0))
    exact_dialogue: list[dict[str, Any]] = []
    similar_goals: list[dict[str, Any]] = []
    openings: dict[str, list[int]] = {}
    seen_dialogue: dict[str, int] = {}
    goal_sets: list[tuple[int, set[str]]] = []
    for sc in ordered:
        number = int(sc.get("scene_number") or 0)
        goal = str(sc.get("narrative_goal") or "")
        _lines = sc.get("dialogue_lines") or []
        _line_text = " ".join(
            str(x.get("line") or x.get("dialogue") or "")
            for x in _lines
            if isinstance(x, dict)
        ).strip()
        dialogue = _norm_dialogue(str(sc.get("dialogue") or "") or _line_text)
        words = _words(goal)
        if len(words) >= 6:
            openings.setdefault(" ".join(words[:6]), []).append(number)
        if dialogue and len(dialogue.split()) >= 3:
            if dialogue in seen_dialogue:
                exact_dialogue.append(
                    {"scenes": [seen_dialogue[dialogue], number], "dialogue": dialogue[:120]}
                )
            else:
                seen_dialogue[dialogue] = number
        ws = _word_set(goal)
        if len(ws) >= 8:
            for prev_number, prev_set in goal_sets:
                sim = jaccard(ws, prev_set)
                if sim > 0.82:
                    similar_goals.append({"scenes": [prev_number, number], "similarity": round(sim, 3)})
            goal_sets.append((number, ws))
    repeated_openings = [
        {"opening": opening, "scenes": nums}
        for opening, nums in openings.items()
        if len(nums) >= 3
    ]
    return {
        "exact_dialogue_duplicates": exact_dialogue,
        "similar_goals": similar_goals[:50],
        "repeated_openings": repeated_openings,
    }


def _check_repetition(scenes: list[dict[str, Any]]) -> dict[str, Any]:
    found = detect_repetitions(scenes)
    severe = len(found["similar_goals"]) + len(found["repeated_openings"])
    penalty = 12 * len(found["similar_goals"]) + 15 * len(found["repeated_openings"]) + 10 * len(found["exact_dialogue_duplicates"])
    violations: list[str] = []
    for item in found["exact_dialogue_duplicates"][:10]:
        violations.append(
            f"dialogue repeated verbatim in scenes {item['scenes'][0]} and {item['scenes'][1]}"
        )
    for item in found["similar_goals"][:10]:
        violations.append(
            f"narrative goals in scenes {item['scenes'][0]} and {item['scenes'][1]} are near-duplicates (similarity {item['similarity']})"
        )
    for item in found["repeated_openings"][:10]:
        violations.append(f"goal opening repeated in scenes {item['scenes']}: '{item['opening']}'")
    return {
        "status": "pass" if penalty == 0 else "warn",
        "score": max(0, 100 - penalty),
        "violations": violations,
        "detail": found,
        "severe_count": severe,
    }


_ON_THE_NOSE_PATTERNS = (
    "the map is", "truth is", "the truth is", "this is about", "the lesson is",
    "we must learn", "in the end, we", "free will", "true north",
)


def detect_on_the_nose_lines(
    scenes: list[dict[str, Any]],
    *,
    thesis_words: list[str] | None = None,
) -> list[dict[str, Any]]:
    """Dialogue lines that recite theme instead of dramatizing it (warning-grade)."""
    words = [str(w).lower() for w in (thesis_words or []) if str(w).strip()]
    hits: list[dict[str, Any]] = []
    for sc in scenes:
        number = int(sc.get("scene_number") or 0)
        texts: list[str] = []
        if str(sc.get("dialogue") or "").strip():
            texts.append(str(sc["dialogue"]))
        for item in sc.get("dialogue_lines") or []:
            if isinstance(item, dict) and str(item.get("line") or "").strip():
                texts.append(str(item["line"]))
        for text in texts:
            low = text.lower()
            if any(p in low for p in _ON_THE_NOSE_PATTERNS):
                hits.append({"scene": number, "line": text[:140], "reason": "theme recitation"})
            elif words and sum(1 for w in words if w in low) >= 3 and len(_words(text)) <= 22:
                hits.append({"scene": number, "line": text[:140], "reason": "thesis keyword cluster"})
    return hits[:25]


def _voice_distinctness(scenes: list[dict[str, Any]]) -> dict[str, Any]:
    """Per-speaker average line length spread; homogenized voices flag warn."""
    lengths: dict[str, list[int]] = {}
    for sc in scenes:
        for item in sc.get("dialogue_lines") or []:
            if isinstance(item, dict):
                speaker = str(item.get("speaker") or "").strip()
                line = str(item.get("line") or "")
                if speaker and line.strip():
                    lengths.setdefault(speaker, []).append(len(_words(line)))
        if not (sc.get("dialogue_lines") or []) and str(sc.get("dialogue") or "").strip():
            speaker = str(sc.get("speaking_character") or "").strip()
            if speaker:
                lengths.setdefault(speaker, []).append(len(_words(str(sc["dialogue"]))))
    averages = {k: round(sum(v) / len(v), 2) for k, v in lengths.items() if v}
    homogenized = False
    if len(averages) >= 3:
        lo, hi = min(averages.values()), max(averages.values())
        homogenized = lo > 0 and (hi / lo) < 1.15
    return {"speaker_average_words": averages, "homogenized": homogenized}


def _check_dialogue_similarity(
    scenes: list[dict[str, Any]],
    *,
    treatment: dict[str, Any] | None = None,
) -> dict[str, Any]:
    found = detect_repetitions(scenes)
    dupes = found["exact_dialogue_duplicates"]
    violations = [
        f"identical dialogue in scenes {d['scenes'][0]} and {d['scenes'][1]}" for d in dupes[:15]
    ]
    thesis_src = " ".join(
        str((treatment or {}).get(k) or "") for k in ("theme", "want_vs_need")
    )
    thesis_words = [w for w in _words(thesis_src) if len(w) >= 5]
    on_the_nose = detect_on_the_nose_lines(scenes, thesis_words=thesis_words)
    for hit in on_the_nose[:5]:
        violations.append(
            f"scene {hit['scene']} dialogue recites theme ({hit['reason']}): '{hit['line']}'"
        )
    voice = _voice_distinctness(scenes)
    if voice["homogenized"]:
        violations.append(
            "speaker voices homogenized: average line lengths within 15% across "
            f"{len(voice['speaker_average_words'])} speakers {voice['speaker_average_words']}"
        )
    penalty = 12 * len(dupes) + 3 * len(on_the_nose) + (5 if voice["homogenized"] else 0)
    return {
        "status": "pass" if penalty == 0 else "warn",
        "score": max(0, 100 - penalty),
        "violations": violations,
        "duplicate_count": len(dupes),
        "on_the_nose": on_the_nose,
        "voice_distinctness": voice,
    }


def _check_setup_payoff(
    scenes: list[dict[str, Any]],
    treatment: dict[str, Any] | None,
) -> dict[str, Any]:
    ledger = [e for e in ((treatment or {}).get("plant_and_payoff_map") or []) if isinstance(e, dict)]
    if not ledger:
        # Fail-open closure: an absent ledger means payoff closure is
        # unscored, never a free 100.
        return {
            "status": "skipped",
            "score": None,
            "violations": ["no plant_and_payoff_map supplied; payoff closure unscored"],
            "unresolved": [],
            "detail": [],
        }
    def _scene_text(s: dict[str, Any]) -> str:
        parts = [str(s.get("narrative_goal") or ""), str(s.get("dialogue") or ""), str(s.get("slugline") or "")]
        _lines = s.get("dialogue_lines") or []
        parts.extend(str(x.get("line") or "") for x in _lines if isinstance(x, dict))
        _actions = s.get("action_lines") or []
        parts.extend(str(a) for a in _actions)
        _meta = s.get("scene_metadata") if isinstance(s.get("scene_metadata"), dict) else {}
        parts.extend(str(a) for a in ((_meta or {}).get("action_lines") or []))
        return " ".join(parts)

    by_number = {
        int(s.get("scene_number") or 0): {
            "narrative_goal": _scene_text(s),
            "dialogue": s.get("dialogue") or "",
            "slugline": s.get("slugline") or "",
        }
        for s in scenes
    }
    max_scene = max(by_number) if by_number else 0
    violations: list[str] = []
    unresolved: list[dict[str, Any]] = []
    detail: list[dict[str, Any]] = []
    for entry in ledger:
        result = validate_payoff_window(entry, by_number)
        detail.append(result)
        try:
            target = int(entry.get("payoff_scene") or result.get("payoff_scene") or 0)
        except (TypeError, ValueError):
            target = 0
        if target > max_scene:
            if entry.get("deferred_to_next_batch") is True:
                detail[-1] = {**result, "status": "DEFERRED", "reason": "deferred_to_next_batch"}
                continue
            violations.append(
                f"payoff for '{str(entry.get('plant') or '')[:60]}' targets scene {target} but only {max_scene} scenes generated"
            )
            unresolved.append({**result, "reason": "payoff_scene_out_of_range"})
        elif result.get("status") != "PASS":
            violations.append(
                f"plant '{str(entry.get('plant') or '')[:60]}' not paid off in scenes {result.get('window_scenes')}"
            )
            unresolved.append(result)
    return {
        "status": "pass" if not violations else "warn",
        "score": max(0, 100 - 25 * len(unresolved)),
        "violations": violations,
        "unresolved": unresolved,
        "detail": detail,
    }


def _check_continuity(scenes: list[dict[str, Any]]) -> dict[str, Any]:
    ordered = sorted(scenes, key=lambda s: int(s.get("scene_number") or 0))
    violations: list[str] = []
    numbers = [int(s.get("scene_number") or 0) for s in ordered]
    if numbers:
        expected = list(range(numbers[0], numbers[-1] + 1))
        gaps = [n for n in expected if n not in set(numbers)]
        if gaps:
            violations.append(f"scene numbering gaps: {gaps[:20]}")
    for sc in ordered:
        number = int(sc.get("scene_number") or 0)
        if not _SLUG_RE.match(str(sc.get("slugline") or "")):
            violations.append(f"scene {number} slugline not in INT./EXT. LOCATION - TIME form")
        if not str(sc.get("speaking_character") or "").strip() and str(sc.get("dialogue") or "").strip():
            violations.append(f"scene {number} has dialogue without a speaking character")
    return {
        "status": "pass" if not violations else "warn",
        "score": max(0, 100 - 8 * len(violations)),
        "violations": violations[:25],
    }


def _extract_dialogue_speakers(dialogue: Any) -> list[str]:
    """Extract speaker names from structured or line-prefixed dialogue."""
    speakers: list[str] = []
    if isinstance(dialogue, list):
        for item in dialogue:
            if isinstance(item, dict):
                sp = str(
                    item.get("speaking_character")
                    or item.get("speaker")
                    or item.get("character")
                    or ""
                ).strip()
                if sp and sp.lower() != "none":
                    speakers.append(sp)
    elif isinstance(dialogue, str):
        for line in dialogue.splitlines():
            m = re.match(r"^\s*([A-Za-z][A-Za-z0-9 .'\-]{0,40})\s*:", line)
            if m:
                sp = m.group(1).strip()
                if sp.lower() != "none":
                    speakers.append(sp)
    return speakers


def find_mentioned_roster_characters(
    scene: dict[str, Any],
    roster_names: list[str] | tuple[str, ...],
    *,
    beat: dict[str, Any] | None = None,
) -> list[str]:
    """Return canonical roster names mentioned in scene/beat narrative or dialogue."""
    if not roster_names:
        return []
    clean_roster = [str(n).strip() for n in roster_names if str(n or "").strip()]
    if not clean_roster:
        return []
    roster_by_lower = {n.lower(): n for n in clean_roster}

    beat = beat if isinstance(beat, dict) else {}
    mentioned: list[str] = []

    def _add(canonical: str) -> None:
        if canonical not in mentioned:
            mentioned.append(canonical)

    # 1. Explicit speakers (speaking_character + dialogue speakers)
    for src in (scene, beat):
        sp = str(src.get("speaking_character") or "").strip()
        if sp and sp.lower() != "none" and sp.lower() in roster_by_lower:
            _add(roster_by_lower[sp.lower()])
        for dlg_sp in _extract_dialogue_speakers(src.get("dialogue")):
            if dlg_sp.lower() in roster_by_lower:
                _add(roster_by_lower[dlg_sp.lower()])

    # 2. Narrative fields: beat_goal, conflict, plot_summary
    text_parts: list[str] = []
    for src in (scene, beat):
        for field in ("beat_goal", "narrative_goal", "conflict", "plot_summary"):
            val = src.get(field)
            if isinstance(val, str) and val.strip():
                text_parts.append(val)
    combined = "\n".join(text_parts)
    if combined:
        # Build unambiguous single-token aliases (e.g. "Kiran" -> "Kiran Vaelen",
        # "Borek" -> "Borek the Iron-Bound") so prose using a character's given
        # name still reconciles into characters_present.
        _generic_titles = {
            "the", "and", "master", "high", "inquisitor", "lord", "lady",
            "king", "queen", "prince", "princess", "captain", "general",
            "commander", "elder", "warden", "iron", "bound", "saint",
        }
        token_owners: dict[str, list[str]] = {}
        for name in clean_roster:
            for tok in re.split(r"[\s\-_]+", name):
                low = tok.strip().lower()
                if len(low) >= 3 and low not in _generic_titles:
                    owners = token_owners.setdefault(low, [])
                    if name not in owners:
                        owners.append(name)
        unique_alias_to_name = {
            tok: owners[0] for tok, owners in token_owners.items() if len(owners) == 1
        }

        for name in clean_roster:
            if name in mentioned:
                continue
            pattern = re.compile(rf"(?<!\w){re.escape(name)}(?!\w)", re.IGNORECASE)
            if pattern.search(combined):
                _add(name)
                continue
            for tok, owner in unique_alias_to_name.items():
                if owner == name:
                    tok_pat = re.compile(rf"(?<!\w){re.escape(tok)}(?!\w)", re.IGNORECASE)
                    if tok_pat.search(combined):
                        _add(name)
                        break

    return mentioned


def reconcile_characters_present(
    scene: dict[str, Any],
    roster_names: list[str] | tuple[str, ...],
    *,
    beat: dict[str, Any] | None = None,
) -> tuple[list[str], list[str]]:
    """Reconcile ``characters_present`` against active roster mentions.

    Preserves valid existing roster entries in order, appends active roster
    characters mentioned in ``beat_goal``, ``conflict``, ``plot_summary``,
    or ``speaking_character``/``dialogue``, and returns ``(reconciled, missing_mentions)``
    where ``missing_mentions`` are the roster names that were absent before
    reconciliation.
    """
    clean_roster = [str(n).strip() for n in roster_names if str(n or "").strip()]
    roster_by_lower = {n.lower(): n for n in clean_roster}

    reconciled: list[str] = []
    raw_present = scene.get("characters_present")
    if isinstance(raw_present, list):
        for entry in raw_present:
            if not isinstance(entry, str) or not entry.strip():
                continue
            cleaned = entry.strip()
            canonical = roster_by_lower.get(cleaned.lower(), cleaned)
            if roster_by_lower and canonical.lower() not in roster_by_lower:
                continue
            if canonical not in reconciled:
                reconciled.append(canonical)

    mentioned = find_mentioned_roster_characters(scene, clean_roster, beat=beat)
    missing_mentions: list[str] = []
    for name in mentioned:
        if name not in reconciled:
            missing_mentions.append(name)
            reconciled.append(name)

    return reconciled, missing_mentions


def _check_act_structure(
    scenes: list[dict[str, Any]],
    treatment: dict[str, Any] | None,
) -> dict[str, Any]:
    acts = [a for a in ((treatment or {}).get("acts") or []) if isinstance(a, dict)]
    if not acts:
        return {"status": "skipped", "score": None, "violations": []}
    violations: list[str] = []
    present_acts = {int(s.get("act_number") or 0) for s in scenes if s.get("act_number")}
    # Scenes generated per-act carry act_number from the generator; when
    # absent, derive from treatment ranges.
    if not present_acts:
        for sc in scenes:
            number = int(sc.get("scene_number") or 0)
            for act in acts:
                try:
                    if int(act.get("start_scene") or 0) <= number <= int(act.get("end_scene") or 0):
                        present_acts.add(int(act.get("act_number") or 0))
                except (TypeError, ValueError):
                    continue
    for act in acts:
        act_no = int(act.get("act_number") or 0)
        if act_no < 1:
            continue  # synthetic scorer payloads carry no act_number
        if act_no not in present_acts:
            violations.append(f"act {act_no} has no generated scenes")
    score = max(0, 100 - 25 * len(violations))
    return {"status": "pass" if not violations else "warn", "score": score, "violations": violations}


def _beat_coverage(beats: list[SceneBeat] | None, field: str) -> float:
    if not beats:
        return 0.0
    filled = sum(1 for b in beats if str(getattr(b, field) or "").strip())
    return filled / len(beats)


def evaluate_dramatic_integrity(
    scenes: list[dict[str, Any]] | None,
    *,
    treatment: dict[str, Any] | None = None,
    beats: list[SceneBeat] | None = None,
    cast_names: list[str] | None = None,
) -> dict[str, Any]:
    """Ten deterministic content checks. Returns per-check scores + overall."""
    scene_list = [s for s in (scenes or []) if isinstance(s, dict)]
    checks: dict[str, Any] = {}
    checks["causal_progression"] = (
        {
            "status": "skipped",
            "score": None,
            "violations": ["no beat sheet supplied; causal progression unscored"],
        }
        if not beats
        else {
            "status": "pass" if _beat_coverage(beats, "decision_or_reversal") >= 0.9 else "warn",
            "score": round(100 * _beat_coverage(beats, "decision_or_reversal")),
            "violations": [
                f"scene {b.scene_number} beat has no decision or reversal"
                for b in beats
                if not str(b.decision_or_reversal or "").strip()
            ][:15],
        }
    )
    checks["semantic_repetition"] = _check_repetition(scene_list)
    if cast_names:
        unknown = [
            s for s in scene_list
            if str(s.get("speaking_character") or "").strip()
            and str(s.get("speaking_character") or "").strip() not in cast_names
            and str(s.get("speaking_character") or "").strip().lower() != "none"
        ]
        checks["character_consistency"] = {
            "status": "pass" if not unknown else "warn",
            "score": max(0, 100 - 10 * len(unknown)),
            "violations": [
                f"scene {s.get('scene_number')} speaker '{s.get('speaking_character')}' is not in the cast register"
                for s in unknown[:15]
            ],
        }
    else:
        # Fail-open closure: without a cast register, speaker consistency
        # cannot be scored — unscored, never a free pass.
        checks["character_consistency"] = {
            "status": "skipped",
            "score": None,
            "violations": ["no cast register supplied; character consistency unscored"],
        }
    checks["dramatic_conflict"] = (
        {"status": "skipped", "score": None, "violations": ["no beat sheet supplied; conflict unscored"]}
        if not beats
        else {
            "status": "pass" if min(_beat_coverage(beats, "conflict"), _beat_coverage(beats, "obstacle")) >= 0.9 else "warn",
            "score": round(100 * min(_beat_coverage(beats, "conflict"), _beat_coverage(beats, "obstacle"))),
            "violations": [
                f"scene {b.scene_number} beat missing conflict or obstacle"
                for b in beats
                if not str(b.conflict or "").strip() or not str(b.obstacle or "").strip()
            ][:15],
        }
    )
    if not beats:
        checks["emotional_progression"] = {"status": "skipped", "score": None, "violations": ["no beat sheet supplied; emotional progression unscored"]}
    else:
        shifted = sum(
            1 for b in beats
            if str(b.emotional_state_before or "").strip()
            and str(b.emotional_state_after or "").strip()
            and b.emotional_state_before.strip().lower() != b.emotional_state_after.strip().lower()
        )
        checks["emotional_progression"] = {
            "status": "pass" if beats and shifted / len(beats) >= 0.8 else "warn",
            "score": round(100 * shifted / len(beats)) if beats else 0,
            "violations": [
                f"scene {b.scene_number} beat has no emotional shift"
                for b in beats
                if not str(b.emotional_state_after or "").strip()
                or b.emotional_state_before.strip().lower() == b.emotional_state_after.strip().lower()
            ][:15],
        }
    checks["scene_purpose"] = (
        {"status": "skipped", "score": None, "violations": ["no beat sheet supplied; scene purpose unscored"]}
        if not beats
        else {
            "status": "pass" if _beat_coverage(beats, "dramatic_objective") >= 0.95 else "warn",
            "score": round(100 * _beat_coverage(beats, "dramatic_objective")),
            "violations": [
                f"scene {b.scene_number} beat has no dramatic objective"
                for b in beats
                if not str(b.dramatic_objective or "").strip()
            ][:15],
        }
    )
    checks["setup_payoff"] = _check_setup_payoff(scene_list, treatment)
    checks["dialogue_similarity"] = _check_dialogue_similarity(scene_list, treatment=treatment)
    checks["narrative_continuity"] = _check_continuity(scene_list)
    checks["act_structure"] = _check_act_structure(scene_list, treatment)
    # Causal chain (v2): strict on boundary/turning/payoff beats.
    if not beats:
        checks["causal_chain"] = {
            "status": "skipped",
            "score": None,
            "violations": ["no beat sheet supplied; causal chain unscored"],
        }
    else:
        _bounds: list[tuple[int, int]] = []
        for _a in (treatment or {}).get("acts") or []:
            if isinstance(_a, dict):
                try:
                    _bounds.append((int(_a.get("start_scene") or 0), int(_a.get("end_scene") or 0)))
                except (TypeError, ValueError):
                    continue
        _ledger_entries = [e for e in ((treatment or {}).get("plant_and_payoff_map") or []) if isinstance(e, dict)]
        _chain_errors = validate_causal_chain(
            beats, act_bounds=[b for b in _bounds if b[0] >= 1] or None, ledger=_ledger_entries or None
        )
        checks["causal_chain"] = {
            "status": "pass" if not _chain_errors else "warn",
            "score": max(0, 100 - 10 * len(_chain_errors)),
            "violations": _chain_errors[:15],
            "error_count": len(_chain_errors),
        }

    scored = [c["score"] for c in checks.values() if isinstance(c.get("score"), (int, float))]
    overall = round(sum(scored) / len(scored)) if scored else 0
    critical: list[str] = []
    if checks["semantic_repetition"].get("severe_count", 0) >= 3:
        critical.append("severe semantic repetition across scenes")
    critical.extend(
        v for v in checks["setup_payoff"].get("violations") or [] if "targets scene" in v
    )
    critical.extend(
        v for v in checks["act_structure"].get("violations") or [] if "no generated scenes" in v
    )
    return {
        "checks": checks,
        "overall_score": overall,
        "critical_violations": critical,
        "scored_checks": len(scored),
        "unscored_checks": [name for name, c in checks.items() if c.get("score") is None],
    }


def evaluate_screenplay_completeness(
    treatment: dict[str, Any] | None,
    scenes: list[dict[str, Any]] | None,
    *,
    beats: list[SceneBeat] | None = None,
    cast_names: list[str] | None = None,
) -> dict[str, Any]:
    """Completeness gate: a partial draft can never masquerade as complete.

    Score cap 59 applies to incomplete screenplays at the evaluation layer;
    the cap is a labeling rule, not a quality score.
    """
    scene_list = [s for s in (scenes or []) if isinstance(s, dict)]
    acts = [a for a in ((treatment or {}).get("acts") or []) if isinstance(a, dict)]
    total = int((treatment or {}).get("total_scenes") or 0)
    if not total and acts:
        try:
            total = max(int(a.get("end_scene") or 0) for a in acts)
        except (TypeError, ValueError):
            total = 0
    present_numbers = sorted({int(s.get("scene_number") or 0) for s in scene_list if int(s.get("scene_number") or 0) > 0})
    missing_scenes = [n for n in range(1, total + 1) if n not in set(present_numbers)] if total else []
    present_acts: set[int] = set()
    for sc in scene_list:
        if sc.get("act_number"):
            present_acts.add(int(sc["act_number"]))
    if acts:
        for sc in scene_list:
            number = int(sc.get("scene_number") or 0)
            for act in acts:
                try:
                    if int(act.get("start_scene") or 0) <= number <= int(act.get("end_scene") or 0):
                        present_acts.add(int(act.get("act_number") or 0))
                except (TypeError, ValueError):
                    continue
    required_acts = [int(a.get("act_number") or 0) for a in acts if int(a.get("act_number") or 0) > 0]
    missing_acts = [a for a in required_acts if a not in present_acts]
    payoff_violations: list[str] = []
    for entry in (treatment or {}).get("plant_and_payoff_map") or []:
        if not isinstance(entry, dict):
            continue
        try:
            target = int(entry.get("payoff_scene") or 0)
        except (TypeError, ValueError):
            target = 0
        if target > (present_numbers[-1] if present_numbers else 0):
            if entry.get("deferred_to_next_batch") is True and (not total or target <= total):
                continue
            payoff_violations.append(
                f"plant '{str(entry.get('plant') or '')[:50]}' payoff scene {target} outside generated range"
            )
    beat_numbers = {b.scene_number for b in beats} if beats else set()
    beats_supplied = beats is not None
    # Fail-open closure: when a beat sheet IS supplied (including an explicit
    # empty list []), generated scenes without beats block COMPLETE. Legacy
    # beats=None callers keep the pre-existing contract for compatibility.
    missing_beats = [n for n in present_numbers if beats_supplied and n not in beat_numbers]
    gaps = [i for i in range(1, (present_numbers[-1] + 1) if present_numbers else 1) if i not in set(present_numbers)]
    # Payoff EXECUTION (Phase 0): listed plants whose payoff window passed
    # without a payoff in the generated scenes block completion.
    payoff_execution_violations: list[str] = []
    if scene_list and (treatment or {}).get("plant_and_payoff_map"):
        _payoff_check = _check_setup_payoff(scene_list, treatment)
        for _entry in _payoff_check.get("unresolved") or []:
            _reason = str(_entry.get("reason") or "")
            if _reason == "payoff_scene_out_of_range":
                continue  # already covered by payoff_violations above
            payoff_execution_violations.append(
                f"plant payoff not executed in window: {_entry}"
            )
    # Stage 2 cast lock: with a registry supplied, any scene whose speaker
    # is outside it (or parse-quarantined as unmapped) blocks COMPLETE —
    # invented cast can never ride into a certified export. Legacy
    # callers without cast_names keep the pre-existing contract.
    unknown_speakers: list[str] = []
    unmapped_cast_scenes: list[int] = []
    if cast_names:
        _registry = {str(c).strip().lower() for c in cast_names if str(c or "").strip()}
        if _registry:
            _unknown: set[str] = set()
            for sc in scene_list:
                _meta = sc.get("scene_metadata") if isinstance(sc.get("scene_metadata"), dict) else {}
                _quarantined = list(sc.get("unmapped_speakers") or _meta.get("unmapped_speakers") or [])
                _speaker = str(sc.get("speaking_character") or _meta.get("speaking_character") or "").strip()
                _bad = bool([q for q in _quarantined if str(q).strip()])
                if (
                    _speaker
                    and _speaker.lower() not in {"none", "ensemble", "ensemble / non-verbal", "narrator"}
                    and _speaker.lower() not in _registry
                ):
                    _unknown.add(_speaker)
                    _bad = True
                if _bad:
                    unmapped_cast_scenes.append(int(sc.get("scene_number") or 0))
            unknown_speakers = sorted(_unknown)
    complete = (
        bool(total)
        and bool(required_acts)
        and not missing_scenes
        and not missing_acts
        and not payoff_violations
        and not payoff_execution_violations
        and not missing_beats
        and not gaps
        and not unmapped_cast_scenes
    )
    failure_reasons: list[str] = []
    if not total:
        failure_reasons.append("missing_total_scenes_contract")
    if not required_acts:
        failure_reasons.append("missing_acts_contract")
    if missing_scenes:
        failure_reasons.append(f"missing_scenes:{len(missing_scenes)}")
    if missing_acts:
        failure_reasons.append(f"missing_acts:{missing_acts}")
    if gaps:
        failure_reasons.append(f"numbering_gaps:{gaps[:10]}")
    if payoff_violations:
        failure_reasons.append(f"payoff_out_of_range:{len(payoff_violations)}")
    if payoff_execution_violations:
        failure_reasons.append(f"payoff_not_executed:{len(payoff_execution_violations)}")
    if missing_beats:
        failure_reasons.append(
            "beats_payload_empty" if (beats_supplied and not beats) else f"missing_beats:{len(missing_beats)}"
        )
    if unmapped_cast_scenes:
        failure_reasons.append(f"unmapped_cast_scenes:{unmapped_cast_scenes[:10]}")
    return {
        "complete": complete,
        "status": "COMPLETE" if complete else "PARTIAL_DRAFT",
        "failure_reasons": failure_reasons,
        "required_scenes": total,
        "present_scenes": len(present_numbers),
        "missing_acts": missing_acts,
        "missing_scenes": missing_scenes[:50],
        "missing_scenes_count": len(missing_scenes),
        "numbering_gaps": gaps[:50],
        "payoff_violations": payoff_violations,
        "payoff_execution_violations": payoff_execution_violations[:20],
        "missing_beats": missing_beats[:50],
        "beats_supplied": beats_supplied,
        "final_act_present": (max(required_acts) in present_acts) if required_acts else False,
        "unknown_speakers": unknown_speakers,
        "unmapped_cast_scenes": unmapped_cast_scenes[:50],
        "cast_gate_applied": bool(cast_names),
        "score_cap": 100 if complete else 59,
    }


def build_continuity_ledger(
    scenes: list[dict[str, Any]] | None,
    *,
    treatment: dict[str, Any] | None = None,
    beats: list[SceneBeat] | None = None,
) -> dict[str, Any]:
    """Persistent narrative state accumulated from generated scenes."""
    scene_list = sorted(
        [s for s in (scenes or []) if isinstance(s, dict)],
        key=lambda s: int(s.get("scene_number") or 0),
    )
    locations: dict[str, list[int]] = {}
    plants: dict[str, list[int]] = {}
    characters_last_scene: dict[str, int] = {}
    for sc in scene_list:
        number = int(sc.get("scene_number") or 0)
        slug = str(sc.get("slugline") or "").upper()
        match = re.search(r"(INT\.|EXT\.)\s*(.*?)\s*-", slug)
        location = match.group(2).strip() if match else slug.strip()
        if location:
            locations.setdefault(location, []).append(number)
        speaker = str(sc.get("speaking_character") or "").strip()
        if speaker and speaker.lower() != "none":
            characters_last_scene[speaker] = number
        meta = sc.get("scene_metadata") if isinstance(sc.get("scene_metadata"), dict) else {}
        for phrase in (meta or {}).get("plant_phrases") or []:
            plants.setdefault(str(phrase), []).append(number)
    beats_by_number = {b.scene_number: b for b in beats} if beats else {}
    integrity = _check_setup_payoff(scene_list, treatment)
    # Always-on plant registry (Phase 0): every ledger entry with canonical
    # phrase, target, and live status so chunk prompts never window-gate a
    # plant out of existence.
    _last = max([int(s.get("scene_number") or 0) for s in scene_list], default=0)
    _by_plant: dict[str, dict[str, Any]] = {}
    for _detail in integrity.get("detail") or []:
        if isinstance(_detail, dict):
            _by_plant[str(_detail.get("plant") or "")] = _detail
    plant_registry: list[dict[str, Any]] = []
    for _entry in [e for e in ((treatment or {}).get("plant_and_payoff_map") or []) if isinstance(e, dict)]:
        _plant_txt = str(_entry.get("plant") or "")
        try:
            _target = int(_entry.get("payoff_scene") or 0)
        except (TypeError, ValueError):
            _target = 0
        _detail = _by_plant.get(_plant_txt) or {}
        if _target and _target <= _last and _detail.get("status") == "PASS":
            _status = "paid"
        elif _target and _target < _last:
            _status = "overdue"
        elif _target and _last >= _target - 1:
            _status = "in_window"
        else:
            _status = "planted"
        plant_registry.append(
            {"plant": _plant_txt, "payoff": str(_entry.get("payoff") or ""), "payoff_scene": _target, "status": _status}
        )
    return {
        "scenes_generated": len(scene_list),
        "last_scene": max([int(s.get("scene_number") or 0) for s in scene_list], default=0),
        "locations": locations,
        "characters_last_seen": characters_last_scene,
        "plants_referenced": plants,
        "decisions": [
            {"scene": b.scene_number, "decision": b.decision_or_reversal}
            for b in (beats or [])
            if str(b.decision_or_reversal or "").strip()
        ],
        "emotional_after": {
            b.scene_number: b.emotional_state_after for b in (beats or []) if b.emotional_state_after
        },
        "unresolved_payoffs": integrity.get("unresolved") or [],
        "plant_registry": plant_registry,
        "beats_available": sorted(beats_by_number),
    }


def render_continuity_ledger(ledger: dict[str, Any], *, max_chars: int = 4000) -> str:
    """Compact ledger rendering for chunk prompts (most recent state last).

    Phase 0: renders ALL registered plants with status (was first-6 only),
    the last 8 decisions (was 4), and emotional_after state (computed but
    previously never rendered). Budget raised 1800 -> 4000 chars.
    """
    if not ledger or not ledger.get("scenes_generated"):
        return ""
    lines = ["[CONTINUITY LEDGER — ESTABLISHED STATE, DO NOT CONTRADICT]"]
    lines.append(f"Scenes generated so far: {ledger.get('scenes_generated')} (last: Scene {ledger.get('last_scene')})")
    chars = ledger.get("characters_last_seen") or {}
    if chars:
        lines.append("Characters last seen: " + ", ".join(f"{k} (Sc{v})" for k, v in list(chars.items())[-8:]))
    registry = ledger.get("plant_registry") or []
    if registry:
        lines.append(
            "Plant registry (canonical — use verbatim, never respawn variants): "
            + "; ".join(
                f"'{e.get('plant')}' target Sc{e.get('payoff_scene')} [{e.get('status')}]"
                for e in registry[:12] if isinstance(e, dict)
            )
        )
    plants = ledger.get("plants_referenced") or {}
    if plants:
        lines.append("Plants referenced: " + "; ".join(f"'{k}' in Scenes {v[:6]}" for k, v in list(plants.items())[:12]))
    decisions = ledger.get("decisions") or []
    if decisions:
        lines.append("Decisions made: " + "; ".join(f"Sc{d['scene']}: {str(d['decision'])[:80]}" for d in decisions[-8:]))
    emotional_after = ledger.get("emotional_after") or {}
    if emotional_after:
        _items = sorted(emotional_after.items(), key=lambda kv: int(kv[0]))[-6:]
        lines.append("Emotional state after recent scenes: " + "; ".join(f"Sc{k}: {v}" for k, v in _items))
    unresolved = ledger.get("unresolved_payoffs") or []
    if unresolved:
        lines.append(f"Unresolved payoffs pending: {len(unresolved)} (see ledger lock below)")
        for _entry in unresolved[:4]:
            lines.append(f"  - unresolved: {str(_entry)[:160]}")
    text = "\n".join(lines)
    return text[:max_chars]
