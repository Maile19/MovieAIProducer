"""Treatment failure observability + beat-sheet extraction resilience.

Regression coverage for the 2026-12-17 incident (project
42579974-adbd-462c-9b87-d6cee0cefe71, FAILED after 47s): upstream LLM
calls all returned 200, per-act beat fill extracted zero usable beats,
and the UI log showed only a generic ``FAILED`` because the exception
detail was discarded.

All LLM behavior is mocked; no live network calls and no database writes.
"""

import asyncio
import json
import logging
import re
from unittest.mock import AsyncMock, patch

import pytest

from backend.app.api.v1 import scenes as scenes_api
from backend.app.core.config import get_settings
from backend.app.domain import generation_log as genlog
from backend.app.domain.blueprint_presets import resolve_blueprint_contract
from backend.app.domain.scene_beat_sheet import (
    SceneBeat,
    beats_from_payload,
    capture_failed_beat_payload,
    coerce_beats,
    summarize_beat_payload,
    validate_beats_for_range,
)
from backend.app.domain.screenwriter import PolyaScreenwriterEngine

PID = "test-treatment-failure-observability"


@pytest.fixture(autouse=True)
def _clean_genlog():
    genlog.reset_for_tests(PID)
    yield
    genlog.reset_for_tests(PID)


def _valid_beat(number, **overrides):
    beat = {
        "scene_number": number,
        "act_number": 1,
        "slugline": f"INT. PLACE {number} - DAY",
        "narrative_goal": f"Hero advances the goal in scene {number}",
        "dramatic_objective": f"Change the situation in scene {number}",
        "character_objective": "Hero wants the truth",
        "conflict": "Rival blocks the hero",
        "obstacle": "Locked door bars entry",
        "emotional_state_before": "Guarded",
        "emotional_state_after": "Resolved",
        "information_revealed": f"A clue surfaces in scene {number}",
        "decision_or_reversal": "Hero commits to the plan",
        "estimated_duration_seconds": 10,
    }
    beat.update(overrides)
    return beat


# --- P0: detail propagation to the live generation log ------------------------


def test_tracked_generation_failure_propagates_detail_to_live_log(caplog):
    async def run():
        async with scenes_api._tracked_generation(PID, "treatment"):
            raise RuntimeError("beat sheet generation failed for Act 1 after retry: beats missing scenes: [1, 2]")

    with caplog.at_level(logging.ERROR, logger="backend.app.api.v1.scenes"):
        with pytest.raises(RuntimeError, match="beat sheet generation failed"):
            asyncio.run(run())

    status = scenes_api._generation_status(PID)
    assert status["status"] == "failed"
    last = status["log"]["entries"][-1]
    assert last["stage"] == "failed"
    assert "FAILED" in last["message"]
    assert "beat sheet generation failed for Act 1" in last["message"]
    assert "generation failed project=" in caplog.text


def test_tracked_generation_timeout_propagates_detail():
    async def run():
        async with scenes_api._tracked_generation(PID, "treatment"):
            raise TimeoutError("LLM batch deadline exceeded")

    with pytest.raises(TimeoutError):
        asyncio.run(run())
    last = genlog.snapshot(PID)["entries"][-1]
    assert "TIMEOUT" in last["message"] and "deadline" in last["message"]


def test_finish_session_detail_appended():
    genlog.start_session(PID, "treatment")
    genlog.finish_session(PID, "failed", detail="specific cause")
    assert genlog.snapshot(PID)["entries"][-1]["message"] == "Status akhir: FAILED — specific cause"


# --- P1: scene-number aliases + string normalization --------------------------


@pytest.mark.parametrize(
    "raw,expected",
    [
        ({"scene": "Scene 3"}, 3),
        ({"scene_no": "scene_04"}, 4),
        ({"scene_id": 5}, 5),
        ({"number": "6"}, 6),
        ({"sceneNumber": 7}, 7),
        ({"scene_number": "Scene 8"}, 8),
        ({"scene_number": 9.0}, 9),
    ],
)
def test_scene_number_aliases_and_string_forms(raw, expected):
    beats = coerce_beats([{**raw, "narrative_goal": "advance"}])
    assert [b.scene_number for b in beats] == [expected]


def test_ambiguous_scene_string_dropped_with_reason(caplog):
    with caplog.at_level(logging.WARNING, logger="backend.app.domain.scene_beat_sheet"):
        beats = coerce_beats([{"scene_number": "Scene 1 Act 2", "narrative_goal": "x"}])
    assert beats == []
    assert "coerce_beats_dropped" in caplog.text
    assert "not an unambiguous scene number" in caplog.text


def test_act_alias_and_parent_injection():
    beat = SceneBeat(scene_number=1, act="Act 1", narrative_goal="x")
    assert beat.act_number == 1
    beats = beats_from_payload(
        {"acts": [{"act_number": 2, "beats": [{"scene_number": 21, "narrative_goal": "y"}]}]}
    )
    assert [(b.scene_number, b.act_number) for b in beats] == [(21, 2)]


# --- P1: nested/wrapper containers --------------------------------------------


def test_nested_acts_and_wrapper_containers_extracted():
    payload = {
        "acts": [
            {"act_number": 1, "scene_beat_sheet": [_valid_beat(1), _valid_beat(2)]},
            {"act_number": 2, "beats": [_valid_beat(3, act_number=2)]},
        ]
    }
    assert [b.scene_number for b in beats_from_payload(payload)] == [1, 2, 3]

    wrapped = {"data": {"scene_beats": [_valid_beat(4)]}}
    assert [b.scene_number for b in beats_from_payload(wrapped)] == [4]


def test_top_level_containers_still_work_and_merge():
    payload = {
        "scene_beat_sheet": [_valid_beat(1)],
        "beats": [_valid_beat(2)],
    }
    assert [b.scene_number for b in beats_from_payload(payload)] == [1, 2]


# --- P0: diagnostics when zero beats are extracted ----------------------------


def test_zero_extraction_logs_diagnostics(caplog):
    payload = {"unexpected_key": [{"scene_number": "bad"}], "scene_beat_sheet": [{"nope": 1}]}
    with caplog.at_level(logging.WARNING, logger="backend.app.domain.scene_beat_sheet"):
        assert beats_from_payload(payload) == []
    assert "beats_from_payload_empty" in caplog.text
    assert "unexpected_key" in caplog.text
    assert "drop_reasons" in caplog.text

    summary = summarize_beat_payload(payload)
    assert summary["raw_candidate_count"] == 1
    assert summary["dropped_count"] == 1
    assert summary["extracted_scene_numbers"] == []


def test_validate_range_distinguishes_missing_vs_filtered():
    # Present in payload but all outside the Act 1 window.
    errors = validate_beats_for_range(
        [], start=1, end=2, act_number=1, total_scenes=4, extracted_scene_numbers=[21, 22]
    )
    assert any("beats missing scenes: [1, 2]" in e for e in errors)
    assert any("all outside" in e and "filtered" in e for e in errors)

    # Nothing extracted at all.
    errors_empty = validate_beats_for_range(
        [], start=1, end=2, act_number=1, total_scenes=4, extracted_scene_numbers=[]
    )
    assert any("no valid beats extracted" in e for e in errors_empty)


# --- P0: post-mortem capture (redaction, truncation, artifact) ----------------


def test_postmortem_capture_redacts_and_truncates(caplog):
    payload = {
        "api_key": "sk-live-secret-value",
        "scene_beat_sheet": [_valid_beat(1, narrative_goal="x" * 5000)],
    }
    with caplog.at_level(logging.WARNING, logger="backend.app.domain.scene_beat_sheet"):
        dump = capture_failed_beat_payload(
            payload, act_number=1, attempt=2, errors=["beats missing scenes: [1]"], max_chars=400
        )
    assert "sk-live-secret-value" not in dump
    assert "sk-live-secret-value" not in caplog.text
    assert len(dump) <= 400 + len("…<truncated 12345 chars>")
    assert "beat_sheet_postmortem" in caplog.text


def test_postmortem_artifact_written_when_dir_configured(tmp_path, monkeypatch):
    monkeypatch.setenv("MOVIEAI_BEAT_POSTMORTEM_DIR", str(tmp_path))
    capture_failed_beat_payload(
        {"scene_beat_sheet": []}, act_number=3, attempt=2, errors=["missing"]
    )
    artifacts = list(tmp_path.glob("beat-sheet-act3-attempt2-*.json"))
    assert len(artifacts) == 1
    data = json.loads(artifacts[0].read_text())
    assert data["act_number"] == 3 and data["errors"] == ["missing"]


# --- P0/P1/P2: per-act fill retry, diagnostics, genlog, routing ---------------


def _treatment_stub():
    return {
        "title": "Epic Stub",
        "logline": "Hero crosses the desert.",
        "theme": "Trust",
        "acts": [{"act_number": 1, "dramatic_goal": "goal", "key_beat": "beat"}],
    }


def test_per_act_fill_succeeds_with_alias_payload_and_emits_genlog():
    engine = PolyaScreenwriterEngine()
    engine.generation_project_id = PID
    genlog.start_session(PID, "treatment")
    payload = {
        "acts": [
            {
                "act_number": 1,
                "beats": [
                    {**_valid_beat(1), "scene_number": "Scene 1"},
                    {**_valid_beat(2), "scene_number": "scene_02", "act_number": "Act 1"},
                ],
            }
        ]
    }
    mock = AsyncMock(return_value=payload)
    with patch.object(engine, "_call_llm", new=mock):
        beats = asyncio.run(engine._generate_beat_sheet_per_act(_treatment_stub(), bounds=[(1, 2)]))

    assert [b.scene_number for b in beats] == [1, 2]
    assert mock.call_count == 1
    kwargs = mock.call_args.kwargs
    assert kwargs["phase"] == "beat_sheet"
    assert kwargs["response_format"] == {"type": "json_object"}
    entries = genlog.snapshot(PID)["entries"]
    stages = [e["stage"] for e in entries]
    assert "beat_sheet" in stages and "validation" in stages
    assert any("lolos validasi" in e["message"] for e in entries)


def test_per_act_fill_failure_logs_diagnostics_postmortem_and_genlog(caplog):
    engine = PolyaScreenwriterEngine()
    engine.generation_project_id = PID
    genlog.start_session(PID, "treatment")
    mock = AsyncMock(return_value={"mystery_container": [{"scene_number": "bad"}]})
    with patch.object(engine, "_call_llm", new=mock):
        with caplog.at_level(logging.WARNING, logger="backend.app.domain.screenwriter"):
            with pytest.raises(RuntimeError, match="beat sheet generation failed for Act 1 after retry"):
                asyncio.run(engine._generate_beat_sheet_per_act(_treatment_stub(), bounds=[(1, 2)]))

    assert mock.call_count == 2
    assert "beat_sheet_fill_retry" in caplog.text
    assert "beat_sheet_per_act_failed" in caplog.text
    assert "beat_sheet_postmortem" in caplog.text
    retry_prompt = mock.call_args_list[1][0][0][1]["content"]
    assert "VALIDATION FAILED" in retry_prompt
    assert "no valid beats extracted" in retry_prompt
    entries = genlog.snapshot(PID)["entries"]
    assert any(e["stage"] == "validation" and e["level"] == "warn" for e in entries)
    assert any(e["stage"] == "beat_sheet" and e["level"] == "error" for e in entries)
    assert any("Retry beat sheet Act 1" in e["message"] for e in entries)


def test_beat_sheet_phase_routing_default_inherits_treatment(monkeypatch):
    settings = get_settings()
    monkeypatch.setattr(settings, "screenwriter_model_beat_sheet", "", raising=False)
    engine = PolyaScreenwriterEngine()
    assert engine._phase_model("beat_sheet") == settings.screenwriter_model_treatment
    assert engine.PHASE_TEMPERATURES["beat_sheet"] == 0.4


def test_beat_sheet_phase_routing_configured_and_explicit_override_wins(monkeypatch):
    settings = get_settings()
    monkeypatch.setattr(settings, "screenwriter_model_beat_sheet", "muse", raising=False)
    assert PolyaScreenwriterEngine()._phase_model("beat_sheet") == "muse"
    overridden = PolyaScreenwriterEngine(model="custom-model")
    assert overridden._phase_model("beat_sheet") == "custom-model"


# --- P2: treatment prompt economics (>60 scenes skips single-call beats) ------


def _contract_for(total_scenes):
    return resolve_blueprint_contract(
        total_scenes=total_scenes,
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
                "prompt_block": "SELECTED BLUEPRINT MARKER",
                "act_mandates": {"1": "m1", "2": "m2", "3": "m3", "4": "m4"},
            },
            "evaluation_srt_refs": [],
            "readiness_status": "siap_pakai",
            "is_active": True,
        },
    )


def _rich_treatment_for(contract, **extra):
    cfg = contract.screenwriter_config
    return {
        "title": "Epic Stub",
        "logline": "A courier plants an anchor motif that pays off.",
        "theme": "Want vs need and subtext theme",
        "dramatic_premise": "Cold open anchor motif plant pays off by active choice sacrifice.",
        "want_vs_need": "Protagonist WANT vs NEED subtext theme",
        "fair_play_twist_plan": "Fair twist clue revelation pattern interrupt",
        "micro_fluctuation_plan": "Comic irony intimacy complication release rhythm",
        "plant_and_payoff_map": [
            {"plant": "brass key anchor motif", "payoff": "echo payoff converges", "payoff_scene": 1}
        ],
        "acts": [
            {
                "act_number": a.act_number,
                "act_title": a.stage_name,
                "dramatic_goal": "Cold open plant anchor motif; want vs need subtext theme",
                "key_beat": "fair play twist clue; comic irony release; payoff converges",
            }
            for a in cfg.freytag_act_distribution
        ],
        **extra,
    }


def test_large_film_treatment_prompt_skips_single_call_beat_sheet_and_fills_per_act():
    contract = _contract_for(80)
    total = contract.screenwriter_config.total_scenes
    assert total > 60
    prompts = []

    async def fake_llm(messages, **_kwargs):
        prompt = messages[1]["content"]
        prompts.append(prompt)
        if len(prompts) == 1:
            return _rich_treatment_for(contract, scene_beat_sheet=[])
        match = re.search(r"Act (\d+) \(Scenes (\d+)-(\d+)\)", prompt)
        act_n, start, end = (int(match.group(i)) for i in (1, 2, 3))
        return {
            "scene_beat_sheet": [
                _valid_beat(n, act_number=act_n) for n in range(start, end + 1)
            ]
        }

    engine = PolyaScreenwriterEngine()
    engine.generation_project_id = PID
    genlog.start_session(PID, "treatment")
    with patch.object(engine, "_call_llm", new=AsyncMock(side_effect=fake_llm)):
        result = asyncio.run(
            engine.generate_master_treatment(
                project_context={
                    "title": "Epic Stub",
                    "genre_tone": "Epic Fantasy",
                    "synopsis": "A courier story.",
                },
                blueprint_contract=contract,
            )
        )

    assert "do NOT include scene_beat_sheet" in prompts[0]
    assert len(prompts) > 1  # per-act follow-up calls happened
    assert result["beat_sheet_source"] == "llm_per_act_fill"
    assert len(result["scene_beat_sheet"]) == total
    entries = genlog.snapshot(PID)["entries"]
    assert any("panggilan LLM treatment utama" in e["message"] for e in entries)
    assert any("per-act fill" in e["message"] for e in entries)


def test_small_film_treatment_prompt_still_demands_beats_concisely():
    contract = _contract_for(12)
    prompts = []

    async def fake_llm(messages, **_kwargs):
        prompts.append(messages[1]["content"])
        return _rich_treatment_for(contract)

    engine = PolyaScreenwriterEngine()
    with patch.object(engine, "_call_llm", new=AsyncMock(side_effect=fake_llm)):
        result = asyncio.run(
            engine.generate_master_treatment(
                project_context={
                    "title": "Small Stub",
                    "genre_tone": "Drama",
                    "synopsis": "A courier story.",
                },
                blueprint_contract=contract,
            )
        )

    assert "MUST contain exactly one beat per scene" in prompts[0]
    assert "max ~25 words" in prompts[0]
    assert result["beat_sheet_source"] == "derived_scaffold"
