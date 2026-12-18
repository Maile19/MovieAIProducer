"""Blueprint QC gate: treatment + act scenes scored vs the selected blueprint.

Below BLUEPRINT_QC_MIN_SCORE the engine regenerates once with rubric
feedback, then blocks (RuntimeError) instead of returning non-compliant
output. Blueprints without quality aspects skip the gate entirely.
"""

import asyncio
from unittest.mock import AsyncMock, patch

import pytest

from backend.app.domain.blueprint_presets import resolve_blueprint_contract
from backend.app.domain.screenwriter import (
    PolyaScreenwriterEngine,
    evaluate_master_blueprint_quality,
)

ASPECTS = [
    "cold_open_impact",
    "plant_and_payoff_integrity",
    "theme_duality_subtext",
    "fair_play_twist",
    "micro_fluctuation",
    "climax_convergence",
]

RICH_GOAL = (
    "Cold open plant anchor motif; want vs need subtext theme"
)
RICH_BEAT = (
    "fair play twist clue; comic irony release; intimacy complication; "
    "payoff echo; active choice sacrifice converges"
)


def _contract(*, aspects=ASPECTS):
    return resolve_blueprint_contract(
        total_scenes=12,
        db_blueprint={
            "id": "test-bp",
            "slug": "master_screenwriter_blueprint",
            "name": "Test Selected Blueprint",
            "version": "6.1.0",
            "tagline": "test",
            "content": {
                "pillars": {},
                "quality_aspects": aspects,
                "quality_rubric": {a: f"rubric:{a}" for a in ASPECTS},
                "prompt_block": "SELECTED BLUEPRINT MARKER",
                "act_mandates": {"1": "m1", "2": "m2", "3": "m3", "4": "m4"},
            },
            "evaluation_srt_refs": [],
            "readiness_status": "siap_pakai",
            "is_active": True,
        },
    )


def _rich_treatment():
    return {
        "title": "QC Film",
        "logline": "A courier plants an anchor motif that pays off.",
        "theme": "Want vs need and subtext theme",
        "dramatic_premise": "Cold open anchor motif plant pays off by active choice sacrifice.",
        "want_vs_need": "Protagonist WANT vs NEED subtext theme",
        "fair_play_twist_plan": "Fair twist clue revelation pattern interrupt",
        "micro_fluctuation_plan": "Comic irony intimacy complication release rhythm",
        "plant_and_payoff_map": [
            {"plant": "brass key anchor motif", "payoff": "echo payoff converges", "payoff_scene": 12}
        ],
        "acts": [
            {
                "act_number": i,
                "act_title": f"Act {i}",
                "dramatic_goal": RICH_GOAL,
                "key_beat": RICH_BEAT,
            }
            for i in range(1, 5)
        ],
    }


def _poor_treatment():
    return {
        "title": "Poor Film",
        "acts": [
            {
                "act_number": i,
                "act_title": f"Act {i}",
                "dramatic_goal": "People walk around town.",
                "key_beat": "Nothing much happens.",
            }
            for i in range(1, 5)
        ],
    }


def test_treatment_qc_retry_then_pass():
    engine = PolyaScreenwriterEngine()
    mock = AsyncMock(side_effect=[_poor_treatment(), _rich_treatment()])
    with patch.object(engine, "_call_llm", new=mock):
        result = asyncio.run(
            engine.generate_master_treatment(
                project_context={
                    "title": "QC Film",
                    "genre_tone": "Drama",
                    "synopsis": "A courier story.",
                },
                blueprint_contract=_contract(),
            )
        )
    assert mock.call_count == 2
    assert result["blueprint_quality"]["score"] == 100
    second_prompt = mock.call_args_list[1][0][0][1]["content"]
    assert "BLUEPRINT QC FAILED" in second_prompt
    assert "cold_open_impact" in second_prompt


def test_treatment_qc_blocks_after_retry():
    engine = PolyaScreenwriterEngine()
    mock = AsyncMock(side_effect=[_poor_treatment(), _poor_treatment()])
    with patch.object(engine, "_call_llm", new=mock), pytest.raises(
        RuntimeError, match="quality gate"
    ):
        asyncio.run(
            engine.generate_master_treatment(
                project_context={
                    "title": "QC Film",
                    "genre_tone": "Drama",
                    "synopsis": "A courier story.",
                },
                blueprint_contract=_contract(),
            )
        )
    assert mock.call_count == 2


def test_treatment_qc_skipped_without_aspects():
    engine = PolyaScreenwriterEngine()
    mock = AsyncMock(return_value=_poor_treatment())
    with patch.object(engine, "_call_llm", new=mock):
        result = asyncio.run(
            engine.generate_master_treatment(
                project_context={
                    "title": "QC Film",
                    "genre_tone": "Drama",
                    "synopsis": "A courier story.",
                },
                blueprint_contract=_contract(aspects=[]),
            )
        )
    assert mock.call_count == 1
    assert result["blueprint_quality"]["aspects"] == {}
RICH_SCENE_GOAL = (
    "Hero plants the anchor motif, wants truth but needs mercy; "
    "fair twist clue revelation, comic irony and intimacy complication release, "
    "active choice sacrifice payoff echo converges"
)


def _scenes_payload(goal: str, dialogue: str):
    # Recovery Phase 6 fixture repair: every scene carries its own distinct
    # turn and line, because the Dramatic Integrity Engine now (correctly)
    # penalises verbatim-repeated goals/dialogue across scenes.
    turns = [
        "at the flooded gatehouse where guards argue over drowned ledgers",
        "inside silent archives beneath marble stairwells dusted hypothetically",
        "across a collapsing rope bridge above frozen ravine winds tonight",
    ]
    return {
        "act_number": 1,
        "act_title": "Setup",
        "act_summary": "Summary",
        "scenes": [
            {
                "scene_number": i,
                "slugline": f"EXT. PLACE {i} - DAY",
                "narrative_goal": f"{turns[i - 1].capitalize()} the hero acts: {goal}",
                "primary_character": "Hero",
                "dialogue": f"{dialogue} (beat {i})",
                "duration_seconds": 10.0,
            }
            for i in range(1, 4)
        ],
    }


_TREATMENT_1 = {
    "acts": [
        {
            "act_number": 1,
            "start_scene": 1,
            "end_scene": 3,
            "dramatic_goal": "Setup",
            "key_beat": "Plant anchor",
        }
    ]
}


def test_act_qc_retry_then_pass():
    engine = PolyaScreenwriterEngine()
    mock = AsyncMock(
        side_effect=[
            _scenes_payload("People walk around town", "Nice weather today."),
            _scenes_payload(RICH_SCENE_GOAL, "Rich compliant dialogue."),
        ]
    )
    with patch.object(engine, "_call_llm", new=mock):
        result = asyncio.run(
            engine.generate_act_scenes(
                act_number=1,
                total_scenes=12,
                treatment=_TREATMENT_1,
                blueprint_contract=_contract(),
            )
        )
    assert mock.call_count == 2
    assert result["blueprint_quality"]["score"] == 100
    assert result["scenes"][0]["dialogue"].startswith("Rich compliant dialogue.")
    second_prompt = mock.call_args_list[1][0][0][1]["content"]
    assert "BLUEPRINT QC FAILED" in second_prompt


def test_act_qc_blocks_after_retry():
    engine = PolyaScreenwriterEngine()
    mock = AsyncMock(
        side_effect=[
            _scenes_payload("People walk around town", "Nice weather today."),
            _scenes_payload("People walk around town", "Nice weather today."),
        ]
    )
    with patch.object(engine, "_call_llm", new=mock), pytest.raises(
        RuntimeError, match="quality gate"
    ):
        asyncio.run(
            engine.generate_act_scenes(
                act_number=1,
                total_scenes=12,
                treatment=_TREATMENT_1,
                blueprint_contract=_contract(),
            )
        )
    assert mock.call_count == 2


def test_scorer_recognizes_indonesian_keywords():
    payload = {
        "acts": [
            {
                "dramatic_goal": (
                    "Adegan pembuka menanam jangkar motif cermin retak; "
                    "ia ingin pulang tetapi butuh berdamai, subteks dan tema maaf"
                ),
                "key_beat": (
                    "pengungkapan petunjuk adil adalah kejutan; "
                    "komedi ironi membawa kedekatan hingga mereda dan lega; "
                    "gema masa lalu terpecahkan lewat pilihan pengorbanan"
                ),
            }
        ]
    }
    result = evaluate_master_blueprint_quality(payload, _contract())
    assert result["score"] == 100
    assert all(v == "pass" for v in result["aspects"].values())


def test_act_scorer_skips_climax_before_final_act():
    payload = {
        "acts": [
            {
                "dramatic_goal": RICH_GOAL,
                "key_beat": (
                    "fair play twist clue; comic irony release; "
                    "intimacy complication; payoff echo"
                ),
            }
        ]
    }
    full = evaluate_master_blueprint_quality(payload, _contract())
    assert full["aspects"]["climax_convergence"] == "warn"
    assert full["score"] == 83

    act1 = evaluate_master_blueprint_quality(payload, _contract(), act_number=1, num_acts=4)
    assert "climax_convergence" not in act1["aspects"]
    assert act1["score"] == 100

    final = evaluate_master_blueprint_quality(payload, _contract(), act_number=4, num_acts=4)
    assert final["aspects"]["climax_convergence"] == "warn"
    assert final["score"] == 83

    single = evaluate_master_blueprint_quality(payload, _contract(), act_number=1, num_acts=1)
    assert single["aspects"]["climax_convergence"] == "warn"


def _chunk_payload(numbers, goal=RICH_SCENE_GOAL):
    return {
        "act_summary": "Summary",
        "scenes": [
            {
                "scene_number": i,
                "slugline": f"EXT. PLACE {i} - DAY",
                "narrative_goal": goal,
                "dialogue": "Rich compliant dialogue.",
                "speaking_character": "Hero",
            }
            for i in numbers
        ],
    }


def test_generate_act_scenes_retries_missing_chunk_scenes_only():
    engine = PolyaScreenwriterEngine()
    calls = []

    async def fake_call_llm(messages, retry_on_parse_error=True, **kwargs):
        calls.append(messages)
        if len(calls) == 1:
            return _chunk_payload([1, 2])
        return _chunk_payload([3])

    with patch.object(engine, "_call_llm", side_effect=fake_call_llm):
        result = asyncio.run(
            engine.generate_act_scenes(
                act_number=1,
                total_scenes=12,
                treatment=_TREATMENT_1,
                blueprint_contract=_contract(),
            )
        )
    assert [s["scene_number"] for s in result["scenes"]] == [1, 2, 3]
    assert len(calls) == 2
    retry_prompt = calls[1][1]["content"]
    assert "missing" in retry_prompt.lower()
    assert "3" in retry_prompt


def test_generate_act_scenes_retries_malformed_chunk():
    engine = PolyaScreenwriterEngine()
    calls = []

    async def fake_call_llm(messages, retry_on_parse_error=True, **kwargs):
        calls.append(messages)
        if len(calls) == 1:
            return {"unexpected": True}
        return _chunk_payload([1, 2, 3])

    with patch.object(engine, "_call_llm", side_effect=fake_call_llm):
        result = asyncio.run(
            engine.generate_act_scenes(
                act_number=1,
                total_scenes=12,
                treatment=_TREATMENT_1,
                blueprint_contract=_contract(),
            )
        )
    assert [s["scene_number"] for s in result["scenes"]] == [1, 2, 3]
    assert len(calls) == 2


def test_generate_act_scenes_chunk_retry_exhausted_partial():
    # New partial contract: valid scenes 1-2 are kept, scene 3 is recorded
    # as a per-scene failure instead of raising and discarding the act.
    engine = PolyaScreenwriterEngine()
    calls = []

    async def fake_call_llm(messages, retry_on_parse_error=True, **kwargs):
        calls.append(messages)
        return _chunk_payload([1, 2])

    with patch.object(engine, "_call_llm", side_effect=fake_call_llm):
        result = asyncio.run(
            engine.generate_act_scenes(
                act_number=1,
                total_scenes=12,
                treatment=_TREATMENT_1,
                blueprint_contract=_contract(),
            )
        )
    assert [s["scene_number"] for s in result["scenes"]] == [1, 2]
    assert result["partial"] is True
    assert result["failed_scenes"] == [3]
    assert result["scene_failures"][0]["error"]
    # Initial attempt plus at most two regenerations of the failed chunk.
    assert len(calls) == 3

