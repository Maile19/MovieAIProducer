"""Live generation log (ring buffer + status merge) and field-level
contract-validation logging for generate_scene_range.

All LLM behavior is mocked; no live network calls and no database writes.
"""

import asyncio
import logging
from pathlib import Path
from unittest.mock import AsyncMock, patch

import pytest

from backend.app.api.v1 import scenes as scenes_api
from backend.app.domain import generation_log as genlog
from backend.app.domain.scene_beat_sheet import derive_beat_scaffold
from backend.app.domain.screenwriter import PolyaScreenwriterEngine, get_act_bounds

PID = "test-project-live-log"


@pytest.fixture(autouse=True)
def _clean_genlog():
    genlog.reset_for_tests(PID)
    yield
    genlog.reset_for_tests(PID)


def _treatment_with_beats(total=50):
    bounds = get_act_bounds(total, "4_act")
    treatment = {
        "title": "Live Log Film",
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
    treatment["scene_beat_sheet"] = [b.model_dump(mode="json") for b in beats]
    return treatment


def _valid_scene(number):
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


# --- generation_log ring buffer -----------------------------------------------


def test_emit_snapshot_seq_and_wib_timestamp():
    genlog.start_session(PID, "generate-range")
    genlog.emit(PID, "screenwriter", "LLM call chunk Scene 47–50…")
    genlog.emit(PID, "validation", "Chunk lolos", level="success")
    snap = genlog.snapshot(PID)
    assert snap["last_seq"] == 3
    assert [e["stage"] for e in snap["entries"]] == ["start", "screenwriter", "validation"]
    assert snap["entries"][1]["message"] == "LLM call chunk Scene 47–50…"
    # Asia/Jakarta wall-clock label + offset in the ISO timestamp.
    assert snap["entries"][1]["time"] and len(snap["entries"][1]["time"]) == 8
    assert "+07:00" in snap["entries"][1]["timestamp"]


def test_finish_then_new_session_resets_entries():
    genlog.start_session(PID, "generate-range")
    genlog.emit(PID, "commit", "Database commit selesai: 4 scene", level="success")
    genlog.finish_session(PID, "completed")
    snap = genlog.snapshot(PID)
    assert snap["entries"][-1]["stage"] == "done"
    assert snap["finished_at"] is not None
    assert snap["elapsed_seconds"] is not None

    genlog.start_session(PID, "generate-range")
    snap2 = genlog.snapshot(PID)
    assert [e["stage"] for e in snap2["entries"]] == ["start"]


def test_ring_buffer_trims_to_max_entries():
    genlog.start_session(PID, "generate-range")
    for i in range(genlog.MAX_ENTRIES_PER_PROJECT + 5):
        genlog.emit(PID, "heartbeat", f"tick {i}")
    snap = genlog.snapshot(PID)
    assert len(snap["entries"]) == genlog.MAX_ENTRIES_PER_PROJECT
    assert snap["entries"][-1]["message"].startswith("tick ")


def test_tracked_generation_merges_status_and_log():
    async def run():
        async with scenes_api._tracked_generation(PID, "generate-range"):
            genlog.emit(PID, "range", "Mulai generate chunk Scene 47–50 dari 50 scene")
            assert scenes_api._generation_status(PID)["running"] is True

    asyncio.run(run())
    status = scenes_api._generation_status(PID)
    assert status["status"] == "completed"
    assert status["running"] is False
    messages = [e["message"] for e in status["log"]["entries"]]
    assert any("Mulai generate chunk Scene 47–50" in m for m in messages)
    assert any("COMPLETED" in m for m in messages)


# --- field-level contract validation logging -----------------------------------


def test_range_validation_failure_logs_field_errors_and_live_log(caplog):
    calls = {"n": 0}

    def fake_llm(messages, **_kwargs):
        calls["n"] += 1
        if calls["n"] == 1:
            # Contract-invalid: slugline + goal present, dialogue entirely absent.
            return {
                "act_summary": "invalid first attempt",
                "scenes": [
                    {
                        "scene_number": n,
                        "slugline": f"INT. PLACE {n} - DAY",
                        "narrative_goal": f"Hero attempts action {n} now",
                    }
                    for n in range(47, 51)
                ],
            }
        return {
            "act_summary": "valid repair attempt",
            "scenes": [_valid_scene(n) for n in range(47, 51)],
        }

    engine = PolyaScreenwriterEngine()
    engine.generation_project_id = PID
    genlog.start_session(PID, "generate-range")
    mock = AsyncMock(side_effect=fake_llm)
    with patch.object(engine, "_call_llm", new=mock):
        with caplog.at_level(logging.WARNING, logger="backend.app.domain.screenwriter"):
            result = asyncio.run(
                engine.generate_scene_range(
                    47,
                    50,
                    50,
                    treatment=_treatment_with_beats(50),
                    characters=[{"name": "Hero", "role": "Lead"}],
                )
            )

    assert [s["scene_number"] for s in result["scenes"]] == [47, 48, 49, 50]
    # Chunk size 3: chunk 47-49 takes call 1 (invalid) + repair call 2;
    # chunk 50-50 takes call 3.
    assert calls["n"] == 3
    # Backend log carries the exact failing field, not only missing=[...].
    assert "field_errors=" in caplog.text
    assert "missing or empty dialogue" in caplog.text
    assert "range_chunk_repair_retry" in caplog.text
    # Live generation log carries the same reason for the dashboard.
    entries = genlog.snapshot(PID)["entries"]
    validation = [e for e in entries if e["stage"] == "validation"]
    assert validation, "expected a validation live-log entry"
    assert any("dialogue" in e["message"] for e in validation)
    assert any(e["level"] == "success" for e in validation)


# --- frontend wiring (static source assertions, repo precedent) ----------------

FRONTEND = Path("frontend/src")


def test_live_log_panel_and_modal_sync_wiring():
    panel = (FRONTEND / "components/scenes/LiveGenerationLog.tsx").read_text()
    modal = (FRONTEND / "components/scenes/BlueprintModal.tsx").read_text()
    api = (FRONTEND / "lib/api.ts").read_text()

    assert "getGenerationStatus" in panel
    assert "RUNNING" in panel and "COMPLETED" in panel and "ERROR" in panel
    assert "Copy" in panel and "Clear" in panel
    assert "BlueprintGenerationStatusResult" in api
    assert "<LiveGenerationLog" in modal
    assert "recoverCommittedBatch" in modal
    assert "backendTerminalRef" in modal
    # The modal must poll/sync status instead of depending solely on the
    # long-lived POST response (the original Scene 47 stuck-spinner cause).
    assert "handleGenerationStatusChange" in modal
