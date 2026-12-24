from datetime import datetime, timedelta, timezone
import io
import json
from pathlib import Path
import sqlite3
import uuid

from fastapi.testclient import TestClient
from PIL import Image
import pytest

from backend.app.core import media_cleanup
from backend.app.services import scene_batch_orchestrator as sbo
from backend.app.api.v1 import render_batches as rb_api
from backend.workers import flow_image_worker as fiw


def _make_jpeg_bytes(w: int = 640, h: int = 360) -> bytes:
    buf = io.BytesIO()
    Image.new("RGB", (w, h), color=(70, 130, 180)).save(buf, format="JPEG", quality=92)
    return buf.getvalue()


def _create_isolated_batch_db(db_path: Path, *, all_six_active: bool = True) -> None:
    conn = sqlite3.connect(str(db_path))
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode=WAL;")
    conn.execute(
        """
        CREATE TABLE projects (
            id CHAR(36) PRIMARY KEY,
            title VARCHAR(255) NOT NULL,
            slug VARCHAR(255) NOT NULL,
            status VARCHAR(32) NOT NULL DEFAULT 'DRAFT',
            aspect_ratio VARCHAR(16) NOT NULL DEFAULT '16:9',
            target_style_code VARCHAR(16) NOT NULL DEFAULT '#Style 01',
            operational_stage INTEGER NOT NULL DEFAULT 1,
            owner_id CHAR(36),
            settings JSON NOT NULL DEFAULT '{}',
            created_at DATETIME NOT NULL,
            updated_at DATETIME NOT NULL
        );
        """
    )
    conn.execute(
        """
        CREATE TABLE master_production_bibles (
            id CHAR(36) PRIMARY KEY,
            project_id CHAR(36) NOT NULL,
            version INTEGER NOT NULL DEFAULT 1,
            style_parameters JSON NOT NULL DEFAULT '{}'
        );
        """
    )
    conn.execute(
        """
        CREATE TABLE characters (
            id CHAR(36) PRIMARY KEY,
            project_id CHAR(36) NOT NULL,
            name VARCHAR(128) NOT NULL,
            base_prompt TEXT NOT NULL,
            closeup_image_url VARCHAR(512),
            front_image_url VARCHAR(512),
            side_image_url VARCHAR(512),
            three_quarter_image_url VARCHAR(512),
            back_image_url VARCHAR(512),
            tpose_image_url VARCHAR(512),
            action_image_url VARCHAR(512),
            expression_image_url VARCHAR(512),
            sheet_metadata JSON NOT NULL DEFAULT '{}',
            sheet_overrides JSON NOT NULL DEFAULT '{}',
            created_at DATETIME NOT NULL
        );
        """
    )
    conn.execute(
        """
        CREATE TABLE character_states (
            id CHAR(36) PRIMARY KEY,
            character_id CHAR(36) NOT NULL,
            state_code VARCHAR(16) NOT NULL,
            wardrobe TEXT NOT NULL DEFAULT '',
            injuries_and_wear TEXT NOT NULL DEFAULT '',
            expression_anchor TEXT NOT NULL DEFAULT '',
            image_url VARCHAR(512)
        );
        """
    )
    conn.execute(
        """
        CREATE TABLE scenes (
            id CHAR(36) PRIMARY KEY,
            project_id CHAR(36) NOT NULL,
            act_number INTEGER NOT NULL,
            scene_number INTEGER NOT NULL,
            slugline VARCHAR(255) NOT NULL,
            narrative_goal TEXT NOT NULL,
            duration_target FLOAT NOT NULL DEFAULT 10.0,
            status VARCHAR(32) NOT NULL DEFAULT 'PLANNED',
            created_at DATETIME NOT NULL
        );
        """
    )
    conn.execute(
        """
        CREATE TABLE shots (
            id CHAR(36) PRIMARY KEY,
            scene_id CHAR(36) NOT NULL,
            shot_number INTEGER NOT NULL,
            duration_seconds FLOAT NOT NULL DEFAULT 5.0,
            camera_code VARCHAR(16) NOT NULL DEFAULT '#Cam 01',
            lens_code VARCHAR(16) NOT NULL DEFAULT '#Lens 01',
            comp_code VARCHAR(16) NOT NULL DEFAULT '#Comp 01',
            light_code VARCHAR(16) NOT NULL DEFAULT '#Light 01',
            act_code VARCHAR(16) NOT NULL DEFAULT '#Act 01',
            speed_code VARCHAR(16) NOT NULL DEFAULT '#Speed 01',
            fg_bg_layers JSON NOT NULL DEFAULT '{}',
            dialogue TEXT,
            transition_type VARCHAR(16) NOT NULL DEFAULT 'NONE',
            status VARCHAR(32) NOT NULL DEFAULT 'PLANNED',
            created_at DATETIME NOT NULL
        );
        """
    )
    conn.execute(
        """
        CREATE TABLE flow_accounts (
            id INTEGER PRIMARY KEY,
            label VARCHAR(64) NOT NULL,
            profile_dir VARCHAR(255) NOT NULL,
            status VARCHAR(32) NOT NULL DEFAULT 'active',
            cooldown_until DATETIME,
            daily_count INTEGER NOT NULL DEFAULT 0,
            last_reset_date VARCHAR(10) NOT NULL,
            total_count INTEGER NOT NULL DEFAULT 0,
            consecutive_failures INTEGER NOT NULL DEFAULT 0,
            last_error TEXT,
            last_used_at DATETIME,
            updated_at DATETIME NOT NULL
        );
        """
    )
    conn.execute(
        """
        CREATE TABLE flow_image_jobs (
            id CHAR(36) PRIMARY KEY,
            project_id CHAR(36),
            scene_id CHAR(36),
            shot_id CHAR(36),
            character_id CHAR(36),
            asset_slot VARCHAR(32),
            target_type VARCHAR(32),
            state_id CHAR(36),
            prompt TEXT NOT NULL,
            aspect_ratio VARCHAR(10) NOT NULL DEFAULT '16:9',
            reference_image_paths JSON,
            preferred_account_id INTEGER,
            assigned_account_id INTEGER,
            status VARCHAR(20) NOT NULL DEFAULT 'queued',
            output_filename VARCHAR(255),
            image_url VARCHAR(512),
            debug_screenshot_url VARCHAR(512),
            error_message TEXT,
            retry_count INTEGER NOT NULL DEFAULT 0,
            max_retries INTEGER NOT NULL DEFAULT 3,
            created_at DATETIME NOT NULL,
            started_at DATETIME,
            completed_at DATETIME
        );
        """
    )
    conn.execute(
        """
        CREATE TABLE flow_settings (
            key VARCHAR(64) PRIMARY KEY,
            value TEXT NOT NULL
        );
        """
    )

    now = datetime.now(timezone.utc)
    for acc_id in range(1, 7):
        status_val = "active" if (all_six_active or acc_id <= 5) else "need_relogin"
        last_used = (now - timedelta(hours=10 - acc_id)).isoformat()
        conn.execute(
            """
            INSERT INTO flow_accounts (
                id, label, profile_dir, status, daily_count, last_reset_date,
                total_count, consecutive_failures, last_used_at, updated_at
            ) VALUES (?, ?, ?, ?, 0, ?, 0, 0, ?, ?)
            """,
            (
                acc_id,
                f"Akun Pro {acc_id}",
                f"/tmp/fake_prof_{acc_id}",
                status_val,
                now.strftime("%Y-%m-%d"),
                last_used,
                now.isoformat(),
            ),
        )
    conn.execute("INSERT INTO flow_settings (key, value) VALUES ('cooldown_minutes', '15')")
    conn.commit()
    fiw.ensure_worker_sqlite_schema(conn)
    conn.close()


def test_full_6_account_failover_persistent_and_rate_limit_immediate_cooldown(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    """Verify full 6-account fallback (no max_retries=3 cap), SQLite persistence across restarts, and RateLimitError cooldown."""
    db_path = tmp_path / "batch_failover.db"
    _create_isolated_batch_db(db_path, all_six_active=True)
    monkeypatch.setattr(fiw, "DB_PATH", db_path)

    with fiw._FAILED_ACCOUNTS_LOCK:
        fiw._FAILED_ACCOUNTS_BY_JOB.clear()
        fiw._FAILED_ACCOUNT_ORDER_BY_JOB.clear()

    job_id = str(uuid.uuid4())
    conn = fiw.get_db_connection()
    conn.execute(
        """
        INSERT INTO flow_image_jobs (
            id, prompt, aspect_ratio, status, retry_count, max_retries, failed_account_ids, created_at
        ) VALUES (?, 'Test 6 account fallback', '16:9', 'queued', 0, 5, '[]', ?)
        """,
        (job_id, datetime.now(timezone.utc).isoformat()),
    )
    conn.commit()

    # Account 1 hits RateLimitError -> immediate cooldown (without 3 consecutive failures) and requeued
    res1 = fiw.handle_job_failure_and_failover(
        conn,
        job_id,
        1,
        "Rate limit terdeteksi pada Akun #1: You've reached the limit",
        is_rate_limit=True,
        cooldown_minutes=15,
    )
    assert res1 == "requeued"
    acc1 = conn.execute("SELECT status, cooldown_until FROM flow_accounts WHERE id = 1").fetchone()
    assert acc1["status"] == "cooldown"
    assert acc1["cooldown_until"] is not None

    # Simulate worker restart by clearing in-memory cache!
    with fiw._FAILED_ACCOUNTS_LOCK:
        fiw._FAILED_ACCOUNTS_BY_JOB.clear()
        fiw._FAILED_ACCOUNT_ORDER_BY_JOB.clear()

    # SQLite-backed failed_account_ids must still remember Account #1!
    assert fiw.get_failed_accounts_for_job(job_id, conn=conn) == {1}

    # Accounts 2, 3, 4, 5 fail -> still requeues until Account #6 (exceeds old max_retries=3/4 cap!)
    for acc_id in (2, 3, 4, 5):
        r = fiw.handle_job_failure_and_failover(
            conn,
            job_id,
            acc_id,
            f"Timeout on Akun #{acc_id}",
            cooldown_minutes=15,
        )
        assert r == "requeued", f"Should continue failover past account #{acc_id}"

    # Verify Account #6 is the only remaining active account and gets claimed
    claimed_job, claimed_acc, lock = fiw.claim_next_job_and_lock_account(conn)
    try:
        assert claimed_job is not None
        assert str(claimed_job["id"]) == job_id
        assert claimed_acc["id"] == 6
    finally:
        if lock:
            lock.release()

    # Now Account #6 also fails -> no active accounts remain -> job marked failed
    res6 = fiw.handle_job_failure_and_failover(
        conn,
        job_id,
        6,
        "Final timeout on Akun #6",
        cooldown_minutes=15,
    )
    assert res6 == "failed"

    job_row = conn.execute("SELECT status, retry_count, failed_account_ids, error_message FROM flow_image_jobs WHERE id = ?", (job_id,)).fetchone()
    assert job_row["status"] == "failed"
    assert job_row["retry_count"] == 5
    assert json.loads(job_row["failed_account_ids"]) == [1, 2, 3, 4, 5, 6]
    assert "RETRY_BUDGET_EXHAUSTED" in (job_row["error_message"] or "")
    assert "Akun #6" in (job_row["error_message"] or "")
    conn.close()


def test_exhausted_retry_budget_terminates_correctly(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    """Confirm that exhausted retry budgets terminate immediately with RETRY_BUDGET_EXHAUSTED."""
    db_path = tmp_path / "budget_exhausted.db"
    _create_isolated_batch_db(db_path, all_six_active=True)
    monkeypatch.setattr(fiw, "DB_PATH", db_path)

    with fiw._FAILED_ACCOUNTS_LOCK:
        fiw._FAILED_ACCOUNTS_BY_JOB.clear()
        fiw._FAILED_ACCOUNT_ORDER_BY_JOB.clear()

    job_id = str(uuid.uuid4())
    conn = fiw.get_db_connection()
    conn.execute(
        """
        INSERT INTO flow_image_jobs (
            id, prompt, aspect_ratio, status, retry_count, max_retries, failed_account_ids, created_at
        ) VALUES (?, 'Test exhausted budget', '16:9', 'queued', 2, 2, '[1, 2]', ?)
        """,
        (job_id, datetime.now(timezone.utc).isoformat()),
    )
    conn.commit()

    outcome = fiw.handle_job_failure_and_failover(
        conn,
        job_id,
        3,
        "Timeout on Akun #3",
        cooldown_minutes=15,
    )
    assert outcome == "failed"

    row = conn.execute(
        "SELECT status, retry_count, failed_account_ids, error_message FROM flow_image_jobs WHERE id = ?",
        (job_id,),
    ).fetchone()
    assert row["status"] == "failed"
    assert row["retry_count"] == 2
    assert "RETRY_BUDGET_EXHAUSTED" in (row["error_message"] or "")
    assert "Akun #3" in (row["error_message"] or "")
    conn.close()


def test_overwrite_background_anchor_and_safe_old_file_cleanup(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    """Verify ignore_existing_preview behavior and safe deletion of unreferenced old files."""
    # 1. Background resolution check
    assert (
        sbo.resolve_target_background_candidate(
            shot_layers={"preview_url": "/media/images/old_shot1.jpg"},
            primary_shot_layers={"preview_url": "/media/images/old_shot1.jpg"},
            is_primary_or_first_shot=True,
            ignore_existing_preview=True,
        )
        is None
    )
    assert (
        sbo.resolve_target_background_candidate(
            shot_layers={"preview_url": "/media/images/old_shot1.jpg", "custom_background": "/media/images/custom_bg.jpg"},
            primary_shot_layers={"preview_url": "/media/images/old_shot1.jpg"},
            is_primary_or_first_shot=True,
            ignore_existing_preview=True,
        )
        == "/media/images/custom_bg.jpg"
    )
    # Shot #2..N ignores self preview_url and uses newly rendered Shot #1 preview_url
    assert (
        sbo.resolve_target_background_candidate(
            shot_layers={"preview_url": "/media/images/old_shot2.jpg"},
            primary_shot_layers={"preview_url": "/media/images/new_shot1.jpg"},
            is_primary_or_first_shot=False,
            ignore_existing_preview=True,
        )
        == "/media/images/new_shot1.jpg"
    )

    # 2. Safe old file deletion inside IMAGES_ROOT
    images_dir = tmp_path / "producer-media" / "images"
    images_dir.mkdir(parents=True)
    outside_file = tmp_path / "secret.txt"
    outside_file.write_text("keep")

    monkeypatch.setenv("FLOW_MEDIA_DIR", str(images_dir))
    monkeypatch.setattr(fiw, "MEDIA_DIR", images_dir)

    old_file = images_dir / "old_shot1.jpg"
    old_file.write_bytes(_make_jpeg_bytes())
    referenced_file = images_dir / "shared_custom_bg.jpg"
    referenced_file.write_bytes(_make_jpeg_bytes())
    new_file = images_dir / "new_shot1.jpg"
    new_file.write_bytes(_make_jpeg_bytes())

    db_path = tmp_path / "cleanup.db"
    _create_isolated_batch_db(db_path)
    conn = sqlite3.connect(str(db_path))
    conn.row_factory = sqlite3.Row
    now_iso = datetime.now(timezone.utc).isoformat()
    proj_id = str(uuid.uuid4())
    sc_id = str(uuid.uuid4())
    sh1_id = str(uuid.uuid4())
    sh2_id = str(uuid.uuid4())
    job_id = str(uuid.uuid4())

    conn.execute("INSERT INTO projects (id, title, slug, created_at, updated_at) VALUES (?, 'P', 'p', ?, ?)", (proj_id, now_iso, now_iso))
    conn.execute("INSERT INTO scenes (id, project_id, act_number, scene_number, slugline, narrative_goal, created_at) VALUES (?, ?, 1, 1, 'INT. LAB', 'Goal', ?)", (sc_id, proj_id, now_iso))
    conn.execute(
        "INSERT INTO shots (id, scene_id, shot_number, fg_bg_layers, created_at) VALUES (?, ?, 1, ?, ?)",
        (sh1_id, sc_id, json.dumps({"preview_url": "/media/images/old_shot1.jpg"}), now_iso),
    )
    conn.execute(
        "INSERT INTO shots (id, scene_id, shot_number, fg_bg_layers, created_at) VALUES (?, ?, 2, ?, ?)",
        (sh2_id, sc_id, json.dumps({"custom_background": "/media/images/shared_custom_bg.jpg"}), now_iso),
    )
    conn.execute(
        """
        INSERT INTO flow_image_jobs (
            id, project_id, scene_id, shot_id, prompt, aspect_ratio, status, delete_old_file, created_at
        ) VALUES (?, ?, ?, ?, 'Prompt', '16:9', 'processing', 1, ?)
        """,
        (job_id, proj_id, sc_id, sh1_id, now_iso),
    )
    conn.commit()

    # Path traversal must be rejected
    assert media_cleanup.resolve_strict_media_image_path("/media/images/../../secret.txt") is None
    assert media_cleanup.resolve_strict_media_image_path(str(outside_file)) is None

    # Referenced file must NOT be deleted
    assert (
        media_cleanup.safe_delete_old_media_file_sqlite(
            conn,
            "/media/images/shared_custom_bg.jpg",
            "/media/images/new_shot1.jpg",
            delete_old_file=True,
        )
        is False
    )
    assert referenced_file.exists()

    # auto_attach_job_result overwrites shot #1 and deletes unreferenced old_shot1.jpg
    fiw.update_job_status(
        conn,
        job_id,
        "completed",
        output_filename="new_shot1.jpg",
        image_url="/media/images/new_shot1.jpg",
    )
    assert not old_file.exists()
    assert new_file.exists()
    conn.close()


def test_worker_sequential_batch_advancement_and_watchdog(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    """Verify worker advances Scene 1 Shot #1 -> #2 -> Scene 2 (no shots) -> completed, and watchdog recovers gaps."""
    db_path = tmp_path / "seq_batch.db"
    _create_isolated_batch_db(db_path)
    images_dir = tmp_path / "images"
    images_dir.mkdir(parents=True)
    monkeypatch.setenv("FLOW_MEDIA_DIR", str(images_dir))
    monkeypatch.setattr(fiw, "DB_PATH", db_path)
    monkeypatch.setattr(fiw, "MEDIA_DIR", images_dir)
    monkeypatch.setattr(sbo, "_transpile_with_rag_sync", lambda **kw: {"positive_prompt": f"Prompt for {kw.get('slugline')} | {kw.get('camera_code')}", "negative_prompt": ""})

    conn = fiw.get_db_connection()
    now_iso = datetime.now(timezone.utc).isoformat()
    proj_id = str(uuid.uuid4())
    sc1_id = str(uuid.uuid4())
    sc2_id = str(uuid.uuid4())
    sh1_id = str(uuid.uuid4())
    sh2_id = str(uuid.uuid4())
    batch_id = str(uuid.uuid4())

    conn.execute("INSERT INTO projects (id, title, slug, created_at, updated_at) VALUES (?, 'Seq', 'seq', ?, ?)", (proj_id, now_iso, now_iso))
    conn.execute("INSERT INTO scenes (id, project_id, act_number, scene_number, slugline, narrative_goal, status, created_at) VALUES (?, ?, 1, 1, 'INT. ROOM 1', 'Beat 1', 'GENERATING', ?)", (sc1_id, proj_id, now_iso))
    conn.execute("INSERT INTO scenes (id, project_id, act_number, scene_number, slugline, narrative_goal, status, created_at) VALUES (?, ?, 1, 2, 'EXT. STREET 2', 'Beat 2', 'PLANNED', ?)", (sc2_id, proj_id, now_iso))
    conn.execute("INSERT INTO shots (id, scene_id, shot_number, camera_code, fg_bg_layers, created_at) VALUES (?, ?, 1, '#Cam 01', '{}', ?)", (sh1_id, sc1_id, now_iso))
    conn.execute("INSERT INTO shots (id, scene_id, shot_number, camera_code, fg_bg_layers, created_at) VALUES (?, ?, 2, '#Cam 06', '{}', ?)", (sh2_id, sc1_id, now_iso))
    # Scene 2 intentionally has 0 shots initially!

    job1_id = str(uuid.uuid4())
    conn.execute(
        """
        INSERT INTO scene_render_batches (
            id, project_id, status, provider, overwrite, delete_old_files,
            total_scenes, completed_scenes, total_shots, completed_shots,
            current_scene_index, current_scene_id, current_scene_number,
            current_shot_index, current_shot_id, current_shot_number,
            active_flow_job_id, created_at, updated_at
        ) VALUES (?, ?, 'running', 'google_flow', 1, 1, 2, 0, 3, 0, 0, ?, 1, 0, ?, 1, ?, ?, ?)
        """,
        (batch_id, proj_id, sc1_id, sh1_id, job1_id, now_iso, now_iso),
    )
    conn.execute(
        """
        INSERT INTO flow_image_jobs (
            id, project_id, scene_id, shot_id, prompt, aspect_ratio, status, batch_id, ignore_existing_preview, delete_old_file, created_at
        ) VALUES (?, ?, ?, ?, 'P1', '16:9', 'processing', ?, 1, 1, ?)
        """,
        (job1_id, proj_id, sc1_id, sh1_id, batch_id, now_iso),
    )
    conn.commit()

    # Complete Job 1 (Scene 1 Shot #1)
    (images_dir / f"{job1_id}.jpg").write_bytes(_make_jpeg_bytes())
    fiw.update_job_status(conn, job1_id, "completed", output_filename=f"{job1_id}.jpg", image_url=f"/media/images/{job1_id}.jpg")
    fiw.advance_render_batch_on_job_terminal(conn, job1_id, "completed")

    batch = conn.execute("SELECT * FROM scene_render_batches WHERE id = ?", (batch_id,)).fetchone()
    assert batch["status"] == "running"
    assert batch["completed_shots"] == 1
    assert batch["completed_scenes"] == 0
    assert str(batch["current_shot_id"]) == sh2_id
    assert batch["current_shot_number"] == 2
    # Scene 1 must NOT be COMPLETED yet because Shot #2 isn't done!
    sc1_row = conn.execute("SELECT status FROM scenes WHERE id = ?", (sc1_id,)).fetchone()
    assert sc1_row["status"] != "COMPLETED"

    # Job 2 must reference Shot #1's newly rendered image as anchor!
    job2_id = str(batch["active_flow_job_id"])
    job2 = conn.execute("SELECT * FROM flow_image_jobs WHERE id = ?", (job2_id,)).fetchone()
    assert json.loads(job2["reference_image_paths"]) == [str((images_dir / f"{job1_id}.jpg").resolve())]

    # Complete Job 2 (Scene 1 Shot #2), and simulate crash BEFORE advance_render_batch_on_job_terminal!
    (images_dir / f"{job2_id}.jpg").write_bytes(_make_jpeg_bytes())
    fiw.update_job_status(conn, job2_id, "completed", output_filename=f"{job2_id}.jpg", image_url=f"/media/images/{job2_id}.jpg")

    # Watchdog reconciles and advances to Scene 2 (0 shots -> shot_id None)!
    fiw.reconcile_running_render_batches(conn)

    batch = conn.execute("SELECT * FROM scene_render_batches WHERE id = ?", (batch_id,)).fetchone()
    assert batch["status"] == "running"
    assert batch["completed_shots"] == 2
    assert batch["completed_scenes"] == 1
    assert str(batch["current_scene_id"]) == sc2_id
    assert batch["current_scene_number"] == 2
    assert batch["current_shot_id"] is None
    assert conn.execute("SELECT status FROM scenes WHERE id = ?", (sc1_id,)).fetchone()["status"] == "COMPLETED"

    # Complete Job 3 (Scene 2, auto-creates Shot #1 and completes batch!)
    job3_id = str(batch["active_flow_job_id"])
    (images_dir / f"{job3_id}.jpg").write_bytes(_make_jpeg_bytes())
    fiw.update_job_status(conn, job3_id, "completed", output_filename=f"{job3_id}.jpg", image_url=f"/media/images/{job3_id}.jpg")
    fiw.advance_render_batch_on_job_terminal(conn, job3_id, "completed")

    batch = conn.execute("SELECT * FROM scene_render_batches WHERE id = ?", (batch_id,)).fetchone()
    assert batch["status"] == "completed"
    assert batch["completed_shots"] == 3
    assert batch["completed_scenes"] == 2
    assert batch["completed_at"] is not None
    assert conn.execute("SELECT status FROM scenes WHERE id = ?", (sc2_id,)).fetchone()["status"] == "COMPLETED"
    sc2_shots = conn.execute("SELECT * FROM shots WHERE scene_id = ?", (sc2_id,)).fetchall()
    assert len(sc2_shots) == 1
    assert json.loads(sc2_shots[0]["fg_bg_layers"])["preview_url"] == f"/media/images/{job3_id}.jpg"
    conn.close()


def test_render_all_scenes_api_start_status_cancel_resume_and_proxy_check(
    client: TestClient, auth_headers: dict[str, str], monkeypatch: pytest.MonkeyPatch
):
    """Verify /render-all-scenes, /status, /cancel, /resume and SOCKS5 offline 503 fail-fast."""
    # Create project + 2 scenes (scene 1 has 2 shots, scene 2 has 0 shots)
    proj_resp = client.post("/api/v1/projects", json={"title": "Batch API Film"}, headers=auth_headers)
    assert proj_resp.status_code == 201
    project_id = proj_resp.json()["data"]["id"]

    sc1_resp = client.post(
        f"/api/v1/projects/{project_id}/scenes",
        json={"act_number": 1, "scene_number": 1, "slugline": "INT. HALL", "narrative_goal": "Enter hall"},
        headers=auth_headers,
    )
    assert sc1_resp.status_code == 201
    sc1_id = sc1_resp.json()["data"]["id"]

    client.post(f"/api/v1/scenes/{sc1_id}/shots", json={"shot_number": 1, "duration_seconds": 5.0}, headers=auth_headers)
    client.post(f"/api/v1/scenes/{sc1_id}/shots", json={"shot_number": 2, "duration_seconds": 5.0}, headers=auth_headers)

    sc2_resp = client.post(
        f"/api/v1/projects/{project_id}/scenes",
        json={"act_number": 1, "scene_number": 2, "slugline": "EXT. YARD", "narrative_goal": "Exit yard"},
        headers=auth_headers,
    )
    assert sc2_resp.status_code == 201

    # Mock RAG inside transpiler to avoid slow network calls during unit test
    async def _fast_rag(*args, **kwargs):
        return {"positive_prompt": "Test batch prompt", "negative_prompt": ""}

    monkeypatch.setattr(sbo.LivePromptTranspiler, "transpile_with_rag", staticmethod(_fast_rag))

    # 1. SOCKS5 offline -> 503 fail-fast
    monkeypatch.setattr(rb_api, "check_socks5_health", lambda *a, **kw: {"healthy": False, "proxy_url": "socks5://127.0.0.1:10808", "detail": "offline"})
    offline_res = client.post(f"/api/v1/projects/{project_id}/render-all-scenes", headers=auth_headers)
    assert offline_res.status_code == 503

    # 2. SOCKS5 online -> start batch
    monkeypatch.setattr(rb_api, "check_socks5_health", lambda *a, **kw: {"healthy": True, "proxy_url": "socks5://127.0.0.1:10808", "detail": "online"})
    monkeypatch.setattr(rb_api, "get_cached_socks5_health", lambda *a, **kw: {"healthy": True, "proxy_url": "socks5://127.0.0.1:10808", "detail": "online"})

    start_res = client.post(f"/api/v1/projects/{project_id}/render-all-scenes", headers=auth_headers)
    assert start_res.status_code == 201
    start_data = start_res.json()["data"]
    assert start_data["status"] == "running"
    assert start_data["total_scenes"] == 2
    assert start_data["total_shots"] == 3
    assert start_data["current_scene_number"] == 1
    assert start_data["current_shot_number"] == 1
    assert start_data["active_flow_job_id"] is not None

    # Starting another batch while running -> 409
    dup_res = client.post(f"/api/v1/projects/{project_id}/render-all-scenes", headers=auth_headers)
    assert dup_res.status_code == 409

    # Status check
    st_res = client.get(f"/api/v1/projects/{project_id}/render-all-scenes/status", headers=auth_headers)
    assert st_res.status_code == 200
    assert st_res.json()["data"]["status"] == "running"
    assert st_res.json()["data"]["proxy_online"] is True

    # Cancel batch
    cancel_res = client.post(f"/api/v1/projects/{project_id}/render-all-scenes/cancel", headers=auth_headers)
    assert cancel_res.status_code == 200
    assert cancel_res.json()["data"]["status"] == "cancelled"
    assert cancel_res.json()["data"]["active_flow_job_id"] is None

    # Resume batch
    resume_res = client.post(f"/api/v1/projects/{project_id}/render-all-scenes/resume", headers=auth_headers)
    assert resume_res.status_code == 200
    res_data = resume_res.json()["data"]
    assert res_data["status"] == "running"
    assert res_data["current_scene_number"] == 1
    assert res_data["current_shot_number"] == 1
    assert res_data["active_flow_job_id"] is not None


# ---------------------------------------------------------------------------
# Muse Image batch: Global Acuan credential wiring + lifecycle parity
# ---------------------------------------------------------------------------

def _seed_muse_global_acuan(db_path: Path, project_id: str, api_key: str = "test-muse-key-123") -> None:
    """Persist a saved Global Acuan Muse config exactly like Save Global Provider."""
    from backend.app.api.v1.render_settings import encrypt_key

    configs = {
        "muse_image": {
            "baseUrl": "https://api.meta.ai/v1",
            "apiKey": encrypt_key(api_key),
            "modelId": "muse-image-1.0",
            "customModelId": None,
        }
    }
    conn = sqlite3.connect(str(db_path))
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS project_render_settings (
            project_id TEXT PRIMARY KEY,
            active_provider_id TEXT NOT NULL,
            apply_to_all_scenes INTEGER NOT NULL DEFAULT 1,
            provider_configs_json TEXT NOT NULL,
            free_portals_json TEXT NOT NULL DEFAULT '[]',
            video_portals_json TEXT NOT NULL DEFAULT '[]',
            updated_at DATETIME DEFAULT CURRENT_TIMESTAMP
        )
        """
    )
    conn.execute(
        """
        INSERT INTO project_render_settings
            (project_id, active_provider_id, apply_to_all_scenes, provider_configs_json, free_portals_json, video_portals_json)
        VALUES (?, 'muse_image', 1, ?, '[]', '[]')
        ON CONFLICT(project_id) DO UPDATE SET
            active_provider_id = excluded.active_provider_id,
            apply_to_all_scenes = 1,
            provider_configs_json = excluded.provider_configs_json
        """,
        (str(project_id), json.dumps(configs)),
    )
    conn.commit()
    conn.close()


def _create_muse_test_project(client: TestClient, auth_headers: dict[str, str], title: str) -> str:
    proj_resp = client.post("/api/v1/projects", json={"title": title}, headers=auth_headers)
    assert proj_resp.status_code == 201
    project_id = proj_resp.json()["data"]["id"]

    sc_resp = client.post(
        f"/api/v1/projects/{project_id}/scenes",
        json={"act_number": 1, "scene_number": 1, "slugline": "INT. HALL", "narrative_goal": "Enter hall"},
        headers=auth_headers,
    )
    assert sc_resp.status_code == 201
    scene_id = sc_resp.json()["data"]["id"]
    client.post(f"/api/v1/scenes/{scene_id}/shots", json={"shot_number": 1, "duration_seconds": 5.0}, headers=auth_headers)
    client.post(f"/api/v1/scenes/{scene_id}/shots", json={"shot_number": 2, "duration_seconds": 5.0}, headers=auth_headers)
    return project_id


def test_muse_batch_shot_forwards_global_acuan_credentials(monkeypatch: pytest.MonkeyPatch):
    """run_muse_batch_shot_async must pass saved base_url/api_key/model to the adapter."""
    import asyncio as _asyncio

    captured: dict = {}

    class _FakeResult:
        local_url = "/media/images/muse-test.png"
        local_path = "/tmp/muse-test.png"
        model_id = "muse-image-1.0"
        seed = 42

    class _FakeAdapter:
        async def generate_image(self, req):
            captured["req"] = req
            return _FakeResult()

    monkeypatch.setattr(sbo, "UniversalImageAdapter", _FakeAdapter)

    class _Job:
        pass

    class _Scene:
        project_id = uuid.uuid4()

    class _Shot:
        fg_bg_layers = "{}"
        shot_number = 1

    result = _asyncio.run(
        sbo.run_muse_batch_shot_async(
            session=None,
            job=_Job(),
            scene=_Scene(),
            shot=_Shot(),
            prompt="A cinematic hall",
            negative_prompt=None,
            aspect_ratio="16:9",
            reference_image_paths=None,
            seed=None,
            style_code="#Style 01",
            filename_suffix="_s1_sh1",
            base_url_override="https://api.meta.ai/v1",
            api_key_override="test-muse-key-123",
            model_id="muse-image-1.0",
        )
    )
    assert result.local_url == "/media/images/muse-test.png"
    req = captured["req"]
    assert req.provider_id == "muse_image"
    assert req.base_url_override == "https://api.meta.ai/v1"
    assert req.api_key_override == "test-muse-key-123"
    assert req.model_id == "muse-image-1.0"


def test_muse_batch_start_cancel_resume_offline_proxy_and_global_acuan(
    client: TestClient, auth_headers: dict[str, str], settings, monkeypatch: pytest.MonkeyPatch
):
    """Muse /start, /cancel and /resume must not depend on SOCKS5, must park jobs as
    muse_queued, must cancel them on /cancel, and must relaunch the in-process
    runner on /resume."""
    project_id = _create_muse_test_project(client, auth_headers, "Muse Batch Film")
    _seed_muse_global_acuan(Path(str(settings.database_path)), project_id)

    async def _fast_rag(*args, **kwargs):
        return {"positive_prompt": "Test muse batch prompt", "negative_prompt": ""}

    monkeypatch.setattr(sbo.LivePromptTranspiler, "transpile_with_rag", staticmethod(_fast_rag))

    # SOCKS5 offline: a Muse batch must still start (no proxy dependency).
    monkeypatch.setattr(
        rb_api,
        "check_socks5_health",
        lambda *a, **kw: {"healthy": False, "proxy_url": "socks5://127.0.0.1:10808", "detail": "offline"},
    )
    monkeypatch.setattr(
        rb_api,
        "get_cached_socks5_health",
        lambda *a, **kw: {"healthy": False, "proxy_url": "socks5://127.0.0.1:10808", "detail": "offline"},
    )
    launched: list = []
    monkeypatch.setattr(rb_api, "process_muse_batch_async", lambda bid: launched.append(bid))

    start_res = client.post(
        f"/api/v1/projects/{project_id}/render-all-scenes",
        json={"provider": "muse_image"},
        headers=auth_headers,
    )
    assert start_res.status_code == 201, start_res.text
    start_data = start_res.json()["data"]
    assert start_data["status"] == "running"
    assert start_data["provider"] == "muse_image"
    assert start_data["total_shots"] == 2
    # muse_queued shots must surface as pending work.
    assert start_data["queued_shots"] == 2
    assert start_data["muse_queued_shots"] == 2
    assert len(launched) == 1
    batch_id = start_data["id"]

    conn = sqlite3.connect(str(settings.database_path))
    conn.row_factory = sqlite3.Row
    statuses = [r[0] for r in conn.execute("SELECT status FROM flow_image_jobs WHERE batch_id = ?", (batch_id,)).fetchall()]
    assert statuses and all(s == "muse_queued" for s in statuses)
    conn.close()

    # Cancel must also cancel muse_queued jobs (no orphans).
    cancel_res = client.post(f"/api/v1/projects/{project_id}/render-all-scenes/cancel", headers=auth_headers)
    assert cancel_res.status_code == 200
    assert cancel_res.json()["data"]["status"] == "cancelled"

    conn = sqlite3.connect(str(settings.database_path))
    statuses = [r[0] for r in conn.execute("SELECT status FROM flow_image_jobs WHERE batch_id = ?", (batch_id,)).fetchall()]
    assert statuses and all(s == "cancelled" for s in statuses)
    conn.close()

    # Resume (still SOCKS5 offline): allowed for Muse, relaunches runner,
    # and resets jobs back to muse_queued.
    resume_res = client.post(f"/api/v1/projects/{project_id}/render-all-scenes/resume", headers=auth_headers)
    assert resume_res.status_code == 200, resume_res.text
    res_data = resume_res.json()["data"]
    assert res_data["status"] == "running"
    assert res_data["provider"] == "muse_image"
    assert len(launched) == 2

    conn = sqlite3.connect(str(settings.database_path))
    statuses = [r[0] for r in conn.execute("SELECT status FROM flow_image_jobs WHERE batch_id = ?", (batch_id,)).fetchall()]
    assert statuses and all(s == "muse_queued" for s in statuses)
    conn.close()
