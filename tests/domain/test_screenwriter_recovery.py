"""Recovery Phases 2-7 tests: beat sheet, context profiles, character voice,
model routing, Dramatic Integrity Engine, completeness gate, independent
six-dimension evaluation. Fixtures reproduce the audited Deep Protocol
defects and assert the new engines detect them."""

import asyncio
from unittest.mock import AsyncMock, patch

import pytest

from backend.app.domain.blueprint_presets import resolve_blueprint_contract
from backend.app.domain.dramatic_integrity import (
    evaluate_dramatic_integrity,
    evaluate_screenplay_completeness,
)
from backend.app.domain.scene_beat_sheet import (
    SceneBeat,
    derive_beat_scaffold,
    render_beats_for_chunk,
    validate_beat_sheet,
)
from backend.app.domain.screenplay_evaluation import (
    DIMENSIONS,
    evaluate_screenplay_independent,
    validate_judge_payload,
)
from backend.app.domain.screenwriter import PolyaScreenwriterEngine

ASPECTS = [
    "cold_open_impact", "plant_and_payoff_integrity", "theme_duality_subtext",
    "fair_play_twist", "micro_fluctuation", "climax_convergence",
]

LEGACY_PARTS_BLOCK = """MASTER BLUEPRINT v6.1
PART I — CORE IDENTITY
Identity sentence one is here. Identity sentence two follows it.
PART III — DRAMATURGICAL ARCHITECTURE
Structure sentence one is here. Structure sentence two follows.
PART XII — SRT PRODUCTION ARCHITECTURE
SRT OUTPUT STANDARD with timestamps and sequential numbers here.
PART XIII — QUALITY SCORING
Score sentence one is here. Score sentence two follows it.
"""


def _contract(total=12, prompt_block=None):
    return resolve_blueprint_contract(
        total_scenes=total,
        db_blueprint={
            "id": "test-bp",
            "slug": "master_screenwriter_blueprint",
            "name": "Test Selected Blueprint",
            "version": "6.1.0",
            "tagline": "test",
            "content": {
                "pillars": {},
                "quality_aspects": ASPECTS,
                "quality_rubric": {a: f"rubric:{a}" for a in ASPECTS},
                "prompt_block": prompt_block or "SELECTED BLUEPRINT MARKER " + LEGACY_PARTS_BLOCK,
                "act_mandates": {"1": "m1", "2": "m2", "3": "m3", "4": "m4"},
            },
            "evaluation_srt_refs": [],
            "readiness_status": "siap_pakai",
            "is_active": True,
        },
    )


def _beats(total=12, bounds=((1, 3), (4, 6), (7, 9), (10, 12))):
    beats = []
    for act_idx, (start, end) in enumerate(bounds, start=1):
        for number in range(start, end + 1):
            beats.append(
                {
                    "scene_number": number,
                    "act_number": act_idx,
                    "slugline": f"INT. PLACE {number} - DAY",
                    "narrative_goal": f"BEATGOAL{number} hero acts at place {number}",
                    "dramatic_objective": f"Change state {number}",
                    "character_objective": f"Hero wants outcome {number}",
                    "conflict": f"Opposition force {number}",
                    "obstacle": f"Concrete obstacle {number}",
                    "emotional_state_before": "Calm",
                    "emotional_state_after": "resolved tension",
                    "information_revealed": f"Fresh information {number}",
                    "decision_or_reversal": f"Decision {number} changes options",
                    "setup_references": [],
                    "payoff_references": [],
                    "continuity_requirements": [],
                    "transition_to_next_scene": "Consequence carries onward",
                    "estimated_duration_seconds": 10.0,
                }
            )
    return beats[:total]


def _rich_treatment(with_beats=True):
    payload = {
        "title": "Recovery Film",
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
                "dramatic_goal": "Cold open plant anchor motif; want vs need subtext theme",
                "key_beat": "fair play twist clue; comic irony release; intimacy complication; payoff echo; active choice sacrifice converges",
            }
            for i in range(1, 5)
        ],
    }
    if with_beats:
        payload["scene_beat_sheet"] = _beats()
    return payload


def test_beat_sheet_validation_coverage_and_fields():
    beats = [SceneBeat(**b) for b in _beats()]
    assert validate_beat_sheet(beats, total_scenes=12, act_bounds=[(1, 3), (4, 6), (7, 9), (10, 12)]) == []
    broken = [SceneBeat(**b) for b in _beats()[:-1]]
    broken[0].conflict = ""
    errors = validate_beat_sheet(broken, total_scenes=12, act_bounds=[(1, 3), (4, 6), (7, 9), (10, 12)])
    assert any("missing scenes" in e for e in errors)
    assert any("missing conflict" in e for e in errors)
    out_of_range = [SceneBeat(**b) for b in _beats()]
    out_of_range[0].payoff_references = [{"payoff_scene": 999}]
    errors = validate_beat_sheet(out_of_range, total_scenes=12, act_bounds=[(1, 3), (4, 6), (7, 9), (10, 12)])
    assert any("nonexistent payoff scene 999" in e for e in errors)


def test_derive_scaffold_fills_every_scene():
    treatment = _rich_treatment(with_beats=False)
    beats = derive_beat_scaffold(
        treatment, total_scenes=12, act_bounds=[(1, 3), (4, 6), (7, 9), (10, 12)]
    )
    assert len(beats) == 12
    assert validate_beat_sheet(beats, total_scenes=12, act_bounds=[(1, 3), (4, 6), (7, 9), (10, 12)]) == []
    rendered = render_beats_for_chunk(beats[:3])
    assert "Scene 1" in rendered and "PLAN OF RECORD" in rendered


def test_treatment_uses_llm_beats_with_phase_routing_and_diagnostics():
    engine = PolyaScreenwriterEngine()
    mock = AsyncMock(return_value=_rich_treatment(with_beats=True))
    with patch.object(engine, "_call_llm", new=mock):
        result = asyncio.run(
            engine.generate_master_treatment(
                project_context={"title": "Recovery Film", "genre_tone": "Drama", "synopsis": "A courier story."},
                blueprint_contract=_contract(),
            )
        )
    assert result["beat_sheet_source"] == "llm_treatment"
    assert len(result["scene_beat_sheet"]) == 12
    assert result["scene_beat_sheet"][0]["narrative_goal"].startswith("BEATGOAL1")
    assert result["prompt_diagnostics"]["phase"] == "treatment"
    assert result["prompt_diagnostics"]["prompt_chars"] > 0
    # First (only) LLM call was routed to the treatment phase.
    assert mock.call_args_list[0][1].get("phase") == "treatment" or mock.call_args_list[0][0][1] == {}


def test_treatment_without_beats_derives_scaffold_without_extra_calls():
    engine = PolyaScreenwriterEngine()
    mock = AsyncMock(return_value=_rich_treatment(with_beats=False))
    with patch.object(engine, "_call_llm", new=mock):
        result = asyncio.run(
            engine.generate_master_treatment(
                project_context={"title": "Recovery Film", "genre_tone": "Drama", "synopsis": "A courier story."},
                blueprint_contract=_contract(),
            )
        )
    assert result["beat_sheet_source"] == "derived_scaffold"
    assert len(result["scene_beat_sheet"]) == 12
    assert mock.call_count == 1


def _distinct_scenes_payload():
    return {
        "act_summary": "Summary",
        "scenes": [
            {
                "scene_number": i,
                "slugline": f"INT. PLACE {i} - DAY",
                "narrative_goal": f"BEATGOAL{i} hero acts at place {i} and forces turn {i}",
                "dialogue": f"Line for beat {i} spoken here.",
                "speaking_character": "Hero",
                "retention_mechanisms": [],
                "plant_phrases": [],
                "payoff_action": "",
            }
            for i in range(1, 4)
        ],
    }


def test_act_generation_consumes_beats_and_phase_profile():
    engine = PolyaScreenwriterEngine()
    mock = AsyncMock(return_value=_distinct_scenes_payload())
    treatment = _rich_treatment(with_beats=True)
    treatment["acts"] = [
        {"act_number": 1, "start_scene": 1, "end_scene": 3, "dramatic_goal": "Setup goal", "key_beat": "Setup beat"}
    ]
    with patch.object(engine, "_call_llm", new=mock):
        result = asyncio.run(
            engine.generate_act_scenes(
                act_number=1,
                total_scenes=12,
                treatment=treatment,
                blueprint_contract=_contract(),
            )
        )
    prompt = mock.call_args_list[0][0][0][1]["content"]
    assert "SCENE BEAT SHEET" in prompt
    assert "BEATGOAL1" in prompt
    assert "reflecting active wardrobe" not in prompt
    assert "SRT OUTPUT STANDARD" not in prompt
    assert result["beat_sheet_source"] == "llm_treatment"
    assert result["scenes"][0]["scene_beat"]["narrative_goal"].startswith("BEATGOAL1")
    assert result["prompt_diagnostics"]
    assert result["dramatic_integrity"]["overall_score"] >= 70


def test_deep_protocol_defects_are_detected_by_integrity_engine():
    # Reproduction of the audited defects: wardrobe-loop goals, verbatim
    # dialogue repetition (Scenes 5 and 11), missing plants.
    wardrobe_goal = (
        "Marcus Cole in his pristine dark grey high-density security commander rig uniform "
        "stands with steady gaze watching the bulkhead warning lights"
    )
    scenes = []
    for i in range(1, 13):
        scenes.append(
            {
                "scene_number": i,
                "act_number": 1,
                "slugline": f"INT. RIG SPACE {i} - NIGHT",
                "narrative_goal": wardrobe_goal,
                "dialogue": "The ancient structure awakens when the magnetic alignment peaks." if i in (5, 11) else f"Unique status line {i} relayed now.",
                "speaking_character": "Marcus Cole",
                "scene_metadata": {"plant_phrases": [], "retention_mechanisms": []},
            }
        )
    treatment = {
        "total_scenes": 200,
        "acts": [
            {"act_number": n, "start_scene": (n - 1) * 50 + 1, "end_scene": n * 50}
            for n in range(1, 5)
        ],
        "plant_and_payoff_map": [
            {"plant": "flashing amber security seal", "payoff": "Marcus overrides the amber seal", "payoff_scene": 185}
        ],
    }
    report = evaluate_dramatic_integrity(scenes, treatment=treatment)
    repetition = report["checks"]["semantic_repetition"]
    assert repetition["status"] == "warn"
    assert any("near-duplicates" in v or "repeated" in v for v in repetition["violations"])
    dialogue_check = report["checks"]["dialogue_similarity"]
    assert dialogue_check["duplicate_count"] >= 1
    assert any("5" in v and "11" in v for v in dialogue_check["violations"])
    payoff_check = report["checks"]["setup_payoff"]
    assert any("targets scene 185" in v for v in payoff_check["violations"])

    completeness = evaluate_screenplay_completeness(treatment, scenes)
    assert completeness["status"] == "PARTIAL_DRAFT"
    assert completeness["complete"] is False
    assert completeness["missing_acts"] == [2, 3, 4]
    assert completeness["score_cap"] == 59


def test_complete_screenplay_passes_completeness_gate():
    treatment = {
        "total_scenes": 4,
        "acts": [
            {"act_number": 1, "start_scene": 1, "end_scene": 2},
            {"act_number": 2, "start_scene": 3, "end_scene": 4},
        ],
        "plant_and_payoff_map": [],
    }
    scenes = [
        {"scene_number": i, "act_number": 1 if i <= 2 else 2}
        for i in range(1, 5)
    ]
    result = evaluate_screenplay_completeness(treatment, scenes)
    assert result["complete"] is True
    assert result["status"] == "COMPLETE"
    assert result["score_cap"] == 100


def test_dynamic_duration_mapping_scales_dialogue():
    from backend.app.domain.screenwriter import _determine_scene_duration

    assert _determine_scene_duration(1) == 7.0
    assert _determine_scene_duration(1, "flat_5s") == 7.0
    assert _determine_scene_duration(1, "dynamic") == 7.0
    assert _determine_scene_duration(2, "dynamic") == 8.0
    assert _determine_scene_duration(4, "dynamic") == 9.0
    assert _determine_scene_duration(3, "unknown-mode") == 8.5
    for mode in ("flat_5s", "flat_10s", "flat_15s", "dynamic", None):
        assert all(_determine_scene_duration(a, mode) < 10.0 for a in range(1, 6))


def test_evidence_packet_contains_full_beats_dialogue_and_payoff_state():
    from backend.app.domain.screenplay_evaluation import build_evidence_packet

    treatment = _rich_treatment(with_beats=True)
    beats = [SceneBeat(**b) for b in _beats()]
    scenes = [
        {
            "scene_number": 1,
            "act_number": 1,
            "slugline": "INT. PLACE 1 - DAY",
            "narrative_goal": "Hero locks the brass key anchor motif into the console",
            "dialogue": "Full attributed line one with subtext and pressure in it.",
            "speaking_character": "Hero",
            "scene_metadata": {
                "plant_phrases": ["brass key"],
                "payoff_targets": [{"payoff_action": "turns the key"}],
                "retention_mechanisms": ["tension_compression"],
            },
        }
    ]
    packet = build_evidence_packet(
        treatment,
        scenes,
        beats=beats,
        completeness={"status": "COMPLETE", "present_scenes": 1, "required_scenes": 12},
    )
    # Full beat fields, not one-line summaries.
    assert "conflict: Opposition force 1" in packet
    assert "obstacle: Concrete obstacle 1" in packet
    assert "reveals: Fresh information 1" in packet
    # Speaker-attributed full dialogue.
    assert "SPEAKER: Hero" in packet
    assert "Full attributed line one with subtext" in packet
    # Payoff/continuity state.
    assert "CONTINUITY & PAYOFF STATE" in packet
    assert "brass key" in packet
    assert "Beat decisions carried forward" in packet


def test_multiline_dialogue_parser_and_compat_synthesis():
    from backend.app.domain.screenwriter import _parse_chunk_scenes

    raw = [
        {
            "scene_number": 1,
            "slugline": "INT. RIG - NIGHT",
            "narrative_goal": "Marcus confronts Vespera over the sealed hatch",
            "speaking_character": "Marcus Cole",
            "dialogue": "Open the hatch, Vespera.",
            "dialogue_lines": [
                {"speaker": "Marcus Cole", "line": "Open the hatch, Vespera."},
                {"speaker": "Vespera Vane", "line": "Procedure says we wait for dawn."},
                {"speaker": "Marcus Cole", "line": "Dawn will find us sealed in."},
            ],
        },
        {
            "scene_number": 2,
            "slugline": "INT. RIG - NIGHT",
            "narrative_goal": "Marcus broadcasts alone after the argument",
            "speaking_character": "Marcus Cole",
            "dialogue": "Control, do you copy?",
        },
    ]
    scenes = _parse_chunk_scenes(raw, chunk_start=1, chunk_end=2, act_number=1, fallback_character="Marcus Cole")
    first = scenes[1]
    assert first["speaking_character"] == "Marcus Cole"
    assert first["dialogue"] == "Open the hatch, Vespera."
    assert [line["speaker"] for line in first["dialogue_lines"]] == ["Marcus Cole", "Vespera Vane", "Marcus Cole"]
    assert first["scene_metadata"]["dialogue_lines"][1]["speaker"] == "Vespera Vane"
    # Backward compatibility: single-line payload synthesizes one-element list.
    second = scenes[2]
    assert second["dialogue_lines"] == [{"speaker": "Marcus Cole", "line": "Control, do you copy?"}]
    assert second["dialogue"] == "Control, do you copy?"


def test_distribute_dialogue_lines_across_shots():
    from backend.app.api.v1.scenes import _distribute_dialogue_lines

    lines = [
        {"speaker": "Ana", "line": "We cannot launch tonight."},
        {"speaker": "Bruno", "line": "Then we swim, commander."},
        {"speaker": "Ana", "line": "Swimming is not launching."},
    ]
    shots = [{"shot_number": 1}, {"shot_number": 2}]
    _distribute_dialogue_lines(shots, lines)
    assert shots[0]["dialogue"].startswith("Ana: We cannot launch tonight.")
    assert "Bruno: Then we swim, commander." in shots[0]["dialogue"]
    assert shots[1]["dialogue"] == "Ana: Swimming is not launching."
    # Single-speaker scenes keep raw text (no prefix churn).
    solo = [{"shot_number": 1}]
    _distribute_dialogue_lines(solo, [{"speaker": "Ana", "line": "Alone again."}])
    assert solo[0]["dialogue"] == "Alone again."


def test_state_lock_and_clock_registry_blocks():
    from backend.app.domain.scene_beat_sheet import SceneBeat as _SB
    from backend.app.domain.screenwriter import _build_state_lock_block

    def beat(n, goal, setups=None):
        return _SB(
            scene_number=n, act_number=1, slugline="INT. RIG - NIGHT",
            narrative_goal=goal, dramatic_objective=goal, character_objective="hold",
            conflict="storm", obstacle="hatch", emotional_state_before="tense",
            emotional_state_after="resolved", information_revealed=goal,
            decision_or_reversal=goal, setup_references=setups or [],
            payoff_references=[], continuity_requirements=[],
            transition_to_next_scene="carries", estimated_duration_seconds=10.0,
        )

    prior = [
        beat(5, "Vance is imprisoned in the brig and the hatch is sealed"),
        beat(7, "The eclipse deadline approaches with six hours left"),
    ]
    block = _build_state_lock_block(prior_beats=prior, prior_scenes=[], chunk_beats=[], chunk_start=10)
    assert "STATE LOCKS" in block
    assert "Scene 5" in block
    assert "CLOCK REGISTRY" in block and "Scene 7" in block
    # First-mention chunk: instructs explicit planting.
    block2 = _build_state_lock_block(
        prior_beats=[], prior_scenes=[], chunk_beats=[beat(10, "The eclipse will blind the sensors at dawn")], chunk_start=10
    )
    assert "PLANT IT EXPLICITLY" in block2


def test_action_lines_parser_and_packet():
    from backend.app.domain.screenplay_evaluation import build_evidence_packet
    from backend.app.domain.screenwriter import _parse_chunk_scenes

    raw = [{
        "scene_number": 1, "slugline": "INT. RIG - NIGHT",
        "narrative_goal": "Marcus wrenches the jammed valve wheel against flooding steam",
        "speaking_character": "Marcus Cole", "dialogue": "Hold the line!",
        "action_lines": ["Marcus grips the valve wheel", "steam bursts sideways", "he locks it seated"],
    }]
    scenes = _parse_chunk_scenes(raw, chunk_start=1, chunk_end=1, act_number=1, fallback_character="Marcus Cole")
    assert scenes[1]["action_lines"][0].startswith("Marcus grips")
    assert scenes[1]["scene_metadata"]["action_lines"]
    packet = build_evidence_packet({"title": "T"}, [scenes[1]])
    assert "ACTION: Marcus grips the valve wheel" in packet


def test_effective_api_key_prefers_dedicated_llm_key():
    # Regression (2026-12-16): a stale OPENAI_API_KEY shadowed the valid
    # dedicated LLM_API_KEY and every 9Router call failed HTTP 401.
    from backend.app.core.config import Settings

    settings = Settings(_env_file=None)
    settings.llm_api_key = "dedicated-llm-key"
    settings.openai_api_key = "stale-openai-key"
    settings.openai_base_url = None
    assert settings.effective_llm_api_key == "dedicated-llm-key"
    settings.openai_base_url = "https://api.openai.com/v1"
    assert settings.effective_llm_api_key == "stale-openai-key"


def test_model_routing_phase_models_and_temperatures():
    from backend.app.core.config import get_settings

    engine = PolyaScreenwriterEngine()
    settings = get_settings()
    assert engine._phase_model("treatment") == settings.screenwriter_model_treatment
    assert engine._phase_model("judge") == settings.screenwriter_model_judge
    assert engine._phase_model("judge") != engine._phase_model("treatment")
    assert PolyaScreenwriterEngine.PHASE_TEMPERATURES["treatment"] == 0.7
    assert PolyaScreenwriterEngine.PHASE_TEMPERATURES["scene"] == 0.5
    assert PolyaScreenwriterEngine.PHASE_TEMPERATURES["judge"] == 0.15
    assert engine.last_call_provenance["model"] == engine.model


def test_voice_retrieval_filters_relevant_speakers():
    engine = PolyaScreenwriterEngine()
    context = {
        "cast_characters": [
            {"name": "Ana", "role": "PROTAGONIST", "voice_dna_profile": " clipped " * 40, "narrative_summary": "Wants home."},
            {"name": "Bruno", "role": "ANTAGONIST", "voice_dna_profile": "grandiloquent", "narrative_summary": "Wants the gate."},
        ]
    }
    block = asyncio.run(engine._fetch_voice_rag_block(context, roles="Ana"))
    assert "Ana" in block
    assert "Bruno" not in block
    assert "Voice DNA" in block


def _judge_payload(score=80):
    return {
        "dimensions": {
            name: {
                "score": score,
                "evidence": ["Scene 1: hero makes an irreversible choice at the gate"],
                "weaknesses": ["midpoint could escalate sooner"],
                "revision_instructions": ["move the reversal one scene earlier"],
                "confidence": 0.8,
            }
            for name in DIMENSIONS
        },
        "summary": "Coherent but uneven middle.",
    }


def test_independent_evaluation_weighted_score_and_cap():
    treatment = _rich_treatment(with_beats=True)
    scenes = [
        {
            "scene_number": i,
            "act_number": 1,
            "slugline": f"INT. PLACE {i} - DAY",
            "narrative_goal": f"Distinct goal {i} advances the chase",
            "dialogue": f"Distinct line {i}.",
            "speaking_character": "Hero",
        }
        for i in range(1, 4)
    ]

    async def fake_call(messages, phase="default", **kwargs):
        assert phase == "judge"
        return _judge_payload(80)

    report = asyncio.run(
        evaluate_screenplay_independent(fake_call, treatment, scenes, beats=[SceneBeat(**b) for b in _beats()])
    )
    assert report["status"] == "evaluated"
    assert report["weighted_score_uncapped"] == 80
    # Only 3 of 12 treatment scenes exist -> PARTIAL_DRAFT cap applies.
    assert report["completeness"]["status"] == "PARTIAL_DRAFT"
    assert report["effective_score"] == 59


def test_independent_evaluation_judge_unavailable_never_fabricates():
    async def failing_call(messages, phase="default", **kwargs):
        raise RuntimeError("judge down")

    report = asyncio.run(
        evaluate_screenplay_independent(failing_call, {"title": "X"}, [], beats=None)
    )
    assert report["status"] == "judge_unavailable"
    assert report["final_score"] is None
    assert report["effective_score"] is None


def test_judge_payload_requires_evidence_per_dimension():
    payload = _judge_payload(90)
    payload["dimensions"]["dialogue_quality"]["evidence"] = []
    validated = validate_judge_payload(payload)
    assert validated["valid"] is False
    assert "dialogue_quality" not in validated["dimensions"]
    assert any("dialogue_quality" in e for e in validated["errors"])
