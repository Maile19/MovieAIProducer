"""Regression and latency benchmark tests for image pipeline optimizations."""

from __future__ import annotations

import io
import sqlite3
import tempfile
import time
from pathlib import Path
from unittest.mock import patch

from PIL import Image

from backend.app.services import video_orchestrator
from backend.workers import flow_image_worker as fw


def _make_jpeg_bytes(color: tuple[int, int, int], size: tuple[int, int] = (256, 256)) -> bytes:
    buf = io.BytesIO()
    img = Image.new("RGB", size, color)
    img.save(buf, format="JPEG", quality=92)
    return buf.getvalue()


def test_perceptual_clone_cache_accuracy_and_speed():
    """Cached perceptual check preserves char_* rejection and avoids repeated ref decoding."""
    with tempfile.TemporaryDirectory() as tmpdir:
        ref_path = Path(tmpdir) / "char_hero_closeup.jpg"
        char_bytes = _make_jpeg_bytes((180, 90, 40), (512, 512))
        ref_path.write_bytes(char_bytes)

        # Slightly re-encoded clone (still mean_diff < 4.5) on a brand-new post-submit URL
        reencoded_clone = _make_jpeg_bytes((181, 90, 41), (512, 512))
        distinct_keyframe = _make_jpeg_bytes((20, 140, 210), (512, 512))

        fw._REF_SIGNATURE_CACHE.clear()

        # 1st call populates cache and must reject re-encoded char_* clone
        assert fw._is_perceptual_clone_of_refs(
            reencoded_clone,
            [str(ref_path)],
            candidate_src="https://flow.google.com/asb/new_post_submit_url=s0",
            pre_submit_srcs={"https://flow.google.com/asb/old_url=s0"},
        ) is True

        # Distinct scene keyframe must be allowed
        assert fw._is_perceptual_clone_of_refs(
            distinct_keyframe,
            [str(ref_path)],
            candidate_src="https://flow.google.com/asb/new_post_submit_url=s0",
            pre_submit_srcs={"https://flow.google.com/asb/old_url=s0"},
        ) is False

        # Subsequent calls must hit cache without re-reading ref_path from disk
        with patch("builtins.open", side_effect=AssertionError("ref_path should be served from cache")):
            t0 = time.perf_counter()
            for _ in range(25):
                assert fw._is_perceptual_clone_of_refs(
                    reencoded_clone,
                    [str(ref_path)],
                    candidate_src="https://flow.google.com/asb/new_post_submit_url=s0",
                    pre_submit_srcs={"https://flow.google.com/asb/old_url=s0"},
                ) is True
            cached_elapsed_ms = (time.perf_counter() - t0) * 1000.0
        assert cached_elapsed_ms < 500.0


def test_scene_keyframe_prioritized_over_character_sheet_and_skips_need_relogin():
    """claim_next_job_and_lock_account prioritizes scene_keyframe and skips need_relogin accounts."""
    with tempfile.TemporaryDirectory() as tmpdir:
        db_path = Path(tmpdir) / "test.db"
        conn = sqlite3.connect(str(db_path))
        conn.row_factory = sqlite3.Row
        conn.executescript(
            """
            CREATE TABLE flow_accounts (
                id INTEGER PRIMARY KEY,
                label TEXT,
                profile_dir TEXT,
                status TEXT,
                last_used_at TEXT,
                updated_at TEXT
            );
            CREATE TABLE flow_image_jobs (
                id TEXT PRIMARY KEY,
                project_id TEXT,
                scene_id TEXT,
                shot_id TEXT,
                character_id TEXT,
                asset_slot TEXT,
                target_type TEXT,
                state_id TEXT,
                preferred_account_id INTEGER,
                assigned_account_id INTEGER,
                status TEXT,
                retry_count INTEGER DEFAULT 0,
                max_retries INTEGER DEFAULT 3,
                next_retry_at TEXT,
                started_at TEXT,
                created_at TEXT
            );
            INSERT INTO flow_accounts (id, label, profile_dir, status) VALUES
                (6, 'Akun Pro 6', '/tmp/p6', 'need_relogin'),
                (7, 'Akun Pro 7', '/tmp/p7', 'need_relogin'),
                (1, 'Akun Pro 1', '/tmp/p1', 'active');
            INSERT INTO flow_image_jobs (id, scene_id, shot_id, character_id, asset_slot, status, created_at) VALUES
                ('char-job-1', NULL, NULL, 'char-1', 'front', 'queued', '2026-12-26T10:00:00Z'),
                ('shot-job-1', 'scene-1', 'shot-1', NULL, NULL, 'queued', '2026-12-26T10:01:00Z');
            """
        )
        conn.commit()

        lock_dir = Path(tmpdir) / "locks"
        with patch.object(fw, "PROFILE_LOCK_DIR", lock_dir):
            job, acc, lock = fw.claim_next_job_and_lock_account(conn)
            try:
                assert job is not None
                assert acc is not None
                assert job["id"] == "shot-job-1"
                assert acc["id"] == 1
            finally:
                if lock is not None:
                    lock.release()
                conn.close()


def test_video_orchestrator_open_sqlite_sets_busy_timeout():
    """_open_sqlite configures busy_timeout=15000 to prevent SQLite lock contention."""
    with tempfile.TemporaryDirectory() as tmpdir:
        db_file = Path(tmpdir) / "orch.sqlite"
        conn = video_orchestrator._open_sqlite(db_file, wal=True)
        try:
            timeout_ms = conn.execute("PRAGMA busy_timeout;").fetchone()[0]
            journal = conn.execute("PRAGMA journal_mode;").fetchone()[0]
            assert int(timeout_ms) == 15000
            assert str(journal).lower() == "wal"
        finally:
            conn.close()
