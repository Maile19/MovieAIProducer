"""Auto-Run generation-run claim: stale takeover + honest release.

Regression for the tab-closed-mid-Auto-Run deadlock: the old run's claim
stayed in ``_generation_runs`` for the full TTL (1h), so every batch from a
new tab was rejected 409 naming a run nothing was executing. A claim whose
owner has no active generation task and has been idle past the stale
grace window may be taken over; a claim with a live task, or a fresh
claim between batches of a live Auto-Run, must still conflict.
"""

import time

import pytest
from fastapi import HTTPException

from backend.app.api.v1 import scenes as scenes_api

PID = "test-project-run-claim"
RUN_A = "aaaaaaaa-1111-4111-8111-aaaaaaaaaaaa"
RUN_B = "bbbbbbbb-2222-4222-8222-bbbbbbbbbbbb"


@pytest.fixture(autouse=True)
def _clean_claim_state():
    with scenes_api._generation_registry_guard:
        scenes_api._generation_runs.pop(PID, None)
        scenes_api._generation_registry.pop(PID, None)
    yield
    with scenes_api._generation_registry_guard:
        scenes_api._generation_runs.pop(PID, None)
        scenes_api._generation_registry.pop(PID, None)


class _FakeTask:
    def __init__(self, done: bool):
        self._done = done

    def done(self) -> bool:
        return self._done


def _backdate_claim(run_id: str, age_seconds: float) -> None:
    scenes_api._claim_generation_run(PID, run_id)
    now = time.monotonic()
    with scenes_api._generation_registry_guard:
        entry = scenes_api._generation_runs[PID]
        entry["started_at"] = now - age_seconds
        entry["updated_at"] = now - age_seconds
        entry["expires_at"] = now - age_seconds + scenes_api.GENERATION_RUN_TTL_SECONDS


def _register_previous_task(task) -> None:
    with scenes_api._generation_registry_guard:
        scenes_api._generation_registry[PID] = {
            "event": None,
            "task": task,
            "kind": "generate-range",
            "status": "running",
            "started_at": time.monotonic(),
        }


def test_same_run_reclaim_refreshes_claim():
    scenes_api._claim_generation_run(PID, RUN_A)
    scenes_api._claim_generation_run(PID, RUN_A)  # next batch of same Auto-Run
    with scenes_api._generation_registry_guard:
        assert scenes_api._generation_runs[PID]["run_id"] == RUN_A


def test_fresh_foreign_claim_conflicts_between_batches():
    # Within the grace window a foreign claim must still be rejected so a
    # live Auto-Run's between-batch gap stays protected.
    _backdate_claim(RUN_A, age_seconds=5)
    with pytest.raises(HTTPException) as exc:
        scenes_api._claim_generation_run(PID, RUN_B)
    assert exc.value.status_code == 409
    assert RUN_A in exc.value.detail


def test_stale_claim_without_active_task_is_taken_over():
    # Tab closed mid-Auto-Run: last batch finished long ago, registry holds
    # no live task. The new run takes over instead of 409ing for an hour.
    _backdate_claim(RUN_A, age_seconds=scenes_api.GENERATION_RUN_STALE_TAKEOVER_SECONDS + 60)
    scenes_api._claim_generation_run(PID, RUN_B)
    with scenes_api._generation_registry_guard:
        assert scenes_api._generation_runs[PID]["run_id"] == RUN_B


def test_stale_claim_with_live_task_still_conflicts():
    # Idle age alone is not enough: a live generation task owns the run.
    _backdate_claim(RUN_A, age_seconds=scenes_api.GENERATION_RUN_STALE_TAKEOVER_SECONDS + 60)
    _register_previous_task(_FakeTask(done=False))
    with pytest.raises(HTTPException) as exc:
        scenes_api._claim_generation_run(PID, RUN_B)
    assert exc.value.status_code == 409


def test_done_previous_task_counts_as_idle_for_takeover():
    _backdate_claim(RUN_A, age_seconds=scenes_api.GENERATION_RUN_STALE_TAKEOVER_SECONDS + 60)
    _register_previous_task(_FakeTask(done=True))
    scenes_api._claim_generation_run(PID, RUN_B)
    with scenes_api._generation_registry_guard:
        assert scenes_api._generation_runs[PID]["run_id"] == RUN_B


def test_release_only_pops_matching_run_and_reports_truth():
    scenes_api._claim_generation_run(PID, RUN_A)
    assert scenes_api._release_generation_run(PID, RUN_B) is False
    with scenes_api._generation_registry_guard:
        assert PID in scenes_api._generation_runs
    assert scenes_api._release_generation_run(PID, RUN_A) is True
    with scenes_api._generation_registry_guard:
        assert PID not in scenes_api._generation_runs
    # Releasing a missing claim is a no-op that reports False, not success.
    assert scenes_api._release_generation_run(PID, RUN_A) is False
    assert scenes_api._release_generation_run(PID, None) is False
