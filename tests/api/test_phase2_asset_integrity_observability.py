"""Phase 2 regression tests: Asset Persistence, Asset Integrity, Worker Observability, and Audio Integration."""

from __future__ import annotations

from datetime import datetime, timezone
import hashlib
import io
import logging
from pathlib import Path
import sqlite3
import subprocess
import uuid
from unittest.mock import AsyncMock, patch

from fastapi.testclient import TestClient
import httpx
from PIL import Image
import pytest

from backend.app.services import elevenlabs_service
from backend.app.services.flow_observability import (
    get_flow_metrics_snapshot,
    record_flow_metric,
    record_generation_duration_ms,
    reset_flow_metrics,
)
from backend.workers import flow_image_worker as fiw


def _make_valid_image_bytes(fmt: str = "JPEG", size: tuple[int, int] = (640, 360), color=(30, 120, 210)) -> bytes:
    buf = io.BytesIO()
    img = Image.new("RGB", size, color=color)
    img.save(buf, format=fmt)
    return buf.getvalue()


def _create_phase2_worker_db(db_path: Path, project_id: str, shot_id: str) -> None:
    conn = sqlite3.connect(db_path)
    conn.executescript(
        """
        PRAGMA foreign_keys=ON;
        CREATE TABLE projects (
            id CHAR(36) PRIMARY KEY,
            title TEXT
        );
        CREATE TABLE scenes (
            id CHAR(36) PRIMARY KEY,
            project_id CHAR(36) NOT NULL,
            status TEXT DEFAULT 'PLANNED'
        );
        CREATE TABLE shots (
            id CHAR(36) PRIMARY KEY,
            scene_id CHAR(36) NOT NULL,
            fg_bg_layers TEXT DEFAULT '{}'
        );
        CREATE TABLE assets (
            id CHAR(36) PRIMARY KEY,
            project_id CHAR(36) NOT NULL REFERENCES projects(id) ON DELETE CASCADE,
            shot_id CHAR(36) REFERENCES shots(id) ON DELETE SET NULL,
            asset_type VARCHAR(32) NOT NULL,
            storage_key VARCHAR(255) NOT NULL,
            sha256_checksum VARCHAR(64) NOT NULL UNIQUE,
            file_size_bytes BIGINT NOT NULL,
            mime_type VARCHAR(64) NOT NULL,
            duration_seconds FLOAT,
            created_at DATETIME NOT NULL
        );
        CREATE TABLE flow_accounts (
            id INTEGER PRIMARY KEY,
            label TEXT NOT NULL,
            profile_dir TEXT NOT NULL,
            status TEXT NOT NULL DEFAULT 'active',
            cooldown_until TEXT,
            daily_count INTEGER NOT NULL DEFAULT 0,
            last_reset_date TEXT NOT NULL DEFAULT '2026-01-01',
            total_count INTEGER NOT NULL DEFAULT 0,
            consecutive_failures INTEGER NOT NULL DEFAULT 0,
            last_error TEXT,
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
            prompt TEXT NOT NULL,
            aspect_ratio TEXT DEFAULT '16:9',
            status TEXT NOT NULL DEFAULT 'queued',
            assigned_account_id INTEGER,
            preferred_account_id INTEGER,
            output_filename TEXT,
            image_url TEXT,
            artifact_checksum TEXT,
            debug_screenshot_url TEXT,
            error_message TEXT,
            retry_count INTEGER NOT NULL DEFAULT 0,
            max_retries INTEGER NOT NULL DEFAULT 3,
            failed_account_ids TEXT DEFAULT '[]',
            next_retry_at TEXT,
            created_at TEXT,
            started_at TEXT,
            completed_at TEXT
        );
        """
    )
    scene_id = str(uuid.uuid4())
    conn.execute("INSERT INTO projects (id, title) VALUES (?, 'Phase2 Test')", (project_id,))
    conn.execute("INSERT INTO scenes (id, project_id) VALUES (?, ?)", (scene_id, project_id))
    conn.execute("INSERT INTO shots (id, scene_id) VALUES (?, ?)", (shot_id, scene_id))
    for acc_id in (1, 2):
        conn.execute(
            "INSERT INTO flow_accounts (id, label, profile_dir, status) VALUES (?, ?, ?, 'active')",
            (acc_id, f"Akun {acc_id}", f"/tmp/akun_{acc_id}"),
        )
    conn.commit()
    conn.close()


# ---------------------------------------------------------------------------
# Task 1 & 2: Asset Persistence & Asset Integrity
# ---------------------------------------------------------------------------
def test_flow_completion_persists_asset_model_and_deduplicates_retries(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    reset_flow_metrics()
    db_path = tmp_path / "phase2_assets.db"
    media_dir = tmp_path / "media"
    media_dir.mkdir(parents=True, exist_ok=True)

    project_id = str(uuid.uuid4())
    shot_id = str(uuid.uuid4())
    _create_phase2_worker_db(db_path, project_id, shot_id)

    monkeypatch.setattr(fiw, "DB_PATH", db_path)
    monkeypatch.setattr(fiw, "MEDIA_DIR", media_dir)

    job1_id = str(uuid.uuid4())
    job2_id = str(uuid.uuid4())
    now_iso = datetime.now(timezone.utc).isoformat()
    conn = fiw.get_db_connection()
    for jid in (job1_id, job2_id):
        conn.execute(
            "INSERT INTO flow_image_jobs (id, project_id, shot_id, prompt, status, created_at) "
            "VALUES (?, ?, ?, 'cinematic shot', 'processing', ?)",
            (jid, project_id, shot_id, now_iso),
        )
    conn.commit()
    conn.close()

    raw_img = _make_valid_image_bytes("JPEG")
    url1, meta1 = fiw._save_and_complete_job_attempt(job1_id, 1, raw_img)
    assert url1 == f"/media/images/{job1_id}.jpg"
    assert meta1["mime_type"] == "image/jpeg"
    assert meta1["size_bytes"] > 0
    assert len(meta1["checksum"]) == 64

    # Second completion with identical image bytes (simulating retry/duplicate) must not duplicate AssetModel
    url2, meta2 = fiw._save_and_complete_job_attempt(job2_id, 1, raw_img)
    assert meta2["checksum"] == meta1["checksum"]

    conn = fiw.get_db_connection()
    assets = conn.execute("SELECT * FROM assets").fetchall()
    assert len(assets) == 1
    row = assets[0]
    assert row["project_id"] == project_id
    assert row["shot_id"] == shot_id
    assert row["asset_type"] == "SHOT_PREVIEW"
    assert row["mime_type"] == "image/jpeg"
    assert row["file_size_bytes"] == meta1["size_bytes"]
    assert row["sha256_checksum"] == meta1["checksum"]
    assert Path(row["storage_key"]).is_file()
    conn.close()


def test_asset_integrity_png_and_corruption_guards(tmp_path: Path):
    png_path = tmp_path / "valid.png"
    png_bytes = _make_valid_image_bytes("PNG", size=(512, 512))
    png_path.write_bytes(png_bytes)

    meta = fiw.validate_image_artifact_file(png_path)
    assert meta["mime_type"] == "image/png"
    assert meta["checksum"] == hashlib.sha256(png_bytes).hexdigest()
    assert meta["size_bytes"] == len(png_bytes)

    # Checksum mismatch raises
    with pytest.raises(ValueError, match="checksum mismatch"):
        fiw.validate_image_artifact_file(png_path, expected_checksum="0" * 64)

    # Corrupted bytes fail validation
    bad_path = tmp_path / "corrupt.png"
    bad_path.write_bytes(b"not-a-real-png-header")
    with pytest.raises(Exception):
        fiw.validate_image_artifact_file(bad_path)


def test_job_not_marked_completed_if_asset_persistence_fails(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    reset_flow_metrics()
    db_path = tmp_path / "phase2_fail_persist.db"
    media_dir = tmp_path / "media"
    media_dir.mkdir(parents=True, exist_ok=True)
    project_id = str(uuid.uuid4())
    shot_id = str(uuid.uuid4())
    _create_phase2_worker_db(db_path, project_id, shot_id)

    monkeypatch.setattr(fiw, "DB_PATH", db_path)
    monkeypatch.setattr(fiw, "MEDIA_DIR", media_dir)

    job_id = str(uuid.uuid4())
    conn = fiw.get_db_connection()
    conn.execute(
        "INSERT INTO flow_image_jobs (id, project_id, shot_id, prompt, status, created_at) "
        "VALUES (?, ?, ?, 'test', 'processing', ?)",
        (job_id, project_id, shot_id, datetime.now(timezone.utc).isoformat()),
    )
    conn.commit()
    conn.close()

    def _boom(*args, **kwargs):
        record_flow_metric("asset_persistence_failures", 1)
        raise RuntimeError("simulated asset persistence failure")

    monkeypatch.setattr(fiw, "_persist_job_asset_record", _boom)

    raw_img = _make_valid_image_bytes("JPEG")
    with pytest.raises(RuntimeError, match="simulated asset persistence failure"):
        fiw._save_and_complete_job_attempt(job_id, 1, raw_img)

    conn = fiw.get_db_connection()
    job_row = conn.execute("SELECT status FROM flow_image_jobs WHERE id = ?", (job_id,)).fetchone()
    assert job_row["status"] == "processing"
    assert not (media_dir / f"{job_id}.jpg").exists()
    conn.close()
    assert get_flow_metrics_snapshot()["asset_persistence_failures"] == 1


# ---------------------------------------------------------------------------
# Task 3: Worker Observability & /api/flow/metrics
# ---------------------------------------------------------------------------
def test_worker_observability_counters_and_metrics_endpoint(
    client: TestClient, auth_headers: dict[str, str]
):
    reset_flow_metrics()
    record_flow_metric("jobs_submitted", 3)
    record_flow_metric("jobs_completed", 2)
    record_flow_metric("jobs_failed", 1)
    record_flow_metric("jobs_timed_out", 1)
    record_flow_metric("retry_attempts", 2)
    record_flow_metric("account_failovers", 2)
    record_flow_metric("account_cooldowns", 1)
    record_flow_metric("lease_recoveries", 1)
    record_generation_duration_ms(1250.0)
    record_generation_duration_ms(1750.0)

    # Unauthenticated request must be rejected (Phase 1 security preserved)
    client.cookies.clear()
    unauth = client.get("/api/flow/metrics")
    assert unauth.status_code == 401

    resp = client.get("/api/flow/metrics", headers=auth_headers)
    assert resp.status_code == 200
    body = resp.json()
    assert "job_counts" in body
    assert "account_counts" in body
    tel = body["worker_telemetry"]
    assert tel["jobs_submitted"] == 3
    assert tel["jobs_completed"] == 2
    assert tel["jobs_failed"] == 1
    assert tel["jobs_timed_out"] == 1
    assert tel["retry_attempts"] == 2
    assert tel["account_failovers"] == 2
    assert tel["account_cooldowns"] == 1
    assert tel["lease_recoveries"] == 1
    assert tel["avg_generation_duration_ms"] == 1500.0


# ---------------------------------------------------------------------------
# Task 4: ElevenLabs & Mutagen Audio Integration
# ---------------------------------------------------------------------------
@pytest.mark.anyio
async def test_elevenlabs_audio_retry_mutagen_metadata_and_secret_redaction(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
):
    mp3_path = tmp_path / "sample.mp3"
    subprocess.run(
        [
            "ffmpeg", "-y", "-f", "lavfi", "-i", "sine=frequency=440:duration=1",
            "-c:a", "libmp3lame", "-b:a", "128k", str(mp3_path),
        ],
        check=True,
        capture_output=True,
    )
    valid_mp3_bytes = mp3_path.read_bytes()

    secret_key = "sk-elevenlabs-super-secret-do-not-log"
    monkeypatch.setattr(
        elevenlabs_service,
        "get_provider_credential",
        lambda key: {
            "api_key": secret_key,
            "base_url_override": "https://api.elevenlabs.io/v1",
            "extra_config_json": "{}",
        },
    )

    # Redirect storage root via os.path.join monkeypatch or tmp project dir
    orig_join = elevenlabs_service.os.path.join
    monkeypatch.setattr(
        elevenlabs_service.os.path,
        "join",
        lambda *parts: orig_join(str(tmp_path), *parts[1:]) if parts and parts[0] == "/home/ubuntu/storage/projects" else orig_join(*parts),
    )
    monkeypatch.setattr(elevenlabs_service.asyncio, "sleep", AsyncMock())

    calls = {"count": 0}

    class FakeResp:
        def __init__(self, status_code: int, content: bytes = b""):
            self.status_code = status_code
            self.content = content
            self.request = httpx.Request("POST", "https://api.elevenlabs.io/v1/text-to-speech/voice?api_key=" + secret_key)

        def raise_for_status(self):
            if self.status_code >= 400:
                raise httpx.HTTPStatusError(
                    f"HTTP {self.status_code} api_key={secret_key}",
                    request=self.request,
                    response=httpx.Response(self.status_code, request=self.request),
                )

    class FakeAsyncClient:
        def __init__(self, *args, **kwargs):
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, *exc):
            return False

        async def post(self, *args, **kwargs):
            calls["count"] += 1
            if calls["count"] == 1:
                return FakeResp(429)
            return FakeResp(200, valid_mp3_bytes)

    monkeypatch.setattr(elevenlabs_service.httpx, "AsyncClient", FakeAsyncClient)

    with caplog.at_level(logging.WARNING):
        out_path, duration = await elevenlabs_service.generate_elevenlabs_audio(
            "Hello world", "proj_audio_1", 7
        )

    assert calls["count"] == 2
    assert Path(out_path).is_file()
    assert duration > 0.8
    meta = elevenlabs_service.extract_audio_metadata(out_path)
    assert meta["mime_type"] == "audio/mpeg"
    assert meta["file_size_bytes"] == len(valid_mp3_bytes)
    assert meta["sha256_checksum"] == hashlib.sha256(valid_mp3_bytes).hexdigest()
    assert secret_key not in caplog.text
