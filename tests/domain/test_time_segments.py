"""Phase 0/1 time-coded breakdown: TimeSegment, transpiler, video payload."""

import asyncio
from unittest.mock import AsyncMock, patch

import pytest

from backend.app.domain.time_segments import (
    cumulative_time_segments,
    format_time_range,
    normalize_time_segments,
)
from backend.app.domain.transpiler import LivePromptTranspiler
from backend.app.domain.video_prompt_compiler import compile_scene_video_payload


def _segs(*ranges, **extra):
    return [{"start_sec": s, "end_sec": e, "action": f"beat {s}-{e}", **extra} for s, e in ranges]


# --- normalize_time_segments -------------------------------------------------


def test_normalize_repairs_last_segment_rounding_within_tolerance():
    out = normalize_time_segments(_segs((0, 3.3), (3.3, 6.6), (6.6, 9.9)), 10.0)
    assert [s.start_sec for s in out] == [0.0, 3.3, 6.6]
    assert out[-1].end_sec == 10.0


def test_normalize_rejects_gap():
    with pytest.raises(ValueError, match="contiguous|gap"):
        normalize_time_segments(_segs((0, 3), (4, 10)), 10.0)


def test_normalize_rejects_segment_below_minimum():
    with pytest.raises(ValueError, match="minimum|1\\.0"):
        normalize_time_segments(_segs((0, 0.5), (0.5, 10)), 10.0)


def test_normalize_rejects_end_mismatch_beyond_tolerance():
    with pytest.raises(ValueError, match="duration"):
        normalize_time_segments(_segs((0, 3), (3, 8)), 10.0)


def test_normalize_rejects_nonzero_start():
    with pytest.raises(ValueError, match="start"):
        normalize_time_segments(_segs((1, 10)), 10.0)


def test_normalize_empty_returns_empty():
    assert normalize_time_segments([], 10.0) == []
    assert normalize_time_segments(None, 10.0) == []


def test_camera_lock_standard_strips_angle_and_lens_only():
    raw = _segs(
        (0, 10),
        camera_code="#Cam 18",
        lens_code="#Lens 04",
        comp_code="#Comp 04",
        light_code="#Light 06",
        act_code="#Act 07",
        speed_code="#Speed 05",
        camera_motion="slow dolly push",
    )
    out = normalize_time_segments(raw, 10.0, is_oner=False)
    assert out[0].camera_code is None
    assert out[0].lens_code is None
    assert out[0].comp_code is None
    assert out[0].light_code is None
    assert out[0].act_code is None
    assert out[0].speed_code == "#Speed 05"
    assert out[0].camera_motion == "slow dolly push"


def test_camera_lock_oner_keeps_angle_and_lens():
    raw = _segs((0, 10), camera_code="#Cam 18", lens_code="#Lens 04")
    out = normalize_time_segments(raw, 10.0, is_oner=True)
    assert out[0].camera_code == "#Cam 18"
    assert out[0].lens_code == "#Lens 04"


def test_cumulative_segments_shift_stored_segments_by_shot_offset():
    shots = [
        {
            "shot_number": 1,
            "duration_seconds": 5.0,
            "fg_bg_layers": {"prompt_override": "establishing walk-in"},
        },
        {
            "shot_number": 2,
            "duration_seconds": 5.0,
            "fg_bg_layers": {
                "time_segments": [
                    {"start_sec": 0, "end_sec": 2, "action": "turn"},
                    {"start_sec": 2, "end_sec": 5, "action": "recoil"},
                ]
            },
        },
    ]
    out = cumulative_time_segments(shots)
    assert [(s.start_sec, s.end_sec) for s in out] == [(0.0, 5.0), (5.0, 7.0), (7.0, 10.0)]
    assert out[0].action == "establishing walk-in"
    assert out[1].shot_number == 2


def test_format_time_range():
    assert format_time_range(0, 3) == "[00:00-00:03]"
    assert format_time_range(65, 75) == "[01:05-01:15]"


# --- LivePromptTranspiler ----------------------------------------------------


def _transpile(target, **kw):
    base = dict(
        provider_target=target,
        style_code="#Style 01",
        camera_code="#Cam 07",
        lens_code="#Lens 02",
        character_name="Ren",
        character_dna="silver-rimmed glasses, scar on left cheek",
        wardrobe="charcoal trench coat",
        state_code="#State 02",
        action_description="walks the catwalk",
        env_dna="rainy harbor",
        duration_seconds=10.0,
    )
    base.update(kw)
    return LivePromptTranspiler.transpile(**base)


SEGS = [
    {"start_sec": 0, "end_sec": 3, "action": "enters frame left"},
    {"start_sec": 3, "end_sec": 10, "action": "crosses to the rail and stops"},
]


def test_single_block_is_default_without_timestamps():
    res = _transpile("veo", time_segments=SEGS)
    assert "[00:" not in res["positive_prompt"]
    assert res["metadata"]["compile_mode"] == "single_block"


def test_timecoded_veo_has_timestamps_and_dna_once():
    res = _transpile("veo", time_segments=SEGS, compile_mode="timecoded")
    pos = res["positive_prompt"]
    assert "[00:00.0-00:03.0]" in pos
    assert "[00:03.0-00:10.0]" in pos
    assert "enters frame left" in pos
    assert pos.count("silver-rimmed glasses") == 1
    assert res["metadata"]["segment_count"] == 2
    assert res["metadata"]["compile_mode"] == "timecoded"


@pytest.mark.parametrize("target", ["kling", "seedance", "runway", "sora", "google_flow"])
def test_timecoded_video_engines_have_timestamps(target):
    res = _transpile(target, time_segments=SEGS, compile_mode="timecoded")
    if target == "runway":
        assert "(00:00.0-00:03.0)" in res["positive_prompt"]
        assert "[00:" not in res["positive_prompt"]
    else:
        assert "[00:00.0-00:03.0]" in res["positive_prompt"]
    if target == "sora":
        assert "Timeline:" in res["positive_prompt"]


def test_timecoded_9router_has_timestamps_per_spec():
    res = _transpile("9router", time_segments=SEGS, compile_mode="timecoded")
    assert "[00:00.0-00:03.0]" in res["positive_prompt"]


@pytest.mark.parametrize("target", ["flux", "sd35", "comfyui"])
def test_timecoded_still_engines_have_no_timestamps(target):
    res = _transpile(target, time_segments=SEGS, compile_mode="timecoded")
    pos = res["positive_prompt"]
    assert "[00:" not in pos
    assert "enters frame left" in pos
    assert pos.count("silver-rimmed glasses") == 1


def test_timecoded_standard_shot_locks_segment_camera_but_oner_keeps_it():
    seg = [{**SEGS[0], "camera_code": "#Cam 18", "speed_code": "#Speed 05"}, SEGS[1]]
    std = _transpile("veo", time_segments=seg, compile_mode="timecoded")
    assert "Tracking Shot" not in std["positive_prompt"]
    assert std["metadata"]["time_segments"][0]["camera_code"] is None

    oner = _transpile("veo", time_segments=seg, compile_mode="timecoded", is_oner=True)
    assert "Tracking Shot" in oner["positive_prompt"]
    assert oner["metadata"]["time_segments"][0]["camera_code"] == "#Cam 18"


def test_transpile_with_rag_footer_once_per_prompt():
    mock_dir = {
        "director_context": "",
        "grammars": [],
        "shots": [{"shot_id": "d1", "positive_prompt": "Wet asphalt reflections"}],
    }
    mock_sw = {
        "writing_directives": {"action_beat_grammar": "Lean silhouette tension"},
        "items": [{"subtext_visual_cue": "Knuckles whitening"}],
        "style_family": "photorealistic",
    }
    with (
        patch(
            "backend.app.domain.transpiler.DirectorRAGClient.retrieve",
            new=AsyncMock(return_value=mock_dir),
        ),
        patch(
            "backend.app.domain.transpiler.ScreenwriterRAGClient.retrieve_scene_craft",
            new=AsyncMock(return_value=mock_sw),
        ),
    ):
        res = asyncio.run(
            LivePromptTranspiler.transpile_with_rag(
                provider_target="veo",
                character_name="Ren",
                character_dna="silver-rimmed glasses",
                action_description="walks",
                duration_seconds=10.0,
                time_segments=SEGS,
                compile_mode="timecoded",
            )
        )
    assert res["positive_prompt"].count("Wet asphalt reflections") == 1
    assert res["positive_prompt"].count("silver-rimmed glasses") == 1
    veo = res["compiled_engines"]["veo"]["positive_prompt"]
    assert veo.count("Wet asphalt reflections") == 1
    assert "[00:00.0-00:03.0]" in veo
    flux = res["compiled_engines"]["flux"]["positive_prompt"]
    assert "[00:" not in flux


# --- compile_scene_video_payload --------------------------------------------


def _job(shots):
    return {"engine": "magi_2", "provider_key": "sand_ai", "prompt": "fallback", "shots": shots}


def test_video_payload_uses_actual_shot_durations_not_hardcoded_ranges():
    shots = [
        {"shot_number": 1, "duration_seconds": 5.0, "action": "walk in", "image_url": "img1"},
        {"shot_number": 2, "duration_seconds": 5.0, "action": "turn", "image_url": "img2"},
    ]
    payload = compile_scene_video_payload(_job(shots), {})
    assert "Shot 1 (0-5s): walk in" in payload["prompt"]
    assert "Shot 2 (5-10s): turn" in payload["prompt"]
    assert "0-3s" not in payload["prompt"]
    assert payload["start_frame"] == "img1"
    assert payload["end_frame"] == "img2"


def test_video_payload_supports_more_than_three_shots():
    shots = [
        {"shot_number": i, "duration_seconds": 2.5, "action": f"a{i}", "image_url": f"img{i}"}
        for i in range(1, 5)
    ]
    payload = compile_scene_video_payload(_job(shots), {})
    assert "Shot 4 (7.5-10s): a4" in payload["prompt"]
    assert payload["start_frame"] == "img1"
    assert payload["end_frame"] == "img4"
    assert payload["mid_frame"] == "img3"


def test_video_payload_legacy_shot_action_keys_still_work():
    job = {
        "engine": "magi_2",
        "provider_key": "sand_ai",
        "prompt": "fallback",
        "shot1_action": "A",
        "shot2_action": "B",
        "shot3_action": "C",
        "shot_durations": [4.0, 3.0, 3.0],
    }
    payload = compile_scene_video_payload(
        job,
        {"shot1_image_url": "i1", "shot2_image_url": "i2", "shot3_image_url": "i3"},
    )
    assert "Shot 1 (0-4s): A" in payload["prompt"]
    assert "Shot 3 (7-10s): C" in payload["prompt"]
    assert payload["mid_frame"] == "i2"
