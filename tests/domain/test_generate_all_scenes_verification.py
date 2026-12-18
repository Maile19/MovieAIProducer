"""Generate-All-Scenes verification (Agent 4): mock-only, no live LLM.

Covers Agent 2/3 leftovers with every LLM/HTTP call stubbed:
1. sequential Generate-All loop succeeds end-to-end (engine + API persist);
2. empty/invalid JSON and scene-contract violations -> directed bounded
   retry or a specific error, never a hang (asyncio.wait_for guards; the
   repo has no pytest-timeout plugin, so each hang-risk await is wrapped);
3. batch deadline + cancel stop in-flight work and update registry status;
4. partial failures keep successful scenes (engine result, range commit,
   act delete scope) and report per-scene failures.

No POST to 9Router/Meta: httpx.AsyncClient and engine._call_llm are faked.
Hang guards: asyncio.wait_for(..., timeout<=10) around every long await.
"""

import asyncio
import json
import re
import time
import uuid
from contextlib import ExitStack, asynccontextmanager, suppress
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from fastapi import HTTPException

from backend.app.api.v1 import scenes as scenes_api
from backend.app.api.v1.scenes import (
    BlueprintActGenerateRequest,
    BlueprintGenerateRangeRequest,
    LlmConfigOverride,
    _scene_engine_kwargs_from_llm_config,
    blueprint_generation_status,
    cancel_blueprint_generation,
    generate_blueprint_act,
    generate_blueprint_range,
)
from backend.app.core.config import get_settings
from backend.app.domain import screenwriter as screenwriter_mod
from backend.app.domain.scene_beat_sheet import derive_beat_scaffold
from backend.app.domain.screenwriter import PolyaScreenwriterEngine, get_act_bounds


def _treatment_with_beats(total=50):
    bounds = get_act_bounds(total, "4_act")
    treatment = {
        "title": "Verify Film",
        "logline": "A courier crosses the city.",
        "theme": "Trust",
        "structure_type": "4_act",
        "acts": [
            {"act_number": i, "start_scene": s, "end_scene": e,
             "act_title": f"Act {i}", "dramatic_goal": f"Goal {i}", "key_beat": f"Beat {i}"}
            for i, (s, e) in enumerate(bounds, start=1)
        ],
    }
    beat_dicts = [b.model_dump(mode="json") for b in derive_beat_scaffold(treatment, total_scenes=total, act_bounds=bounds)]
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
        "retention_mechanisms": [], "plant_phrases": [], "payoff_action": "",
        "action_lines": [f"Hero acts in place {number}", "Obstacle intervenes here"],
        "transition_intent": "HARD_CUT", "visual_motif_cue": "clock",
    }


def _chunk_payload_from_prompt(messages, **_kwargs):
    match = re.search(r"Write exactly \d+ scenes: Scene (\d+) to Scene (\d+)", messages[1]["content"])
    assert match, "chunk prompt must state its exact scene range"
    start, end = int(match.group(1)), int(match.group(2))
    return {"act_summary": f"Scenes {start}-{end} summarized.", "scenes": [_scene_payload(n) for n in range(start, end + 1)]}


def _engine(**kw):
    kw.setdefault("base_url", "https://llm.test/v1")
    kw.setdefault("api_key", "test-key")
    kw.setdefault("model", "muse")
    kw.setdefault("timeout", 5.0)
    return PolyaScreenwriterEngine(**kw)


# --- (1) Generate-All sequential loop, mocked LLM -----------------------------

def test_generate_all_loop_sequential_ranges_complete():
    async def main():
        engine = _engine()
        mock = AsyncMock(side_effect=_chunk_payload_from_prompt)
        treatment = _treatment_with_beats(50)
        collected = []
        with patch.object(engine, "_call_llm", new=mock):
            for start, end in [(1, 5), (6, 10), (11, 13)]:  # Auto-Run UI loop shape
                result = await asyncio.wait_for(
                    engine.generate_scene_range(start, end, 50, treatment=treatment,
                                                characters=[{"name": "Hero", "role": "Lead"}]),
                    timeout=10,
                )
                assert result["complete"] is True and result["partial"] is False
                assert result["failed_scenes"] == []
                collected.extend(result["scenes"])
        assert [s["scene_number"] for s in collected] == list(range(1, 14))
        assert all(s["slugline"].strip() and s["dialogue"].strip() for s in collected)

    asyncio.run(main())


# --- (2) empty / invalid JSON at _call_llm layer (httpx faked) -----------------

def _fake_http_client(contents):
    """Fake httpx.AsyncClient serving queued chat-completion contents."""
    queue = list(contents)
    calls = []

    class FakeResp:
        def __init__(self, content):
            self.status_code = 200
            self.text = content
            self.headers = {}
            self._content = content

        def json(self):
            return {"choices": [{"message": {"content": self._content}}]}

        async def aread(self):
            return self.text.encode()

        async def aiter_lines(self):
            # Plain (non-SSE) endpoint: one envelope line, exercising the
            # raw-JSON fallback parse in _post_streaming.
            if self._content:
                yield json.dumps(
                    {"choices": [{"message": {"content": self._content}}]}
                )

    class FakeClient:
        def __init__(self, timeout=None):
            self.timeout = timeout

        async def __aenter__(self):
            return self

        async def __aexit__(self, *args):
            return False

        async def post(self, url, headers=None, json=None):
            calls.append({"url": url, "json": json})
            return FakeResp(queue.pop(0) if queue else "")

        @asynccontextmanager
        async def stream(self, method, url, headers=None, json=None):
            calls.append({"url": url, "json": json})
            yield FakeResp(queue.pop(0) if queue else "")

    return FakeClient, calls


def test_call_llm_empty_response_repair_retry_recovers():
    valid = json.dumps({"scenes": [_scene_payload(1)], "act_summary": "ok"})
    client_cls, calls = _fake_http_client(["", valid])
    engine = _engine(batch_timeout=0)

    async def main():
        with patch.object(screenwriter_mod.httpx, "AsyncClient", client_cls):
            return await asyncio.wait_for(
                engine._call_llm([{"role": "user", "content": "go"}], phase="scene"), timeout=10)

    result = asyncio.run(main())
    assert result["scenes"][0]["scene_number"] == 1
    assert len(calls) == 2
    repair_content = calls[1]["json"]["messages"][-1]["content"]
    assert "response was empty" in repair_content


def test_call_llm_invalid_json_twice_raises_specific_valueerror():
    client_cls, calls = _fake_http_client(["not json {", "still not json"])
    engine = _engine(batch_timeout=0)

    async def main():
        with patch.object(screenwriter_mod.httpx, "AsyncClient", client_cls):
            await engine._call_llm([{"role": "user", "content": "go"}], phase="scene")

    started = time.monotonic()
    with pytest.raises(ValueError, match="Could not parse valid JSON"):
        asyncio.run(main())
    assert time.monotonic() - started < 10  # bounded: 1 attempt + 1 repair, no hang
    assert len(calls) == 2


# --- (2) contract violations -> directed bounded retry / partial --------------

def test_range_empty_scenes_list_partial_with_specific_errors():
    engine = PolyaScreenwriterEngine()
    mock = AsyncMock(return_value={"act_summary": "empty", "scenes": []})

    async def main():
        with patch.object(engine, "_call_llm", new=mock), patch.object(
            engine, "_interruptible_sleep", new=AsyncMock()
        ):
            return await asyncio.wait_for(
                engine.generate_scene_range(11, 12, 50, treatment=_treatment_with_beats(50),
                                            characters=[{"name": "Hero", "role": "Lead"}]),
                timeout=10)

    result = asyncio.run(main())
    assert result["scenes"] == [] and result["partial"] is True
    assert result["failed_scenes"] == [11, 12]
    assert all("not returned" in f["error"] for f in result["scene_failures"])
    assert mock.call_count == 3  # initial + CHUNK_SCENE_RETRY_MAX, bounded
    assert "VALIDATION FAILED" in mock.call_args_list[1][0][0][1]["content"]


def test_range_transient_llm_exception_partial_not_raise():
    engine = PolyaScreenwriterEngine()
    mock = AsyncMock(side_effect=RuntimeError("upstream 502"))

    async def main():
        with patch.object(engine, "_call_llm", new=mock), patch.object(
            engine, "_interruptible_sleep", new=AsyncMock()
        ):
            return await asyncio.wait_for(
                engine.generate_scene_range(11, 12, 50, treatment=_treatment_with_beats(50),
                                            characters=[{"name": "Hero", "role": "Lead"}]),
                timeout=10)

    result = asyncio.run(main())
    assert result["partial"] is True and result["scenes"] == []
    assert result["failed_scenes"] == [11, 12]
    assert all(f["error"].startswith("LLM error:") and "502" in f["error"] for f in result["scene_failures"])
    assert mock.call_count == 3


def test_beat_sheet_per_act_empty_retries_once_then_raises_specific():
    engine = PolyaScreenwriterEngine()
    mock = AsyncMock(return_value={"scene_beat_sheet": []})
    treatment = {"title": "T", "acts": [{"act_number": 1, "dramatic_goal": "g", "key_beat": "k"}]}

    async def main():
        with patch.object(engine, "_call_llm", new=mock):
            await engine._generate_beat_sheet_per_act(treatment, bounds=[(1, 2)])

    with pytest.raises(RuntimeError, match="beat sheet generation failed for Act 1 after retry"):
        asyncio.run(main())
    assert mock.call_count == 2
    retry_prompt = mock.call_args_list[1][0][0][1]["content"]
    assert "VALIDATION FAILED" in retry_prompt and "missing scenes: [1, 2]" in retry_prompt


# --- (3) deadline + cancel at engine level -------------------------------------

def test_range_batch_deadline_aborts_instead_of_partial():
    engine = PolyaScreenwriterEngine()
    calls = {"n": 0}

    async def slow_chunk(messages, **_kw):
        calls["n"] += 1
        await asyncio.sleep(0.6)  # past the 0.3s batch deadline, then valid chunk 1
        return _chunk_payload_from_prompt(messages)

    async def main():
        with patch.object(engine, "_call_llm", new=AsyncMock(side_effect=slow_chunk)), patch.object(
            engine, "_interruptible_sleep", new=AsyncMock()
        ):
            await engine.generate_scene_range(
                1, 13, 50, treatment=_treatment_with_beats(50),
                characters=[{"name": "Hero", "role": "Lead"}], batch_timeout_seconds=0.3)

    started = time.monotonic()
    with pytest.raises(TimeoutError, match="batch deadline exceeded"):
        asyncio.run(main())
    assert time.monotonic() - started < 5
    assert calls["n"] == 1  # stopped before chunk 2; TimeoutError never becomes partial


def test_range_cancel_event_stops_before_next_chunk():
    engine = PolyaScreenwriterEngine()
    event = asyncio.Event()
    calls = {"n": 0}

    async def setting_chunk(messages, **_kw):
        calls["n"] += 1
        event.set()  # user cancels while chunk 1 is in flight
        return _chunk_payload_from_prompt(messages)

    async def main():
        with patch.object(engine, "_call_llm", new=AsyncMock(side_effect=setting_chunk)):
            await asyncio.wait_for(
                engine.generate_scene_range(
                    1, 13, 50, treatment=_treatment_with_beats(50),
                    characters=[{"name": "Hero", "role": "Lead"}], cancel_event=event),
                timeout=10)

    with pytest.raises(asyncio.CancelledError):
        asyncio.run(main())
    assert calls["n"] == 1


class _SlowClient:
    def __init__(self, timeout=None):
        self.timeout = timeout

    async def __aenter__(self):
        return self

    async def __aexit__(self, *args):
        return False

    async def post(self, url, headers=None, json=None):
        await asyncio.sleep(30)
        raise AssertionError("slow post must be interrupted before returning")

    @asynccontextmanager
    async def stream(self, method, url, headers=None, json=None):
        await asyncio.sleep(30)
        raise AssertionError("slow stream must be interrupted before returning")
        yield  # pragma: no cover


def test_call_llm_batch_deadline_interrupts_slow_http():
    engine = _engine(timeout=30.0, batch_timeout=0.3)

    async def main():
        with patch.object(screenwriter_mod.httpx, "AsyncClient", _SlowClient):
            await engine._call_llm([{"role": "user", "content": "go"}], phase="scene")

    started = time.monotonic()
    with pytest.raises(TimeoutError, match="batch deadline exceeded"):
        asyncio.run(main())
    assert time.monotonic() - started < 3


def test_call_llm_cancel_event_interrupts_slow_http():
    async def main():
        event = asyncio.Event()
        engine = _engine(timeout=30.0, batch_timeout=0, cancel_event=event)
        with patch.object(screenwriter_mod.httpx, "AsyncClient", _SlowClient):
            task = asyncio.create_task(engine._call_llm([{"role": "user", "content": "go"}], phase="scene"))
            await asyncio.sleep(0.2)
            event.set()
            await asyncio.wait_for(task, timeout=5)

    started = time.monotonic()
    with pytest.raises(asyncio.CancelledError):
        asyncio.run(main())
    assert time.monotonic() - started < 3


# --- (3) scene-override sanitize (Agent 2 leftover) -----------------------------

def test_scene_engine_kwargs_sanitize_bad_and_keep_good():
    settings = get_settings()
    base = settings.effective_llm_base_url
    bad = _scene_engine_kwargs_from_llm_config(
        LlmConfigOverride(base_url="https://api.meta.ai/v1", api_key="k", model="muse-ember-1.1"))
    # Complete off-router card from the generate page: honoured as-is
    # (engine rotates to 9Router combos on failure).
    assert bad == {"base_url": "https://api.meta.ai/v1", "api_key": "k", "model": "muse-ember-1.1"}
    good = _scene_engine_kwargs_from_llm_config(
        LlmConfigOverride(base_url=base, api_key="k", model="muse"))
    assert good == {"base_url": base, "api_key": "k", "model": "muse"}
    unknown_model = _scene_engine_kwargs_from_llm_config(
        LlmConfigOverride(base_url=base, api_key="k", model="muse-ember-1.1"))
    assert unknown_model == {"base_url": base, "api_key": "k"}  # model only dropped


def test_scene_engine_kwargs_drops_stale_muse_card_override(monkeypatch):
    # Browser card persists model=muse (NineRouter preset default) and
    # would win over env phase routing; once the operator reroutes the
    # configured scene model away from muse, the stale override is
    # dropped so phase routing (geminis) applies instead of 404s.
    from types import SimpleNamespace

    base = get_settings().effective_llm_base_url
    fake = SimpleNamespace(
        effective_llm_base_url=base,
        screenwriter_model_scene="geminis",
        screenwriter_model_treatment="geminis",
        screenwriter_model_act="geminis",
        screenwriter_model_dialogue="geminis",
    )
    monkeypatch.setattr(scenes_api, "get_settings", lambda: fake)
    stale = _scene_engine_kwargs_from_llm_config(
        LlmConfigOverride(base_url=base, api_key="k", model="muse"))
    assert stale == {"base_url": base, "api_key": "k"}  # model dropped only
    kept = _scene_engine_kwargs_from_llm_config(
        LlmConfigOverride(base_url=base, api_key="k", model="geminis"))
    assert kept["model"] == "geminis"


# --- (3) generation registry: cancel/status scoping ------------------------------

def test_tracked_generation_cancel_stops_only_matching_project():
    async def main():
        started_a, started_b = asyncio.Event(), asyncio.Event()

        async def run(started):
            async with scenes_api._tracked_generation("proj-x", "generate-range"):
                started.set()
                await asyncio.sleep(30)

        async def run_b():
            async with scenes_api._tracked_generation("proj-y", "generate-range"):
                started_b.set()
                await asyncio.sleep(30)

        task_a = asyncio.create_task(run(started_a))
        await asyncio.wait_for(started_a.wait(), timeout=5)
        _status_x = scenes_api._generation_status("proj-x")
        assert _status_x["status"] == "running"
        assert _status_x["kind"] == "generate-range"
        assert _status_x["running"] is True
        assert "log" in _status_x  # live-log snapshot merged into status
        task_b = asyncio.create_task(run_b())
        await asyncio.wait_for(started_b.wait(), timeout=5)

        cancelled = scenes_api._cancel_generation("proj-x")
        assert cancelled["cancelled"] is True and cancelled["status"] == "cancelled"
        with suppress(asyncio.CancelledError):
            await asyncio.wait_for(task_a, timeout=5)
        assert scenes_api._generation_status("proj-x")["status"] == "cancelled"
        assert scenes_api._generation_status("proj-x")["running"] is False
        # Other project untouched; re-cancel of finished run is a no-op.
        assert scenes_api._generation_status("proj-y")["running"] is True
        assert scenes_api._cancel_generation("proj-x")["cancelled"] is False
        assert scenes_api._cancel_generation("proj-idle")["cancelled"] is False

        # Handler-level cancel/status endpoints report the same registry.
        with patch.object(scenes_api, "_resolve_project", new=AsyncMock(return_value=MagicMock())):
            status_data = await blueprint_generation_status(
                "proj-x", current_user=MagicMock(), session=MagicMock())
            cancel_data = await cancel_blueprint_generation(
                "proj-y", current_user=MagicMock(), session=MagicMock())
        assert status_data["data"]["status"] == "cancelled"
        assert cancel_data["data"]["cancelled"] is True
        with suppress(asyncio.CancelledError):
            await asyncio.wait_for(task_b, timeout=5)
        assert scenes_api._generation_status("proj-y")["status"] == "cancelled"

    asyncio.run(main())


def test_tracked_generation_timeout_and_completed_statuses():
    async def main():
        async def run_timeout():
            async with scenes_api._tracked_generation("proj-t", "generate-range"):
                raise TimeoutError("batch deadline exceeded")

        with pytest.raises(TimeoutError):
            await run_timeout()
        assert scenes_api._generation_status("proj-t")["status"] == "timeout"

        async def run_ok():
            async with scenes_api._tracked_generation("proj-t", "generate-range"):
                return "done"

        assert await run_ok() == "done"
        assert scenes_api._generation_status("proj-t")["status"] == "completed"

    asyncio.run(main())


# --- API-level persist: (1) success and (4) partial keeps valid scenes ----------

class _FakeResult:
    def scalar_one_or_none(self):
        return None

    def scalars(self):
        return self

    def all(self):
        return []

    def scalar(self):
        return 0


class _FakeSession:
    def __init__(self):
        self.added = []
        self.added_all = []
        self.deletes = []
        self.commits = 0

    async def execute(self, stmt):
        if getattr(stmt, "is_delete", False):
            self.deletes.append(stmt)
        return _FakeResult()

    def add(self, obj):
        self.added.append(obj)

    def add_all(self, objs):
        self.added_all.extend(objs)

    async def commit(self):
        self.commits += 1

    async def rollback(self):
        pass


class _FakeDirector:
    def __init__(self, *_a, **_kw):
        pass

    async def plan_act_shots(self, **_kw):
        return {"shots_by_scene": {}, "rag_telemetry": [], "batches_executed": 0, "repaired_scenes": []}


class _FakeWriter:
    instances = []
    range_result = None
    range_exc = None
    act_result = None

    def __init__(self, **kwargs):
        self.kwargs = kwargs
        _FakeWriter.instances.append(self)

    async def generate_master_treatment(self, **_kw):
        return {"title": "Auto Treatment", "acts": [{"act_number": 1}], "rag_telemetry": []}

    async def generate_scene_range(self, *_a, **_kw):
        if _FakeWriter.range_exc is not None:
            raise _FakeWriter.range_exc
        return _FakeWriter.range_result

    async def generate_act_scenes(self, **_kw):
        return _FakeWriter.act_result


def _handler_patches(project):
    stack = ExitStack()
    for patcher in [
        patch.object(scenes_api, "_resolve_project", new=AsyncMock(return_value=project)),
        patch.object(scenes_api, "_load_cast_with_states", new=AsyncMock(return_value=([], [], {}))),
        patch.object(scenes_api, "_resolve_project_context_resilient",
                     return_value=(SimpleNamespace(master_style_code="#Style 01"), None)),
        patch.object(scenes_api, "_resolve_active_blueprint_contract", new=AsyncMock(return_value=None)),
        patch.object(scenes_api, "PolyaScreenwriterEngine", _FakeWriter),
        patch.object(scenes_api, "PolyaDirectorBlueprintEngine", _FakeDirector),
        patch.object(scenes_api, "flag_modified", lambda *a, **k: None),
        patch.object(scenes_api, "get_style_family", lambda *a, **k: "test_family"),
        patch.object(scenes_api, "effective_project_rag_techniques", lambda *a, **k: []),
        patch.object(scenes_api, "stamp_shot_cast_bindings_async", new=AsyncMock()),
        patch.object(scenes_api, "stamp_scenes_cast_bindings_async", new=AsyncMock(return_value=0)),
    ]:
        stack.enter_context(patcher)
    return stack


def _project(settings):
    project = MagicMock()
    project.id = uuid.uuid4()
    project.title = "Fake Film"
    project.settings = settings
    project.target_style_code = "#Style 01"
    return project


def _api_scene(number):
    return {"scene_number": number, "slugline": f"INT. PLACE {number} - DAY",
            "narrative_goal": f"Hero acts in scene {number}", "dialogue": f"Line {number}.",
            "is_fallback": False, "scene_metadata": {}}


def test_api_range_complete_persists_all_scenes():
    _FakeWriter.instances = []
    _FakeWriter.range_exc = None
    _FakeWriter.range_result = {
        "scenes": [_api_scene(1), _api_scene(2)], "act_summary": "Done.",
        "scene_failures": [], "rag_telemetry": [], "scene_beat_sheet": [],
        "model_provenance": {"phase": "scene"}}
    treatment = {"title": "Existing", "acts": [{"act_number": 1}], "structure_type": "4_act", "act_summaries": {}}
    project = _project({"treatment": treatment})
    session = _FakeSession()
    payload = BlueprintGenerateRangeRequest(start_scene=1, end_scene=2, total_scenes=50, allow_cast_generation=True)
    with _handler_patches(project):
        result = asyncio.run(generate_blueprint_range(
            "project-1", payload, current_user=MagicMock(), session=session))
    assert [s.scene_number for s in session.added] == [1, 2]
    assert session.commits >= 1
    assert result["data"]["partial"] is False and result["data"]["complete"] is True
    assert result["data"]["scenes_generated"] == 2
    assert project.settings["treatment"]["act_summaries"]  # written only when complete


def test_api_range_partial_commits_only_successful_scenes():
    _FakeWriter.instances = []
    _FakeWriter.range_exc = None
    _FakeWriter.range_result = {
        "scenes": [_api_scene(11)], "act_summary": "Partial.",
        "scene_failures": [{"scene_number": 12, "error": "missing dialogue"},
                           {"scene_number": 13, "error": "scene not returned"}],
        "rag_telemetry": [], "scene_beat_sheet": [], "model_provenance": {"phase": "scene"}}
    treatment = {"title": "Existing", "acts": [{"act_number": 1}], "structure_type": "4_act", "act_summaries": {}}
    project = _project({"treatment": treatment})
    session = _FakeSession()
    payload = BlueprintGenerateRangeRequest(start_scene=11, end_scene=13, total_scenes=50, allow_cast_generation=True)
    with _handler_patches(project):
        result = asyncio.run(generate_blueprint_range(
            "project-1", payload, current_user=MagicMock(), session=session))
    # Scene 11 persisted; failed 12/13 absent (never fabricated), summaries untouched.
    assert [s.scene_number for s in session.added] == [11]
    assert session.commits >= 1
    assert result["data"]["partial"] is True and result["data"]["complete"] is False
    assert result["data"]["failed_scenes"] == [12, 13]
    assert project.settings["treatment"]["act_summaries"] == {}


def test_api_range_writer_timeout_maps_to_http_504():
    _FakeWriter.instances = []
    _FakeWriter.range_result = None
    _FakeWriter.range_exc = TimeoutError("batch deadline exceeded")
    treatment = {"title": "Existing", "acts": [{"act_number": 1}], "structure_type": "4_act", "act_summaries": {}}
    project = _project({"treatment": treatment})
    session = _FakeSession()
    payload = BlueprintGenerateRangeRequest(start_scene=1, end_scene=2, total_scenes=50, allow_cast_generation=True)
    with _handler_patches(project):
        with pytest.raises(HTTPException) as exc_info:
            asyncio.run(generate_blueprint_range(
                "project-1", payload, current_user=MagicMock(), session=session))
    assert exc_info.value.status_code == 504
    assert session.added == []  # nothing persisted on timeout


def test_api_act_partial_deletes_only_kept_scene_numbers():
    _FakeWriter.instances = []
    _FakeWriter.act_result = {
        "scenes": [_api_scene(1)], "act_summary": "Act partial.",
        "scene_failures": [{"scene_number": 2, "error": "scene 2 not returned"}],
        "rag_telemetry": [], "scene_beat_sheet": [], "used_fallback": False,
        "start_scene": 1, "end_scene": 2}
    project = _project({})  # auto-treatment branch, as in guardrail tests
    session = _FakeSession()
    payload = BlueprintActGenerateRequest(act_number=1, total_scenes=50, allow_cast_generation=True)
    with _handler_patches(project):
        result = asyncio.run(generate_blueprint_act(
            "project-1", payload, current_user=MagicMock(), session=session))
    assert len(session.deletes) == 1
    where = str(session.deletes[0].whereclause)
    assert "scene_number" in where and "act_number" not in where  # not whole-act delete
    assert [s.scene_number for s in session.added_all] == [1]
    assert result["data"]["partial"] is True and result["data"]["failed_scenes"] == [2]
    assert "1" not in project.settings["treatment"].get("act_summaries", {})
