"""Phase 4 hardening: per-provider segment syntax hooks + edge contracts."""

import asyncio
from unittest.mock import AsyncMock, patch

import pytest

from backend.app.domain.transpiler import LivePromptTranspiler
from backend.app.domain.video_prompt_compiler import compile_scene_video_payload

SEGS_10 = [
    {"start_sec": 0, "end_sec": 3, "action": "enter"},
    {"start_sec": 3, "end_sec": 10, "action": "cross"},
]
SEGS_7 = [
    {"start_sec": 0, "end_sec": 3, "action": "enter"},
    {"start_sec": 3, "end_sec": 7, "action": "cross"},
]


def _transpile(target, **kw):
    base = dict(
        provider_target=target,
        character_name="Ren",
        character_dna="silver-rimmed glasses",
        action_description="walks",
        env_dna="harbor",
    )
    base.update(kw)
    return LivePromptTranspiler.transpile(**base)


# --- syntax profile hook -------------------------------------------------------


def test_default_profile_preserves_bracket_format_and_reports_it():
    res = _transpile("veo", time_segments=SEGS_10, compile_mode="timecoded", duration_seconds=10.0)
    assert "[00:00.0-00:03.0]" in res["positive_prompt"]
    assert res["metadata"]["segment_syntax"] == {
        "timestamp_style": "bracket_tenths",
        "joiner": ". ",
        "intro": "",
    }
    assert res["metadata"]["format_version"] == 2


def test_syntax_override_changes_only_the_target_engine():
    overrides = {"veo": {"timestamp_style": "paren_tenths"}}
    veo = _transpile(
        "veo", time_segments=SEGS_10, compile_mode="timecoded",
        duration_seconds=10.0, segment_syntax_overrides=overrides,
    )
    assert "(00:00.0-00:03.0)" in veo["positive_prompt"]
    assert "[00:" not in veo["positive_prompt"]
    assert veo["metadata"]["segment_syntax"]["timestamp_style"] == "paren_tenths"

    kling = _transpile(
        "kling", time_segments=SEGS_10, compile_mode="timecoded",
        duration_seconds=10.0, segment_syntax_overrides=overrides,
    )
    assert "[00:00.0-00:03.0]" in kling["positive_prompt"]


def test_syntax_override_intro_and_joiner():
    res = _transpile(
        "veo", time_segments=SEGS_10, compile_mode="timecoded", duration_seconds=10.0,
        segment_syntax_overrides={"veo": {"intro": "Timeline:", "joiner": " | "}},
    )
    assert "Timeline: [00:00.0-00:03.0]" in res["positive_prompt"]
    assert " | [00:03.0-00:10.0]" in res["positive_prompt"]


def test_rag_compiled_engines_still_no_timestamps_video_engines_have():
    mock_dir = {"shots": [{"shot_id": "d1", "positive_prompt": "Wet asphalt reflections"}]}
    mock_sw = {
        "writing_directives": {"action_beat_grammar": "Lean tension"},
        "items": [],
        "style_family": "photorealistic",
    }
    with (
        patch("backend.app.domain.transpiler.DirectorRAGClient.retrieve",
              new=AsyncMock(return_value=mock_dir)),
        patch("backend.app.domain.transpiler.ScreenwriterRAGClient.retrieve_scene_craft",
              new=AsyncMock(return_value=mock_sw)),
    ):
        res = asyncio.run(
            LivePromptTranspiler.transpile_with_rag(
                provider_target="veo",
                character_name="Ren",
                character_dna="silver-rimmed glasses",
                action_description="walks",
                duration_seconds=10.0,
                time_segments=SEGS_10,
                compile_mode="timecoded",
            )
        )
    engines = res["compiled_engines"]
    for still in ("flux", "sd35", "comfyui"):
        assert "[00:" not in engines[still]["positive_prompt"], still
    for video in ("veo", "google_flow", "kling", "seedance", "runway", "sora"):
        if video == "runway":
            assert "(00:00.0-00:03.0)" in engines[video]["positive_prompt"], video
        else:
            assert "[00:00.0-00:03.0]" in engines[video]["positive_prompt"], video


# --- edge contracts ------------------------------------------------------------


def test_invalid_compile_mode_falls_back_to_single_block():
    res = _transpile(
        "veo", time_segments=SEGS_10, compile_mode="banana", duration_seconds=10.0
    )
    assert res["metadata"]["compile_mode"] == "single_block"
    assert "[00:" not in res["positive_prompt"]


def test_empty_segments_timecoded_falls_back_to_single_block():
    res = _transpile(
        "veo", time_segments=[], compile_mode="timecoded", duration_seconds=10.0
    )
    assert res["metadata"]["compile_mode"] == "single_block"
    assert res["metadata"]["segment_count"] == 0


def test_malformed_segments_raise_value_error_in_domain():
    bad = [
        {"start_sec": 0, "end_sec": 3, "action": "a"},
        {"start_sec": 4, "end_sec": 10, "action": "b"},
    ]
    with pytest.raises(ValueError):
        _transpile("veo", time_segments=bad, compile_mode="timecoded", duration_seconds=10.0)


def test_duration_none_derives_engine_duration_from_last_segment_end():
    res = _transpile("veo", time_segments=SEGS_7, compile_mode="timecoded")
    assert "[00:03.0-00:07.0]" in res["positive_prompt"]
    assert res["metadata"]["engine_params"]["duration_seconds"] == 7.0


# --- video_prompt_compiler profiles + fallbacks ---------------------------------


def test_video_payload_malformed_stored_segments_fall_back_to_shot_line():
    job = {
        "engine": "magi_2", "provider_key": "sand_ai", "prompt": "fallback",
        "shots": [{
            "shot_number": 1, "duration_seconds": 5.0, "action": "walk in",
            "image_url": "img1",
            "fg_bg_layers": {"time_segments": [
                {"start_sec": 0, "end_sec": 2, "action": "a"},
                {"start_sec": 4, "end_sec": 5, "action": "b"},
            ]},
        }],
    }
    payload = compile_scene_video_payload(job, {})
    assert "Shot 1 (0-5s): walk in" in payload["prompt"]


def test_video_payload_syntax_override_bracket_range():
    job = {
        "engine": "magi_2", "provider_key": "sand_ai", "prompt": "fallback",
        "shots": [{"shot_number": 1, "duration_seconds": 5.0, "action": "walk in", "image_url": "i1"}],
    }
    payload = compile_scene_video_payload(
        job, {}, syntax_overrides={"magi_2": {"range_style": "bracket_mmss"}}
    )
    assert "Shot 1 [00:00-00:05]: walk in" in payload["prompt"]
    assert "(0-5s)" not in payload["prompt"]


def test_video_payload_empty_shots_uses_legacy_fallback_prompt():
    job = {"engine": "magi_2", "provider_key": "sand_ai", "prompt": "only prompt"}
    payload = compile_scene_video_payload(
        job, {"shot1_image_url": "i1", "shot2_image_url": "i2", "shot3_image_url": "i3"}
    )
    assert payload["prompt"] == "only prompt"
    assert payload["start_frame"] == "i1"
    assert payload["mid_frame"] == "i2"
    assert payload["end_frame"] == "i3"
