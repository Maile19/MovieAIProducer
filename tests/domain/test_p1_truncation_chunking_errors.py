"""Focused P1 regression tests: truncation splitting, shared chunk size, 502/504 mapping.

Strict no-mock guarantee: truncated/failed scenes are never fabricated; all LLM
calls in these tests are deterministic fakes with zero network access.
"""

from __future__ import annotations

import asyncio
import json
import re
from unittest.mock import AsyncMock, MagicMock, patch

import httpx
import pytest
from fastapi import HTTPException

from backend.app.api.v1 import scenes as scenes_api
from backend.app.core.config import Settings, get_settings
from backend.app.domain import generation_log as genlog
from backend.app.domain import screenwriter as sw
from backend.app.domain.scene_beat_sheet import derive_beat_scaffold
from backend.app.domain.screenwriter import (
    PolyaScreenwriterEngine,
    TruncatedLLMOutputError,
    _halve_missing_ranges,
    get_act_bounds,
)


def _scene_payload(num: int) -> dict:
    return {
        "scene_number": num,
        "slugline": f"INT. STUDIO {num} - DAY",
        "narrative_goal": f"Hero attempts maneuver {num} and the tension shifts {num}",
        "dialogue": f"Move now for beat {num}.",
        "speaking_character": "Hero",
        "retention_mechanisms": [],
        "plant_phrases": [],
        "payoff_action": "",
        "action_lines": [f"Hero enters studio {num}", "Obstacle blocks the door"],
        "transition_intent": "HARD_CUT",
        "visual_motif_cue": "watch",
    }


def _treatment_with_beats(total: int = 12) -> dict:
    bounds = get_act_bounds(total, "4_act")
    treatment = {
        "title": "P1 Test Film",
        "logline": "A courier races a closing bridge.",
        "theme": "Urgency",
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
    treatment["scene_beat_sheet"] = [b.model_dump(mode="json") for b in beats]
    return treatment


def _extract_range(messages: list[dict], pattern: str) -> tuple[int, int]:
    match = re.search(pattern, messages[1]["content"])
    assert match, f"Expected scene range pattern {pattern!r} in prompt"
    return int(match.group(1)), int(match.group(2))


# --- (1) Shared Settings.screenwriter_scene_chunk_size == 3 -------------------


def test_shared_chunk_size_setting_default_and_env_override(monkeypatch):
    monkeypatch.delenv("SCREENWRITER_SCENE_CHUNK_SIZE", raising=False)
    s_default = Settings(_env_file=None)
    assert s_default.screenwriter_scene_chunk_size == 3

    monkeypatch.setenv("SCREENWRITER_SCENE_CHUNK_SIZE", "2")
    s_override = Settings(_env_file=None)
    assert s_override.screenwriter_scene_chunk_size == 2


def test_act_and_range_both_honor_shared_chunk_size():
    treatment = _treatment_with_beats(24)
    bounds = get_act_bounds(24, "4_act")
    act1_start, act1_end = bounds[0]
    engine = PolyaScreenwriterEngine()
    engine.scene_chunk_size = 3

    act_ranges: list[tuple[int, int]] = []

    async def fake_act_llm(messages, **_kw):
        s, e = _extract_range(messages, r"Write exactly \d+ scenes from Scene (\d+) to Scene (\d+)")
        act_ranges.append((s, e))
        return {"act_summary": "ok", "scenes": [_scene_payload(n) for n in range(s, e + 1)]}

    with patch.object(engine, "_call_llm", new=AsyncMock(side_effect=fake_act_llm)):
        act_res = asyncio.run(
            engine.generate_act_scenes(
                act_number=1,
                total_scenes=24,
                treatment=treatment,
                characters=[{"name": "Hero", "role": "Lead"}],
            )
        )
    assert act_ranges
    assert all((e - s + 1) <= 3 for s, e in act_ranges)
    assert [s["scene_number"] for s in act_res["scenes"]] == list(range(act1_start, act1_end + 1))

    range_calls: list[tuple[int, int]] = []

    async def fake_range_llm(messages, **_kw):
        s, e = _extract_range(messages, r"Write exactly \d+ scenes: Scene (\d+) to Scene (\d+)")
        range_calls.append((s, e))
        return {"act_summary": "ok", "scenes": [_scene_payload(n) for n in range(s, e + 1)]}

    with patch.object(engine, "_call_llm", new=AsyncMock(side_effect=fake_range_llm)):
        range_res = asyncio.run(
            engine.generate_scene_range(
                1, 7, 24,
                treatment=treatment,
                characters=[{"name": "Hero", "role": "Lead"}],
            )
        )
    assert range_calls == [(1, 3), (4, 6), (7, 7)]
    assert len(range_res["scenes"]) == 7


# --- (2) finish_reason == "length" retry / recursive chunk-halving ------------


def test_halve_missing_ranges_splits_down_to_one():
    assert _halve_missing_ranges([1, 2, 3]) == [(1, 2), (3, 3)]
    assert _halve_missing_ranges([1, 2]) == [(1, 1), (2, 2)]
    assert _halve_missing_ranges([5]) == [(5, 5)]
    assert _halve_missing_ranges([1, 3, 4]) == [(1, 1), (3, 3), (4, 4)]


def test_call_llm_truncated_unparseable_scene_raises_immediately(monkeypatch, tmp_path):
    monkeypatch.setattr(sw, "_MODEL_FAILURE_LOG", tmp_path / "failures.log")
    sw._MODEL_LAST_CALL_AT.clear()
    sw._MODEL_COOLDOWN_UNTIL.clear()
    monkeypatch.setenv("POLYA_LLM_MIN_INTERVAL_S", "0")

    calls = 0

    class _FakeResp:
        status_code = 200
        text = ""
        headers = {}

        async def aiter_lines(self):
            yield 'data: {"choices":[{"delta":{"content":"{\\"scenes\\":[{\\"scene_number\\":1"},"finish_reason":"length"}]}'
            yield "data: [DONE]"

    class _FakeClient:
        def __init__(self, timeout=None):
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, *exc):
            return False

        def stream(self, method, url, headers=None, json=None):
            nonlocal calls
            calls += 1

            class _CM:
                async def __aenter__(self):
                    return _FakeResp()

                async def __aexit__(self, *exc):
                    return False

            return _CM()

    engine = PolyaScreenwriterEngine.__new__(PolyaScreenwriterEngine)
    engine.base_url = "http://llm.test/v1"
    engine.api_key = "test-key"
    engine.model = "geminis"
    engine._explicit_model_override = False
    engine.timeout = 5.0
    engine.batch_timeout = 0
    engine.cancel_event = None
    engine.last_call_provenance = {}
    engine.provider_name = "TestProvider"
    engine._explicit_card_credentials = False
    engine._explicit_offrouter = False
    engine._configured_base_url = engine.base_url
    engine._configured_api_key = engine.api_key
    monkeypatch.setattr(sw.httpx, "AsyncClient", _FakeClient)

    with pytest.raises(TruncatedLLMOutputError, match="finish_reason=length"):
        asyncio.run(engine._call_llm([{"role": "user", "content": "go"}], phase="scene"))
    # No wasted full JSON repair call on a truncated scene chunk.
    assert calls == 1
    assert engine.last_call_provenance["truncated"] is True


def test_range_truncation_splits_recursively_down_to_one(monkeypatch, tmp_path):
    monkeypatch.setattr(sw, "_MODEL_FAILURE_LOG", tmp_path / "failures.log")
    engine = PolyaScreenwriterEngine()
    engine.scene_chunk_size = 3
    seen: list[tuple[int, int]] = []

    async def fake_llm(messages, **_kw):
        s, e = _extract_range(messages, r"Write exactly \d+ scenes: Scene (\d+) to Scene (\d+)")
        seen.append((s, e))
        if e - s + 1 > 1:
            engine.last_call_provenance = {"finish_reason": "length", "truncated": True}
            raise TruncatedLLMOutputError("incomplete JSON")
        engine.last_call_provenance = {"finish_reason": "stop", "truncated": False}
        return {"act_summary": f"s{s}", "scenes": [_scene_payload(s)]}

    with patch.object(engine, "_call_llm", new=AsyncMock(side_effect=fake_llm)):
        result = asyncio.run(
            engine.generate_scene_range(
                1, 3, 12,
                treatment=_treatment_with_beats(12),
                characters=[{"name": "Hero", "role": "Lead"}],
            )
        )

    assert seen == [(1, 3), (1, 2), (1, 1), (2, 2), (3, 3)]
    assert [s["scene_number"] for s in result["scenes"]] == [1, 2, 3]
    assert result["complete"] is True and result["partial"] is False
    assert result["used_fallback"] is False


def test_range_truncated_full_json_is_not_silently_accepted(monkeypatch, tmp_path):
    monkeypatch.setattr(sw, "_MODEL_FAILURE_LOG", tmp_path / "failures.log")
    engine = PolyaScreenwriterEngine()
    engine.scene_chunk_size = 3
    seen: list[tuple[int, int]] = []

    async def fake_llm(messages, **_kw):
        s, e = _extract_range(messages, r"Write exactly \d+ scenes: Scene (\d+) to Scene (\d+)")
        seen.append((s, e))
        if (s, e) == (1, 3):
            # All 3 minimal fields present, BUT finish_reason == "length"
            engine.last_call_provenance = {"finish_reason": "length", "truncated": True}
            return {"act_summary": "cut", "scenes": [_scene_payload(1), _scene_payload(2), _scene_payload(3)]}
        engine.last_call_provenance = {"finish_reason": "stop", "truncated": False}
        return {"act_summary": "clean", "scenes": [_scene_payload(n) for n in range(s, e + 1)]}

    with patch.object(engine, "_call_llm", new=AsyncMock(side_effect=fake_llm)):
        result = asyncio.run(
            engine.generate_scene_range(
                1, 3, 12,
                treatment=_treatment_with_beats(12),
                characters=[{"name": "Hero", "role": "Lead"}],
            )
        )

    # Trailing scene 3 was dropped and re-requested on its own.
    assert seen == [(1, 3), (3, 3)]
    assert [s["scene_number"] for s in result["scenes"]] == [1, 2, 3]
    assert result["complete"] is True


def test_act_single_scene_persistent_truncation_never_fabricates_mock(monkeypatch, tmp_path):
    monkeypatch.setattr(sw, "_MODEL_FAILURE_LOG", tmp_path / "failures.log")
    engine = PolyaScreenwriterEngine()
    engine.scene_chunk_size = 3

    async def fake_llm(messages, **_kw):
        s, e = _extract_range(messages, r"Write exactly \d+ scenes from Scene (\d+) to Scene (\d+)")
        if s <= 1 <= e:
            engine.last_call_provenance = {"finish_reason": "length", "truncated": True}
            if s == e == 1:
                return {"act_summary": "cut", "scenes": [_scene_payload(1)]}
            raise TruncatedLLMOutputError("cut off")
        engine.last_call_provenance = {"finish_reason": "stop", "truncated": False}
        return {"act_summary": "ok", "scenes": [_scene_payload(n) for n in range(s, e + 1)]}

    with patch.object(engine, "_call_llm", new=AsyncMock(side_effect=fake_llm)):
        res = asyncio.run(
            engine.generate_act_scenes(
                act_number=1,
                total_scenes=12,
                treatment=_treatment_with_beats(12),
                characters=[{"name": "Hero", "role": "Lead"}],
            )
        )

    assert res["partial"] is True
    assert res["used_fallback"] is False
    assert 1 in res["failed_scenes"]
    assert all(s["scene_number"] != 1 for s in res["scenes"])
    err_1 = next(f["error"] for f in res["scene_failures"] if f["scene_number"] == 1)
    assert "truncated" in err_1.lower() and "length" in err_1.lower()


# --- (3) Canonical 502 / 504 mapping in scenes.py -----------------------------


def _dummy_writer(prov: dict):
    w = MagicMock()
    w.last_call_provenance = prov
    return w


def test_canonical_error_mapping_timeout_returns_504():
    writer = _dummy_writer({"request_id": "req-1", "model_actual": "geminis", "attempts": 2})
    req = httpx.Request("POST", "http://127.0.0.1:8080/v1/chat/completions")
    read_timeout = httpx.ReadTimeout("read timed out", request=req)
    wrapped = RuntimeError("Polya AI Screenwriter call failed")
    wrapped.__cause__ = read_timeout

    with pytest.raises(HTTPException) as exc_info:
        scenes_api._raise_canonical_llm_http_error(
            wrapped, writer=writer, label="Treatment generation"
        )
    assert exc_info.value.status_code == 504
    assert exc_info.value.headers["X-LLM-Error-Code"] == "llm_timeout"
    assert exc_info.value.headers["X-Request-Id"] == "req-1"
    assert "model_actual=geminis" in exc_info.value.detail
    assert "attempts=2" in exc_info.value.detail


def test_canonical_error_mapping_401_auth_error_sanitized_502():
    writer = _dummy_writer(
        {"request_id": "req-auth", "model_actual": "muse", "attempts": 1, "http_status": 401}
    )
    exc = RuntimeError(
        "Polya AI LLM returned HTTP 401 (phase=treatment, model=muse): "
        "Invalid Bearer sk-supersecretkey123456789"
    )
    with pytest.raises(HTTPException) as exc_info:
        scenes_api._raise_canonical_llm_http_error(
            exc, writer=writer, label="Treatment generation"
        )
    assert exc_info.value.status_code == 502
    assert exc_info.value.headers["X-LLM-Error-Code"] == "llm_upstream_auth_error"
    assert "sk-supersecretkey123456789" not in exc_info.value.detail
    assert "[REDACTED]" in exc_info.value.detail
    assert "upstream_status=401" in exc_info.value.detail
    assert "request_id=req-auth" in exc_info.value.detail


def test_canonical_error_mapping_429_preserves_retry_after():
    writer = _dummy_writer(
        {
            "request_id": "req-rl",
            "model_actual": "geminis",
            "attempts": 2,
            "http_status": 429,
            "provider_cooldown_s": 42.3,
        }
    )
    exc = RuntimeError("Polya AI LLM returned HTTP 429 (phase=scene, model=geminis): rate limited")
    with pytest.raises(HTTPException) as exc_info:
        scenes_api._raise_canonical_llm_http_error(
            exc, writer=writer, label="Act 1 generation"
        )
    assert exc_info.value.status_code == 502
    assert exc_info.value.headers["X-LLM-Error-Code"] == "llm_upstream_rate_limited"
    assert exc_info.value.headers["Retry-After"] == "43"
    assert "retry_after=43s" in exc_info.value.detail


def test_tracked_generation_marks_http_504_as_timeout():
    pid = "test-p1-tracked-504"
    genlog.reset_for_tests(pid)
    try:
        async def run():
            async with scenes_api._tracked_generation(pid, "treatment"):
                raise HTTPException(status_code=504, detail="upstream timed out")

        with pytest.raises(HTTPException) as exc_info:
            asyncio.run(run())
        assert exc_info.value.status_code == 504
        assert scenes_api._generation_status(pid)["status"] == "timeout"
    finally:
        genlog.reset_for_tests(pid)


def test_treatment_timeout_maps_to_http_504():
    from backend.app.api.v1.scenes import BlueprintTreatmentRequest, generate_blueprint_treatment
    from tests.domain.test_treatment_transaction_safety import _patches, _project, _session, _state

    state = _state(3)

    class TimeoutEngine:
        def __init__(self, **_kwargs):
            self.last_call_provenance = {"request_id": "req-to", "model_actual": "geminis", "attempts": 1}

        async def generate_master_treatment(self, **_kwargs):
            raise TimeoutError("LLM batch deadline exceeded (phase=treatment)")

    project = _project()
    session = _session(state)
    payload = BlueprintTreatmentRequest(total_scenes=12, clear_existing=False, allow_cast_generation=True)
    p1, p2, p3, p4, p5 = _patches(project, TimeoutEngine)
    with p1, p2, p3, p4, p5:
        with pytest.raises(HTTPException) as exc_info:
            asyncio.run(
                generate_blueprint_treatment(
                    "project-1", payload, current_user=MagicMock(), session=session
                )
            )
    assert exc_info.value.status_code == 504
    assert exc_info.value.headers["X-LLM-Error-Code"] == "llm_timeout"
    assert "request_id=req-to" in exc_info.value.detail
