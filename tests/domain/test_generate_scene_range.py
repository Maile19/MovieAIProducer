"""Scene-range generation, llm_config threading, and check-llm-connection tests.

All LLM/HTTP behavior is mocked; no live network calls are made.
"""

import asyncio
import re
import uuid
from unittest.mock import AsyncMock, MagicMock, patch

import httpx
import pytest
from fastapi import HTTPException

from backend.app.api.v1 import scenes as scenes_api
from backend.app.api.v1.scenes import (
    BlueprintGenerateRangeRequest,
    BlueprintTreatmentRequest,
    LlmConfigOverride,
    _engine_kwargs_from_llm_config,
    check_llm_connection,
    generate_blueprint_range,
    generate_blueprint_treatment,
)
from backend.app.core.config import get_settings
from backend.app.domain.blueprint_presets import resolve_blueprint_contract
from backend.app.domain.scene_beat_sheet import derive_beat_scaffold
from backend.app.domain.screenwriter import PolyaScreenwriterEngine, get_act_bounds

ASPECTS = [
    "cold_open_impact", "plant_and_payoff_integrity", "theme_duality_subtext",
    "fair_play_twist", "micro_fluctuation", "climax_convergence",
]
SECRET = "UNIT-TEST-SECRET-KEY-12345"


def _contract(total=50):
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
                "prompt_block": "SELECTED BLUEPRINT MARKER " + ("blueprint word " * 40),
                "act_mandates": {"1": "m1", "2": "m2", "3": "m3", "4": "m4"},
            },
            "evaluation_srt_refs": [],
            "readiness_status": "siap_pakai",
            "is_active": True,
        },
    )


def _treatment_with_beats(total=50):
    bounds = get_act_bounds(total, "4_act")
    treatment = {
        "title": "Range Film",
        "logline": "A courier crosses the city.",
        "theme": "Trust",
        "structure_type": "4_act",
        "acts": [
            {
                "act_number": idx,
                "start_scene": start,
                "end_scene": end,
                "act_title": f"Act {idx}",
                "dramatic_goal": f"Goal {idx}",
                "key_beat": f"Beat {idx}",
            }
            for idx, (start, end) in enumerate(bounds, start=1)
        ],
    }
    beats = derive_beat_scaffold(treatment, total_scenes=total, act_bounds=bounds)
    beat_dicts = [b.model_dump(mode="json") for b in beats]
    for beat in beat_dicts:
        n = int(beat["scene_number"])
        beat["narrative_goal"] = f"BEATGOAL{n} hero attempts action {n} against obstacle {n}"
    treatment["scene_beat_sheet"] = beat_dicts
    return treatment


def _scene_payload(number):
    return {
        "scene_number": number,
        "slugline": f"INT. PLACE {number} - DAY",
        "narrative_goal": f"Hero attempts action {number} and the situation changes {number}",
        "dialogue": f"Line for scene {number} spoken now.",
        "speaking_character": "Hero",
        "retention_mechanisms": [],
        "plant_phrases": [],
        "payoff_action": "",
        "action_lines": [f"Hero acts in place {number}", "Obstacle intervenes here"],
        "transition_intent": "HARD_CUT",
        "visual_motif_cue": "clock",
    }


def _chunk_payload_from_prompt(messages, **_kwargs):
    prompt = messages[1]["content"]
    match = re.search(r"Write exactly \d+ scenes: Scene (\d+) to Scene (\d+)", prompt)
    assert match, "chunk prompt must state its exact scene range"
    start, end = int(match.group(1)), int(match.group(2))
    return {
        "act_summary": f"Scenes {start}-{end} summarized here.",
        "scenes": [_scene_payload(n) for n in range(start, end + 1)],
    }


# --- Engine override behavior -------------------------------------------------

def test_explicit_model_overrides_phase_routing():
    engine = PolyaScreenwriterEngine(
        base_url="  https://llm.test/v1  ", api_key=SECRET, model="custom-model"
    )
    assert engine.base_url == "https://llm.test/v1"
    assert engine.api_key == SECRET
    assert engine._phase_model("scene") == "custom-model"
    assert engine._phase_model("treatment") == "custom-model"
    assert engine._phase_model("judge") == "custom-model"


def test_empty_overrides_fall_back_to_env_defaults():
    settings = get_settings()
    engine = PolyaScreenwriterEngine(base_url="", api_key="", model="")
    assert engine.base_url == settings.effective_llm_base_url
    assert engine._phase_model("scene") == settings.screenwriter_model_scene
    assert engine._explicit_model_override is False


def test_engine_kwargs_helper_strips_empty_values():
    assert _engine_kwargs_from_llm_config(None) == {}
    cfg = LlmConfigOverride(base_url="  ", api_key="", model="custom-model")
    assert _engine_kwargs_from_llm_config(cfg) == {"model": "custom-model"}
    cfg_full = LlmConfigOverride(
        provider_name="P", base_url="https://llm.test/v1", api_key=SECRET, model="m1"
    )
    assert _engine_kwargs_from_llm_config(cfg_full) == {
        "provider_name": "P",
        "base_url": "https://llm.test/v1",
        "api_key": SECRET,
        "model": "m1",
    }


# --- generate_scene_range ------------------------------------------------------

def test_generate_scene_range_cross_act_with_contract():
    engine = PolyaScreenwriterEngine()
    mock = AsyncMock(side_effect=_chunk_payload_from_prompt)
    treatment = _treatment_with_beats(50)
    with patch.object(engine, "_call_llm", new=mock):
        result = asyncio.run(
            engine.generate_scene_range(
                11,
                15,
                50,
                treatment=treatment,
                characters=[{"name": "Hero", "role": "Lead"}],
                blueprint_contract=_contract(50),
                previous_scenes_tail="[PREVIOUS SCENES TAIL]\nTAILMARKER line",
                prior_scene_mechanics={10: ["pattern_interrupt"]},
                prior_scene_locations={10: "PLACE 10"},
            )
        )
    assert [s["scene_number"] for s in result["scenes"]] == [11, 12, 13, 14, 15]
    assert result["act_numbers"] == [1, 2]
    assert [s["act_number"] for s in result["scenes"]] == [1, 1, 2, 2, 2]
    assert result["start_scene"] == 11 and result["end_scene"] == 15
    assert result["act_summary"]
    assert result["diagnostics"]["chunks"] == [
        {"start_scene": 11, "end_scene": 13},
        {"start_scene": 14, "end_scene": 15},
    ]
    assert result["scenes"][0]["scene_beat"]["narrative_goal"].startswith("BEATGOAL11")
    prompt = mock.call_args_list[0][0][0][1]["content"]
    assert "Scene 11 to Scene 15 of 50 total scenes" in prompt
    assert "BEATGOAL11" in prompt
    assert "TAILMARKER" in prompt
    # Cold-open mandate only when the range overlaps the cold-open scenes.
    assert "COLD OPEN ARCHITECTURE" not in prompt


def test_generate_scene_range_subchunks_at_three():
    engine = PolyaScreenwriterEngine()
    mock = AsyncMock(side_effect=_chunk_payload_from_prompt)
    with patch.object(engine, "_call_llm", new=mock):
        result = asyncio.run(
            engine.generate_scene_range(
                1, 13, 50, treatment=_treatment_with_beats(50),
                characters=[{"name": "Hero", "role": "Lead"}],
            )
        )
    assert [s["scene_number"] for s in result["scenes"]] == list(range(1, 14))
    assert mock.call_count == 5
    assert result["diagnostics"]["chunks"] == [
        {"start_scene": 1, "end_scene": 3},
        {"start_scene": 4, "end_scene": 6},
        {"start_scene": 7, "end_scene": 9},
        {"start_scene": 10, "end_scene": 12},
        {"start_scene": 13, "end_scene": 13},
    ]
    second_prompt = mock.call_args_list[1][0][0][1]["content"]
    assert "Direct Narrative Handover" in second_prompt


def test_generate_scene_range_chunk_callback_fires_per_chunk():
    # Per-chunk snapshot hook: fires once per validated internal chunk so
    # the handler can commit scenes incrementally instead of at range end.
    engine = PolyaScreenwriterEngine()
    seen: list[list[int]] = []

    async def _cb(chunk_scenes):
        seen.append([int(s["scene_number"]) for s in chunk_scenes])

    engine._on_chunk_scenes = _cb
    mock = AsyncMock(side_effect=_chunk_payload_from_prompt)
    with patch.object(engine, "_call_llm", new=mock):
        result = asyncio.run(
            engine.generate_scene_range(
                1, 13, 50, treatment=_treatment_with_beats(50),
                characters=[{"name": "Hero", "role": "Lead"}],
            )
        )
    assert [s["scene_number"] for s in result["scenes"]] == list(range(1, 14))
    assert seen == [[1, 2, 3], [4, 5, 6], [7, 8, 9], [10, 11, 12], [13]]


def test_generate_scene_range_repair_retry_recovers_missing_scene():
    engine = PolyaScreenwriterEngine()

    # First call omits scene 13; the repair retry returns only scene 13.
    mock = AsyncMock(side_effect=[{"act_summary": "partial", "scenes": [_scene_payload(11), _scene_payload(12)]}, {"act_summary": "repaired", "scenes": [_scene_payload(13)]}])
    with patch.object(engine, "_call_llm", new=mock):
        result = asyncio.run(
            engine.generate_scene_range(
                11, 13, 50, treatment=_treatment_with_beats(50),
                characters=[{"name": "Hero", "role": "Lead"}],
            )
        )
    assert [s["scene_number"] for s in result["scenes"]] == [11, 12, 13]
    assert mock.call_count == 2
    repair_prompt = mock.call_args_list[1][0][0][1]["content"]
    assert "REPAIR RETRY" in repair_prompt and "13" in repair_prompt


def test_generate_scene_range_partial_after_failed_repair():
    # New partial contract: scene 11 (valid) is kept, 12/13 are recorded as
    # per-scene failures with specific errors instead of raising and losing
    # the whole range. Bounded: initial + CHUNK_SCENE_RETRY_MAX retries.
    engine = PolyaScreenwriterEngine()
    incomplete = {"act_summary": "partial", "scenes": [_scene_payload(11)]}
    mock = AsyncMock(return_value=incomplete)
    with patch.object(engine, "_call_llm", new=mock):
        result = asyncio.run(
            engine.generate_scene_range(
                11, 13, 50, treatment=_treatment_with_beats(50),
                characters=[{"name": "Hero", "role": "Lead"}],
            )
        )
    assert [s["scene_number"] for s in result["scenes"]] == [11]
    assert result["partial"] is True
    assert result["complete"] is False
    assert result["failed_scenes"] == [12, 13]
    failures = {f["scene_number"]: f["error"] for f in result["scene_failures"]}
    assert "not returned" in failures[12] and "not returned" in failures[13]
    assert mock.call_count == 3
    # Directed retry prompt carries the specific missing-scene reason.
    retry_prompt = mock.call_args_list[1][0][0][1]["content"]
    assert "VALIDATION FAILED" in retry_prompt
    assert "scene 12" in retry_prompt and "scene 13" in retry_prompt


def test_generate_scene_range_invalid_retry_does_not_overwrite_valid_scene():
    engine = PolyaScreenwriterEngine()
    good11 = _scene_payload(11)
    bad12 = _scene_payload(12)
    bad12["dialogue"] = ""
    bad12["dialogue_lines"] = []
    bad11 = _scene_payload(11)
    bad11["slugline"] = ""
    good12 = _scene_payload(12)
    mock = AsyncMock(side_effect=[
        {"act_summary": "first", "scenes": [good11, bad12]},
        {"act_summary": "retry", "scenes": [bad11, good12]},
    ])
    with patch.object(engine, "_call_llm", new=mock):
        result = asyncio.run(
            engine.generate_scene_range(
                11, 12, 50, treatment=_treatment_with_beats(50),
                characters=[{"name": "Hero", "role": "Lead"}],
            )
        )
    assert [s["scene_number"] for s in result["scenes"]] == [11, 12]
    assert result["partial"] is False
    # Scene 11 kept its first valid slugline; the invalid retry entry for
    # 11 (empty slugline) must not overwrite it.
    assert result["scenes"][0]["slugline"] == good11["slugline"]
    # Retry prompt named scene 12's specific contract error.
    retry_prompt = mock.call_args_list[1][0][0][1]["content"]
    assert "scene 12" in retry_prompt and "dialogue" in retry_prompt


def test_validate_beats_for_range_empty_and_flat_emotion_fail():
    from backend.app.domain.scene_beat_sheet import SceneBeat, validate_beats_for_range

    errors = validate_beats_for_range([], start=4, end=6, act_number=2, total_scenes=12)
    assert any("missing scenes: [4, 5, 6]" in e for e in errors)

    beat = SceneBeat(
        scene_number=4,
        act_number=2,
        narrative_goal="Hero acts",
        dramatic_objective="Change state",
        character_objective="Hero wants out",
        conflict="Opposition",
        obstacle="Blocked door",
        emotional_state_before="Calm",
        emotional_state_after="calm",
        information_revealed="New fact",
        decision_or_reversal="Chooses to stay",
    )
    errors = validate_beats_for_range([beat], start=4, end=4, act_number=2, total_scenes=12)
    assert any("must differ" in e for e in errors)


def test_generate_scene_range_rejects_invalid_bounds():
    engine = PolyaScreenwriterEngine()
    for start, end, total in [(0, 5, 50), (11, 10, 50), (45, 55, 50)]:
        with pytest.raises(ValueError, match="Invalid scene range"):
            asyncio.run(engine.generate_scene_range(start, end, total, treatment={}))


# --- generate-range handler validation ------------------------------------------

def test_generate_range_handler_rejects_more_than_15_scenes():
    payload = BlueprintGenerateRangeRequest(start_scene=1, end_scene=16, total_scenes=50)
    with pytest.raises(HTTPException) as exc_info:
        asyncio.run(
            generate_blueprint_range(
                "project-1", payload, current_user=MagicMock(), session=MagicMock()
            )
        )
    assert exc_info.value.status_code == 422
    assert "maximum 15" in exc_info.value.detail


@pytest.mark.parametrize(
    "kwargs",
    [
        {"start_scene": 0, "end_scene": 5, "total_scenes": 50},
        {"start_scene": 10, "end_scene": 5, "total_scenes": 50},
        {"start_scene": 45, "end_scene": 55, "total_scenes": 50},
        {"start_scene": 1, "end_scene": 5, "total_scenes": 50, "batch_size": 16},
        {"start_scene": 1, "end_scene": 5, "total_scenes": 50, "batch_size": 0},
    ],
)
def test_generate_range_handler_rejects_invalid_ranges(kwargs):
    payload = BlueprintGenerateRangeRequest(**kwargs)
    with pytest.raises(HTTPException) as exc_info:
        asyncio.run(
            generate_blueprint_range(
                "project-1", payload, current_user=MagicMock(), session=MagicMock()
            )
        )
    assert exc_info.value.status_code == 422


# --- treatment handler ignores card llm_config (verified phase routing) ----------

class _FakeColdOpen:
    def model_dump(self, mode=None):
        return {"enabled": False}


class _FakeContract:
    class _Cfg:
        cold_open = _FakeColdOpen()
        structure_type = "4_act"

    class _Overrides:
        target_style_code = None

    class _QC:
        def model_dump(self, mode=None):
            return {}

    screenwriter_config = _Cfg()
    user_overrides = _Overrides()
    qc_thresholds = _QC()

    def model_dump(self, mode=None):
        return {"preset_id": "fake-contract"}


class _ExecResult:
    def scalar_one_or_none(self):
        return None


def test_treatment_handler_honors_complete_llm_config_card_override():
    captured = {}

    class FakeEngine:
        def __init__(self, **kwargs):
            captured.update(kwargs)

        async def generate_master_treatment(self, **_kw):
            return {"title": "From Fake", "acts": [{"act_number": 1}]}

    project = MagicMock()
    project.id = uuid.uuid4()
    project.title = "Fake Film"
    project.settings = {}
    project.target_style_code = "#Style 01"
    session = MagicMock()
    session.execute = AsyncMock(return_value=_ExecResult())
    session.commit = AsyncMock()

    payload = BlueprintTreatmentRequest(
        total_scenes=12,
        allow_cast_generation=True,
        llm_config=LlmConfigOverride(
            base_url="https://llm.test/v1", api_key=SECRET, model="custom-model"
        ),
    )
    with (
        patch.object(scenes_api, "_resolve_project", new=AsyncMock(return_value=project)),
        patch.object(scenes_api, "_load_cast_with_states", new=AsyncMock(return_value=([], [], {}))),
        patch.object(scenes_api, "_resolve_project_context_resilient", return_value=(MagicMock(), None)),
        patch.object(scenes_api, "_resolve_active_blueprint_contract", new=AsyncMock(return_value=_FakeContract())),
        patch.object(scenes_api, "PolyaScreenwriterEngine", FakeEngine),
    ):
        result = asyncio.run(
            generate_blueprint_treatment(
                "project-1", payload, current_user=MagicMock(), session=session
            )
        )
    # A complete generate-page card is honoured for treatment as-is.
    assert captured == {
        "base_url": "https://llm.test/v1",
        "api_key": SECRET,
        "model": "custom-model",
    }
    assert SECRET not in str(result)


# --- check-llm-connection ---------------------------------------------------------

class _FakeResp:
    def __init__(self, status_code):
        self.status_code = status_code
        self.text = ""


def _fake_async_client(get_status=200, post_status=200, get_exc=None, post_exc=None):
    seen = {}

    class FakeClient:
        def __init__(self, timeout=None):
            seen["timeout"] = timeout

        async def __aenter__(self):
            return self

        async def __aexit__(self, *args):
            return False

        async def get(self, url, headers=None):
            seen["get_url"] = url
            seen["get_headers"] = headers or {}
            if get_exc is not None:
                raise get_exc
            return _FakeResp(get_status)

        async def post(self, url, headers=None, json=None):
            seen["post_url"] = url
            seen["post_headers"] = headers or {}
            seen["post_json"] = json
            if post_exc is not None:
                raise post_exc
            return _FakeResp(post_status)

    return FakeClient, seen


def _run_check(payload, client_factory):
    with (
        patch.object(scenes_api, "_resolve_project", new=AsyncMock(return_value=MagicMock())),
        patch.object(scenes_api.httpx, "AsyncClient", client_factory),
    ):
        return asyncio.run(
            check_llm_connection(
                "project-1", payload, current_user=MagicMock(), session=MagicMock()
            )
        )


def test_check_llm_connection_chat_ping_verifies_key_and_model():
    factory, seen = _fake_async_client(post_status=200)
    payload = LlmConfigOverride(
        provider_name="TestProv",
        base_url="https://llm.test/v1/",
        api_key=SECRET,
        model="m1",
    )
    result = _run_check(payload, factory)
    assert result["ok"] is True
    assert result["status"] == "ok"
    assert result["probe"] == "chat_completions"
    assert result["probe_mode"] == "POST /chat/completions ping"
    assert result["model_compatibility_verified"] is True
    assert result["model_compatibility_note"] is None
    assert result["base_url"] == "https://llm.test/v1"
    assert result["model"] == "m1"
    assert result["provider_name"] == "TestProv"
    assert isinstance(result["latency_ms"], int) and result["latency_ms"] >= 0
    assert seen["post_url"] == "https://llm.test/v1/chat/completions"
    assert seen["post_json"]["model"] == "m1"
    assert seen["post_headers"]["Authorization"] == f"Bearer {SECRET}"
    # A passing chat ping already proves reachability + auth + model; GET
    # /models (which answers 200 with no key at all) must not be the verdict.
    assert "get_url" not in seen
    assert SECRET not in str(result)


def test_check_llm_connection_does_not_trust_unauthenticated_models_endpoint():
    """Regression guard: GET /models 200 + chat ping 401 must report an error.

    9Router answers HTTP 200 on GET /models without any Authorization header,
    so the old /models-first order showed a bogus API key as "connected".
    """
    factory, seen = _fake_async_client(get_status=200, post_status=401)
    payload = LlmConfigOverride(
        provider_name="TestProv", base_url="https://llm.test/v1", api_key=SECRET, model="m1"
    )
    result = _run_check(payload, factory)
    assert result["ok"] is False
    assert result["status"] == "error"
    assert result["probe"] == "chat_completions"
    assert result["model_compatibility_verified"] is False
    assert result["upstream_status"] == 401
    assert "GET /models returned HTTP 200" in result["message"]
    assert seen["get_url"] == "https://llm.test/v1/models"
    assert SECRET not in str(result)


def test_check_llm_connection_upstream_failure_returns_error_body():
    factory, _seen = _fake_async_client(get_status=401, post_status=401)
    payload = LlmConfigOverride(base_url="https://llm.test/v1", api_key=SECRET, model="m1")
    result = _run_check(payload, factory)
    assert result["ok"] is False
    assert result["status"] == "error"
    assert result["upstream_status"] == 401
    assert SECRET not in str(result)


def test_check_llm_connection_transport_error_returns_error_body():
    request = httpx.Request("POST", "https://llm.test/v1/chat/completions")
    factory, _seen = _fake_async_client(post_exc=httpx.ConnectError("boom", request=request))
    payload = LlmConfigOverride(base_url="https://llm.test/v1", api_key=SECRET, model="m1")
    result = _run_check(payload, factory)
    assert result["ok"] is False
    assert result["status"] == "error"
    assert SECRET not in str(result)


def test_check_llm_connection_rejects_non_http_scheme():
    factory, _seen = _fake_async_client()
    payload = LlmConfigOverride(base_url="ftp://llm.test/v1", api_key=SECRET, model="m1")
    result = _run_check(payload, factory)
    assert result["ok"] is False
    assert "http" in result["message"]
    assert SECRET not in str(result)
