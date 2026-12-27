"""Treatment clear_existing transaction safety + per-project generation lock.

Direct handler calls with a mocked session/engine, following the pattern in
test_generate_scene_range.py. The fake session tracks scene-count changes
caused by DELETE statements and records an event order (llm/delete/commit)
so ordering claims are observed, not assumed. No live LLM calls are made.
"""

import asyncio
import uuid
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from fastapi import HTTPException

from backend.app.api.v1 import scenes as scenes_api
from backend.app.api.v1.scenes import (
    BlueprintTreatmentRequest,
    generate_blueprint_treatment,
)
from backend.app.infrastructure.database.models.story import SceneModel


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


def _project():
    project = MagicMock()
    project.id = uuid.uuid4()
    project.title = "Fake Film"
    project.settings = {}
    project.target_style_code = "#Style 01"
    return project


def _state(scene_count):
    return {
        "scene_count": scene_count,
        "delete_executed": False,
        "delete_calls": 0,
        "events": [],
    }


def _session(state):
    """Mock session: DELETE statements drain state['scene_count']."""
    session = MagicMock()

    async def _execute(stmt):
        if getattr(stmt, "is_delete", False) and getattr(stmt, "table", None) == SceneModel.__table__:
            state["delete_executed"] = True
            state["delete_calls"] += 1
            state["scene_count"] = 0
            state["events"].append("delete")
        return _ExecResult()

    async def _commit():
        state["events"].append("commit")

    session.execute = AsyncMock(side_effect=_execute)
    session.commit = AsyncMock(side_effect=_commit)
    return session


def _patches(project, engine_cls):
    return (
        patch.object(scenes_api, "_resolve_project", new=AsyncMock(return_value=project)),
        patch.object(
            scenes_api,
            "_load_cast_with_states",
            new=AsyncMock(return_value=([], [], {})),
        ),
        patch.object(
            scenes_api,
            "_resolve_project_context_resilient",
            return_value=(MagicMock(), None),
        ),
        patch.object(
            scenes_api,
            "_resolve_active_blueprint_contract",
            new=AsyncMock(return_value=_FakeContract()),
        ),
        patch.object(scenes_api, "PolyaScreenwriterEngine", engine_cls),
    )


def test_treatment_llm_failure_with_clear_existing_preserves_scenes():
    state = _state(5)

    class FailingEngine:
        def __init__(self, **_kwargs):
            pass

        async def generate_master_treatment(self, **_kwargs):
            state["events"].append("llm")
            raise RuntimeError("upstream LLM 502")

    project = _project()
    session = _session(state)
    payload = BlueprintTreatmentRequest(total_scenes=12, clear_existing=True, allow_cast_generation=True)
    p1, p2, p3, p4, p5 = _patches(project, FailingEngine)
    with p1, p2, p3, p4, p5:
        with pytest.raises(HTTPException) as exc_info:
            asyncio.run(
                generate_blueprint_treatment(
                    "project-1", payload, current_user=MagicMock(), session=session
                )
            )
    assert exc_info.value.status_code == 502
    assert state["scene_count"] == 5
    assert state["delete_executed"] is False
    assert state["delete_calls"] == 0
    assert state["events"] == ["llm"]
    session.commit.assert_not_awaited()


def test_treatment_success_with_clear_existing_deletes_only_after_success():
    state = _state(5)
    observed = {}

    class OkEngine:
        def __init__(self, **_kwargs):
            pass

        async def generate_master_treatment(self, **_kwargs):
            state["events"].append("llm")
            observed["scene_count_during_llm"] = state["scene_count"]
            observed["delete_during_llm"] = state["delete_executed"]
            return {"title": "Recovered", "acts": [{"act_number": 1}]}

    project = _project()
    session = _session(state)
    payload = BlueprintTreatmentRequest(total_scenes=12, clear_existing=True, allow_cast_generation=True)
    p1, p2, p3, p4, p5 = _patches(project, OkEngine)
    with p1, p2, p3, p4, p5:
        result = asyncio.run(
            generate_blueprint_treatment(
                "project-1", payload, current_user=MagicMock(), session=session
            )
        )
    # During the LLM call the old scenes were still present...
    assert observed == {"scene_count_during_llm": 5, "delete_during_llm": False}
    # ...and cleared afterwards, in the same single commit as the save.
    assert state["scene_count"] == 0
    assert state["delete_calls"] == 1
    assert state["events"] == ["llm", "delete", "commit"]
    session.commit.assert_awaited_once()
    assert result["data"]["title"] == "Recovered"
    assert project.settings["treatment"]["title"] == "Recovered"


def test_selected_treatment_with_clear_existing_deletes_at_post_success_point():
    state = _state(5)

    class ExplodingEngine:
        def __init__(self, **_kwargs):
            raise AssertionError("engine must not run for selected_treatment")

    project = _project()
    session = _session(state)
    payload = BlueprintTreatmentRequest(
        total_scenes=12,
        clear_existing=True,
        selected_treatment={"title": "Picked", "acts": [{"act_number": 1}]},
        allow_cast_generation=True,
    )
    p1, p2, p3, p4, p5 = _patches(project, ExplodingEngine)
    with p1, p2, p3, p4, p5:
        result = asyncio.run(
            generate_blueprint_treatment(
                "project-1", payload, current_user=MagicMock(), session=session
            )
        )
    assert result["data"]["title"] == "Picked"
    assert state["delete_calls"] == 1
    assert state["scene_count"] == 0
    assert state["events"] == ["delete", "commit"]
    session.commit.assert_awaited_once()


def test_generation_lock_released_after_treatment_failure():
    class FailingEngine:
        def __init__(self, **_kwargs):
            pass

        async def generate_master_treatment(self, **_kwargs):
            raise RuntimeError("upstream LLM 502")

    class OkEngine:
        def __init__(self, **_kwargs):
            pass

        async def generate_master_treatment(self, **_kwargs):
            return {"title": "Second Try", "acts": [{"act_number": 1}]}

    project = _project()
    payload = BlueprintTreatmentRequest(total_scenes=12, clear_existing=True, allow_cast_generation=True)

    session1 = _session(_state(3))
    p1, p2, p3, p4, p5 = _patches(project, FailingEngine)
    with p1, p2, p3, p4, p5:
        with pytest.raises(HTTPException) as exc_info:
            asyncio.run(
                generate_blueprint_treatment(
                    "project-1", payload, current_user=MagicMock(), session=session1
                )
            )
    assert exc_info.value.status_code == 502

    # A fresh event loop (separate asyncio.run) can acquire the lock again.
    session2 = _session(_state(3))
    q1, q2, q3, q4, q5 = _patches(project, OkEngine)
    with q1, q2, q3, q4, q5:
        result = asyncio.run(
            generate_blueprint_treatment(
                "project-1", payload, current_user=MagicMock(), session=session2
            )
        )
    assert result["data"]["title"] == "Second Try"


def test_concurrent_same_project_generation_rejected_409():
    async def main():
        started = asyncio.Event()
        release = asyncio.Event()
        calls = {"n": 0}

        class BlockingEngine:
            def __init__(self, **_kwargs):
                pass

            async def generate_master_treatment(self, **_kwargs):
                calls["n"] += 1
                if calls["n"] == 1:
                    started.set()
                    await asyncio.wait_for(release.wait(), timeout=10)
                return {"title": "T", "acts": [{"act_number": 1}]}

        project = _project()
        first_session = _session(_state(0))
        second_session = _session(_state(0))
        third_session = _session(_state(0))
        payload = BlueprintTreatmentRequest(total_scenes=12, allow_cast_generation=True)

        p1, p2, p3, p4, p5 = _patches(project, BlockingEngine)
        with p1, p2, p3, p4, p5:
            first = asyncio.create_task(
                generate_blueprint_treatment(
                    "project-A", payload, current_user=MagicMock(), session=first_session
                )
            )
            try:
                await asyncio.wait_for(started.wait(), timeout=5)
                # Same project while the first generation holds the lock.
                with pytest.raises(HTTPException) as exc_info:
                    await generate_blueprint_treatment(
                        "project-A",
                        payload,
                        current_user=MagicMock(),
                        session=second_session,
                    )
                assert exc_info.value.status_code == 409
                assert "already in progress" in exc_info.value.detail
                second_session.execute.assert_not_awaited()
                # A different project is unaffected and completes.
                other = await asyncio.wait_for(
                    generate_blueprint_treatment(
                        "project-B",
                        payload,
                        current_user=MagicMock(),
                        session=third_session,
                    ),
                    timeout=5,
                )
                assert other["data"]["title"] == "T"
            finally:
                release.set()
                await asyncio.wait_for(first, timeout=5)

        # Lock is free again after the first generation completes.
        again_session = _session(_state(0))
        q1, q2, q3, q4, q5 = _patches(project, BlockingEngine)
        with q1, q2, q3, q4, q5:
            again = await generate_blueprint_treatment(
                "project-A", payload, current_user=MagicMock(), session=again_session
            )
        assert again["data"]["title"] == "T"

    asyncio.run(main())
