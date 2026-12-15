"""Schema v2 time-coded format: lanes, tenths, profiles, fallback, linter."""

import asyncio
from unittest.mock import AsyncMock, patch

from backend.app.domain.blueprint_presets import resolve_blueprint_contract
from backend.app.domain.director_blueprint import ForensicBlueprintLinter
from backend.app.domain.screenwriter import PolyaScreenwriterEngine
from backend.app.domain.time_segments import (
    cumulative_time_segments,
    format_time_range_v2,
)
from backend.app.domain.transpiler import LivePromptTranspiler

SEGS_V2 = [
    {
        "start_sec": 0, "end_sec": 3.3,
        "action": "Ren steps into the rain light",
        "atmosphere": "rain streaks through neon glow",
        "fg_description": "wet rail in near foreground",
        "bg_description": "harbour lights smear behind",
        "camera_motion": "slow tracking push-in",
        "framing": "medium shot, 35mm, shallow depth of field",
        "speed_code": "#Speed 03",
        "ambience": "harbour rain bed, distant gulls",
        "foley": "boots on wet steel",
        "sfx": "chain links clink",
    },
    {
        "start_sec": 3.3, "end_sec": 6.6,
        "action": "Ren stops at the rail and lifts his chin",
        "atmosphere": "wind gusts bend the hanging chains",
        "camera_motion": "gentle arc right",
        "framing": "medium close-up",
        "dialogue": "They smell the breeze already.",
        "dialogue_start_sec": 0.9,
        "dialogue_end_sec": 2.6,
        "continuity_delta": "coat cuff tears at the rail",
    },
    {
        "start_sec": 6.6, "end_sec": 10.0,
        "action": "Ren turns with a slow smile",
        "ambience": "rain bed thins",
        "transition_type": "L_CUT",
    },
]


def _transpile(target, **kw):
    base = dict(
        provider_target=target,
        character_name="Ren",
        character_dna="silver-rimmed glasses",
        wardrobe="charcoal trench coat",
        state_code="#State 04",
        action_description="crosses the catwalk",
        duration_seconds=10.0,
        time_segments=SEGS_V2,
        compile_mode="timecoded",
    )
    base.update(kw)
    return LivePromptTranspiler.transpile(**base)


def test_tenths_formatter():
    assert format_time_range_v2(0, 3.3) == "[00:00.0-00:03.3]"
    assert format_time_range_v2(3.3, 6.6) == "[00:03.3-00:06.6]"
    assert format_time_range_v2(0, 10) == "[00:00.0-00:10.0]"


def test_v2_lanes_rendered_in_fixed_order_with_continuity_header():
    res = _transpile("veo")
    pos = res["positive_prompt"]
    assert "[00:00.0-00:03.3] VISUAL:" in pos
    assert "ATMOS:" in pos
    assert "rain streaks through neon glow" in pos
    assert "wet rail in near foreground" in pos
    assert "harbour lights smear behind" in pos
    assert "CAMERA:" in pos
    assert "slow tracking push-in" in pos
    assert "medium shot, 35mm, shallow depth of field" in pos
    assert "AUDIO:" in pos
    assert "boots on wet steel" in pos
    assert "chain links clink" in pos
    assert 'dialogue "They smell the breeze already." @00:04.2-00:05.9' in pos
    assert "CONTINUITY_DELTA: coat cuff tears at the rail" in pos
    assert pos.rstrip().endswith("TRANSITION: L_CUT.") or "TRANSITION: L_CUT" in pos
    assert pos.index("VISUAL:") < pos.index("ATMOS:") < pos.index("CAMERA:") < pos.index("AUDIO:")
    assert "CONTINUITY:" in pos and pos.index("CONTINUITY:") < pos.index("[00:00.0")
    assert pos.count("silver-rimmed glasses") == 1
    assert res["metadata"]["format_version"] == 2
    assert res["metadata"]["segment_syntax"]["timestamp_style"] == "bracket_tenths"


def test_v2_runway_uses_parenthesized_tenths():
    res = _transpile("runway")
    pos = res["positive_prompt"]
    assert "(00:00.0-00:03.3)" in pos
    assert "[00:00" not in pos
    assert res["metadata"]["segment_syntax"]["timestamp_style"] == "paren_tenths"


def test_v2_sora_uses_timeline_prose_intro():
    res = _transpile("sora")
    pos = res["positive_prompt"]
    assert "Timeline:" in pos
    assert "[00:00.0-00:03.3]" in pos


def test_v2_still_engine_has_no_timestamps_but_keeps_lanes():
    res = _transpile("flux")
    pos = res["positive_prompt"]
    assert "[00:" not in pos
    assert "00:00.0" not in pos
    assert "VISUAL:" in pos
    assert "Ren steps into the rain light" in pos


def test_v2_legacy_segment_without_new_fields_still_renders():
    res = _transpile(
        "veo",
        time_segments=[{"start_sec": 0, "end_sec": 10, "action": "walks", "dialogue": "Hi there."}],
    )
    pos = res["positive_prompt"]
    assert "[00:00.0-00:10.0] VISUAL: walks" in pos
    assert 'dialogue "Hi there."' in pos
    assert "ATMOS:" not in pos


def test_shot_level_fg_bg_and_camera_fill_segment_lanes():
    res = _transpile(
        "veo",
        time_segments=[{"start_sec": 0, "end_sec": 10, "action": "walks the pier"}],
        fg_description="wet rail in near foreground",
        bg_description="harbour lights smear behind",
        camera_code="#Cam 07",
    )
    pos = res["positive_prompt"]
    assert "ATMOS: foreground: wet rail in near foreground; background: harbour lights smear behind" in pos
    assert "CAMERA:" in pos and "(#Cam 07)" in pos


def test_cumulative_fallback_never_uses_dialogue_as_action():
    shots = [{
        "shot_number": 1,
        "duration_seconds": 5.0,
        "dialogue": "They smell the breeze already.",
        "fg_bg_layers": {
            "foreground_description": "rain streaks near camera",
            "background_description": "harbour lights behind",
        },
    }]
    out = cumulative_time_segments(shots)
    assert out[0].action != "They smell the breeze already."
    assert out[0].dialogue == "They smell the breeze already."
    assert out[0].fg_description == "rain streaks near camera"
    assert out[0].bg_description == "harbour lights behind"


def _contract():
    return resolve_blueprint_contract(
        preset_id="mythic_freytag_saga",
        total_scenes=50,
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
                "act_mandates": {"1": "m1", "2": "m2", "3": "m3", "4": "m4"},
            },
            "evaluation_srt_refs": [],
            "readiness_status": "siap_pakai",
            "is_active": True,
        },
    )


def _lint_shot(**over):
    shot = {
        "shot_number": 1, "duration_seconds": 5.0, "camera_code": "#Cam 04",
        "lens_code": "#Lens 02", "comp_code": "#Comp 01", "light_code": "#Light 03",
        "act_code": "#Act 01", "speed_code": "#Speed 03", "dialogue": "",
        "transition_type": "J_CUT",
    }
    shot.update(over)
    return shot


def _lint(segs):
    return ForensicBlueprintLinter.lint_director_batch(
        [{"scene_number": 1, "duration_target": 5.0}],
        {1: [_lint_shot(time_segments=segs)]},
        _contract(), act_number=1,
    )


def test_linter_warns_empty_visual_action_non_blocking():
    crit, warn = _lint([{"start_sec": 0, "end_sec": 5, "action": ""}])
    assert crit == []
    assert any("empty visual" in w for w in warn)


def test_linter_warns_dialogue_subwindow_out_of_bounds():
    crit, warn = _lint([{
        "start_sec": 0, "end_sec": 5, "action": "enter",
        "dialogue": "Hi there.", "dialogue_start_sec": 4.5, "dialogue_end_sec": 6.0,
    }])
    assert crit == []
    assert any("dialogue window" in w and "outside" in w for w in warn)


def test_linter_wps_uses_dialogue_subwindow_duration():
    words = " ".join(f"w{i}" for i in range(12))
    crit, warn = _lint([{
        "start_sec": 0, "end_sec": 5, "action": "enter", "dialogue": words,
        "dialogue_start_sec": 1.0, "dialogue_end_sec": 3.0,
    }])
    assert crit == []
    assert any("segment" in w and "spoken" in w for w in warn)


def test_screenwriter_fallback_action_is_not_dialogue():
    engine = PolyaScreenwriterEngine()
    with patch.object(engine, "_call_llm", new=AsyncMock(return_value=None)):
        planned = asyncio.run(engine.plan_scene_shot_split(
            scene_number=7, slugline="INT. STUDIO - NIGHT",
            narrative_goal="Hero crosses the room and stops.",
            dialogue="Hello there, wait for me now.",
            target_duration=10.0, coverage_style="classic_coverage",
            style_code="#Style 01", act_number=1,
        ))
    for shot in planned:
        assert shot["time_segments"]
        for seg in shot["time_segments"]:
            assert seg["action"] != shot["dialogue"]
