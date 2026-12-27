"""Regression tests for Master Blueprint v6.1 remediation gates."""

from __future__ import annotations

from backend.app.domain.qc import QCEvaluationEngine
from backend.app.domain.scene_beat_sheet import (
    SceneBeat,
    backfill_v61_psychological_fields,
    reconcile_setup_payoff_graph,
    validate_beat_sheet,
)
from backend.app.domain.style_coherence import validate_style_genre_coherence
from backend.app.domain.universal_blueprint_validator import validate_blueprint_payload
from backend.app.services.qc_inference import build_post_render_qc_telemetry
from backend.app.services.scene_batch_orchestrator import (
    _resolve_previous_scene_preview_url_sqlite,
    resolve_target_background_candidate,
)


def _sample_beat(scene_number: int, act_number: int = 1, **overrides) -> SceneBeat:
    base = {
        "scene_number": scene_number,
        "act_number": act_number,
        "slugline": f"INT. CHAMBER {scene_number} - NIGHT",
        "narrative_goal": f"Advance scene {scene_number}",
        "dramatic_objective": f"Shift stakes {scene_number}",
        "character_objective": "Survive",
        "conflict": "Regime pursuit",
        "obstacle": "Locked gate",
        "emotional_state_before": "Guarded",
        "emotional_state_after": "Determined",
        "information_revealed": "New clue",
        "decision_or_reversal": "Press forward",
        "setup_references": [],
        "payoff_references": [],
        "transition_to_next_scene": "Cut to next",
        "dilemma_options": ["Option A", "Option B"],
    }
    base.update(overrides)
    return SceneBeat.model_validate(base)


def test_style_genre_coherence_blocks_silent_clash_and_allows_override() -> None:
    clash = validate_style_genre_coherence(
        target_style_code="#Style 07",
        genre="Epic Fantasy",
        sluglines=["INT. PRIVATE TERMINAL - NIGHT (COLD OPEN)"],
    )
    assert clash["coherent"] is False
    assert clash["conflicts"]

    overridden = validate_style_genre_coherence(
        target_style_code="#Style 07",
        genre="Epic Fantasy",
        sluglines=["INT. PRIVATE TERMINAL - NIGHT (COLD OPEN)"],
        allow_style_genre_mismatch=True,
    )
    assert overridden["coherent"] is True
    assert overridden["override_applied"] is True
    assert overridden["warnings"]


def test_continuous_shot1_continuity_hook_enforces_role_separation() -> None:
    # Valid scene_keyframe prev_scene_preview_url is accepted for CONTINUOUS Shot #1
    url = resolve_target_background_candidate(
        shot_layers={},
        primary_shot_layers={},
        is_primary_or_first_shot=True,
        ignore_existing_preview=True,
        prev_scene_preview_url="/media/images/scene_002_shot_01.jpg",
        is_continuous_scene=True,
    )
    assert url == "/media/images/scene_002_shot_01.jpg"

    # Character sheet URL is strictly rejected even on CONTINUOUS Shot #1
    rejected = resolve_target_background_candidate(
        shot_layers={},
        primary_shot_layers={},
        is_primary_or_first_shot=True,
        ignore_existing_preview=True,
        prev_scene_preview_url="/media/images/char_4806d65d_front_1c2ff380.jpg",
        is_continuous_scene=True,
    )
    assert rejected is None


def test_setup_payoff_reconciliation_and_v61_psychology_completeness() -> None:
    beats = [
        _sample_beat(1, 1, setup_references=[], payoff_references=[]),
        _sample_beat(2, 1, setup_references=[1, 2, 3], payoff_references=[]),
        _sample_beat(3, 1, setup_references=[1, 3], payoff_references=[]),
    ]
    stats = reconcile_setup_payoff_graph(beats)
    assert (2, 2) in stats["removed_non_causal_setups"]
    assert (2, 3) in stats["removed_non_causal_setups"]
    assert (3, 3) in stats["removed_non_causal_setups"]
    assert 2 in beats[0].payoff_references
    assert 3 in beats[0].payoff_references

    filled = backfill_v61_psychological_fields(beats)
    assert filled == 3
    errs = validate_beat_sheet(
        beats,
        total_scenes=3,
        act_bounds=[(1, 3)],
        strict_v61_graph=True,
        strict_v61_psychology=True,
    )
    assert errs == []


def test_universal_blueprint_validator_flags_non_causal_and_unpaired_graph() -> None:
    payload = {
        "project": {"title": "Test", "total_scenes": 2, "blueprint_version": "6.1.0"},
        "characters": [{"name": "Aria", "scene_visual_prompt": "Aria in rain"}],
        "scenes": [
            {"scene_number": 1, "time_of_day": "NIGHT", "beat_goal": "Open", "plot_summary": "A"},
            {"scene_number": 2, "time_of_day": "NIGHT", "beat_goal": "Close", "plot_summary": "B"},
        ],
        "director_sync": [
            {"scene_number": 1, "spatial_anchor": "alley", "exposition_budget": "low"},
            {"scene_number": 2, "spatial_anchor": "roof", "exposition_budget": "low"},
        ],
        "export_status": {"status": "COMPLETE", "certified": True, "effective_score": 100},
        "data": {
            "storyline": {
                "characters": [{"name": "Aria"}],
                "scenes": [{}, {}],
                "scene_beat_sheet": [
                    {"scene_number": 1, "plot_summary": "A", "setup_references": [], "payoff_references": []},
                    {"scene_number": 2, "plot_summary": "B", "setup_references": [1, 2], "payoff_references": []},
                ],
            }
        },
    }
    res = validate_blueprint_payload(payload)
    codes = {i["code"] for i in res["issues"]}
    assert "non_causal_setup_reference" in codes
    assert "unpaired_payoff_graph" in codes
    assert "incomplete_v61_psychology" in codes


def test_honest_qc_telemetry_separates_unavailable_engines() -> None:
    telemetry = build_post_render_qc_telemetry(
        deterministic_audit={"overall_score_100": 88.0, "status": "PASS"},
        validated_engines=frozenset(),
    )
    assert telemetry["non_blocking"] is True
    assert telemetry["certification_eligible"] is False
    assert telemetry["deterministic_fallback_score"] == 0.88
    assert set(telemetry["unavailable_engines"]) == {
        "insightface",
        "clip",
        "laion_aesthetic",
        "optical_flow",
    }

    eval_res = QCEvaluationEngine.evaluate()
    assert eval_res["passed"] is False
    assert eval_res["scoring_mode"] == "DETERMINISTIC_FALLBACK"
    assert len(eval_res["unavailable_engines"]) == 4


def test_continuous_sqlite_prev_scene_lookup_and_post_render_qc_report_contract() -> None:
    import json
    import sqlite3

    conn = sqlite3.connect(":memory:")
    conn.row_factory = sqlite3.Row
    conn.execute("CREATE TABLE scenes (id TEXT PRIMARY KEY, project_id TEXT, scene_number INTEGER)")
    conn.execute("CREATE TABLE shots (id TEXT PRIMARY KEY, scene_id TEXT, shot_number INTEGER, fg_bg_layers TEXT)")
    conn.execute("INSERT INTO scenes VALUES ('sc1', 'p1', 1)")
    conn.execute(
        "INSERT INTO shots VALUES ('sh1', 'sc1', 1, ?)",
        (json.dumps({"preview_url": "/media/images/scene_001_shot_01.jpg"}),),
    )
    assert (
        _resolve_previous_scene_preview_url_sqlite(conn, project_id="p1", scene_number=2)
        == "/media/images/scene_001_shot_01.jpg"
    )
    # Character-sheet URL in prior scene must be rejected
    conn.execute(
        "UPDATE shots SET fg_bg_layers = ? WHERE id = 'sh1'",
        (json.dumps({"preview_url": "/media/images/char_4806d65d_front.jpg"}),),
    )
    assert _resolve_previous_scene_preview_url_sqlite(conn, project_id="p1", scene_number=2) is None
    conn.close()

    # Post-render qc_reports contract
    class _Scene:
        id = "sc2"
        scene_number = 2
        act_number = 1
        slugline = "INT. CORRIDOR - CONTINUOUS"
        narrative_goal = "Escape pursuit"
        duration_target = 8.0
        scene_metadata = {}

    class _Shot:
        id = "sh2"
        dialogue = ""
        duration_seconds = 8.0
        camera_code = "#Cam 01"
        lens_code = "#Lens 01"
        comp_code = "#Comp 01"
        light_code = "#Light 01"
        fg_bg_layers = {}

    rep = QCEvaluationEngine.build_post_render_qc_report(
        shot_id="sh2",
        scene=_Scene(),
        shots=[_Shot()],
    )
    assert rep["shot_id"] == "sh2"
    assert rep["passed"] is False
    assert rep["findings_json"]["scoring_mode"] == "DETERMINISTIC_AUDIT_FALLBACK"
    assert rep["findings_json"]["non_blocking"] is True
    assert rep["findings_json"]["correlation"]["scene_id"] == "sc2"
    assert rep["findings_json"]["correlation"]["shot_id"] == "sh2"
    assert "failure_summary" in rep["findings_json"]
    assert set(rep["findings_json"]["unavailable_engines"]) == {
        "insightface",
        "clip",
        "laion_aesthetic",
        "optical_flow",
    }


def test_partial_batch_graph_reconciliation_preserves_cross_batch_links() -> None:
    # Batch 2 (scenes 16..18) of a 50-scene project: scene 16 references scene 5 (earlier batch)
    # and pays off in scene 45 (later batch), while scene 17 has a non-causal causal_parent_scene=17.
    batch = [
        _sample_beat(16, 2, setup_references=[5, 16, 20], payoff_references=[45], causal_parent_scene=15),
        _sample_beat(17, 2, setup_references=[16], payoff_references=[], causal_parent_scene=17),
        _sample_beat(18, 2, setup_references=[17], payoff_references=[], causal_parent_scene=17),
    ]
    stats = reconcile_setup_payoff_graph(batch, known_scene_numbers=set(range(1, 51)))
    assert batch[0].setup_references == [5]
    assert batch[0].payoff_references == [17, 45]
    assert batch[1].causal_parent_scene == 16
    assert (16, 16) in stats["removed_non_causal_setups"]
    assert (16, 20) in stats["removed_non_causal_setups"]
    assert (17, 17, 16) in stats["repaired_causal_parents"]

    from backend.app.services.qc_inference import get_all_inference_readiness

    readiness = get_all_inference_readiness()
    assert readiness["scoring_mode"] == "DETERMINISTIC_AUDIT_FALLBACK"
    assert len(readiness["blockers"]) == 4


def test_style_genre_coherence_allows_blended_science_fantasy_and_missing_fields() -> None:
    hybrid = validate_style_genre_coherence(
        target_style_code="#Style 07",
        genre="Epic Fantasy",
        premise=(
            "A rogue engineer uncovers a signal in their private terminal while a "
            "wandering rune-weaver and exiled sun-knight escort a celestial titan "
            "through obsidian valleys with enforcer gunships closing in."
        ),
        sluglines=["INT. PRIVATE TERMINAL - NIGHT", "EXT. OBSIDIAN VALLEYS - DAWN"],
    )
    assert hybrid["coherent"] is True
    assert hybrid["hybrid_detected"] is True
    assert hybrid["warnings"]
    assert hybrid["diagnostics"]["matched_sci_fi"]
    assert hybrid["diagnostics"]["matched_fantasy"]

    minimal = validate_style_genre_coherence(target_style_code=None, genre=None, sluglines=None)
    assert minimal["coherent"] is True
    assert minimal["style_code"] == "#Style 01"


def test_generate_scene_range_reconciles_partial_beats_preserving_cross_batch_links() -> None:
    import asyncio
    import json
    from unittest.mock import AsyncMock, patch
    from backend.app.domain import scene_beat_sheet as sbs
    from backend.app.domain.screenwriter import PolyaScreenwriterEngine

    # Build a 50-scene beat sheet where scene 16 has valid cross-batch refs (5, 45)
    # and invalid self/forward setup refs (16, 20), plus non-causal causal_parent_scene=16.
    raw_beats = []
    for sn in range(1, 51):
        act = 1 if sn <= 12 else (2 if sn <= 25 else (3 if sn <= 38 else 4))
        b = _sample_beat(sn, act).model_dump(mode="json")
        if sn == 16:
            b["setup_references"] = [5, 16, 20]
            b["payoff_references"] = [45]
            b["causal_parent_scene"] = 16
        raw_beats.append(b)
    backfill_v61_psychological_fields([SceneBeat.model_validate(x) for x in raw_beats])
    # Re-apply dirty scene 16 refs after backfill
    raw_beats[15]["setup_references"] = [5, 16, 20]
    raw_beats[15]["payoff_references"] = [45]
    raw_beats[15]["causal_parent_scene"] = 16
    for rb in raw_beats:
        rb.setdefault("fear_triggered", "Fear")
        rb.setdefault("relationship_before", "Before")
        rb.setdefault("relationship_after", "After")
        rb.setdefault("emotion_subject", "Elowen")
        rb.setdefault("dilemma_chosen", "Option A")
        rb.setdefault("price_paid", "Cost")
        rb.setdefault("misbelief_challenged", "Misbelief")
        rb.setdefault("previous_condition", "Prev")
        rb.setdefault("new_condition", "Next")

    treatment = {
        "title": "Test 50",
        "total_scenes": 50,
        "structure_type": "4_act",
        "scene_beat_sheet": raw_beats,
        "plant_and_payoff_map": [],
    }

    fake_llm_scene = {
        "scenes": [
            {
                "scene_number": 16,
                "act_number": 2,
                "slugline": "EXT. OBSIDIAN VALLEYS - DAWN",
                "narrative_goal": "Elowen crosses the valley under pursuit.",
                "dialogue": "Elowen: Keep moving.",
                "dialogue_lines": [{"speaker": "Elowen", "line": "Keep moving."}],
                "action_lines": ["Elowen crosses the obsidian ridge."],
                "characters_present": ["Elowen"],
                "estimated_duration_seconds": 7,
                "retention_mechanisms": ["ticking_clock"],
            }
        ],
        "act_summary": "Act 2 progresses.",
    }

    engine = PolyaScreenwriterEngine()
    reconcile_calls: list[dict] = []
    orig_reconcile = sbs.reconcile_setup_payoff_graph

    def _spy_reconcile(beats, *, known_scene_numbers=None):
        reconcile_calls.append(
            {
                "scene_numbers": [b.scene_number for b in beats],
                "known_scene_numbers": known_scene_numbers,
            }
        )
        return orig_reconcile(beats, known_scene_numbers=known_scene_numbers)

    with (
        patch.object(sbs, "reconcile_setup_payoff_graph", side_effect=_spy_reconcile),
        patch.object(engine, "_call_llm", new=AsyncMock(return_value=json.dumps(fake_llm_scene))),
    ):
        res = asyncio.run(
            engine.generate_scene_range(
                16,
                16,
                50,
                treatment=treatment,
                characters=[{"name": "Elowen", "role": "PROTAGONIST"}],
            )
        )

    assert reconcile_calls, "reconcile_setup_payoff_graph was not called inside generate_scene_range"
    assert reconcile_calls[0]["known_scene_numbers"] == set(range(1, 51))
    beat_16 = res["scene_beat_sheet"][0]
    assert beat_16["setup_references"] == [5]
    assert beat_16["payoff_references"] == [45]
    assert beat_16["causal_parent_scene"] == 15


def test_project_generation_lock_409_includes_active_diagnostics_and_stale_reclaim() -> None:
    import time
    from fastapi import HTTPException
    from backend.app.api.v1 import scenes as scenes_api

    pid = "39f16aff-0000-0000-0000-000000000409"
    # Simulate an active registered generation holding the per-project lock
    with scenes_api._generation_registry_guard:
        scenes_api._generation_registry[pid] = {
            "kind": "generate-range",
            "status": "running",
            "started_at": time.monotonic() - 12.5,
            "task": None,
        }
    try:
        with scenes_api._project_generation_lock(pid):
            try:
                with scenes_api._project_generation_lock(pid):
                    raise AssertionError("Expected HTTP 409 for concurrent lock acquisition")
            except HTTPException as exc:
                assert exc.status_code == 409
                assert f"Generation already in progress for project {pid}" in str(exc.detail)
                assert "active_kind=generate-range" in str(exc.detail)
                assert "elapsed=" in str(exc.detail)
    finally:
        with scenes_api._generation_registry_guard:
            scenes_api._generation_registry.pop(pid, None)

    # Verify _claim_generation_run rejects live run_id and reclaims stale run_id
    scenes_api._claim_generation_run(pid, "run-1")
    try:
        try:
            scenes_api._claim_generation_run(pid, "run-2")
            raise AssertionError("Expected 409 for live second run_id")
        except HTTPException as exc:
            assert exc.status_code == 409

        # Backdate run-1 past stale takeover window and verify run-2 reclaims it
        with scenes_api._generation_registry_guard:
            scenes_api._generation_runs[pid]["updated_at"] = (
                time.monotonic() - scenes_api.GENERATION_RUN_STALE_TAKEOVER_SECONDS - 5.0
            )
        scenes_api._claim_generation_run(pid, "run-2")
        assert scenes_api._generation_runs[pid]["run_id"] == "run-2"
    finally:
        scenes_api._release_generation_run(pid, "run-1")
        scenes_api._release_generation_run(pid, "run-2")
