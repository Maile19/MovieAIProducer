"""Blueprint QC gate: treatment + act scenes scored vs the selected blueprint.

Below BLUEPRINT_QC_MIN_SCORE the engine regenerates once with rubric
feedback, then blocks (RuntimeError) instead of returning non-compliant
output. Blueprints without quality aspects skip the gate entirely.
"""

import asyncio
from unittest.mock import AsyncMock, patch

import pytest

from backend.app.domain.blueprint_presets import resolve_blueprint_contract
from backend.app.domain.screenwriter import PolyaScreenwriterEngine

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
    return {
        "act_number": 1,
        "act_title": "Setup",
        "act_summary": "Summary",
        "scenes": [
            {
                "scene_number": i,
                "slugline": f"EXT. PLACE {i} - DAY",
                "narrative_goal": goal,
                "primary_character": "Hero",
                "dialogue": dialogue,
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
    assert result["scenes"][0]["dialogue"] == "Rich compliant dialogue."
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

