"""Regression tests for atomic media permissions (0644) and batch partial_success accounting."""

from __future__ import annotations

import io
import sqlite3
import stat
from pathlib import Path

from fastapi.testclient import TestClient
from PIL import Image

from backend.app.main import app
from backend.workers import flow_image_worker as fiw


def _make_png_bytes(width: int = 1280, height: int = 720) -> bytes:
    buf = io.BytesIO()
    Image.new("RGB", (width, height), color=(24, 36, 48)).save(buf, format="PNG")
    return buf.getvalue()


def test_save_flow_image_jpeg_sets_world_readable_permissions_atomically(tmp_path: Path) -> None:
    dest = tmp_path / "shot_out.jpg"
    raw = _make_png_bytes()
    dims = fiw.save_flow_image_jpeg(raw, dest)
    assert dims == (1280, 720)
    assert dest.is_file()
    mode = stat.S_IMODE(dest.stat().st_mode)
    assert mode & stat.S_IROTH, f"Expected world-readable (o+r) mode for Nginx, got {oct(mode)}"
    assert mode == 0o644, f"Expected 0o644, got {oct(mode)}"
    leftover_tmps = list(tmp_path.glob("*.tmp.jpg"))
    assert leftover_tmps == []


def _seed_batch_db(conn: sqlite3.Connection, statuses: list[str]) -> str:
    conn.row_factory = sqlite3.Row
    conn.execute(
        """
        CREATE TABLE scene_render_batches (
            id TEXT PRIMARY KEY,
            project_id TEXT,
            status TEXT,
            total_scenes INTEGER,
            completed_scenes INTEGER,
            total_shots INTEGER,
            completed_shots INTEGER,
            failed_shots INTEGER,
            active_flow_job_id TEXT,
            last_error TEXT,
            completed_at TEXT,
            updated_at TEXT
        )
        """
    )
    conn.execute(
        """
        CREATE TABLE flow_image_jobs (
            id TEXT PRIMARY KEY,
            batch_id TEXT,
            scene_id TEXT,
            shot_id TEXT,
            status TEXT
        )
        """
    )
    batch_id = "batch-1"
    conn.execute(
        """
        INSERT INTO scene_render_batches
        (id, project_id, status, total_scenes, completed_scenes, total_shots, completed_shots, failed_shots)
        VALUES (?, 'proj-1', 'running', 1, 0, ?, 0, 0)
        """,
        (batch_id, len(statuses)),
    )
    for idx, st in enumerate(statuses):
        conn.execute(
            "INSERT INTO flow_image_jobs (id, batch_id, scene_id, shot_id, status) VALUES (?, ?, 'sc-1', ?, ?)",
            (f"job-{idx}", batch_id, f"sh-{idx}", st),
        )
    conn.commit()
    return batch_id


def test_sync_parallel_batch_marks_partial_success_on_mixed_outcomes(tmp_path: Path) -> None:
    conn = sqlite3.connect(str(tmp_path / "partial.db"))
    batch_id = _seed_batch_db(conn, ["completed", "failed"])
    batch_row = conn.execute("SELECT * FROM scene_render_batches WHERE id = ?", (batch_id,)).fetchone()
    fiw._sync_parallel_batch_progress_tx(conn, batch_row, last_error="1 shot timeout")
    updated = conn.execute("SELECT * FROM scene_render_batches WHERE id = ?", (batch_id,)).fetchone()
    assert updated["status"] == "partial_success"
    assert updated["completed_shots"] == 1
    assert updated["failed_shots"] == 1
    assert updated["completed_at"] is not None
    assert "timeout" in (updated["last_error"] or "")


def test_sync_parallel_batch_marks_completed_only_when_zero_failures(tmp_path: Path) -> None:
    conn = sqlite3.connect(str(tmp_path / "ok.db"))
    batch_id = _seed_batch_db(conn, ["completed", "completed"])
    batch_row = conn.execute("SELECT * FROM scene_render_batches WHERE id = ?", (batch_id,)).fetchone()
    fiw._sync_parallel_batch_progress_tx(conn, batch_row)
    updated = conn.execute("SELECT * FROM scene_render_batches WHERE id = ?", (batch_id,)).fetchone()
    assert updated["status"] == "completed"
    assert updated["completed_shots"] == 2
    assert updated["failed_shots"] == 0
    assert updated["last_error"] is None


def test_sync_parallel_batch_marks_failed_when_zero_completed(tmp_path: Path) -> None:
    conn = sqlite3.connect(str(tmp_path / "fail.db"))
    batch_id = _seed_batch_db(conn, ["failed", "failed"])
    batch_row = conn.execute("SELECT * FROM scene_render_batches WHERE id = ?", (batch_id,)).fetchone()
    fiw._sync_parallel_batch_progress_tx(conn, batch_row, last_error="All failed")
    updated = conn.execute("SELECT * FROM scene_render_batches WHERE id = ?", (batch_id,)).fetchone()
    assert updated["status"] == "failed"
    assert updated["completed_shots"] == 0
    assert updated["failed_shots"] == 2
    assert updated["completed_at"] is None


def test_protected_route_returns_401_and_media_route_serves_200(tmp_path: Path, monkeypatch) -> None:
    img_path = tmp_path / "sample.jpg"
    fiw.save_flow_image_jpeg(_make_png_bytes(), img_path)
    monkeypatch.setenv("FLOW_MEDIA_DIR", str(tmp_path))

    client = TestClient(app)
    unauth = client.get("/api/v1/projects")
    assert unauth.status_code == 401

    ok_media = client.get("/media/images/sample.jpg")
    assert ok_media.status_code == 200
    assert ok_media.headers.get("content-type", "").startswith("image/jpeg")

    traversal = client.get("/media/images/..%2Fsecret.txt")
    assert traversal.status_code == 404
