"""Scale guards for Generate All scenes at 100/200 total_scenes.

Covered:
- P0-1: above the 60-scene single-call threshold, a treatment without a
  valid LLM beat sheet must hard-fail (ValueError -> 422 in handlers)
  instead of silently generating 100/200 template/scaffold beats.
  Per-act fill returning valid beats is accepted; fill returning
  nothing/invalid is rejected.
- P1-1: Auto-Run generation_run_id claim blocks a second run between
  batches (409), same run refreshes, release frees, expired claim frees.
- P1-3: live log keeps one run across batches (keep_open + same run_id),
  and overflow is visible via dropped_entries/truncated instead of silent.
- P0-2: SceneModel carries the (project_id, scene_number) unique
  constraint, and migration 0022 dedupes deterministically before
  creating it (real SQLite via Alembic upgrade/downgrade).
"""

from pathlib import Path

import pytest
from fastapi import HTTPException
from sqlalchemy import create_engine, inspect, text

from backend.app.api.v1 import scenes as scenes_api
from backend.app.domain import generation_log as genlog
from backend.app.domain.scene_beat_sheet import derive_beat_scaffold
from backend.app.domain.screenwriter import PolyaScreenwriterEngine, get_act_bounds

PID = "test-project-scale-guards"


@pytest.fixture(autouse=True)
def _clean_state():
    genlog.reset_for_tests(PID)
    scenes_api._generation_runs.pop(PID, None)
    yield
    genlog.reset_for_tests(PID)
    scenes_api._generation_runs.pop(PID, None)


def _legacy_treatment(total: int) -> dict:
    """Treatment with act goals but NO scene_beat_sheet (legacy shape)."""
    bounds = get_act_bounds(total, "4_act")
    return {
        "title": "Scale Guard Film",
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


def _scaffold_beats(treatment: dict, total: int):
    bounds = get_act_bounds(total, "4_act")
    return derive_beat_scaffold(treatment, total_scenes=total, act_bounds=bounds)


# --- P0-1: scaffold hard-fail above 60 ----------------------------------------


@pytest.mark.asyncio
async def test_range_no_beats_hard_fails_at_200_when_fill_returns_nothing():
    engine = PolyaScreenwriterEngine()

    async def _empty_fill(*args, **kwargs):
        return []

    engine._generate_beat_sheet_per_act = _empty_fill  # type: ignore[method-assign]
    with pytest.raises(ValueError, match="Scene beat sheet unavailable"):
        await engine.generate_scene_range(
            1, 10, 200, treatment=_legacy_treatment(200), characters=[]
        )


@pytest.mark.asyncio
async def test_act_no_beats_hard_fails_at_100_when_fill_fails():
    engine = PolyaScreenwriterEngine()

    async def _failing_fill(*args, **kwargs):
        raise RuntimeError("provider down")

    engine._generate_beat_sheet_per_act = _failing_fill  # type: ignore[method-assign]
    with pytest.raises(ValueError, match="Scene beat sheet unavailable"):
        await engine.generate_act_scenes(
            1, 100, treatment=_legacy_treatment(100), characters=[]
        )


@pytest.mark.asyncio
async def test_resolve_required_beats_at_60_still_allows_recorded_scaffold():
    engine = PolyaScreenwriterEngine()
    beats, source = await engine._resolve_required_beats(
        _legacy_treatment(60),
        bounds=get_act_bounds(60, "4_act"),
        start_scene=1,
        end_scene=10,
        total_scenes=60,
    )
    assert source == "derived_scaffold"
    assert len(beats) == 60


@pytest.mark.asyncio
async def test_resolve_required_beats_at_100_accepts_valid_fill():
    engine = PolyaScreenwriterEngine()
    treatment = _legacy_treatment(100)
    expected = _scaffold_beats(treatment, 100)

    async def _good_fill(*args, **kwargs):
        return expected

    engine._generate_beat_sheet_per_act = _good_fill  # type: ignore[method-assign]
    beats, source = await engine._resolve_required_beats(
        treatment,
        bounds=get_act_bounds(100, "4_act"),
        start_scene=1,
        end_scene=10,
        total_scenes=100,
    )
    assert source == "llm_per_act_fill"
    assert len(beats) == 100


# --- P1-1: run claim across batches -------------------------------------------


def test_run_claim_blocks_second_run_until_release():
    scenes_api._claim_generation_run(PID, "run-A")
    scenes_api._claim_generation_run(PID, "run-A")  # same run refreshes
    with pytest.raises(HTTPException) as excinfo:
        scenes_api._claim_generation_run(PID, "run-B")
    assert excinfo.value.status_code == 409

    scenes_api._release_generation_run(PID, "run-A")
    scenes_api._claim_generation_run(PID, "run-B")  # now free


def test_run_claim_none_is_noop_and_wrong_release_keeps_holder():
    scenes_api._claim_generation_run(PID, None)
    scenes_api._claim_generation_run(PID, "run-A")
    scenes_api._release_generation_run(PID, "run-other")
    with pytest.raises(HTTPException):
        scenes_api._claim_generation_run(PID, "run-B")


def test_act_payload_default_run_claim_still_blocks_second_run():
    from backend.app.api.v1.scenes import BlueprintActGenerateRequest

    first = BlueprintActGenerateRequest(
        act_number=1, total_scenes=100, generation_run_id="run-act-A"
    )
    scenes_api._claim_generation_run(PID, first.generation_run_id)
    with pytest.raises(HTTPException) as excinfo:
        scenes_api._claim_generation_run(PID, "run-act-B")
    assert excinfo.value.status_code == 409


def test_expired_run_claim_frees_project():
    scenes_api._generation_runs[PID] = {
        "run_id": "run-old",
        "started_at": 0.0,
        "expires_at": 0.0,
    }
    scenes_api._claim_generation_run(PID, "run-new")
    assert scenes_api._generation_runs[PID]["run_id"] == "run-new"


# --- P1-3: live log per-run ----------------------------------------------------


def test_log_run_survives_batch_boundary_with_keep_open():
    genlog.start_session(PID, "generate-range", run_id="run-1")
    genlog.emit(PID, "range", "batch 1 done")
    genlog.finish_session(PID, "completed", keep_open=True)
    snap = genlog.snapshot(PID)
    assert snap["run_id"] == "run-1"
    assert snap["run_id"] == "run-1"
    assert snap["finished_at"] is None
    assert any("batch 1 done" in e["message"] for e in snap["entries"])

    genlog.start_session(PID, "generate-range", run_id="run-1")
    genlog.emit(PID, "range", "batch 2 done")
    snap2 = genlog.snapshot(PID)
    assert any("batch 1 done" in e["message"] for e in snap2["entries"])
    assert any("batch 2 done" in e["message"] for e in snap2["entries"])

    genlog.finish_session(PID, "completed")
    assert genlog.snapshot(PID)["run_id"] is None


def test_failed_run_closes_log_and_new_run_starts_fresh():
    import asyncio

    async def _boom():
        async with scenes_api._tracked_generation(PID, "generate-range", run_id="run-fail"):
            genlog.emit(PID, "range", "run-fail entry")
            raise RuntimeError("provider down")

    with pytest.raises(RuntimeError):
        asyncio.run(_boom())
    snap = genlog.snapshot(PID)
    assert snap["run_id"] is None
    assert snap["finished_at"] is not None
    status = scenes_api._generation_status(PID)
    assert status["status"] == "failed"
    assert status["running"] is False

    genlog.start_session(PID, "generate-range", run_id="run-next")
    snap2 = genlog.snapshot(PID)
    assert snap2["run_id"] == "run-next"
    assert all("run-fail entry" not in e["message"] for e in snap2["entries"])


def test_log_truncation_is_detected_not_silent():
    genlog.start_session(PID, "generate-range", run_id="run-1")
    for i in range(genlog.MAX_ENTRIES_PER_PROJECT + 3):
        genlog.emit(PID, "heartbeat", f"tick {i}")
    snap = genlog.snapshot(PID)
    assert snap["truncated"] is True
    assert snap["dropped_entries"] >= 3
    assert len(snap["entries"]) == genlog.MAX_ENTRIES_PER_PROJECT


# --- P0-2: unique constraint + migration 0022 ----------------------------------


def test_scene_model_declares_unique_project_scene_number():
    from backend.app.infrastructure.database.models.story import SceneModel

    names = {c.name for c in SceneModel.__table__.constraints if c.__class__.__name__ == "UniqueConstraint"}
    assert "uq_scenes_project_scene_number" in names


def test_migration_0022_dedupes_then_constrains_and_downgrades(tmp_path: Path):
    from alembic import command
    from alembic.config import Config

    repo_root = Path(__file__).resolve().parent.parent.parent
    db_file = tmp_path / "test_0022.db"
    cfg = Config(str(repo_root / "alembic.ini"))
    cfg.set_main_option("sqlalchemy.url", f"sqlite+aiosqlite:///{db_file}")
    cfg.set_main_option("script_location", str(repo_root / "migrations"))

    command.upgrade(cfg, "0021_repair_screenwriter_v61")
    engine = create_engine(f"sqlite:///{db_file}")
    try:
        with engine.connect() as conn:
            conn.execute(
                text(
                    "INSERT INTO projects (id, title, slug, settings, created_at, updated_at) "
                    "VALUES ('aaaaaaaa-aaaa-aaaa-aaaa-aaaaaaaaaaaa', 'Scale', 'scale', '{}', '2026-01-01 00:00:00', '2026-01-01 00:00:00')"
                )
            )
            conn.execute(
                text(
                    "INSERT INTO scenes (id, project_id, act_number, scene_number, slugline, narrative_goal, scene_metadata, duration_target, status, created_at) "
                    "VALUES ('11111111-1111-1111-1111-111111111111', 'aaaaaaaa-aaaa-aaaa-aaaa-aaaaaaaaaaaa', 1, 1, 'INT. A - DAY', 'goal a', '{}', 9.0, 'PLANNED', '2026-01-01 00:00:00')"
                )
            )
            conn.execute(
                text(
                    "INSERT INTO scenes (id, project_id, act_number, scene_number, slugline, narrative_goal, scene_metadata, duration_target, status, created_at) "
                    "VALUES ('22222222-2222-2222-2222-222222222222', 'aaaaaaaa-aaaa-aaaa-aaaa-aaaaaaaaaaaa', 1, 1, 'INT. DUP - DAY', 'goal dup', '{}', 9.0, 'PLANNED', '2026-01-02 00:00:00')"
                )
            )
            conn.execute(
                text(
                    "INSERT INTO scenes (id, project_id, act_number, scene_number, slugline, narrative_goal, scene_metadata, duration_target, status, created_at) "
                    "VALUES ('33333333-3333-3333-3333-333333333333', 'aaaaaaaa-aaaa-aaaa-aaaa-aaaaaaaaaaaa', 1, 2, 'INT. B - DAY', 'goal b', '{}', 9.0, 'PLANNED', '2026-01-01 00:00:00')"
                )
            )
            conn.commit()

        command.upgrade(cfg, "head")
        with engine.connect() as conn:
            rows = conn.execute(
                text("SELECT id, scene_number FROM scenes ORDER BY scene_number")
            ).fetchall()
            assert [r[1] for r in rows] == [1, 2]
            # Earliest-inserted duplicate survives.
            assert str(rows[0][0]) == "11111111-1111-1111-1111-111111111111"
            uniques = {c["name"] for c in inspect(engine).get_unique_constraints("scenes")}
            assert "uq_scenes_project_scene_number" in uniques

        command.downgrade(cfg, "0021_repair_screenwriter_v61")
        with engine.connect() as conn:
            uniques = {c["name"] for c in inspect(engine).get_unique_constraints("scenes")}
            assert "uq_scenes_project_scene_number" not in uniques
    finally:
        engine.dispose()
