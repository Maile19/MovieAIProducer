"""Phase 1: DB prompt_block must reach LLM prompt builders (two-tier digest)."""

from __future__ import annotations

from types import SimpleNamespace

import pytest

from backend.app.domain.master_screenwriter_blueprint import (
    blueprint_prompt_block_from_manifest,
    compact_blueprint_digest,
)
from backend.app.domain.screenwriter import (
    build_blueprint_craft_block,
    evaluate_master_blueprint_quality,
)


def _contract(manifest):
    return SimpleNamespace(
        blueprint_manifest=manifest,
        screenwriter_config=SimpleNamespace(
            theme_statement="Theme X",
            want_vs_need="Want Y",
            fair_play_twist_plan="Twist Z",
            micro_fluctuation_plan="Micro M",
        ),
        transition_rules=SimpleNamespace(recurring_motif_mandate="Motif R"),
    )


def test_craft_block_uses_db_prompt_block_over_static():
    block = build_blueprint_craft_block(
        _contract({"prompt_block": "DB EDITED BLOCK UNIQUE MARKER"})
    )
    assert "DB EDITED BLOCK UNIQUE MARKER" in block
    assert "Conflict scale directive" in block
    assert "Theme statement: Theme X" in block


def test_craft_block_refuses_without_selected_blueprint():
    with pytest.raises(ValueError, match="No selected screenwriter blueprint"):
        build_blueprint_craft_block(_contract(None))


def test_craft_block_full_returns_verbatim_db_block():
    long_block = "HDR UNIQUE\n" + ("Sentence number two. " * 500)
    block = build_blueprint_craft_block(
        _contract({"prompt_block": long_block}), full=True
    )
    assert long_block.strip() in block


def test_digest_caps_long_block_within_budget():
    long_block = "HDR UNIQUE\n" + "".join(
        f"{i}. Section {i} heading\nBody sentence {i} explains the rule in detail.\n"
        for i in range(1, 60)
    )
    digest = compact_blueprint_digest(long_block, max_chars=1500)
    assert len(digest) <= 1900
    assert "HDR UNIQUE" in digest
    assert "Section 1" in digest


def test_manifest_helper_refuses_without_selection():
    with pytest.raises(ValueError, match="No selected screenwriter blueprint"):
        blueprint_prompt_block_from_manifest(None)
    with pytest.raises(ValueError, match="No selected screenwriter blueprint"):
        blueprint_prompt_block_from_manifest({})


def test_pacing_metrics_respect_blueprint_wps():
    from backend.app.domain.screenwriter import PolyaScreenwriterEngine

    text = " ".join(["word"] * 21)
    default = PolyaScreenwriterEngine._compute_dialogue_pacing_metrics(text, 10.0)
    assert default["max_allowed_words"] == 28
    assert default["passes_duration_limit"] is True

    tight = PolyaScreenwriterEngine._compute_dialogue_pacing_metrics(text, 10.0, wps=2.0)
    assert tight["max_allowed_words"] == 20
    assert tight["passes_duration_limit"] is False
    assert tight["estimated_duration_seconds"] == 10.5


def test_pacing_metrics_nonverbal_lock_and_sfx_alternatives():
    from backend.app.domain.screenwriter import PolyaScreenwriterEngine

    engine = PolyaScreenwriterEngine.__new__(PolyaScreenwriterEngine)
    metrics = PolyaScreenwriterEngine._compute_dialogue_pacing_metrics(
        "hello there world", 10.0, spoken_dialogue_allowed=False
    )
    assert metrics["max_allowed_words"] == 0
    assert metrics["passes_duration_limit"] is False

    alts = engine._finalize_dialogue_alternatives(
        None,
        dialogue_text="hello there world",
        max_seconds=10.0,
        style_family="dramatic",
        spoken_dialogue_allowed=False,
    )
    assert alts and all(alt["dialogue"].startswith("[SFX:") for alt in alts)


def test_audio_prosody_clamped_to_blueprint_envelope():
    from backend.app.domain.audio_script import _derive_prosody

    urgent = _derive_prosody("clipped urgent voice", "tense", "HARD_CUT", dialogue_calibration={"wps_max": 2.0})
    assert urgent["speaking_rate_wps"] <= 2.0
    slow = _derive_prosody("slow measured voice", "calm", "HARD_CUT", dialogue_calibration={"wps_min": 2.6})
    assert slow["speaking_rate_wps"] >= 2.6
    default = _derive_prosody("clipped urgent voice", "tense", "HARD_CUT")
    assert default["speaking_rate_wps"] == 3.0


def test_manifest_helper_default_returns_verbatim_long_block():
    long_block = "HDR UNIQUE\n" + "".join(
        f"{i}. Section {i} heading\nBody sentence {i} explains the rule in detail.\n"
        for i in range(1, 60)
    )
    assert blueprint_prompt_block_from_manifest({"prompt_block": long_block}) == long_block


def test_craft_block_default_uses_phase_profile_within_budget():
    # Recovery Phase 3 contract: the default production path sends the
    # budgeted phase profile, not the verbatim block. Explicit full=True
    # (test above) remains the verbatim path.
    long_block = "HDR UNIQUE\n" + "".join(
        f"{i}. Section {i} heading\nBody sentence {i} explains the rule in detail.\n"
        for i in range(1, 300)
    )
    block = build_blueprint_craft_block(_contract({"prompt_block": long_block}))
    assert "HDR UNIQUE" in block
    assert long_block.strip() not in block
    assert len(block) < len(long_block)


def test_manifest_helper_refuses_selected_manifest_without_block():
    with pytest.raises(ValueError, match="refusing static fallback"):
        blueprint_prompt_block_from_manifest({"pillars": {"a": {"directives": ["x"]}}})
    with pytest.raises(ValueError, match="refusing static fallback"):
        blueprint_prompt_block_from_manifest({"prompt_block": "   "})


def test_craft_block_refuses_selected_manifest_without_block():
    with pytest.raises(ValueError, match="refusing static fallback"):
        build_blueprint_craft_block(_contract({"quality_aspects": ["x"]}))


def test_quality_evaluator_prefers_manifest_aspects_and_rubric():
    contract = _contract(
        {
            "quality_aspects": ["cold_open_impact", "custom_aspect"],
            "quality_rubric": {"cold_open_impact": "RB1", "custom_aspect": "RB2"},
        }
    )
    result = evaluate_master_blueprint_quality({}, contract)
    assert set(result["aspects"]) == {"cold_open_impact", "custom_aspect"}
    assert result["rubric"]["custom_aspect"] == "RB2"
