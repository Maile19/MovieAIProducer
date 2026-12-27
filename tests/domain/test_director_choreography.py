"""Test-first (Red -> Patch -> Green) tests for Polya AI Director Phases 1 & 3."""

from __future__ import annotations

import pytest

from backend.app.domain.blueprint_presets import resolve_blueprint_contract
from backend.app.domain.director_blueprint import (
    ForensicBlueprintLinter,
    PolyaDirectorBlueprintEngine,
    attach_camera_choreography,
    normalize_camera_choreography,
)
from backend.app.domain.transpiler import LivePromptTranspiler


def _contract():
    return resolve_blueprint_contract(
        preset_id=None,
        total_scenes=50,
        project_style_code="#Style 01",
        db_blueprint={
            "id": "test-bp",
            "slug": "master_screenwriter_blueprint",
            "name": "Test Selected Blueprint",
            "version": "6.1.0",
            "tagline": "test",
            "content": {
                "pillars": {},
                "quality_aspects": [],
                "quality_rubric": {},
                "prompt_block": "TEST SELECTED BLUEPRINT BLOCK",
            },
        },
    )


def test_camera_choreography_backward_compat_and_contract_validation() -> None:
    # Existing fg_bg_layers without camera_choreography remain untouched
    legacy_layers = {"audio_lead_seconds": -1.2, "transition_policy": "J_CUT"}
    out_legacy = attach_camera_choreography(legacy_layers, None)
    assert out_legacy == legacy_layers
    assert "camera_choreography" not in out_legacy

    # Valid camera_choreography normalizes and round-trips inside fg_bg_layers
    norm = normalize_camera_choreography(
        {
            "motivation": "Follow Elowen into the terminal corridor",
            "axis_direction": "l_to_r",
            "start_framing": "WS",
            "end_framing": "MCU",
            "motion_budget": "kinetic",
        }
    )
    assert norm == {
        "motivation": "Follow Elowen into the terminal corridor",
        "axis_direction": "L_TO_R",
        "start_framing": "WS",
        "end_framing": "MCU",
        "motion_budget": "KINETIC",
    }
    enriched = attach_camera_choreography(legacy_layers, norm)
    assert enriched["audio_lead_seconds"] == -1.2
    assert enriched["camera_choreography"] == norm

    with pytest.raises(ValueError):
        normalize_camera_choreography({"axis_direction": "DIAGONAL_UP"})
    with pytest.raises(ValueError):
        normalize_camera_choreography({"motion_budget": "WARP_SPEED"})


def test_linter_flags_contradictory_camera_speed_monotony_and_180_axis_flip() -> None:
    contract = _contract()
    scenes = [
        {
            "scene_number": 1,
            "act_number": 1,
            "duration_target": 8.0,
            "slugline": "INT. CORRIDOR - NIGHT",
            "narrative_goal": "Elowen and Kaelo argue in the corridor.",
        },
        {
            "scene_number": 2,
            "act_number": 1,
            "duration_target": 8.0,
            "slugline": "EXT. RIDGE - NIGHT",
            "narrative_goal": "Gunships pursue across the ridge.",
        },
    ]
    plans = {
        1: [
            {
                "shot_number": 1,
                "duration_seconds": 4.0,
                "camera_code": "#Cam 11",  # OTS
                "lens_code": "#Lens 02",
                "comp_code": "#Comp 01",
                "light_code": "#Light 01",
                "act_code": "#Act 01",
                "speed_code": "#Speed 02",
                "transition_type": "J_CUT",
                "camera_choreography": {"axis_direction": "L_TO_R", "motion_budget": "SUBTLE"},
            },
            {
                "shot_number": 2,
                "duration_seconds": 4.0,
                "camera_code": "#Cam 11",  # OTS flip L_TO_R -> R_TO_L
                "lens_code": "#Lens 02",
                "comp_code": "#Comp 01",
                "light_code": "#Light 01",
                "act_code": "#Act 01",
                "speed_code": "#Speed 02",
                "transition_type": "NONE",
                "camera_choreography": {"axis_direction": "R_TO_L", "motion_budget": "SUBTLE"},
            },
        ],
        2: [
            {
                "shot_number": 1,
                "duration_seconds": 4.0,
                "camera_code": "#Cam 11",  # 3rd consecutive #Cam 11 -> monotony
                "lens_code": "#Lens 02",
                "comp_code": "#Comp 01",
                "light_code": "#Light 01",
                "act_code": "#Act 01",
                "speed_code": "#Speed 02",
                "transition_type": "NONE",
            },
            {
                "shot_number": 2,
                "duration_seconds": 4.0,
                "camera_code": "#Cam 22",  # Whip Pan + Static #Speed 01 -> contradiction
                "lens_code": "#Lens 02",
                "comp_code": "#Comp 01",
                "light_code": "#Light 01",
                "act_code": "#Act 01",
                "speed_code": "#Speed 01",
                "transition_type": "NONE",
            },
        ],
    }

    crit, warns = ForensicBlueprintLinter.lint_director_batch(scenes, plans, contract, act_number=1)
    assert crit == []
    joined = "\n".join(warns).lower()
    assert "contradictory camera/speed" in joined
    assert "monotony" in joined
    assert "180-degree axis" in joined


def test_deterministic_schema_repair_uses_beat_aware_camera_and_speed() -> None:
    contract = _contract()
    scenes = [
        {
            "scene_number": 1,
            "act_number": 1,
            "duration_target": 8.0,
            "slugline": "INT. SANCTUM - NIGHT",
            "narrative_goal": "Elowen and Kaelo whisper a secret confession.",
            "dialogue": "Elowen: We cannot stay here. Kaelo: Then we move at dawn.",
        },
        {
            "scene_number": 2,
            "act_number": 1,
            "duration_target": 8.0,
            "slugline": "EXT. CANYON - NIGHT",
            "narrative_goal": "Elowen sprints through explosions while gunships chase them.",
            "dialogue": "",
        },
    ]
    repaired = PolyaDirectorBlueprintEngine._deterministic_schema_repair(
        scenes,
        raw_plans={},
        contract=contract,
        act_number=1,
        auto_split_shots=True,
        rag_shots=[],
        hooks_by_scene={},
    )
    dialogue_shot = repaired[1][0]
    action_shot = repaired[2][0]

    assert dialogue_shot["camera_code"] in {"#Cam 11", "#Cam 03", "#Cam 04", "#Cam 31", "#Cam 02"}
    assert dialogue_shot["speed_code"] in {"#Speed 01", "#Speed 02", "#Speed 03"}

    assert action_shot["camera_code"] in {"#Cam 18", "#Cam 24", "#Cam 21", "#Cam 25", "#Cam 19"}
    assert action_shot["speed_code"] in {"#Speed 03", "#Speed 04"}


def test_transpile_single_block_vs_timecoded_and_aspect_ratio_parity() -> None:
    segments = [
        {
            "start_sec": 0.0,
            "end_sec": 4.0,
            "action": "Elowen ducks behind the console",
            "camera_motion": "low tracking push",
            "speed_code": "#Speed 04",
        },
        {
            "start_sec": 4.0,
            "end_sec": 8.0,
            "action": "Alarm strobes sweep the chamber",
            "camera_motion": "slow dolly-in",
            "speed_code": "#Speed 03",
        },
    ]
    for ar in ("16:9", "2.39:1"):
        single = LivePromptTranspiler.transpile(
            provider_target="google_flow",
            style_code="#Style 01",
            camera_code="#Cam 18",
            speed_code="#Speed 03",
            aspect_ratio=ar,
            duration_seconds=8.0,
            compile_mode="single_block",
        )
        timecoded = LivePromptTranspiler.transpile(
            provider_target="google_flow",
            style_code="#Style 01",
            camera_code="#Cam 18",
            speed_code="#Speed 03",
            aspect_ratio=ar,
            duration_seconds=8.0,
            compile_mode="timecoded",
            time_segments=segments,
        )
        assert ar in single["positive_prompt"]
        assert ar in timecoded["positive_prompt"]
        assert single["metadata"]["aspect_ratio"] == ar
        assert timecoded["metadata"]["compile_mode"] == "timecoded"
        assert "low tracking push" in timecoded["positive_prompt"]
