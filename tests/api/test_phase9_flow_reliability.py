"""Phase 9 regression tests: Google Flow image generation reliability,
account/session selection, job lifecycle & lease recovery, snapshot error
classification, duplicate 'processing' job prevention, cross-project/character
attachment isolation, media validation (JPEG/PNG/WebP/corrupt/empty/bounds),
and API error sanitization.

All tests are strictly isolated (in-memory/tmp_path SQLite + mock providers).
No live Google Flow generation jobs are submitted against production.
"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
import hashlib
import io
import json
from pathlib import Path
import sqlite3
import uuid
from unittest.mock import patch

from fastapi.testclient import TestClient
from PIL import Image
import pytest
from sqlalchemy.orm import Session

from backend.app.core.config import Settings
from backend.app.infrastructure.database.models.character import CharacterModel, CharacterStateModel
from backend.app.infrastructure.database.models.flow import FlowAccountModel, FlowImageJobModel
from backend.app.services.flow_observability import get_flow_metrics_snapshot, reset_flow_metrics
from backend.workers import flow_image_worker as fiw


def _make_image_bytes(fmt: str = "PNG", size: tuple[int, int] = (128, 128), color=(40, 80, 120)) -> bytes:
    buf = io.BytesIO()
    Image.new("RGB", size, color=color).save(buf, format=fmt)
    return buf.getvalue()


def _init_worker_test_db() -> sqlite3.Connection:
    conn = sqlite3.connect(":memory:")
    conn.row_factory = sqlite3.Row
    conn.execute(
        """CREATE TABLE flow_accounts (
            id INTEGER PRIMARY KEY, label TEXT, profile_dir TEXT, status TEXT,
            cooldown_until TEXT, daily_count INTEGER DEFAULT 0, total_count INTEGER DEFAULT 0,
            consecutive_failures INTEGER DEFAULT 0, last_error TEXT, last_used_at TEXT, updated_at TEXT
        )"""
    )
    conn.execute(
        """CREATE TABLE flow_image_jobs (
            id TEXT PRIMARY KEY, project_id TEXT, scene_id TEXT, shot_id TEXT,
            character_id TEXT, asset_slot TEXT, target_type TEXT, state_id TEXT,
            prompt TEXT, aspect_ratio TEXT DEFAULT '16:9', status TEXT DEFAULT 'queued',
            preferred_account_id INTEGER, assigned_account_id INTEGER,
            output_filename TEXT, image_url TEXT, debug_screenshot_url TEXT,
            error_message TEXT, retry_count INTEGER DEFAULT 0, max_retries INTEGER DEFAULT 3,
            failed_account_ids TEXT DEFAULT '[]', next_retry_at TEXT, deadline_at TEXT,
            artifact_checksum TEXT, created_at TEXT, started_at TEXT, completed_at TEXT,
            prompt_snapshot TEXT, prompt_snapshot_hash TEXT, final_prompt_sha256 TEXT,
            anchor_status_json TEXT, runtime_anchor_status_json TEXT
        )"""
    )
    conn.commit()
    return conn


def test_phase9_error_classification_snapshot_image_and_persistence():
    code, status, flags = fiw._classify_attempt_error(
        ValueError("Prompt hash does not match immutable snapshot"),
        "Prompt hash does not match immutable snapshot",
    )
    assert code == "SNAPSHOT_MISMATCH"
    assert status == 400
    assert flags == {"is_prompt_rejected": True}

    code_img, status_img, _ = fiw._classify_attempt_error(
        ValueError("Disallowed image format/MIME: format='SVG'"),
        "Disallowed image format/MIME: format='SVG'",
    )
    assert code_img == "INVALID_IMAGE"
    assert status_img == 422

    code_pers, status_pers, _ = fiw._classify_attempt_error(
        ValueError("Missing SHA-256 checksum for Flow job j1"),
        "Missing SHA-256 checksum for Flow job j1",
    )
    assert code_pers == "ASSET_PERSISTENCE_FAILED"
    assert status_pers == 500


def test_phase9_account_selection_excludes_need_relogin_and_cooldown(tmp_path: Path):
    conn = _init_worker_test_db()
    now = datetime.now(timezone.utc)
    future = (now + timedelta(minutes=10)).isoformat()
    conn.executemany(
        "INSERT INTO flow_accounts (id, label, profile_dir, status, cooldown_until, updated_at) VALUES (?, ?, ?, ?, ?, ?)",
        [
            (1, "Relogin", str(tmp_path / "p1"), "need_relogin", None, now.isoformat()),
            (2, "Cooldown", str(tmp_path / "p2"), "cooldown", future, now.isoformat()),
            (3, "Healthy", str(tmp_path / "p3"), "active", None, now.isoformat()),
        ],
    )
    conn.execute(
        "INSERT INTO flow_image_jobs (id, prompt, status, created_at) VALUES ('j-acc', 'Test prompt', 'queued', ?)",
        (now.isoformat(),),
    )
    conn.commit()

    job, acc, lock = fiw.claim_next_job_and_lock_account(conn, now=now)
    try:
        assert job is not None and str(job["id"]) == "j-acc"
        assert acc is not None and acc["id"] == 3
    finally:
        if lock:
            lock.release()


def test_phase9_stale_processing_exhaustion_releases_busy_account_and_deadline_records_metrics():
    reset_flow_metrics()
    conn = _init_worker_test_db()
    now = datetime.now(timezone.utc)
    old = (now - timedelta(minutes=10)).isoformat()
    conn.execute(
        "INSERT INTO flow_accounts (id, label, profile_dir, status, updated_at) VALUES (1, 'A1', '/tmp/p1', 'busy', ?)",
        (old,),
    )
    conn.execute(
        "INSERT INTO flow_image_jobs (id, prompt, status, assigned_account_id, started_at, retry_count, max_retries) VALUES ('j-stale', 'P', 'processing', 1, ?, 3, 3)",
        (old,),
    )
    conn.commit()

    fiw.requeue_stale_processing_jobs(conn, stale_threshold_minutes=2, now=now)
    jrow = conn.execute("SELECT status, error_message FROM flow_image_jobs WHERE id='j-stale'").fetchone()
    arow = conn.execute("SELECT status FROM flow_accounts WHERE id=1").fetchone()
    assert jrow["status"] == "failed"
    assert "RETRY_BUDGET_EXHAUSTED" in jrow["error_message"]
    assert arow["status"] == "active"

    # Deadline expiry updates metrics
    conn.execute(
        "UPDATE flow_accounts SET status='busy', updated_at=? WHERE id=1", (old,)
    )
    conn.execute(
        "INSERT INTO flow_image_jobs (id, prompt, status, assigned_account_id, started_at, deadline_at) VALUES ('j-dl', 'P', 'processing', 1, ?, ?)",
        (old, (now - timedelta(seconds=5)).isoformat()),
    )
    conn.commit()
    expired = fiw.enforce_processing_job_deadlines(conn, now=now)
    assert expired == 1
    snap = get_flow_metrics_snapshot()
    assert snap["jobs_timed_out"] >= 1
    assert snap["jobs_failed"] >= 1
    assert conn.execute("SELECT status FROM flow_image_jobs WHERE id='j-dl'").fetchone()["status"] == "failed"
    assert conn.execute("SELECT status FROM flow_accounts WHERE id=1").fetchone()["status"] == "active"


def test_phase9_media_validation_formats_and_corrupt_guards(tmp_path: Path):
    for fmt, expected_mime in (("JPEG", "image/jpeg"), ("PNG", "image/png"), ("WEBP", "image/webp")):
        raw = _make_image_bytes(fmt=fmt, size=(128, 128))
        meta = fiw.validate_image_bytes(raw)
        assert meta["format"] == fmt
        assert meta["mime_type"] == expected_mime
        assert meta["width"] == 128 and meta["height"] == 128

        dest = tmp_path / f"out_{fmt.lower()}.jpg"
        w, h = fiw.save_flow_image_jpeg(raw, dest)
        assert (w, h) == (128, 128)
        fmeta = fiw.validate_image_artifact_file(dest)
        assert fmeta["checksum"] == hashlib.sha256(dest.read_bytes()).hexdigest()

    # Empty, corrupt, too small
    with pytest.raises(ValueError, match="empty"):
        fiw.validate_image_bytes(b"")
    with pytest.raises(Exception):
        fiw.validate_image_bytes(b"not-an-image")
    with pytest.raises(ValueError, match="out of allowed bounds"):
        fiw.validate_image_bytes(_make_image_bytes("PNG", size=(16, 16)))
    with pytest.raises(FileNotFoundError):
        fiw.validate_image_artifact_file(tmp_path / "missing.jpg")


def test_phase9_state_job_dedup_processing_cross_ownership_and_error_sanitization(
    client: TestClient,
    auth_headers: dict[str, str],
    settings: Settings,
):
    from sqlalchemy import create_engine

    # Create two isolated projects, characters, and states
    p1 = client.post(
        "/api/v1/projects",
        json={"title": f"P9FlowA {uuid.uuid4().hex[:6]}", "aspect_ratio": "16:9", "target_style_code": "#Style 01"},
        headers=auth_headers,
    ).json()["data"]
    p2 = client.post(
        "/api/v1/projects",
        json={"title": f"P9FlowB {uuid.uuid4().hex[:6]}", "aspect_ratio": "16:9", "target_style_code": "#Style 01"},
        headers=auth_headers,
    ).json()["data"]
    c1 = client.post(f"/api/v1/projects/{p1['id']}/characters", json={"name": "Hero A", "role": "PROTAGONIST", "base_prompt": "A"}, headers=auth_headers).json()["data"]
    c2 = client.post(f"/api/v1/projects/{p2['id']}/characters", json={"name": "Hero B", "role": "PROTAGONIST", "base_prompt": "B"}, headers=auth_headers).json()["data"]
    st1 = client.post(f"/api/v1/characters/{c1['id']}/states", json={"state_code": "#State 01", "state_label": "Base", "wardrobe": "Coat"}, headers=auth_headers).json()["data"]

    engine = create_engine(f"sqlite:///{settings.database_path}")
    job_processing_id = uuid.uuid4()
    job_other_proj_id = uuid.uuid4()
    try:
        with Session(engine) as db:
            if db.get(FlowAccountModel, 99) is None:
                db.add(FlowAccountModel(id=99, label="A99", profile_dir="/tmp/p99", status="active"))
            db.add(FlowImageJobModel(
                id=job_processing_id,
                project_id=uuid.UUID(p1["id"]),
                character_id=uuid.UUID(c1["id"]),
                target_type="state",
                state_id=uuid.UUID(st1["id"]),
                asset_slot="state",
                prompt="processing state job",
                aspect_ratio="3:4",
                status="processing",
                error_message="auth failed token=super_secret_12345",
            ))
            db.add(FlowImageJobModel(
                id=job_other_proj_id,
                project_id=uuid.UUID(p2["id"]),
                character_id=uuid.UUID(c2["id"]),
                target_type="sheet",
                asset_slot="front",
                prompt="other project job",
                aspect_ratio="3:4",
                status="completed",
                image_url="/api/v1/assets/previews/other.png",
            ))
            db.commit()

        # 1. Deduplication MUST catch active 'processing' status (not just 'queued')
        with patch("backend.app.api.v1.bible._assert_socks5_healthy_for_flow", return_value=None):
            dedup_resp = client.post(
                f"/api/v1/characters/{c1['id']}/generate-asset",
                json={"target_type": "state", "state_id": st1["id"], "provider": "google_flow"},
                headers=auth_headers,
            )
        assert dedup_resp.status_code == 200, dedup_resp.text
        assert dedup_resp.json()["deduplicated"] is True
        assert dedup_resp.json()["job_id"] == str(job_processing_id)

        # 2. GET /api/flow/images/jobs/{id} MUST redact secrets from error_message
        job_resp = client.get(f"/api/flow/images/jobs/{job_processing_id}", headers=auth_headers)
        assert job_resp.status_code == 200
        assert "super_secret_12345" not in (job_resp.json()["error_message"] or "")
        assert "[REDACTED]" in (job_resp.json()["error_message"] or "")

        # 3. Cross-project attach-job-result MUST be rejected (404)
        cross_attach = client.post(
            f"/api/v1/characters/{c1['id']}/attach-job-result",
            json={"job_id": str(job_other_proj_id), "target_type": "sheet", "angle": "front"},
            headers=auth_headers,
        )
        assert cross_attach.status_code == 404

        # 4. Cross-project preview attach and traversal token MUST be rejected
        cross_prev = client.post(
            f"/api/v1/projects/{p1['id']}/characters/preview/attach",
            json={"job_id": str(job_other_proj_id), "preview_token": "tok_ok", "slot": "front"},
            headers=auth_headers,
        )
        assert cross_prev.status_code == 404

        trav_prev = client.post(
            f"/api/v1/projects/{p2['id']}/characters/preview/attach",
            json={"job_id": str(job_other_proj_id), "preview_token": "../evil", "slot": "front"},
            headers=auth_headers,
        )
        assert trav_prev.status_code == 400
    finally:
        with Session(engine) as db:
            for jid in (job_processing_id, job_other_proj_id):
                row = db.get(FlowImageJobModel, jid)
                if row is not None:
                    db.delete(row)
            acc99 = db.get(FlowAccountModel, 99)
            if acc99 is not None:
                db.delete(acc99)
            db.commit()
        engine.dispose()


def test_phase9_worker_cross_project_isolation_and_rollback(tmp_path: Path):
    conn = sqlite3.connect(":memory:")
    conn.row_factory = sqlite3.Row
    conn.execute("CREATE TABLE projects (id TEXT PRIMARY KEY, settings TEXT)")
    conn.execute("CREATE TABLE scenes (id TEXT PRIMARY KEY, project_id TEXT, status TEXT, duration_target REAL)")
    conn.execute("CREATE TABLE shots (id TEXT PRIMARY KEY, scene_id TEXT, shot_number INTEGER, fg_bg_layers TEXT)")
    conn.execute("CREATE TABLE characters (id TEXT PRIMARY KEY, project_id TEXT, closeup_image_url TEXT, front_image_url TEXT, sheet_metadata TEXT, dna_seed INTEGER)")
    conn.execute("CREATE TABLE character_states (id TEXT PRIMARY KEY, character_id TEXT, image_url TEXT)")
    conn.execute(
        """CREATE TABLE assets (
            id TEXT PRIMARY KEY, project_id TEXT, shot_id TEXT, asset_type TEXT,
            storage_key TEXT, sha256_checksum TEXT UNIQUE, file_size_bytes INTEGER,
            mime_type TEXT, duration_seconds REAL, created_at TEXT
        )"""
    )
    conn.execute(
        """CREATE TABLE flow_image_jobs (
            id TEXT PRIMARY KEY, project_id TEXT, scene_id TEXT, shot_id TEXT,
            character_id TEXT, asset_slot TEXT, target_type TEXT, state_id TEXT,
            prompt TEXT, aspect_ratio TEXT, reference_image_paths TEXT, status TEXT,
            output_filename TEXT, image_url TEXT, artifact_checksum TEXT, completed_at TEXT,
            batch_id TEXT, delete_old_file INTEGER DEFAULT 0
        )"""
    )

    p1 = str(uuid.uuid4())
    p2 = str(uuid.uuid4())
    sc1 = str(uuid.uuid4())
    sc2 = str(uuid.uuid4())
    sh2 = str(uuid.uuid4())
    c2 = str(uuid.uuid4())
    st2 = str(uuid.uuid4())

    conn.executemany("INSERT INTO projects (id, settings) VALUES (?, '{}')", [(p1,), (p2,)])
    conn.executemany("INSERT INTO scenes (id, project_id, status, duration_target) VALUES (?, ?, 'PLANNED', 5.0)", [(sc1, p1), (sc2, p2)])
    conn.execute("INSERT INTO shots (id, scene_id, shot_number, fg_bg_layers) VALUES (?, ?, 1, '{}')", (sh2, sc2))
    conn.execute("INSERT INTO characters (id, project_id, sheet_metadata, dna_seed) VALUES (?, ?, '{}', 1)", (c2, p2))
    conn.execute("INSERT INTO character_states (id, character_id, image_url) VALUES (?, ?, NULL)", (st2, c2))

    # 1. Cross-project character sheet attach MUST be refused
    conn.execute(
        "INSERT INTO flow_image_jobs (id, project_id, character_id, asset_slot, target_type, prompt, aspect_ratio, status) VALUES ('j-xc', ?, ?, 'front', 'sheet', 'P', '1:1', 'processing')",
        (p1, c2),
    )
    # 2. Cross-project character state attach MUST be refused
    conn.execute(
        "INSERT INTO flow_image_jobs (id, project_id, character_id, target_type, state_id, prompt, aspect_ratio, status) VALUES ('j-xs', ?, ?, 'state', ?, 'P', '1:1', 'processing')",
        (p1, c2, st2),
    )
    # 3. Cross-project scene attach MUST be refused
    conn.execute(
        "INSERT INTO flow_image_jobs (id, project_id, scene_id, prompt, aspect_ratio, status) VALUES ('j-xsc', ?, ?, 'P', '16:9', 'processing')",
        (p1, sc2),
    )
    # 4. Cross-scene shot attach MUST be refused
    conn.execute(
        "INSERT INTO flow_image_jobs (id, project_id, scene_id, shot_id, prompt, aspect_ratio, status) VALUES ('j-xsh', ?, ?, ?, 'P', '16:9', 'processing')",
        (p1, sc1, sh2),
    )
    conn.commit()

    fiw.auto_attach_job_result(conn, "j-xc", "/media/images/evil.jpg")
    fiw.auto_attach_job_result(conn, "j-xs", "/media/images/evil.jpg")
    fiw.auto_attach_job_result(conn, "j-xsc", "/media/images/evil.jpg")
    fiw.auto_attach_job_result(conn, "j-xsh", "/media/images/evil.jpg")
    assert conn.execute("SELECT front_image_url FROM characters WHERE id=?", (c2,)).fetchone()[0] is None
    assert conn.execute("SELECT image_url FROM character_states WHERE id=?", (st2,)).fetchone()[0] is None
    assert json.loads(conn.execute("SELECT fg_bg_layers FROM shots WHERE id=?", (sh2,)).fetchone()[0]) == {}

    # 5. Duplicate SHA-256 checksum across different projects MUST NOT mutate other project's AssetModel.shot_id
    shared_sha = "a" * 64
    conn.execute(
        "INSERT INTO assets (id, project_id, shot_id, asset_type, storage_key, sha256_checksum, file_size_bytes, mime_type, created_at) VALUES (?, ?, NULL, 'FLOW_IMAGE', 'k', ?, 123, 'image/jpeg', '2026-01-01T00:00:00+00:00')",
        (str(uuid.uuid4()), p2, shared_sha),
    )
    conn.execute(
        "INSERT INTO flow_image_jobs (id, project_id, scene_id, shot_id, prompt, aspect_ratio, status) VALUES ('j-dup', ?, ?, ?, 'P', '16:9', 'processing')",
        (p1, sc1, str(uuid.uuid4())),
    )
    conn.commit()
    fiw._persist_job_asset_record(
        conn,
        "j-dup",
        "/media/images/dup.jpg",
        {"checksum": shared_sha, "size_bytes": 123, "mime_type": "image/jpeg", "path": "/media/images/dup.jpg"},
        "2026-01-01T00:00:00+00:00",
    )
    assert conn.execute("SELECT shot_id FROM assets WHERE sha256_checksum=?", (shared_sha,)).fetchone()[0] is None

    # 6. Auto-attach error inside update_job_status(..., 'completed') MUST roll back completion
    conn.execute(
        "INSERT INTO flow_image_jobs (id, project_id, prompt, aspect_ratio, status) VALUES ('j-rb', ?, 'P', '16:9', 'processing')",
        (p1,),
    )
    conn.commit()
    with patch.object(fiw, "auto_attach_job_result", side_effect=RuntimeError("attach boom")):
        with pytest.raises(RuntimeError, match="attach boom"):
            fiw.update_job_status(conn, "j-rb", "completed", image_url="/media/images/nonexistent_test.jpg")
    # Transaction rolled back: job MUST still be 'processing', NOT 'completed'
    assert conn.execute("SELECT status FROM flow_image_jobs WHERE id='j-rb'").fetchone()[0] == "processing"


def test_phase9_stale_null_started_at_and_concurrent_claim_protection(tmp_path: Path):
    import threading

    db_file = tmp_path / "concurrent_flow.db"
    conn = sqlite3.connect(str(db_file), timeout=20.0)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode=WAL;")
    conn.execute(
        """CREATE TABLE flow_accounts (
            id INTEGER PRIMARY KEY, label TEXT, profile_dir TEXT, status TEXT,
            cooldown_until TEXT, daily_count INTEGER DEFAULT 0, total_count INTEGER DEFAULT 0,
            consecutive_failures INTEGER DEFAULT 0, last_error TEXT, last_used_at TEXT, updated_at TEXT
        )"""
    )
    conn.execute(
        """CREATE TABLE flow_image_jobs (
            id TEXT PRIMARY KEY, project_id TEXT, scene_id TEXT, shot_id TEXT,
            character_id TEXT, asset_slot TEXT, target_type TEXT, state_id TEXT,
            prompt TEXT, aspect_ratio TEXT DEFAULT '16:9', status TEXT DEFAULT 'queued',
            preferred_account_id INTEGER, assigned_account_id INTEGER,
            output_filename TEXT, image_url TEXT, debug_screenshot_url TEXT,
            error_message TEXT, retry_count INTEGER DEFAULT 0, max_retries INTEGER DEFAULT 3,
            failed_account_ids TEXT DEFAULT '[]', next_retry_at TEXT, deadline_at TEXT,
            artifact_checksum TEXT, created_at TEXT, started_at TEXT, completed_at TEXT
        )"""
    )
    now = datetime.now(timezone.utc)
    conn.execute(
        "INSERT INTO flow_image_jobs (id, prompt, status, assigned_account_id, started_at, retry_count, max_retries) VALUES ('j-null', 'P', 'processing', NULL, NULL, 0, 2)"
    )
    conn.execute(
        "INSERT INTO flow_accounts (id, label, profile_dir, status, updated_at) VALUES (1, 'A1', ?, 'active', ?)",
        (str(tmp_path / "p1"), now.isoformat()),
    )
    conn.execute(
        "INSERT INTO flow_accounts (id, label, profile_dir, status, updated_at) VALUES (2, 'A2', ?, 'active', ?)",
        (str(tmp_path / "p2"), now.isoformat()),
    )
    conn.commit()

    # Stale job with started_at IS NULL must be recovered
    recovered = fiw.requeue_stale_processing_jobs(conn, stale_threshold_minutes=2, now=now)
    assert recovered == 1
    assert conn.execute("SELECT status FROM flow_image_jobs WHERE id='j-null'").fetchone()[0] == "queued"

    # Concurrent claim race: 2 threads racing for 1 queued job -> exactly 1 succeeds
    conn.close()
    claimed_results: list[tuple[str | None, int | None]] = []
    lock_list = threading.Lock()
    barrier = threading.Barrier(2)

    def _racer():
        c = sqlite3.connect(str(db_file), timeout=20.0)
        c.row_factory = sqlite3.Row
        c.execute("PRAGMA busy_timeout=15000;")
        try:
            barrier.wait()
            job, acc, fl = fiw.claim_next_job_and_lock_account(c)
            try:
                with lock_list:
                    claimed_results.append((str(job["id"]) if job else None, int(acc["id"]) if acc else None))
            finally:
                if fl:
                    fl.release()
        finally:
            c.close()

    t1 = threading.Thread(target=_racer)
    t2 = threading.Thread(target=_racer)
    t1.start()
    t2.start()
    t1.join()
    t2.join()
    winners = [r for r in claimed_results if r[0] is not None]
    assert len(winners) == 1


def test_phase9_error_classification_download_and_empty_prompt():
    code_dl, status_dl, flags_dl = fiw._classify_attempt_error(
        RuntimeError("Gagal menangkap gambar hasil dari Google Flow dalam 90 detik."),
        "Gagal menangkap gambar hasil dari Google Flow dalam 90 detik.",
    )
    assert code_dl == "OUTPUT_DOWNLOAD_FAILED"
    assert status_dl == 502
    assert flags_dl == {}

    code_miss, status_miss, _ = fiw._classify_attempt_error(
        FileNotFoundError("Artifact file missing on disk: /tmp/nope.jpg"),
        "Artifact file missing on disk: /tmp/nope.jpg",
    )
    assert code_miss == "INVALID_IMAGE"
    assert status_miss == 422

    # Empty prompt fails fast as deterministic rejection
    with pytest.raises(fiw.DeterministicRejectionError, match="PROMPT_REJECTED"):
        fiw.execute_flow_generation(
            page=None,  # type: ignore[arg-type]
            selectors={},
            job={"id": "j-empty", "prompt": "   ", "aspect_ratio": "16:9", "reference_image_paths": None},  # type: ignore[arg-type]
            account={"id": 1, "label": "A1"},  # type: ignore[arg-type]
        )


def test_phase9_api_dedup_snapshot_and_scene_attach_guards(
    client: TestClient,
    auth_headers: dict[str, str],
    settings: Settings,
    tmp_path: Path,
):
    from sqlalchemy import create_engine

    p1 = client.post(
        "/api/v1/projects",
        json={"title": f"P9ApiA {uuid.uuid4().hex[:6]}", "aspect_ratio": "16:9", "target_style_code": "#Style 01"},
        headers=auth_headers,
    ).json()["data"]
    p2 = client.post(
        "/api/v1/projects",
        json={"title": f"P9ApiB {uuid.uuid4().hex[:6]}", "aspect_ratio": "16:9", "target_style_code": "#Style 01"},
        headers=auth_headers,
    ).json()["data"]
    sc1 = client.post(
        f"/api/v1/projects/{p1['id']}/scenes",
        json={"scene_number": 1, "act_number": 1, "slugline": "INT. HALL - DAY", "narrative_goal": "Test", "duration_target": 5.0},
        headers=auth_headers,
    ).json()["data"]
    sc2 = client.post(
        f"/api/v1/projects/{p2['id']}/scenes",
        json={"scene_number": 1, "act_number": 1, "slugline": "INT. ROOM - NIGHT", "narrative_goal": "Other", "duration_target": 5.0},
        headers=auth_headers,
    ).json()["data"]
    c1 = client.post(f"/api/v1/projects/{p1['id']}/characters", json={"name": "Lead 9", "role": "PROTAGONIST", "base_prompt": "Test hero"}, headers=auth_headers).json()["data"]

    # 1. Project concept preview stores snapshot/trace_id and deduplicates active processing job
    with patch("backend.app.api.v1.previews._assert_socks5_healthy_for_flow", return_value=None):
        r1 = client.post(
            f"/api/v1/projects/{p1['id']}/generate-preview",
            json={"aspect_ratio": "16:9", "provider": "google_flow", "respect_provider_override": True},
            headers=auth_headers,
        )
        assert r1.status_code == 200, r1.text
        body1 = r1.json()
        assert body1["trace_id"]
        r2 = client.post(
            f"/api/v1/projects/{p1['id']}/generate-preview",
            json={"aspect_ratio": "16:9", "provider": "google_flow", "respect_provider_override": True},
            headers=auth_headers,
        )
        assert r2.status_code == 200, r2.text
        assert r2.json()["deduplicated"] is True
        assert r2.json()["job_id"] == body1["job_id"]

    # Verify prompt_snapshot & final_prompt_sha256 were persisted on project concept preview job
    engine = create_engine(f"sqlite:///{settings.database_path}")
    with Session(engine) as db:
        proj_job = db.get(FlowImageJobModel, uuid.UUID(body1["job_id"]))
        assert proj_job is not None
        assert proj_job.prompt_snapshot is not None
        assert proj_job.final_prompt_sha256

    # 2. Scene preview deduplicates active job
    with patch("backend.app.api.v1.previews._assert_socks5_healthy_for_flow", return_value=None):
        sr1 = client.post(
            f"/api/v1/scenes/{sc1['id']}/generate-preview",
            json={"aspect_ratio": "16:9", "provider": "google_flow", "respect_provider_override": True},
            headers=auth_headers,
        )
        sr2 = client.post(
            f"/api/v1/scenes/{sc1['id']}/generate-preview",
            json={"aspect_ratio": "16:9", "provider": "google_flow", "respect_provider_override": True},
            headers=auth_headers,
        )
        assert sr1.status_code == 200 and sr2.status_code == 200
        assert sr2.json()["deduplicated"] is True
        assert sr2.json()["job_id"] == sr1.json()["job_id"]

    # 3. Character sheet slot deduplicates active job and persists snapshot
    with patch("backend.app.api.v1.bible._assert_socks5_healthy_for_flow", return_value=None):
        cr1 = client.post(
            f"/api/v1/characters/{c1['id']}/generate-asset",
            json={"target_type": "sheet", "angle": "closeup", "provider": "google_flow"},
            headers=auth_headers,
        )
        cr2 = client.post(
            f"/api/v1/characters/{c1['id']}/generate-asset",
            json={"target_type": "sheet", "angle": "closeup", "provider": "google_flow"},
            headers=auth_headers,
        )
        assert cr1.status_code == 200 and cr2.status_code == 200
        assert cr2.json()["deduplicated"] is True
        assert cr2.json()["job_id"] == cr1.json()["job_id"]
        assert cr1.json()["trace_id"]

    # 4. attach-scene-preview rejects traversal, javascript:, and cross-project/cross-scene job_id
    bad_url = client.post(
        f"/api/v1/scenes/{sc1['id']}/attach-preview",
        json={"preview_url": "javascript:alert(1)", "preview_provider": "google_flow"},
        headers=auth_headers,
    )
    assert bad_url.status_code == 400
    trav_url = client.post(
        f"/api/v1/scenes/{sc1['id']}/attach-preview",
        json={"preview_url": "/media/images/../../etc/passwd", "preview_provider": "google_flow"},
        headers=auth_headers,
    )
    assert trav_url.status_code == 400
    cross_sc = client.post(
        f"/api/v1/scenes/{sc2['id']}/attach-preview",
        json={"preview_url": "/media/images/ok.jpg", "preview_provider": "google_flow", "job_id": sr1.json()["job_id"]},
        headers=auth_headers,
    )
    assert cross_sc.status_code == 404

    # 5. attach-job-result rejects corrupt file on sheet slot too
    corrupt_file = tmp_path / "corrupt_sheet.jpg"
    corrupt_file.write_bytes(b"corrupt-not-jpeg")
    corrupt_job_id = uuid.uuid4()
    with Session(engine) as db:
        db.add(FlowImageJobModel(
            id=corrupt_job_id,
            project_id=uuid.UUID(p1["id"]),
            character_id=uuid.UUID(c1["id"]),
            target_type="sheet",
            asset_slot="closeup",
            prompt="corrupt sheet",
            aspect_ratio="1:1",
            status="completed",
            image_url=str(corrupt_file),
        ))
        db.commit()
    engine.dispose()

    with patch("backend.app.api.v1.bible._url_to_local_path", return_value=str(corrupt_file)):
        corrupt_resp = client.post(
            f"/api/v1/characters/{c1['id']}/attach-job-result",
            json={"job_id": str(corrupt_job_id), "target_type": "sheet", "angle": "closeup"},
            headers=auth_headers,
        )
    assert corrupt_resp.status_code == 422
