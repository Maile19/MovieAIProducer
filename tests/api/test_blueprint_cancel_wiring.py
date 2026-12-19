"""Cancel wiring for single batches and the first treatment call.

Backend registry/handler behaviour is covered in
tests/domain/test_generate_all_scenes_verification.py
(test_tracked_generation_cancel_stops_only_matching_project). These tests
guard the frontend half added on top of it: one shared cancel handler that
aborts the in-flight fetch and POSTs to the per-project backend cancel
endpoint, reachable from both single-batch and Auto-Run flows.

Static source assertions follow the existing precedent in
test_character_dna_workflow.py (no frontend test runner in this repo).
"""

from pathlib import Path

MODAL = Path("frontend/src/components/scenes/BlueprintModal.tsx")
API = Path("frontend/src/lib/api.ts")


def _modal() -> str:
    return MODAL.read_text(encoding="utf-8")


def _api() -> str:
    return API.read_text(encoding="utf-8")


def test_cancel_handler_aborts_fetch_and_posts_backend_cancel():
    code = _modal()
    handler_start = code.index("const handleCancelAutoRun")
    handler = code[handler_start : code.index("const handleResumeAutoRun", handler_start)]

    # Stale-click guard: no in-flight controller and no Auto-Run loop -> no-op,
    # so a completed batch is not flipped to cancelled and no idle POST fires.
    assert "if (!controller && !batchRunningRef.current) return;" in handler
    assert "controller?.abort();" in handler
    assert "await api.blueprint.cancelGeneration(projectId);" in handler


def test_single_batch_flow_shares_run_range_batch_and_cancel_button():
    code = _modal()

    # Generate Next Batch and Generate Single Scene both go through the
    # single-batch wrapper, which delegates to the shared range runner.
    assert "await runSingleBatch(batchSize);" in code
    assert "await runSingleBatch(1);" in code
    assert "await runRangeBatch(size);" in code

    # Cancel is visible for Auto-Run and for single batches, in both the
    # Step 2 controls and the Step 3 footer (runRangeBatch jumps to Step 3).
    assert code.count("(batchProgress.running || singleBatchRunning)") == 2
    assert code.count("onClick={() => void handleCancelAutoRun()}") == 2


def test_treatment_call_receives_the_batch_abort_signal():
    code = _modal()
    api_code = _api()

    # ensureTreatmentLocked forwards its signal to generateTreatment and only
    # locks the treatment after that await succeeds, so an aborted first
    # treatment is regenerated on retry.
    assert "const ensureTreatmentLocked = async (options?: { signal?: AbortSignal })" in code
    assert "{ signal: options?.signal }" in code
    treatment_idx = code.index("await api.blueprint.generateTreatment")
    locked_idx = code.index("treatmentLockedRef.current = true;", treatment_idx)
    assert treatment_idx < locked_idx

    # The shared batch controller drives treatment first, then the range.
    # The current modal routes the range through ``callGenerateRange``
    # (stale-claim release + retry wrapper), which still forwards the
    # shared controller signal to ``api.blueprint.generateRange``.
    call_idx = code.index("await ensureTreatmentLocked({ signal: controller.signal });")
    range_idx = code.index("api.blueprint.generateRange(projectId, rangePayload, { signal: controller.signal });")
    assert call_idx < range_idx

    # api.ts forwards AbortSignal for both treatment and range requests.
    assert "signal: options?.signal," in api_code


def test_api_cancel_and_status_endpoints_are_project_scoped():
    api_code = _api()

    cancel_idx = api_code.index("cancelGeneration: async (")
    cancel_block = api_code[cancel_idx : cancel_idx + 600]
    assert "`/projects/${projectId}/blueprint/generation/cancel`" in cancel_block
    assert 'method: "POST"' in cancel_block

    status_idx = api_code.index("getGenerationStatus: async (")
    status_block = api_code[status_idx : status_idx + 600]
    assert "`/projects/${projectId}/blueprint/generation/status`" in status_block
