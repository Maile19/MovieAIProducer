"""Phase 30B (BUG-04) regression tests: watchdog race condition, per-attempt deadlines, and state guards."""

from __future__ import annotations

import json
import sqlite3
import threading
from datetime import datetime, timedelta, timezone
from pathlib import Path

from PIL import Image
import pytest

from backend.workers import flow_image_worker as fiw


def _init_db(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> tuple[sqlite3.Connection, Path]:
    db_path = tmp_path / "watchdog.db"
    media_dir = tmp_path / "media"
    media_dir.mkdir(parents=True, exist_ok=True)
    monkeypatch.setattr(fiw, "DB_PATH", db_path)
    monkeypatch.setattr(fiw, "MEDIA_DIR", media_dir)

    conn = sqlite3.connect(str(db_path), check_same_thread=False)
    conn.row_factory = sqlite3.Row
    conn.execute(
        """
        CREATE TABLE flow_accounts (
            id INTEGER PRIMARY KEY,
            label TEXT,
            profile_dir TEXT,
            status TEXT DEFAULT 'active',
            daily_count INTEGER DEFAULT 0,
            total_count INTEGER DEFAULT 0,
            consecutive_failures INTEGER DEFAULT 0,
            cooldown_until TEXT,
            last_error TEXT,
            last_used_at TEXT,
            updated_at TEXT
        )
        """
    )
    conn.execute(
        """
        CREATE TABLE flow_image_jobs (
            id TEXT PRIMARY KEY,
            project_id TEXT,
            scene_id TEXT,
            shot_id TEXT,
            character_id TEXT,
            asset_slot TEXT,
            target_type TEXT,
            prompt TEXT,
            aspect_ratio TEXT,
            preferred_account_id INTEGER,
            assigned_account_id INTEGER,
            status TEXT DEFAULT 'queued',
            output_filename TEXT,
            image_url TEXT,
            debug_screenshot_url TEXT,
            error_message TEXT,
            retry_count INTEGER DEFAULT 0,
            max_retries INTEGER DEFAULT 4,
            failed_account_ids JSON DEFAULT '[]',
            next_retry_at TEXT,
            deadline_at TEXT,
            attempt_deadline_at TEXT,
            heartbeat_at TEXT,
            artifact_checksum TEXT,
            created_at TEXT,
            started_at TEXT,
            completed_at TEXT
        )
        """
    )
    conn.execute(
        "CREATE TABLE assets (id TEXT PRIMARY KEY, project_id TEXT, scene_id TEXT, shot_id TEXT, character_id TEXT, "
        "asset_type TEXT, file_url TEXT, local_path TEXT, checksum TEXT, width INTEGER, height INTEGER, file_size INTEGER, mime_type TEXT, created_at TEXT)"
    )
    conn.commit()
    return conn, media_dir


def _make_valid_jpg(path: Path) -> bytes:
    img = Image.new("RGB", (600, 600), (40, 80, 120))
    img.save(path, format="JPEG", quality=92)
    return path.read_bytes()


def test_phase30b_watchdog_skips_active_inprocess_job_and_preserves_failed_accounts(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    conn, _ = _init_db(tmp_path, monkeypatch)
    now = datetime.now(timezone.utc)
    past = (now - timedelta(seconds=300)).isoformat()
    conn.execute("INSERT INTO flow_accounts (id, label, profile_dir, status, updated_at) VALUES (2, 'A2', '/tmp/p2', 'busy', ?)", (past,))
    conn.execute(
        "INSERT INTO flow_image_jobs (id, prompt, status, assigned_account_id, started_at, deadline_at, attempt_deadline_at, failed_account_ids) "
        "VALUES ('j-active', 'P', 'processing', 2, ?, ?, ?, '[5, 1, 3]')",
        (past, (now - timedelta(seconds=20)).isoformat(), (now - timedelta(seconds=20)).isoformat()),
    )
    conn.commit()
    fiw.record_failed_account_for_job("j-active", 5, conn=conn)

    with fiw.track_active_processing_job("j-active"):
        expired = fiw.enforce_processing_job_deadlines(conn, now=now)
        assert expired == 0

    jrow = conn.execute("SELECT status, error_message, failed_account_ids FROM flow_image_jobs WHERE id='j-active'").fetchone()
    arow = conn.execute("SELECT status FROM flow_accounts WHERE id=2").fetchone()
    assert jrow["status"] == "processing"
    assert jrow["error_message"] is None
    assert 5 in json.loads(jrow["failed_account_ids"])
    assert arow["status"] == "busy"
    fiw.clear_failed_accounts_for_job("j-active")
    conn.close()


def test_phase30b_watchdog_skips_fresh_db_heartbeat_even_without_inprocess_tracking(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    conn, _ = _init_db(tmp_path, monkeypatch)
    now = datetime.now(timezone.utc)
    past = (now - timedelta(seconds=300)).isoformat()
    fresh_hb = (now - timedelta(seconds=10)).isoformat()
    conn.execute("INSERT INTO flow_accounts (id, label, profile_dir, status, updated_at) VALUES (1, 'A1', '/tmp/p1', 'busy', ?)", (past,))
    conn.execute(
        "INSERT INTO flow_image_jobs (id, prompt, status, assigned_account_id, started_at, deadline_at, attempt_deadline_at, heartbeat_at) "
        "VALUES ('j-hb', 'P', 'processing', 1, ?, ?, ?, ?)",
        (past, (now - timedelta(seconds=30)).isoformat(), (now - timedelta(seconds=30)).isoformat(), fresh_hb),
    )
    conn.commit()

    assert fiw.enforce_processing_job_deadlines(conn, now=now) == 0
    assert conn.execute("SELECT status FROM flow_image_jobs WHERE id='j-hb'").fetchone()["status"] == "processing"

    # Once heartbeat becomes stale, watchdog reaps the orphaned job
    stale_time = now + timedelta(seconds=fiw.ATTEMPT_HEARTBEAT_STALE_SECONDS + 15)
    assert fiw.enforce_processing_job_deadlines(conn, now=stale_time) == 1
    assert conn.execute("SELECT status FROM flow_image_jobs WHERE id='j-hb'").fetchone()["status"] == "failed"
    assert conn.execute("SELECT status FROM flow_accounts WHERE id=1").fetchone()["status"] == "active"
    conn.close()


def test_phase30b_per_attempt_deadline_resets_across_retries(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    conn, _ = _init_db(tmp_path, monkeypatch)
    monkeypatch.setattr(fiw, "PROFILE_LOCK_DIR", tmp_path / "locks")
    t0 = datetime(2026, 12, 25, 10, 0, 0, tzinfo=timezone.utc)
    conn.execute("INSERT INTO flow_accounts (id, label, profile_dir, status, updated_at) VALUES (1, 'A1', '/tmp/p1', 'active', ?)", (t0.isoformat(),))
    conn.execute("INSERT INTO flow_accounts (id, label, profile_dir, status, updated_at) VALUES (2, 'A2', '/tmp/p2', 'active', ?)", (t0.isoformat(),))
    conn.execute("INSERT INTO flow_image_jobs (id, prompt, status, max_retries, created_at) VALUES ('j-retry', 'P', 'queued', 3, ?)", (t0.isoformat(),))
    conn.commit()

    job1, acc1, lock1 = fiw.claim_next_job_and_lock_account(conn, now=t0)
    assert job1 is not None and acc1 is not None and lock1 is not None
    lock1.release()
    row1 = conn.execute("SELECT deadline_at, attempt_deadline_at FROM flow_image_jobs WHERE id='j-retry'").fetchone()
    dl1 = datetime.fromisoformat(row1["deadline_at"])
    assert abs((dl1 - t0).total_seconds() - fiw.JOB_OVERALL_DEADLINE_SECONDS) < 1.0

    # Fail attempt 1 at t0 + 250s (past attempt 1 deadline!)
    t_fail = t0 + timedelta(seconds=250)
    outcome = fiw.handle_job_failure_and_failover(conn, "j-retry", acc1["id"], "transient error", now=t_fail)
    assert outcome == "requeued"

    # Attempt 2 claimed at t0 + 260s must get a FRESH deadline (t0 + 260 + 240), NOT attempt 1's deadline!
    t_claim2 = t0 + timedelta(seconds=260)
    job2, acc2, lock2 = fiw.claim_next_job_and_lock_account(conn, now=t_claim2, respect_backoff=False)
    assert job2 is not None and acc2 is not None and lock2 is not None
    lock2.release()
    row2 = conn.execute("SELECT deadline_at, attempt_deadline_at FROM flow_image_jobs WHERE id='j-retry'").fetchone()
    dl2 = datetime.fromisoformat(row2["attempt_deadline_at"])
    assert dl2 > t_claim2 + timedelta(seconds=fiw.JOB_OVERALL_DEADLINE_SECONDS - 1)
    assert fiw.enforce_processing_job_deadlines(conn, now=t_claim2 + timedelta(seconds=30)) == 0
    fiw.clear_failed_accounts_for_job("j-retry")
    conn.close()


def test_phase30b_completed_clears_stale_error_and_blocks_illegal_transitions(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    conn, media_dir = _init_db(tmp_path, monkeypatch)
    now = datetime.now(timezone.utc).isoformat()
    _make_valid_jpg(media_dir / "j-clean.jpg")
    _make_valid_jpg(media_dir / "j-failed.jpg")

    # 1. Completing a processing job with stale error_message MUST clear error_message to NULL
    conn.execute(
        "INSERT INTO flow_image_jobs (id, prompt, status, error_message, created_at, started_at) "
        "VALUES ('j-clean', 'P', 'processing', '[JOB_DEADLINE_EXCEEDED] stale', ?, ?)",
        (now, now),
    )
    # 2. Failed job MUST NOT transition to completed or queued
    conn.execute(
        "INSERT INTO flow_image_jobs (id, prompt, status, error_message, created_at, completed_at) "
        "VALUES ('j-failed', 'P', 'failed', 'Permanent failure', ?, ?)",
        (now, now),
    )
    conn.commit()

    ok = fiw.update_job_status(
        conn, "j-clean", "completed", output_filename="j-clean.jpg", image_url="/media/images/j-clean.jpg"
    )
    assert ok is True
    clean_row = conn.execute("SELECT status, error_message FROM flow_image_jobs WHERE id='j-clean'").fetchone()
    assert clean_row["status"] == "completed"
    assert clean_row["error_message"] is None

    # Watchdog or failed update must NOT overwrite completed
    assert fiw.update_job_status(conn, "j-clean", "failed", error_message="late watchdog") is False
    assert fiw.enforce_processing_job_deadlines(conn) == 0
    assert conn.execute("SELECT status, error_message FROM flow_image_jobs WHERE id='j-clean'").fetchone()["status"] == "completed"

    # Illegal failed -> completed and failed -> queued must be rejected
    assert fiw.update_job_status(
        conn, "j-failed", "completed", output_filename="j-failed.jpg", image_url="/media/images/j-failed.jpg"
    ) is False
    assert fiw.update_job_status(conn, "j-failed", "queued", increment_retry=True, error_message="retry") is False
    failed_row = conn.execute("SELECT status, error_message FROM flow_image_jobs WHERE id='j-failed'").fetchone()
    assert failed_row["status"] == "failed"
    assert failed_row["error_message"] == "Permanent failure"
    conn.close()


def test_phase30b_concurrent_watchdog_and_completion_race(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    conn, media_dir = _init_db(tmp_path, monkeypatch)
    now = datetime.now(timezone.utc)
    past = (now - timedelta(seconds=300)).isoformat()
    _make_valid_jpg(media_dir / "j-race.jpg")
    conn.execute(
        "INSERT INTO flow_image_jobs (id, prompt, status, started_at, deadline_at, attempt_deadline_at) "
        "VALUES ('j-race', 'P', 'processing', ?, ?, ?)",
        (past, (now - timedelta(seconds=10)).isoformat(), (now - timedelta(seconds=10)).isoformat()),
    )
    conn.commit()

    results: dict[str, object] = {}

    def _run_watchdog():
        c = sqlite3.connect(str(tmp_path / "watchdog.db"), timeout=10.0)
        c.row_factory = sqlite3.Row
        results["watchdog"] = fiw.enforce_processing_job_deadlines(c, now=now)
        c.close()

    def _run_complete():
        c = sqlite3.connect(str(tmp_path / "watchdog.db"), timeout=10.0)
        c.row_factory = sqlite3.Row
        results["complete"] = fiw.update_job_status(
            c, "j-race", "completed", output_filename="j-race.jpg", image_url="/media/images/j-race.jpg"
        )
        c.close()

    with fiw.track_active_processing_job("j-race"):
        t1 = threading.Thread(target=_run_watchdog)
        t2 = threading.Thread(target=_run_complete)
        t1.start()
        t2.start()
        t1.join()
        t2.join()

    assert results["watchdog"] == 0
    assert results["complete"] is True
    row = conn.execute("SELECT status, error_message FROM flow_image_jobs WHERE id='j-race'").fetchone()
    assert row["status"] == "completed"
    assert row["error_message"] is None
    conn.close()
