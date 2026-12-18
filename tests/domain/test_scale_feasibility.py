"""Scale & Duration Feasibility Gate ("Scale First, Story Second").

Covers:
- deterministic feasibility scoring + format-tier classification across
  50/100/150/200/400+ scenes (dynamic, flat, explicit-duration modes);
- thin single-escort premise stretched to 200/400+ blocks (HIGH/CRITICAL)
  while a one-lead 100-scene feature only warns (MEDIUM);
- no silent preset_data 50-scene override: act bounds / retention anchors /
  cold-open spans recalibrate to the requested total (resolver + canon);
- preflight gate: 409 SCALE_FEASIBILITY_RISK without opt-in, explicit
  acknowledge / arc-manifest overrides, preflight endpoint + treatment entry;
- anti-padding / anti-looping prompt contract injection;
- cast-lock non-regression (replace_existing default, empty-cast guard).
"""

from __future__ import annotations

import pytest
from fastapi import HTTPException

THIN_ESCORT = "A lone guard escorts a courier across the desert to deliver one sealed letter."
RICH_EPIC = (
    "Across a kingdom torn by war and empire, rival factions of a dynasty court "
    "conspire around a prophecy of betrayal. An ensemble of heirs journeys through "
    "generations of revenge and romance, as guilds and armies collide in a quest "
    "for the crown. " * 3
)


def _specs(n: int):
    return [[i + 1, f"Act {i + 1}", 1.0 / n, 10.0, f"Mandate {i + 1}"] for i in range(n)]


def _db_blueprint(n: int = 4):
    return {
        "id": "db-test-id",
        "slug": "test_blueprint",
        "version": "1.0.0",
        "name": "Test Blueprint",
        "tagline": "t",
        "content": {"contract_raw": {"act_specs": _specs(n)}},
        "evaluation_srt_refs": [],
        "readiness_status": "sempurna",
        "is_active": True,
    }


# --- scoring / tiers ----------------------------------------------------------


def test_format_tiers_across_50_100_150_200_400():
    from backend.app.domain.scale_feasibility import evaluate_scale_feasibility

    rich = {"premise": RICH_EPIC, "subplot_count": 4, "faction_count": 3}
    expected = {
        50: "short_feature",
        100: "standard_feature",
        150: "standard_feature",
        200: "extended_cut",
        400: "multi_arc_saga",
        450: "multi_arc_saga",
    }
    for total, tier in expected.items():
        report = evaluate_scale_feasibility(
            total, cast_count=8, premise_signals=rich, structure_type="4_act"
        )
        assert report.format_tier == tier, (total, report.format_tier)
        assert report.padding_risk == "LOW", (total, report.feasibility_score)
        assert report.estimated_runtime_sec > 0


def test_dynamic_runtime_estimate_matches_sub_10s_pacing():
    from backend.app.domain.scale_feasibility import evaluate_scale_feasibility

    r50 = evaluate_scale_feasibility(50, cast_count=5, premise_signals=RICH_EPIC)
    # Dynamic v6.1 scenes are strictly <10s (act bases 7.0/8.0/8.5/9.0).
    assert 300 < r50.estimated_runtime_sec < 500
    assert r50.duration_seconds_per_scene < 10.0
    assert r50.duration_mode == "dynamic"
    r100 = evaluate_scale_feasibility(100, cast_count=5, premise_signals=RICH_EPIC)
    assert r100.estimated_runtime_sec > r50.estimated_runtime_sec


def test_flat_and_explicit_duration_modes():
    from backend.app.domain.scale_feasibility import evaluate_scale_feasibility

    flat = evaluate_scale_feasibility(
        50, duration_mode="flat_15s", cast_count=8, premise_signals=RICH_EPIC
    )
    assert flat.duration_seconds_per_scene == 15.0
    assert flat.estimated_runtime_sec == 750.0
    assert any(w["code"] == "legacy_flat_duration_mode" for w in flat.warnings)

    explicit = evaluate_scale_feasibility(
        50,
        duration_seconds=90.0,
        cast_count=8,
        premise_signals=RICH_EPIC,
    )
    assert explicit.estimated_runtime_sec == 4500.0
    # Runtime tier (extended_cut at 75min) bumps the scene-count tier.
    assert explicit.format_tier == "extended_cut"
    assert any(
        w["code"] == "duration_seconds_above_dynamic_ceiling" for w in explicit.warnings
    )


def test_thin_single_escort_premise_stretch_is_blocked_at_200_and_400():
    from backend.app.domain.scale_feasibility import evaluate_scale_feasibility

    r50 = evaluate_scale_feasibility(50, cast_count=2, premise_signals=THIN_ESCORT)
    r100 = evaluate_scale_feasibility(100, cast_count=2, premise_signals=THIN_ESCORT)
    r150 = evaluate_scale_feasibility(150, cast_count=2, premise_signals=THIN_ESCORT)
    r200 = evaluate_scale_feasibility(200, cast_count=2, premise_signals=THIN_ESCORT)
    r400 = evaluate_scale_feasibility(400, cast_count=2, premise_signals=THIN_ESCORT)

    assert r50.padding_risk == "LOW"
    assert r100.padding_risk == "LOW"
    assert r150.padding_risk == "MEDIUM"
    assert r200.padding_risk == "HIGH"
    assert r400.padding_risk == "CRITICAL"
    assert (
        r50.feasibility_score
        > r100.feasibility_score
        > r150.feasibility_score
        > r200.feasibility_score
        > r400.feasibility_score
    )
    assert r200.is_blocked is True
    assert r400.is_blocked is True
    # Compression recommendation: ~2 threads x 50 scenes/thread.
    assert r200.recommended_total_scenes == 100
    assert any("Compress" in a for a in r200.recommended_adjustments)


def test_one_lead_100_scene_feature_warns_but_does_not_block():
    from backend.app.domain.scale_feasibility import evaluate_scale_feasibility

    # Mirrors the pre-existing staged-writer API test shape (1 registered
    # character, short premise, 100 scenes): MEDIUM warning, no hard block.
    report = evaluate_scale_feasibility(
        100,
        cast_count=1,
        premise_signals="A rogue operative seeks to liberate an imprisoned synthetic mind.",
    )
    assert report.padding_risk == "MEDIUM"
    assert report.is_blocked is False


def test_unknown_cast_and_premise_at_50_does_not_hard_block():
    # Story-first flows (allow_cast_generation) start with no signals;
    # at the canonical 50 the gate must not invent a CRITICAL verdict.
    from backend.app.domain.scale_feasibility import evaluate_scale_feasibility

    report = evaluate_scale_feasibility(50)
    assert report.is_blocked is False
    assert report.padding_risk in ("LOW", "MEDIUM")


def test_explicit_signals_raise_capacity():
    from backend.app.domain.scale_feasibility import evaluate_scale_feasibility

    thin = evaluate_scale_feasibility(200, cast_count=2, premise_signals=THIN_ESCORT)
    funded = evaluate_scale_feasibility(
        200,
        cast_count=2,
        premise_signals={
            "premise": THIN_ESCORT,
            "subplot_count": 4,
            "faction_count": 3,
        },
    )
    assert funded.capacity_threads > thin.capacity_threads
    assert funded.feasibility_score > thin.feasibility_score
    assert funded.is_blocked is False


def test_act_bounds_and_beat_budget_recalibrate_per_total():
    from backend.app.domain.scale_feasibility import evaluate_scale_feasibility

    for total in (50, 100, 150, 200, 400):
        report = evaluate_scale_feasibility(
            total, cast_count=8, premise_signals=RICH_EPIC
        )
        bounds = [tuple(b) for b in report.act_bounds]
        assert bounds[0][0] == 1
        assert bounds[-1][1] == total
        for (s1, e1), (s2, _e2) in zip(bounds, bounds[1:]):
            assert s1 <= e1 < s2  # contiguous, no gaps/overlaps
        budget = report.beat_sheet_budget
        assert budget["fill_chunk_scenes"] == 25
        assert budget["mode"] == ("single_call" if total <= 60 else "per_act_fill")
        # Cold-open span sits inside Act 1 at every scale.
        co_s, co_e = report.cold_open_scene_range
        assert 1 <= co_s <= co_e <= bounds[0][1]


def test_400_plus_requires_arc_manifest_or_acknowledgement():
    from backend.app.domain.scale_feasibility import evaluate_scale_feasibility

    rich400 = evaluate_scale_feasibility(
        400, cast_count=8, premise_signals=RICH_EPIC
    )
    assert rich400.padding_risk == "LOW"  # capacity is ample...
    assert rich400.requires_arc_manifest is True
    assert rich400.is_blocked is True  # ...but saga scale still needs opt-in
    assert rich400.arc_manifest is not None
    assert len(rich400.arc_manifest) == 8  # proposed 8 x 50-scene episodes
    assert rich400.arc_manifest[0]["start_scene"] == 1
    assert rich400.arc_manifest[-1]["end_scene"] == 400

    acked = evaluate_scale_feasibility(
        400,
        cast_count=8,
        premise_signals=RICH_EPIC,
        acknowledge_scale_stretch=True,
    )
    assert acked.is_blocked is False

    manifest = [
        {"episode_number": 1, "start_scene": 1, "end_scene": 200},
        {"episode_number": 2, "start_scene": 201, "end_scene": 400},
    ]
    manifested = evaluate_scale_feasibility(
        400, cast_count=8, premise_signals=RICH_EPIC, arc_manifest=manifest
    )
    assert manifested.has_explicit_arc_manifest is True
    assert manifested.is_blocked is False
    assert manifested.arc_manifest == manifest


# --- preset override / recalibration -------------------------------------------


def test_no_silent_preset_50_override_in_contract_resolution():
    from backend.app.domain.blueprint_presets import resolve_blueprint_contract

    # Retention overrides authored against a 50-scene contract (anchors in
    # the old act windows) must re-anchor into the 200-scene windows.
    stale_blocks = [
        {"block_id": "msb-cold_open_hook", "order_index": 0, "act_number": 1,
         "scene_anchor": 6, "scene_span": None, "mechanic": "hook",
         "hook_type": "zeigarnik_loop", "enabled": True, "locked": False},
        {"block_id": "msb-climax_choice", "order_index": 1, "act_number": 4,
         "scene_anchor": 48, "scene_span": None, "mechanic": "climax",
         "hook_type": "final_suspense", "enabled": True, "locked": False},
    ]
    contract = resolve_blueprint_contract(
        total_scenes=200,
        db_blueprint=_db_blueprint(4),
        user_overrides={
            "retention_blocks": stale_blocks,
            "cold_open_scene_range": (1, 60),  # stale span from a tiny contract
        },
    )
    cfg = contract.screenwriter_config
    assert cfg.total_scenes == 200
    assert [(a.start_scene, a.end_scene) for a in cfg.freytag_act_distribution] == [
        (1, 50), (51, 100), (101, 150), (151, 200)
    ]
    bounds = [(a.start_scene, a.end_scene) for a in cfg.freytag_act_distribution]
    for blk in contract.retention_blocks:
        b_s, b_e = bounds[blk.act_number - 1]
        assert b_s <= blk.scene_anchor <= b_e, blk
    # Cold-open span clamped inside Act 1 (no overlap into Act 2).
    co_s, co_e = cfg.cold_open.scene_range
    assert 1 <= co_s <= co_e <= bounds[0][1]
    assert any("retention" in w or "cold_open" in w for w in contract.sanity_warnings)


def test_canon_sanitizer_reconciles_stale_preset_defaults_to_treatment():
    from backend.app.domain.canon_sanitizer import (
        detect_canon_drift,
        sanitize_settings_for_export,
    )

    settings = {
        "preset_data": {
            "storyboard_defaults": {
                "total_scenes": 50,
                "cold_open_30s": {"enabled": True, "scene_range": [1, 80]},
            },
            "project_defaults": {"settings": {}},
        }
    }
    treatment = {
        "total_scenes": 200,
        "structure_type": "4_act",
        "acts": [
            {"act_number": i + 1, "start_scene": s, "end_scene": e}
            for i, (s, e) in enumerate([(1, 50), (51, 100), (101, 150), (151, 200)])
        ],
    }
    codes = {f["code"] for f in detect_canon_drift(settings, treatment, [])}
    assert "storyboard_defaults_mismatch" in codes

    cleaned, _audit = sanitize_settings_for_export(settings, treatment, [])
    sd = cleaned["preset_data"]["storyboard_defaults"]
    assert sd["total_scenes"] == 200
    co = sd["cold_open_30s"]["scene_range"]
    assert co[1] <= 50  # clamped into Act 1 of the 200-scene canon


def test_scale_contract_persists_preset_mismatch_audit():
    from backend.app.domain.scale_feasibility import evaluate_scale_feasibility

    report = evaluate_scale_feasibility(
        200,
        cast_count=8,
        premise_signals=RICH_EPIC,
        preset_total_scenes=50,
    )
    contract = report.to_scale_contract()
    assert contract["total_scenes"] == 200
    assert contract["preset_total_scenes"] == 50
    assert contract["preset_scale_overridden"] is True
    assert any(w["code"] == "preset_scale_mismatch" for w in contract["warnings"])
    assert contract["act_bounds"][-1][1] == 200


# --- preflight gate -------------------------------------------------------------


def test_enforce_helper_blocks_high_without_opt_in_and_passes_with_ack():
    from backend.app.api.v1.scenes import _enforce_scale_feasibility

    with pytest.raises(HTTPException) as exc:
        _enforce_scale_feasibility(
            total_scenes=200,
            duration_mode="dynamic",
            duration_seconds=None,
            cast_count=2,
            premise=THIN_ESCORT,
            premise_signals=None,
            structure_type="4_act",
            preset_total_scenes=50,
            acknowledge_scale_stretch=False,
            arc_manifest=None,
        )
    assert exc.value.status_code == 409
    detail = exc.value.detail
    assert detail["code"] == "SCALE_FEASIBILITY_RISK"
    assert detail["scale_contract"]["padding_risk"] in ("HIGH", "CRITICAL")
    assert detail["scale_contract"]["preset_total_scenes"] == 50

    # Explicit opt-in passes and returns the report for stamping.
    report = _enforce_scale_feasibility(
        total_scenes=200,
        duration_mode="dynamic",
        duration_seconds=None,
        cast_count=2,
        premise=THIN_ESCORT,
        premise_signals=None,
        structure_type="4_act",
        preset_total_scenes=50,
        acknowledge_scale_stretch=True,
        arc_manifest=None,
    )
    assert report.padding_risk == "HIGH"
    assert report.acknowledged_scale_stretch is True


def test_enforce_helper_400_needs_ack_or_manifest_even_when_rich():
    from backend.app.api.v1.scenes import _enforce_scale_feasibility

    kwargs = dict(
        duration_mode="dynamic",
        duration_seconds=None,
        cast_count=8,
        premise=RICH_EPIC,
        premise_signals=None,
        structure_type="4_act",
        preset_total_scenes=None,
    )
    with pytest.raises(HTTPException) as exc:
        _enforce_scale_feasibility(
            total_scenes=400,
            acknowledge_scale_stretch=False,
            arc_manifest=None,
            **kwargs,
        )
    assert exc.value.status_code == 409

    _enforce_scale_feasibility(
        total_scenes=400,
        acknowledge_scale_stretch=False,
        arc_manifest=[{"episode_number": 1, "start_scene": 1, "end_scene": 400}],
        **kwargs,
    )


def test_scale_preflight_endpoint_and_treatment_gate(client, auth_headers):
    create = client.post(
        "/api/v1/projects",
        json={"title": "Scale Gate Film", "settings": {"synopsis": THIN_ESCORT}},
        headers=auth_headers,
    )
    assert create.status_code == 201
    project_id = create.json()["data"]["id"]

    preflight = client.post(
        f"/api/v1/projects/{project_id}/blueprint/scale-preflight",
        json={
            "total_scenes": 200,
            "duration_mode": "dynamic",
            "structure_type": "4_act",
            "premise": THIN_ESCORT,
            "cast_count": 2,
            "preset_total_scenes": 50,
        },
        headers=auth_headers,
    )
    assert preflight.status_code == 200
    data = preflight.json()["data"]
    assert data["padding_risk"] in ("HIGH", "CRITICAL")
    assert data["is_blocked"] is True
    assert data["scale_contract"]["total_scenes"] == 200

    # Treatment entry is gated before any LLM generation.
    blocked = client.post(
        f"/api/v1/projects/{project_id}/blueprint/treatment",
        json={
            "total_scenes": 200,
            "duration_mode": "dynamic",
            "premise": THIN_ESCORT,
            "clear_existing": False,
            "allow_cast_generation": True,
        },
        headers=auth_headers,
    )
    assert blocked.status_code == 409
    # App envelope: {"error": {code, message, scale_contract, ...}}.
    error = blocked.json().get("error") or {}
    assert error.get("code") == "SCALE_FEASIBILITY_RISK"
    assert error["scale_contract"]["padding_risk"] in ("HIGH", "CRITICAL")
    assert error["scale_contract"]["total_scenes"] == 200


# --- anti-looping prompt contract ----------------------------------------------


def test_anti_padding_prompt_block_directives():
    from backend.app.domain.scale_feasibility import (
        build_anti_padding_prompt_block,
        evaluate_scale_feasibility,
    )

    report = evaluate_scale_feasibility(
        200, cast_count=2, premise_signals=THIN_ESCORT
    )
    block = build_anti_padding_prompt_block(report)
    assert "ANTI-PADDING" in block
    assert "distinct narrative delta" in block
    assert "state change" in block
    assert "information reveal" in block
    assert "relationship shift" in block
    assert "consequence" in block
    assert "loop" in block.lower()
    assert "escalating stakes" in block.lower()


def test_screenwriter_scale_block_uses_stored_contract_or_evaluates():
    from backend.app.domain.screenwriter import _build_scale_contract_prompt_block

    block = _build_scale_contract_prompt_block(
        treatment={}, total_scenes=200, cast_names=["A", "B"], premise=THIN_ESCORT
    )
    assert "ANTI-PADDING" in block
    assert "200" in block

    stored = _build_scale_contract_prompt_block(
        treatment={
            "scale_contract": {
                "format_tier": "extended_cut",
                "feasibility_score": 42,
                "padding_risk": "HIGH",
                "estimated_runtime_sec": 1625.0,
            }
        },
        total_scenes=200,
        cast_names=["A", "B"],
        premise=THIN_ESCORT,
    )
    assert "extended_cut" in stored
    assert "42" in stored


# --- cast-lock non-regression ----------------------------------------------------


def test_cast_lock_defaults_unchanged_by_scale_gate():
    from backend.app.api.v1.bible import CharacterGenerateCastRequest
    from backend.app.api.v1.scenes import (
        BlueprintActGenerateRequest,
        BlueprintGenerateRangeRequest,
        BlueprintTreatmentRequest,
    )

    # Stage 1 lock untouched.
    assert CharacterGenerateCastRequest().replace_existing is False
    # Scale opt-in defaults OFF everywhere (never silently acknowledged),
    # while the cast opt-in also stays default-False.
    for req in (
        BlueprintTreatmentRequest(total_scenes=50),
        BlueprintActGenerateRequest(act_number=1, total_scenes=50),
        BlueprintGenerateRangeRequest(start_scene=1, end_scene=2, total_scenes=50),
    ):
        assert req.acknowledge_scale_stretch is False
        assert req.allow_cast_generation is False
        assert req.scale_arc_manifest is None
