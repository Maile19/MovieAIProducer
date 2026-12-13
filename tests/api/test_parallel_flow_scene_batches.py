from __future__ import annotations

import asyncio
from datetime import datetime, timedelta, timezone
import io
import json
from pathlib import Path
import sqlite3
import threading
import uuid

from alembic import command
from alembic.config import Config
from fastapi.testclient import TestClient
from PIL import Image
import pytest
from sqlalchemy import create_engine, inspect

from backend.app.api.v1 import render_batches as rb_api
from backend.app.core import media_cleanup
from backend.app.infrastructure.database.engine import run_sqlite_immediate_tx
from backend.app.services import scene_batch_orchestrator as sbo
from backend.workers import flow_image_worker as fiw
from tests.api.test_render_all_scenes_batch import _create_isolated_batch_db


def _make_jpeg_bytes(w: int = 640, h: int = 360, color: tuple[int, int, int] = (70, 130, 180)) -> bytes:
    buf = io.BytesIO()
    Image.new("RGB", (w, h), color=color).save(buf, format="JPEG", quality=92)
    return buf.getvalue()


def _isolate_worker_locks(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    orig_init = fiw.AccountProfileLock.__init__

    def _tmp_init(self, account_id: int):
        orig_init(self, account_id)
        self.lock_path = tmp_path / f"flow_account_{account_id}.lock"

    monkeypatch.setattr(fiw.AccountProfileLock, "__init__", _tmp_init)


def test_alembic_0015_parallel_flow_scene_batches_lifecycle(tmp_path: Path):
    """Verify 0015_parallel_flow_scene_batches adds expected columns/index and cleanly downgrades to 0014."""
    repo_root = Path(__file__).resolve().parent.parent.parent
    db_file = tmp_path / "mig_0015.db"
    cfg = Config(str(repo_root / "alembic.ini"))
    cfg.set_main_option("sqlalchemy.url", f"sqlite+aiosqlite:///{db_file}")
    cfg.set_main_option("script_location", str(repo_root / "migrations"))

    command.upgrade(cfg, "head")

    sync_engine = create_engine(f"sqlite:///{db_file}")
    try:
        with sync_engine.connect() as conn:
            insp = inspect(conn)
            job_cols = {c["name"] for c in insp.get_columns("flow_image_jobs")}
            job_indexes = {idx["name"] for idx in insp.get_indexes("flow_image_jobs")}
            batch_cols = {c["name"] for c in insp.get_columns("scene_render_batches")}
            assert "depends_on_job_id" in job_cols
            assert "ix_flow_image_jobs_depends_on_job_id" in job_indexes
            assert "failed_shots" in batch_cols
    finally:
        sync_engine.dispose()

    command.downgrade(cfg, "0014_add_character_bank")

    sync_engine = create_engine(f"sqlite:///{db_file}")
    try:
        with sync_engine.connect() as conn:
            insp = inspect(conn)
            job_cols = {c["name"] for c in insp.get_columns("flow_image_jobs")}
            batch_cols = {c["name"] for c in insp.get_columns("scene_render_batches")}
            assert "depends_on_job_id" not in job_cols
            assert "failed_shots" not in batch_cols
    finally:
        sync_engine.dispose()

    command.upgrade(cfg, "head")


def test_parallel_scene_shot1_claims_and_waiting_parent_unlock_with_race_guard(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    """Verify (a) parallel Shot #1 claims across worker slots/accounts & (b) Shot #2 unlocks with Shot #1's new preview_url."""
    db_path = tmp_path / "parallel_batch.db"
    images_dir = tmp_path / "images"
    images_dir.mkdir(parents=True)
    _create_isolated_batch_db(db_path, all_six_active=False)
    _isolate_worker_locks(tmp_path, monkeypatch)

    monkeypatch.setenv("FLOW_MEDIA_DIR", str(images_dir))
    monkeypatch.setattr(fiw, "DB_PATH", db_path)
    monkeypatch.setattr(fiw, "MEDIA_DIR", images_dir)

    conn = fiw.get_db_connection()
    now_iso = datetime.now(timezone.utc).isoformat()
    proj_id = str(uuid.uuid4())
    sc1_id = str(uuid.uuid4())
    sc2_id = str(uuid.uuid4())
    sh1_1_id = str(uuid.uuid4())
    sh1_2_id = str(uuid.uuid4())
    sh2_1_id = str(uuid.uuid4())
    sh2_2_id = str(uuid.uuid4())
    batch_id = str(uuid.uuid4())

    # Old stale preview on Scene 1 Shot #1 must NEVER be reused by Shot #2!
    stale_shot1_img = images_dir / "stale_sc1_sh1.jpg"
    stale_shot1_img.write_bytes(_make_jpeg_bytes(color=(10, 10, 10)))

    conn.execute(
        "INSERT INTO projects (id, title, slug, created_at, updated_at) VALUES (?, 'Parallel', 'parallel', ?, ?)",
        (proj_id, now_iso, now_iso),
    )
    conn.execute(
        "INSERT INTO scenes (id, project_id, act_number, scene_number, slugline, narrative_goal, status, created_at) VALUES (?, ?, 1, 1, 'INT. LAB', 'Goal 1', 'GENERATING', ?)",
        (sc1_id, proj_id, now_iso),
    )
    conn.execute(
        "INSERT INTO scenes (id, project_id, act_number, scene_number, slugline, narrative_goal, status, created_at) VALUES (?, ?, 1, 2, 'EXT. ROOF', 'Goal 2', 'GENERATING', ?)",
        (sc2_id, proj_id, now_iso),
    )
    conn.execute(
        "INSERT INTO shots (id, scene_id, shot_number, fg_bg_layers, created_at) VALUES (?, ?, 1, ?, ?)",
        (sh1_1_id, sc1_id, json.dumps({"preview_url": "/media/images/stale_sc1_sh1.jpg"}), now_iso),
    )
    conn.execute(
        "INSERT INTO shots (id, scene_id, shot_number, fg_bg_layers, created_at) VALUES (?, ?, 2, '{}', ?)",
        (sh1_2_id, sc1_id, now_iso),
    )
    conn.execute(
        "INSERT INTO shots (id, scene_id, shot_number, fg_bg_layers, created_at) VALUES (?, ?, 1, '{}', ?)",
        (sh2_1_id, sc2_id, now_iso),
    )
    conn.execute(
        "INSERT INTO shots (id, scene_id, shot_number, fg_bg_layers, created_at) VALUES (?, ?, 2, '{}', ?)",
        (sh2_2_id, sc2_id, now_iso),
    )

    j1_1 = str(uuid.uuid4())
    j1_2 = str(uuid.uuid4())
    j2_1 = str(uuid.uuid4())
    j2_2 = str(uuid.uuid4())

    conn.execute(
        """
        INSERT INTO scene_render_batches (
            id, project_id, status, provider, overwrite, delete_old_files,
            total_scenes, completed_scenes, total_shots, completed_shots, failed_shots,
            current_scene_index, current_scene_id, current_scene_number,
            current_shot_index, current_shot_id, current_shot_number,
            active_flow_job_id, created_at, updated_at
        ) VALUES (?, ?, 'running', 'google_flow', 1, 1, 2, 0, 4, 0, 0, 0, ?, 1, 0, ?, 1, ?, ?, ?)
        """,
        (batch_id, proj_id, sc1_id, sh1_1_id, j1_1, now_iso, now_iso),
    )

    jobs_seed = [
        (j1_1, sc1_id, sh1_1_id, "queued", None, "2026-11-29T00:00:01+00:00"),
        (j1_2, sc1_id, sh1_2_id, "waiting_parent", j1_1, "2026-11-29T00:00:02+00:00"),
        (j2_1, sc2_id, sh2_1_id, "queued", None, "2026-11-29T00:00:03+00:00"),
        (j2_2, sc2_id, sh2_2_id, "waiting_parent", j2_1, "2026-11-29T00:00:04+00:00"),
    ]
    for jid, scid, shid, st, dep, cat in jobs_seed:
        conn.execute(
            """
            INSERT INTO flow_image_jobs (
                id, project_id, scene_id, shot_id, prompt, aspect_ratio, status,
                batch_id, depends_on_job_id, ignore_existing_preview, delete_old_file, created_at
            ) VALUES (?, ?, ?, ?, ?, '16:9', ?, ?, ?, 1, 1, ?)
            """,
            (jid, proj_id, scid, shid, f"Prompt {jid}", st, batch_id, dep, cat),
        )
    conn.commit()

    # Worker Slot 0 claims Scene 1 Shot #1; Worker Slot 1 simultaneously claims Scene 2 Shot #1
    claimed_1, acc_1, lock_1 = fiw.claim_next_job_and_lock_account(conn)
    claimed_2, acc_2, lock_2 = fiw.claim_next_job_and_lock_account(conn)
    # No 3rd claimable job yet because Shot #2 of both scenes are still waiting_parent!
    claimed_3, acc_3, lock_3 = fiw.claim_next_job_and_lock_account(conn)
    try:
        assert claimed_1 is not None and str(claimed_1["id"]) == j1_1
        assert claimed_2 is not None and str(claimed_2["id"]) == j2_1
        assert acc_1["id"] != acc_2["id"]
        assert claimed_3 is None and acc_3 is None and lock_3 is None

        # Warm claim on held account must also NOT claim waiting_parent jobs
        assert fiw.claim_job_for_specific_account(conn, acc_1["id"]) is None
    finally:
        if lock_1:
            lock_1.release()
        if lock_2:
            lock_2.release()
        if lock_3:
            lock_3.release()

    # Complete Scene 1 Shot #1 -> commits preview_url, deletes stale file, and atomically unlocks Scene 1 Shot #2
    new_j1_1_path = images_dir / f"{j1_1}.jpg"
    new_j1_1_path.write_bytes(_make_jpeg_bytes(color=(200, 50, 50)))
    fiw._complete_job_and_advance_tx(conn, j1_1, acc_1["id"], f"{j1_1}.jpg", f"/media/images/{j1_1}.jpg")

    assert not stale_shot1_img.exists()
    j1_2_row = conn.execute("SELECT * FROM flow_image_jobs WHERE id = ?", (j1_2,)).fetchone()
    assert j1_2_row["status"] == "queued"
    assert json.loads(j1_2_row["reference_image_paths"]) == [str(new_j1_1_path.resolve())]
    # Scene 1 is NOT COMPLETED yet because Shot #2 hasn't finished
    assert conn.execute("SELECT status FROM scenes WHERE id = ?", (sc1_id,)).fetchone()["status"] != "COMPLETED"

    # Scene 2 Shot #2 must STILL be waiting_parent until Scene 2 Shot #1 finishes
    assert conn.execute("SELECT status FROM flow_image_jobs WHERE id = ?", (j2_2,)).fetchone()["status"] == "waiting_parent"

    # Complete Scene 2 Shot #1 -> unlocks Scene 2 Shot #2 with Scene 2 Shot #1's new preview_url
    new_j2_1_path = images_dir / f"{j2_1}.jpg"
    new_j2_1_path.write_bytes(_make_jpeg_bytes(color=(50, 200, 50)))
    fiw._complete_job_and_advance_tx(conn, j2_1, acc_2["id"], f"{j2_1}.jpg", f"/media/images/{j2_1}.jpg")

    j2_2_row = conn.execute("SELECT * FROM flow_image_jobs WHERE id = ?", (j2_2,)).fetchone()
    assert j2_2_row["status"] == "queued"
    assert json.loads(j2_2_row["reference_image_paths"]) == [str(new_j2_1_path.resolve())]

    # Complete Shot #2 of both scenes -> authoritative COUNT(*) rollups finalize the batch
    (images_dir / f"{j1_2}.jpg").write_bytes(_make_jpeg_bytes())
    fiw._complete_job_and_advance_tx(conn, j1_2, acc_1["id"], f"{j1_2}.jpg", f"/media/images/{j1_2}.jpg")
    (images_dir / f"{j2_2}.jpg").write_bytes(_make_jpeg_bytes())
    fiw._complete_job_and_advance_tx(conn, j2_2, acc_2["id"], f"{j2_2}.jpg", f"/media/images/{j2_2}.jpg")

    batch = conn.execute("SELECT * FROM scene_render_batches WHERE id = ?", (batch_id,)).fetchone()
    assert batch["status"] == "completed"
    assert batch["completed_shots"] == 4
    assert batch["completed_scenes"] == 2
    assert batch["failed_shots"] == 0
    assert conn.execute("SELECT status FROM scenes WHERE id = ?", (sc1_id,)).fetchone()["status"] == "COMPLETED"
    assert conn.execute("SELECT status FROM scenes WHERE id = ?", (sc2_id,)).fetchone()["status"] == "COMPLETED"
    conn.close()


def test_concurrent_sqlite_writes_rollups_and_safe_media_cleanup_no_lock_errors(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    """Verify (c) concurrent worker DB writes, COUNT(*) rollups, and safe_delete_old_media_file_sqlite without lock/race errors."""
    db_path = tmp_path / "concurrent_writes.db"
    images_dir = tmp_path / "images"
    images_dir.mkdir(parents=True)
    _create_isolated_batch_db(db_path)

    monkeypatch.setenv("FLOW_MEDIA_DIR", str(images_dir))
    monkeypatch.setattr(fiw, "DB_PATH", db_path)
    monkeypatch.setattr(fiw, "MEDIA_DIR", images_dir)

    conn = fiw.get_db_connection()
    assert conn.execute("PRAGMA busy_timeout;").fetchone()[0] == 15000

    now_iso = datetime.now(timezone.utc).isoformat()
    proj_id = str(uuid.uuid4())
    batch_id = str(uuid.uuid4())
    conn.execute(
        "INSERT INTO projects (id, title, slug, created_at, updated_at) VALUES (?, 'Conc', 'conc', ?, ?)",
        (proj_id, now_iso, now_iso),
    )

    scene_count = 8
    conn.execute(
        """
        INSERT INTO scene_render_batches (
            id, project_id, status, provider, overwrite, delete_old_files,
            total_scenes, completed_scenes, total_shots, completed_shots, failed_shots,
            current_scene_index, current_shot_index, created_at, updated_at
        ) VALUES (?, ?, 'running', 'google_flow', 1, 1, ?, 0, ?, 0, 0, 0, 0, ?, ?)
        """,
        (batch_id, proj_id, scene_count, scene_count, now_iso, now_iso),
    )

    shared_keep = images_dir / "shared_keep.jpg"
    shared_keep.write_bytes(_make_jpeg_bytes())

    job_specs: list[tuple[str, int, Path]] = []
    for idx in range(scene_count):
        sc_id = str(uuid.uuid4())
        sh_id = str(uuid.uuid4())
        jid = str(uuid.uuid4())
        old_file = images_dir / f"old_{idx}.jpg"
        old_file.write_bytes(_make_jpeg_bytes())
        new_file = images_dir / f"{jid}.jpg"
        new_file.write_bytes(_make_jpeg_bytes())

        conn.execute(
            "INSERT INTO scenes (id, project_id, act_number, scene_number, slugline, narrative_goal, status, created_at) VALUES (?, ?, 1, ?, 'INT. S', 'Goal', 'GENERATING', ?)",
            (sc_id, proj_id, idx + 1, now_iso),
        )
        # First shot retains reference to shared_keep.jpg in custom_background on shot #0, while old_{idx}.jpg is unreferenced after attach
        layers = {"preview_url": f"/media/images/old_{idx}.jpg"}
        if idx == 0:
            layers["custom_background"] = "/media/images/shared_keep.jpg"
        conn.execute(
            "INSERT INTO shots (id, scene_id, shot_number, fg_bg_layers, created_at) VALUES (?, ?, 1, ?, ?)",
            (sh_id, sc_id, json.dumps(layers), now_iso),
        )
        conn.execute(
            """
            INSERT INTO flow_image_jobs (
                id, project_id, scene_id, shot_id, prompt, aspect_ratio, status,
                batch_id, ignore_existing_preview, delete_old_file, created_at
            ) VALUES (?, ?, ?, ?, 'P', '16:9', 'processing', ?, 1, 1, ?)
            """,
            (jid, proj_id, sc_id, sh_id, batch_id, now_iso),
        )
        job_specs.append((jid, (idx % 4) + 1, old_file))
    conn.commit()
    conn.close()

    errors: list[BaseException] = []
    barrier = threading.Barrier(len(job_specs))

    def _worker_commit(jid: str, acc_id: int) -> None:
        w_conn = fiw.get_db_connection()
        try:
            barrier.wait(timeout=5.0)
            fiw._complete_job_and_advance_tx(
                w_conn, jid, acc_id, f"{jid}.jpg", f"/media/images/{jid}.jpg"
            )
            # Also exercise concurrent safe_delete_old_media_file_sqlite on still-referenced shared_keep.jpg
            media_cleanup.safe_delete_old_media_file_sqlite(
                w_conn,
                "/media/images/shared_keep.jpg",
                f"/media/images/{jid}.jpg",
                delete_old_file=True,
            )
        except BaseException as exc:
            errors.append(exc)
        finally:
            w_conn.close()

    threads = [threading.Thread(target=_worker_commit, args=(jid, acc_id)) for jid, acc_id, _ in job_specs]
    for t in threads:
        t.start()
    for t in threads:
        t.join(timeout=15.0)

    assert errors == []

    check_conn = fiw.get_db_connection()
    batch = check_conn.execute("SELECT * FROM scene_render_batches WHERE id = ?", (batch_id,)).fetchone()
    assert batch["status"] == "completed"
    assert batch["completed_shots"] == scene_count
    assert batch["completed_scenes"] == scene_count
    assert batch["failed_shots"] == 0
    assert shared_keep.exists()
    for _, _, old_file in job_specs:
        assert not old_file.exists()
    check_conn.close()


def test_single_scene_terminal_failure_does_not_halt_healthy_scenes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    """Verify (d) terminal failure on Scene 1 Shot #1 cancels Scene 1 Shot #2 without blocking Scene 2."""
    db_path = tmp_path / "non_blocking_failure.db"
    images_dir = tmp_path / "images"
    images_dir.mkdir(parents=True)
    _create_isolated_batch_db(db_path, all_six_active=False)

    monkeypatch.setenv("FLOW_MEDIA_DIR", str(images_dir))
    monkeypatch.setattr(fiw, "DB_PATH", db_path)
    monkeypatch.setattr(fiw, "MEDIA_DIR", images_dir)

    conn = fiw.get_db_connection()
    now_iso = datetime.now(timezone.utc).isoformat()
    proj_id = str(uuid.uuid4())
    sc1_id = str(uuid.uuid4())
    sc2_id = str(uuid.uuid4())
    sh1_1_id = str(uuid.uuid4())
    sh1_2_id = str(uuid.uuid4())
    sh2_1_id = str(uuid.uuid4())
    batch_id = str(uuid.uuid4())

    conn.execute("INSERT INTO projects (id, title, slug, created_at, updated_at) VALUES (?, 'Fail', 'fail', ?, ?)", (proj_id, now_iso, now_iso))
    conn.execute("INSERT INTO scenes (id, project_id, act_number, scene_number, slugline, narrative_goal, status, created_at) VALUES (?, ?, 1, 1, 'INT. S1', 'G1', 'GENERATING', ?)", (sc1_id, proj_id, now_iso))
    conn.execute("INSERT INTO scenes (id, project_id, act_number, scene_number, slugline, narrative_goal, status, created_at) VALUES (?, ?, 1, 2, 'EXT. S2', 'G2', 'GENERATING', ?)", (sc2_id, proj_id, now_iso))
    conn.execute("INSERT INTO shots (id, scene_id, shot_number, fg_bg_layers, created_at) VALUES (?, ?, 1, '{}', ?)", (sh1_1_id, sc1_id, now_iso))
    conn.execute("INSERT INTO shots (id, scene_id, shot_number, fg_bg_layers, created_at) VALUES (?, ?, 2, '{}', ?)", (sh1_2_id, sc1_id, now_iso))
    conn.execute("INSERT INTO shots (id, scene_id, shot_number, fg_bg_layers, created_at) VALUES (?, ?, 1, '{}', ?)", (sh2_1_id, sc2_id, now_iso))

    j1_1 = str(uuid.uuid4())
    j1_2 = str(uuid.uuid4())
    j2_1 = str(uuid.uuid4())

    conn.execute(
        """
        INSERT INTO scene_render_batches (
            id, project_id, status, provider, overwrite, delete_old_files,
            total_scenes, completed_scenes, total_shots, completed_shots, failed_shots,
            current_scene_index, current_shot_index, active_flow_job_id, created_at, updated_at
        ) VALUES (?, ?, 'running', 'google_flow', 1, 1, 2, 0, 3, 0, 0, 0, 0, ?, ?, ?)
        """,
        (batch_id, proj_id, j1_1, now_iso, now_iso),
    )
    for jid, scid, shid, st, dep in (
        (j1_1, sc1_id, sh1_1_id, "processing", None),
        (j1_2, sc1_id, sh1_2_id, "waiting_parent", j1_1),
        (j2_1, sc2_id, sh2_1_id, "queued", None),
    ):
        conn.execute(
            """
            INSERT INTO flow_image_jobs (
                id, project_id, scene_id, shot_id, prompt, aspect_ratio, status,
                batch_id, depends_on_job_id, ignore_existing_preview, delete_old_file, created_at
            ) VALUES (?, ?, ?, ?, 'P', '16:9', ?, ?, ?, 1, 1, ?)
            """,
            (jid, proj_id, scid, shid, st, batch_id, dep, now_iso),
        )
    conn.commit()

    # Scene 1 Shot #1 fails terminally
    fiw.update_job_status(conn, j1_1, "failed", error_message="All accounts exhausted")
    fiw.advance_render_batch_on_job_terminal(conn, j1_1, "failed", "All accounts exhausted")

    batch_mid = conn.execute("SELECT * FROM scene_render_batches WHERE id = ?", (batch_id,)).fetchone()
    assert batch_mid["status"] == "running"  # Must NOT halt Scene 2!
    assert batch_mid["failed_shots"] == 2  # j1_1 failed + j1_2 cancelled
    assert conn.execute("SELECT status FROM scenes WHERE id = ?", (sc1_id,)).fetchone()["status"] == "FAILED"
    assert conn.execute("SELECT status FROM shots WHERE id = ?", (sh1_1_id,)).fetchone()["status"] == "FAILED"
    assert conn.execute("SELECT status FROM flow_image_jobs WHERE id = ?", (j1_2,)).fetchone()["status"] == "cancelled"
    assert conn.execute("SELECT status FROM shots WHERE id = ?", (sh1_2_id,)).fetchone()["status"] == "CANCELLED"
    assert conn.execute("SELECT status FROM flow_image_jobs WHERE id = ?", (j2_1,)).fetchone()["status"] == "queued"

    # Healthy Scene 2 finishes cleanly
    (images_dir / f"{j2_1}.jpg").write_bytes(_make_jpeg_bytes())
    fiw._complete_job_and_advance_tx(conn, j2_1, 1, f"{j2_1}.jpg", f"/media/images/{j2_1}.jpg")

    batch_end = conn.execute("SELECT * FROM scene_render_batches WHERE id = ?", (batch_id,)).fetchone()
    assert batch_end["status"] == "completed"
    assert batch_end["completed_scenes"] == 1
    assert batch_end["completed_shots"] == 1
    assert batch_end["failed_shots"] == 2
    assert conn.execute("SELECT status FROM scenes WHERE id = ?", (sc2_id,)).fetchone()["status"] == "COMPLETED"
    conn.close()


def test_dual_rag_sync_inside_running_event_loop_no_asyncio_run_collision(
    monkeypatch: pytest.MonkeyPatch,
):
    """Verify (e) _transpile_with_rag_sync succeeds inside an active event loop without asyncio.run() error."""
    rag_calls = []

    async def _mock_rag(**kwargs):
        await asyncio.sleep(0.01)
        rag_calls.append(kwargs.get("slugline"))
        return {
            "positive_prompt": f"RAG_ENRICHED::{kwargs.get('slugline')}::{kwargs.get('camera_code')}",
            "negative_prompt": "blurry",
        }

    def _forbidden_sync_fallback(**kwargs):
        raise AssertionError("Sync fallback should not run when transpile_with_rag succeeds!")

    monkeypatch.setattr(sbo.LivePromptTranspiler, "transpile_with_rag", staticmethod(_mock_rag))
    monkeypatch.setattr(sbo.LivePromptTranspiler, "transpile", staticmethod(_forbidden_sync_fallback))

    async def _call_inside_running_loop():
        # Simulates Playwright's running event loop on the calling thread
        return sbo._transpile_with_rag_sync(
            provider_target="google_flow",
            style_code="#Style 01",
            camera_code="#Cam 02",
            slugline="INT. COMMAND DECK",
            narrative_goal="Launch fleet",
        )

    res = asyncio.run(_call_inside_running_loop())
    assert res["positive_prompt"] == "RAG_ENRICHED::INT. COMMAND DECK::#Cam 02"
    assert rag_calls == ["INT. COMMAND DECK"]


def test_parallel_batch_api_enqueue_skip_completed_and_status_active_slots(
    client: TestClient, auth_headers: dict[str, str], monkeypatch: pytest.MonkeyPatch
):
    """Verify up-front parallel enqueue, waiting_parent chaining, live multi-account status, and skip_completed_scenes."""
    proj_resp = client.post("/api/v1/projects", json={"title": "Parallel API Film"}, headers=auth_headers)
    assert proj_resp.status_code == 201
    project_id = proj_resp.json()["data"]["id"]

    # Scene 1: already COMPLETED with preview_url on both shots
    sc1_resp = client.post(
        f"/api/v1/projects/{project_id}/scenes",
        json={"act_number": 1, "scene_number": 1, "slugline": "INT. DONE", "narrative_goal": "Done scene"},
        headers=auth_headers,
    )
    sc1_id = sc1_resp.json()["data"]["id"]
    sh1_1 = client.post(
        f"/api/v1/scenes/{sc1_id}/shots",
        json={"shot_number": 1, "duration_seconds": 5.0, "fg_bg_layers": {"preview_url": "/media/images/done_1_1.jpg"}},
        headers=auth_headers,
    ).json()["data"]["id"]
    client.post(
        f"/api/v1/scenes/{sc1_id}/shots",
        json={"shot_number": 2, "duration_seconds": 5.0, "fg_bg_layers": {"preview_url": "/media/images/done_1_2.jpg"}},
        headers=auth_headers,
    )
    assert client.put(f"/api/v1/scenes/{sc1_id}", json={"status": "COMPLETED"}, headers=auth_headers).status_code == 200

    # Scene 2: incomplete (2 shots)
    sc2_resp = client.post(
        f"/api/v1/projects/{project_id}/scenes",
        json={"act_number": 1, "scene_number": 2, "slugline": "EXT. HARBOR", "narrative_goal": "Dock arrival"},
        headers=auth_headers,
    )
    sc2_id = sc2_resp.json()["data"]["id"]
    sh2_1 = client.post(f"/api/v1/scenes/{sc2_id}/shots", json={"shot_number": 1, "duration_seconds": 5.0}, headers=auth_headers).json()["data"]["id"]
    sh2_2 = client.post(f"/api/v1/scenes/{sc2_id}/shots", json={"shot_number": 2, "duration_seconds": 5.0}, headers=auth_headers).json()["data"]["id"]

    # Scene 3: incomplete (2 shots)
    sc3_resp = client.post(
        f"/api/v1/projects/{project_id}/scenes",
        json={"act_number": 1, "scene_number": 3, "slugline": "INT. VAULT", "narrative_goal": "Open vault"},
        headers=auth_headers,
    )
    sc3_id = sc3_resp.json()["data"]["id"]
    sh3_1 = client.post(f"/api/v1/scenes/{sc3_id}/shots", json={"shot_number": 1, "duration_seconds": 5.0}, headers=auth_headers).json()["data"]["id"]
    sh3_2 = client.post(f"/api/v1/scenes/{sc3_id}/shots", json={"shot_number": 2, "duration_seconds": 5.0}, headers=auth_headers).json()["data"]["id"]

    rag_invocations: list[str] = []

    async def _fast_rag(*args, **kwargs):
        rag_invocations.append(str(kwargs.get("slugline")))
        return {"positive_prompt": f"DualRAG::{kwargs.get('slugline')}", "negative_prompt": ""}

    monkeypatch.setattr(sbo.LivePromptTranspiler, "transpile_with_rag", staticmethod(_fast_rag))
    monkeypatch.setattr(rb_api, "check_socks5_health", lambda *a, **kw: {"healthy": True, "proxy_url": "socks5://127.0.0.1:10808", "detail": "online"})
    monkeypatch.setattr(rb_api, "get_cached_socks5_health", lambda *a, **kw: {"healthy": True, "proxy_url": "socks5://127.0.0.1:10808", "detail": "online"})

    # Start with skip_completed_scenes=True -> skips Scene 1, enqueues Scene 2 & Scene 3 (2 scenes, 4 shots)
    start_res = client.post(
        f"/api/v1/projects/{project_id}/render-all-scenes",
        json={"skip_completed_scenes": True},
        headers=auth_headers,
    )
    assert start_res.status_code == 201
    start_data = start_res.json()["data"]
    assert start_data["status"] == "running"
    assert start_data["total_scenes"] == 2
    assert start_data["total_shots"] == 4
    assert start_data["queued_shots"] == 2
    assert start_data["waiting_parent_shots"] == 2
    assert len(rag_invocations) == 4

    batch_id = start_data["id"]

    # Verify DB job dependency graph in test DB
    from backend.app.core.config import get_settings

    sync_conn = sqlite3.connect(str(get_settings().database_path))
    sync_conn.row_factory = sqlite3.Row
    jobs = sync_conn.execute(
        "SELECT id, scene_id, shot_id, status, depends_on_job_id FROM flow_image_jobs WHERE batch_id = ? ORDER BY created_at ASC",
        (batch_id,),
    ).fetchall()
    assert len(jobs) == 4
    by_shot = {str(r["shot_id"]): r for r in jobs}
    assert by_shot[sh2_1]["status"] == "queued" and by_shot[sh2_1]["depends_on_job_id"] is None
    assert by_shot[sh2_2]["status"] == "waiting_parent" and by_shot[sh2_2]["depends_on_job_id"] == by_shot[sh2_1]["id"]
    assert by_shot[sh3_1]["status"] == "queued" and by_shot[sh3_1]["depends_on_job_id"] is None
    assert by_shot[sh3_2]["status"] == "waiting_parent" and by_shot[sh3_2]["depends_on_job_id"] == by_shot[sh3_1]["id"]
    assert sh1_1 not in by_shot

    # Simulate both Shot #1 jobs currently processing on Account #1 & Account #2
    sync_conn.execute(
        "UPDATE flow_image_jobs SET status = 'processing', assigned_account_id = 1 WHERE id = ?",
        (by_shot[sh2_1]["id"],),
    )
    sync_conn.execute(
        "UPDATE flow_image_jobs SET status = 'processing', assigned_account_id = 2 WHERE id = ?",
        (by_shot[sh3_1]["id"],),
    )
    sync_conn.commit()
    sync_conn.close()

    st_res = client.get(f"/api/v1/projects/{project_id}/render-all-scenes/status", headers=auth_headers)
    assert st_res.status_code == 200
    st_data = st_res.json()["data"]
    assert st_data["processing_shots"] == 2
    assert st_data["waiting_parent_shots"] == 2
    assert len(st_data["active_jobs"]) == 2
    assert len(st_data["active_accounts"]) == 2
    assert "Akun Pro 1" in (st_data["active_account_label"] or "")
    assert "Akun Pro 2" in (st_data["active_account_label"] or "")

    # Cancel must cancel BOTH processing and waiting_parent jobs
    cancel_res = client.post(f"/api/v1/projects/{project_id}/render-all-scenes/cancel", headers=auth_headers)
    assert cancel_res.status_code == 200
    assert cancel_res.json()["data"]["status"] == "cancelled"

    sync_conn = sqlite3.connect(str(get_settings().database_path))
    sync_conn.row_factory = sqlite3.Row
    cancelled_statuses = [
        r["status"]
        for r in sync_conn.execute("SELECT status FROM flow_image_jobs WHERE batch_id = ?", (batch_id,)).fetchall()
    ]
    assert cancelled_statuses == ["cancelled", "cancelled", "cancelled", "cancelled"]
    sync_conn.close()

    # Resume restores Shot #1s to queued and Shot #2s to waiting_parent
    resume_res = client.post(f"/api/v1/projects/{project_id}/render-all-scenes/resume", headers=auth_headers)
    assert resume_res.status_code == 200
    res_data = resume_res.json()["data"]
    assert res_data["status"] == "running"
    assert res_data["queued_shots"] == 2
    assert res_data["waiting_parent_shots"] == 2


def test_sqlite_immediate_tx_retries_locked_and_concurrency_guard_preserved(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    """Verify run_sqlite_immediate_tx retries on OperationalError('database is locked') and concurrency guard stays at 2."""
    assert fiw.DEFAULT_MAX_CONCURRENT_BROWSERS == 2
    monkeypatch.delenv("MAX_CONCURRENT_FLOW_BROWSERS", raising=False)
    monkeypatch.setattr(fiw, "get_available_memory_mb", lambda: 4096.0)
    assert fiw.get_effective_concurrency() == 2
    monkeypatch.setattr(fiw, "get_available_memory_mb", lambda: 1500.0)
    assert fiw.get_effective_concurrency() == 1

    db_path = tmp_path / "retry_lock.db"
    conn = sqlite3.connect(str(db_path))
    conn.execute("CREATE TABLE kv (k TEXT PRIMARY KEY, v INTEGER)")
    conn.commit()

    attempts = {"count": 0}

    def _flaky_write(tx_conn: sqlite3.Connection) -> str:
        attempts["count"] += 1
        if attempts["count"] < 3:
            raise sqlite3.OperationalError("database is locked")
        tx_conn.execute("INSERT INTO kv (k, v) VALUES ('ok', 1)")
        return "committed"

    res = run_sqlite_immediate_tx(conn, _flaky_write, max_attempts=5, base_sleep=0.005)
    assert res == "committed"
    assert attempts["count"] == 3
    assert conn.execute("SELECT v FROM kv WHERE k = 'ok'").fetchone()[0] == 1
    conn.close()


def test_warm_batch_limit_never_claims_or_strands_subsequent_job(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    """Verify warm session stops at max_batch_size without claiming or stranding job #5 in processing."""
    db_path = tmp_path / "warm_limit.db"
    images_dir = tmp_path / "images"
    debug_dir = tmp_path / "debug"
    images_dir.mkdir(parents=True)
    debug_dir.mkdir(parents=True)
    _create_isolated_batch_db(db_path, all_six_active=False)
    _isolate_worker_locks(tmp_path, monkeypatch)

    monkeypatch.setenv("FLOW_MEDIA_DIR", str(images_dir))
    monkeypatch.setattr(fiw, "DB_PATH", db_path)
    monkeypatch.setattr(fiw, "MEDIA_DIR", images_dir)
    monkeypatch.setattr(fiw, "DEBUG_DIR", debug_dir)

    conn = fiw.get_db_connection()
    now_iso = datetime.now(timezone.utc).isoformat()
    for acc_id in range(1, 7):
        prof = tmp_path / f"prof_{acc_id}"
        prof.mkdir(parents=True, exist_ok=True)
        conn.execute("UPDATE flow_accounts SET profile_dir = ? WHERE id = ?", (str(prof), acc_id))

    proj_id = str(uuid.uuid4())
    conn.execute(
        "INSERT INTO projects (id, title, slug, created_at, updated_at) VALUES (?, 'WarmLimit', 'warmlimit', ?, ?)",
        (proj_id, now_iso, now_iso),
    )

    job_ids = [str(uuid.uuid4()) for _ in range(5)]
    for idx, jid in enumerate(job_ids):
        conn.execute(
            """
            INSERT INTO flow_image_jobs (
                id, project_id, prompt, aspect_ratio, preferred_account_id, status, created_at
            ) VALUES (?, ?, ?, '16:9', 1, 'queued', ?)
            """,
            (jid, proj_id, f"Prompt {idx}", f"2026-11-29T00:00:0{idx + 1}+00:00"),
        )
    conn.commit()

    # Unit check 1: claim_warm_subsequent_job must refuse when warm_batch_count == max_batch_size
    refused = fiw.claim_warm_subsequent_job(conn, 1, warm_batch_count=4, max_batch_size=4)
    assert refused is None
    assert conn.execute("SELECT COUNT(*) FROM flow_image_jobs WHERE status = 'processing'").fetchone()[0] == 0

    # Unit check 2: release_unstarted_claimed_job explicitly resets a claimed processing job to queued
    claimed = fiw.claim_job_for_specific_account(conn, 1)
    assert claimed is not None and str(claimed["id"]) == job_ids[0]
    assert fiw.release_unstarted_claimed_job(conn, job_ids[0]) is True
    released_row = conn.execute(
        "SELECT status, assigned_account_id, started_at FROM flow_image_jobs WHERE id = ?",
        (job_ids[0],),
    ).fetchone()
    assert released_row["status"] == "queued"
    assert released_row["assigned_account_id"] is None
    assert released_row["started_at"] is None
    conn.execute("UPDATE flow_accounts SET status = 'active' WHERE id = 1")
    conn.commit()
    conn.close()

    # Integration check: run worker_thread_loop for 1 warm cycle (4 jobs) and stop when warm context closes
    executed_jobs: list[tuple[str, bool]] = []
    close_calls = {"count": 0}
    orig_running = fiw.running

    class _FakePage:
        pass

    class _FakeContext:
        def __init__(self):
            self.pages = [_FakePage()]

        def new_page(self):
            return _FakePage()

        def close(self):
            close_calls["count"] += 1
            # Stop the worker loop right after the warm session closes at max_batch_size == 4
            if len(executed_jobs) >= 4:
                fiw.running = False

    class _FakeChromium:
        def launch_persistent_context(self, **kwargs):
            return _FakeContext()

    class _FakePlaywright:
        chromium = _FakeChromium()

    class _FakePlaywrightCM:
        def __enter__(self):
            return _FakePlaywright()

        def __exit__(self, exc_type, exc, tb):
            return False

    monkeypatch.setattr(fiw, "sync_playwright", lambda: _FakePlaywrightCM())
    monkeypatch.setattr(fiw, "get_effective_concurrency", lambda: 1)
    monkeypatch.setattr(fiw, "get_cached_socks5_health", lambda *a, **kw: {"healthy": True})
    monkeypatch.setattr(fiw, "stagger_browser_launch", lambda: None)
    monkeypatch.setattr(fiw, "load_selectors", lambda: {})
    monkeypatch.setattr(fiw.time, "sleep", lambda _s: None)

    sample_bytes = _make_jpeg_bytes()

    def _fake_generate(page, selectors, job, account, is_warm=False, live_ref_paths=None, **_kwargs):
        jid = str(job["id"])
        assert jid in fiw.get_active_processing_job_ids()
        executed_jobs.append((jid, is_warm))
        return sample_bytes

    monkeypatch.setattr(fiw, "execute_flow_generation", _fake_generate)
    monkeypatch.setattr(
        fiw,
        "save_flow_image_jpeg",
        lambda raw, path, quality=95: Path(path).write_bytes(raw),
    )

    fiw.running = True
    try:
        fiw.worker_thread_loop(0)
    finally:
        fiw.running = orig_running

    assert executed_jobs == [
        (job_ids[0], False),
        (job_ids[1], True),
        (job_ids[2], True),
        (job_ids[3], True),
    ]
    assert close_calls["count"] >= 1
    assert fiw.get_active_processing_job_ids() == set()

    check_conn = fiw.get_db_connection()
    rows = {
        str(r["id"]): r
        for r in check_conn.execute(
            "SELECT id, status, assigned_account_id, started_at FROM flow_image_jobs"
        ).fetchall()
    }
    check_conn.close()

    for jid in job_ids[:4]:
        assert rows[jid]["status"] == "completed"
    # Critical: job #5 must remain cleanly queued, NEVER claimed or stranded in processing!
    assert rows[job_ids[4]]["status"] == "queued"
    assert rows[job_ids[4]]["assigned_account_id"] is None
    assert rows[job_ids[4]]["started_at"] is None


def test_requeue_stale_processing_jobs_preserves_actively_tracked_jobs(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    """Verify requeue_stale_processing_jobs resets orphaned stale jobs without touching actively tracked or fresh jobs."""
    db_path = tmp_path / "stale_reaper.db"
    _create_isolated_batch_db(db_path, all_six_active=False)
    monkeypatch.setattr(fiw, "DB_PATH", db_path)

    conn = fiw.get_db_connection()
    now = datetime.now(timezone.utc)
    now_iso = now.isoformat()
    stale_15m_iso = (now - timedelta(minutes=15)).isoformat()
    stale_20m_iso = (now - timedelta(minutes=20)).isoformat()
    fresh_2m_iso = (now - timedelta(minutes=2)).isoformat()

    proj_id = str(uuid.uuid4())
    conn.execute(
        "INSERT INTO projects (id, title, slug, created_at, updated_at) VALUES (?, 'Reaper', 'reaper', ?, ?)",
        (proj_id, now_iso, now_iso),
    )

    job_orphaned_stale = str(uuid.uuid4())
    job_active_stale = str(uuid.uuid4())
    job_fresh = str(uuid.uuid4())
    job_completed = str(uuid.uuid4())

    seeds = [
        (job_orphaned_stale, 1, "processing", stale_15m_iso),
        (job_active_stale, 2, "processing", stale_20m_iso),
        (job_fresh, 3, "processing", fresh_2m_iso),
        (job_completed, 4, "completed", stale_20m_iso),
    ]
    for jid, acc_id, status, started_at in seeds:
        conn.execute(
            """
            INSERT INTO flow_image_jobs (
                id, project_id, prompt, aspect_ratio, assigned_account_id, status, started_at, created_at
            ) VALUES (?, ?, 'P', '16:9', ?, ?, ?, ?)
            """,
            (jid, proj_id, acc_id, status, started_at, now_iso),
        )
    conn.commit()

    with fiw.track_active_processing_job(job_active_stale):
        requeued = fiw.requeue_stale_processing_jobs(conn, stale_threshold_minutes=10)

    assert requeued == 1

    rows = {
        str(r["id"]): r
        for r in conn.execute(
            "SELECT id, status, assigned_account_id, started_at FROM flow_image_jobs"
        ).fetchall()
    }
    conn.close()

    # Orphaned stale job must be reset back to queued with assigned_account_id and started_at cleared
    assert rows[job_orphaned_stale]["status"] == "queued"
    assert rows[job_orphaned_stale]["assigned_account_id"] is None
    assert rows[job_orphaned_stale]["started_at"] is None

    # Actively tracked job must NOT be touched even though started_at > 10m
    assert rows[job_active_stale]["status"] == "processing"
    assert rows[job_active_stale]["assigned_account_id"] == 2
    assert rows[job_active_stale]["started_at"] == stale_20m_iso

    # Fresh untracked job (< 10m) must remain processing
    assert rows[job_fresh]["status"] == "processing"
    assert rows[job_fresh]["assigned_account_id"] == 3
    assert rows[job_fresh]["started_at"] == fresh_2m_iso

    # Completed job must remain completed
    assert rows[job_completed]["status"] == "completed"


