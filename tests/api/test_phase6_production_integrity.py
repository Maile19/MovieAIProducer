"""Phase 6 regression tests: Full movie export integrity, Google Flow snapshot
integrity, character state asset integrity, provider readiness & config_json
preservation, QC calibration integrity, and centralized certification gate.
"""

from __future__ import annotations

from datetime import datetime, timezone
import json
from pathlib import Path
import sqlite3
import subprocess
import uuid
from unittest.mock import MagicMock, patch

from fastapi.testclient import TestClient
from PIL import Image
import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import Session

from backend.app.core.config import Settings
from backend.app.domain.catalog import CHARACTER_STATE_CODES
from backend.app.infrastructure.database.models.character import CharacterModel, CharacterStateModel
from backend.app.infrastructure.database.models.story import SceneModel
from backend.app.services import video_orchestrator as vo
from backend.app.services.character_asset_integrity import audit_character_state_assets
from backend.app.services.provider_readiness import ProviderReadinessStatus, evaluate_provider_readiness
from backend.app.services.video_adapters.sand_ai import SandAIAdapter
from backend.workers import flow_image_worker as fiw


def _make_tiny_mp4(path: Path, duration: float = 1.0) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    subprocess.run(
        [
            "ffmpeg", "-y", "-loglevel", "error",
            "-f", "lavfi", "-i", f"color=c=blue:s=320x240:d={duration}",
            "-c:v", "libx264", "-pix_fmt", "yuv420p", str(path),
        ],
        check=True,
    )


def _setup_isolated_export_env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    main_db = tmp_path / "main.db"
    video_db = tmp_path / "video.db"
    export_root = tmp_path / "exports"
    export_root.mkdir(parents=True, exist_ok=True)

    mconn = sqlite3.connect(main_db)
    mconn.execute("CREATE TABLE scenes (id TEXT PRIMARY KEY, project_id TEXT, scene_number INTEGER)")
    mconn.execute(
        "CREATE TABLE qc_reports (id TEXT PRIMARY KEY, scene_id TEXT, status TEXT, metrics_json TEXT, created_at TEXT)"
    )
    mconn.commit()
    mconn.close()

    vconn = sqlite3.connect(video_db)
    vconn.execute(
        """CREATE TABLE scene_video_jobs (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            project_id TEXT, scene_id TEXT, engine TEXT, provider_key TEXT,
            status TEXT, progress REAL, config_json TEXT, compiled_prompt TEXT,
            audio_path TEXT, video_path TEXT, cloud_job_id TEXT, error_message TEXT,
            created_at TEXT, updated_at TEXT
        )"""
    )
    vconn.execute(
        """CREATE TABLE full_movie_exports (
            export_id TEXT PRIMARY KEY, project_id TEXT, status TEXT, progress REAL,
            scene_count INTEGER, video_path TEXT, error_message TEXT,
            created_at TEXT, updated_at TEXT
        )"""
    )
    vconn.commit()
    vconn.close()

    monkeypatch.setattr(vo, "MAIN_DB_PATH", str(main_db))
    monkeypatch.setattr(vo, "DB_PATH", str(video_db))
    monkeypatch.setattr(vo, "EXPORT_OUTPUT_ROOT", str(export_root))
    return main_db, video_db, export_root


def test_phase6_1_full_movie_export_integrity_paths(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    main_db, video_db, _ = _setup_isolated_export_env(tmp_path, monkeypatch)
    pid = "proj-1"
    s1, s2 = "scene-1", "scene-2"
    other_scene = "other-proj-scene"

    mconn = sqlite3.connect(main_db)
    mconn.execute("INSERT INTO scenes VALUES (?, ?, 1), (?, ?, 2)", (s1, pid, s2, pid))
    mconn.execute("INSERT INTO scenes VALUES (?, ?, 1)", (other_scene, "proj-other"))
    mconn.commit()
    mconn.close()

    clip1 = tmp_path / "c1.mp4"
    clip2 = tmp_path / "c2.mp4"
    _make_tiny_mp4(clip1, 1.0)
    _make_tiny_mp4(clip2, 1.0)

    # 1. Incomplete scenes (only 1 of 2, plus a cross-project scene that must be ignored)
    vconn = sqlite3.connect(video_db)
    vconn.execute(
        "INSERT INTO scene_video_jobs (project_id, scene_id, status, video_path) VALUES (?, ?, 'completed', ?)",
        (pid, s1, str(clip1)),
    )
    vconn.execute(
        "INSERT INTO scene_video_jobs (project_id, scene_id, status, video_path) VALUES (?, ?, 'completed', ?)",
        (pid, other_scene, str(clip2)),
    )
    vconn.commit()
    vconn.close()

    with pytest.raises(vo.VideoPipelineError) as exc_inc:
        vo.start_full_movie_export(pid)
    assert exc_inc.value.status_code == 409

    # 2. Missing video file
    vconn = sqlite3.connect(video_db)
    vconn.execute(
        "INSERT INTO scene_video_jobs (project_id, scene_id, status, video_path) VALUES (?, ?, 'completed', ?)",
        (pid, s2, str(tmp_path / "does_not_exist.mp4")),
    )
    vconn.commit()
    vconn.close()
    with pytest.raises(vo.VideoPipelineError) as exc_miss:
        vo.start_full_movie_export(pid)
    assert exc_miss.value.status_code == 422

    # 3. Corrupt video file (ffprobe fails)
    corrupt = tmp_path / "corrupt.mp4"
    corrupt.write_bytes(b"not-a-valid-mp4-stream")
    vconn = sqlite3.connect(video_db)
    vconn.execute("UPDATE scene_video_jobs SET video_path = ? WHERE scene_id = ?", (str(corrupt), s2))
    vconn.commit()
    vconn.close()
    with pytest.raises(vo.VideoPipelineError) as exc_corrupt:
        vo.start_full_movie_export(pid)
    assert exc_corrupt.value.status_code == 422

    # 4. Valid files, but QC unavailable -> awaiting_qc
    vconn = sqlite3.connect(video_db)
    vconn.execute("UPDATE scene_video_jobs SET video_path = ? WHERE scene_id = ?", (str(clip2), s2))
    vconn.commit()
    vconn.close()
    with pytest.raises(vo.VideoPipelineError) as exc_noqc:
        vo.start_full_movie_export(pid)
    assert exc_noqc.value.status_code == 422
    assert exc_noqc.value.details.get("status") == "awaiting_qc"

    # 5. QC failed -> failed
    mconn = sqlite3.connect(main_db)
    mconn.execute(
        "INSERT INTO qc_reports VALUES ('q1', ?, 'PASS', ?, '2026-12-22T00:00:00Z')",
        (s1, json.dumps({"calibration_status": "CALIBRATED"})),
    )
    mconn.execute(
        "INSERT INTO qc_reports VALUES ('q2', ?, 'FAIL', ?, '2026-12-22T00:00:00Z')",
        (s2, json.dumps({"calibration_status": "CALIBRATED"})),
    )
    mconn.commit()
    mconn.close()
    with pytest.raises(vo.VideoPipelineError) as exc_failqc:
        vo.start_full_movie_export(pid)
    assert exc_failqc.value.details.get("status") == "failed"

    # 6. QC PASS & calibrated -> FFmpeg concat succeeds and validates final MP4
    mconn = sqlite3.connect(main_db)
    mconn.execute("UPDATE qc_reports SET status = 'PASS' WHERE id = 'q2'")
    mconn.commit()
    mconn.close()
    res = vo.start_full_movie_export(pid)
    assert res["status"] == "completed"
    assert res["certified"] is True
    assert res["scene_count"] == 2
    assert res["media_validation"]["duration_sec"] >= 1.5

    # 7. FFmpeg concat failure without fallback -> raises 500 (never completed)
    with patch.object(vo.subprocess, "run", side_effect=[
        subprocess.CompletedProcess([], 0, stdout=json.dumps({"format": {"duration": "1.0"}, "streams": [{"codec_type": "video", "codec_name": "h264", "width": 320, "height": 240}]})),
        subprocess.CompletedProcess([], 0, stdout=json.dumps({"format": {"duration": "1.0"}, "streams": [{"codec_type": "video", "codec_name": "h264", "width": 320, "height": 240}]})),
        subprocess.CalledProcessError(1, "ffmpeg"),
    ]):
        with pytest.raises(vo.VideoPipelineError) as exc_ff:
            vo.start_full_movie_export(pid)
        assert exc_ff.value.status_code == 500

    # 8. Manifest fallback with allow_manifest_fallback=True -> manifest_only, certified=False
    with patch.object(vo.subprocess, "run", side_effect=[
        subprocess.CompletedProcess([], 0, stdout=json.dumps({"format": {"duration": "1.0"}, "streams": [{"codec_type": "video", "codec_name": "h264", "width": 320, "height": 240}]})),
        subprocess.CompletedProcess([], 0, stdout=json.dumps({"format": {"duration": "1.0"}, "streams": [{"codec_type": "video", "codec_name": "h264", "width": 320, "height": 240}]})),
        subprocess.CalledProcessError(1, "ffmpeg"),
    ]):
        fb = vo.start_full_movie_export(pid, allow_manifest_fallback=True)
        assert fb["status"] == "manifest_only"
        assert fb["certified"] is False


def test_phase6_2_flow_snapshot_immutable_and_zero_retry_on_mismatch():
    db = sqlite3.connect(":memory:")
    db.row_factory = sqlite3.Row
    db.execute(
        """CREATE TABLE flow_image_jobs (
            id TEXT PRIMARY KEY, status TEXT, retry_count INTEGER DEFAULT 0,
            max_retries INTEGER DEFAULT 4, preferred_account_id INTEGER,
            assigned_account_id INTEGER, error_message TEXT, debug_screenshot_url TEXT,
            next_retry_at TEXT, started_at TEXT, completed_at TEXT,
            prompt_snapshot TEXT, anchor_status_json TEXT, runtime_anchor_status_json TEXT
        )"""
    )
    db.execute(
        "CREATE TABLE flow_accounts (id INTEGER PRIMARY KEY, status TEXT, consecutive_failures INTEGER DEFAULT 0, last_error TEXT, cooldown_until TEXT, updated_at TEXT)"
    )
    db.execute("INSERT INTO flow_accounts (id, status) VALUES (1, 'busy')")
    snap = json.dumps({"anchor_status": "present"})
    db.execute(
        "INSERT INTO flow_image_jobs (id, status, prompt_snapshot, anchor_status_json) VALUES ('j1', 'running', ?, 'present')",
        (snap,),
    )
    db.commit()

    # _persist_anchor_status must NOT overwrite anchor_status_json with anchor_degraded when prompt_snapshot says 'present'
    fiw._persist_anchor_status(db, "j1", [{"ref": "/missing.png", "reason": "missing"}])
    row = db.execute("SELECT anchor_status_json, runtime_anchor_status_json FROM flow_image_jobs WHERE id = 'j1'").fetchone()
    assert row["anchor_status_json"] == "present"
    assert json.loads(row["runtime_anchor_status_json"])["status"] == "anchor_degraded"

    # Deterministic snapshot error classification & zero-retry handling
    err = "Stored anchor_status_json differs from immutable snapshot anchor_status"
    assert fiw.is_deterministic_snapshot_error(err) is True
    outcome = fiw.handle_job_failure_and_failover(db, "j1", 1, err)
    assert outcome == "failed"
    jrow = db.execute("SELECT status, retry_count, error_message FROM flow_image_jobs WHERE id = 'j1'").fetchone()
    arow = db.execute("SELECT status, consecutive_failures FROM flow_accounts WHERE id = 1").fetchone()
    assert jrow["status"] == "failed"
    assert jrow["retry_count"] == 0
    assert "PROMPT_REJECTED" in jrow["error_message"]
    assert arow["status"] == "active"
    assert arow["consecutive_failures"] == 0


def test_phase6_3_character_asset_integrity_distinguishes_physical_files(tmp_path: Path):
    valid_png = tmp_path / "valid.png"
    Image.new("RGB", (64, 64), color=(10, 20, 30)).save(valid_png, format="PNG")
    corrupt_png = tmp_path / "corrupt.png"
    corrupt_png.write_bytes(b"corrupt")

    class _Char:
        def __init__(self, cid, pid, name, role):
            self.id, self.project_id, self.name, self.role = cid, pid, name, role

    class _State:
        def __init__(self, code, url):
            self.state_code, self.image_url = code, url

    pid = "p-char"
    c1 = _Char("c1", pid, "Hero", "PROTAGONIST")
    # Patch ASSETS_ROOT to tmp_path for clean isolation
    import backend.app.services.character_asset_integrity as cai
    orig_root = cai.ASSETS_ROOT
    cai.ASSETS_ROOT = tmp_path
    try:
        states = {
            "c1": [
                _State(CHARACTER_STATE_CODES[0], "/api/v1/assets/valid.png"),
                _State(CHARACTER_STATE_CODES[1], None),
                _State(CHARACTER_STATE_CODES[2], "/api/v1/assets/missing.png"),
                _State(CHARACTER_STATE_CODES[3], "/api/v1/assets/corrupt.png"),
                _State(CHARACTER_STATE_CODES[4], "/api/v1/assets/../../etc/passwd"),
            ]
        }
        report = audit_character_state_assets(pid, [c1], states)
    finally:
        cai.ASSETS_ROOT = orig_root

    assert report["verified_count"] == 1
    assert report["pending_count"] == 1
    assert report["missing_count"] == 2
    assert report["corrupt_count"] == 1
    assert report["all_verified"] is False


def test_phase6_4_store_result_url_preserves_config_and_retry_on_429(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    _, video_db, _ = _setup_isolated_export_env(tmp_path, monkeypatch)
    vconn = sqlite3.connect(video_db)
    vconn.execute(
        "INSERT INTO scene_video_jobs (project_id, scene_id, status, config_json) VALUES ('p1', 's1', 'cloud_rendering', ?)",
        (json.dumps({"engine": "magi_2", "duration_seconds": 10.0}),),
    )
    job_id = vconn.execute("SELECT last_insert_rowid()").fetchone()[0]
    vconn.commit()
    vconn.close()

    vo._store_result_url(job_id, "https://cdn.example.com/out.mp4")
    vconn = sqlite3.connect(video_db)
    cfg = json.loads(vconn.execute("SELECT config_json FROM scene_video_jobs WHERE id = ?", (job_id,)).fetchone()[0])
    vconn.close()
    assert cfg["engine"] == "magi_2"
    assert cfg["duration_seconds"] == 10.0
    assert cfg["result_url"] == "https://cdn.example.com/out.mp4"

    # Provider readiness: mock vs unconfigured
    assert evaluate_provider_readiness("elevenlabs", mock_mode=True)["status"] == ProviderReadinessStatus.MOCK_ONLY.value
    assert evaluate_provider_readiness("nonexistent_provider")["status"] == ProviderReadinessStatus.NOT_CONFIGURED.value

    # Retry on 429 in BaseVideoAdapter._request
    adapter = SandAIAdapter({"api_key": "test-secret-key"})
    resp_429 = MagicMock(status_code=429)
    resp_200 = MagicMock(status_code=200)
    resp_200.raise_for_status = MagicMock()
    with patch("backend.app.services.video_adapters.base_adapter.time.sleep") as mock_sleep:
        with patch("httpx.Client") as mock_client_cls:
            mock_client = mock_client_cls.return_value.__enter__.return_value
            mock_client.request.side_effect = [resp_429, resp_200]
            out = adapter._request("GET", "https://api.example.com/status")
            assert out.status_code == 200
            mock_sleep.assert_called_once_with(1)


def test_phase6_5_and_6_6_qc_calibration_and_certification_gate(
    client: TestClient,
    auth_headers: dict[str, str],
    settings: Settings,
):
    proj_resp = client.post(
        "/api/v1/projects",
        json={"title": f"Phase6Cert {uuid.uuid4().hex[:6]}", "aspect_ratio": "16:9", "target_style_code": "#Style 01"},
        headers=auth_headers,
    )
    assert proj_resp.status_code == 201
    project_id = proj_resp.json()["data"]["id"]

    # 1. Default QCEvaluateRequest values must be marked MOCK_ONLY and cannot pass certification
    qc_mock = client.post("/api/v1/qc/evaluate", json={"project_id": project_id}, headers=auth_headers)
    assert qc_mock.status_code == 200
    qdata = qc_mock.json()["data"]
    assert qdata["calibration_status"] == "MOCK_ONLY"
    assert qdata["certification_eligible"] is False
    assert qdata["passed"] is False

    # 2. Caller-supplied numeric values without live inference are UNCALIBRATED and cannot pass certification
    qc_uncal = client.post(
        "/api/v1/qc/evaluate",
        json={"project_id": project_id, "face_similarity": 0.95, "clip_score": 0.95},
        headers=auth_headers,
    )
    assert qc_uncal.status_code == 200
    assert qc_uncal.json()["data"]["calibration_status"] == "UNCALIBRATED"
    assert qc_uncal.json()["data"]["certification_eligible"] is False

    # 3. Centralized certification gate blocks incomplete/uncalibrated project with explicit reasons
    cert_resp = client.get(f"/api/v1/projects/{project_id}/certification-status", headers=auth_headers)
    assert cert_resp.status_code == 200
    cdata = cert_resp.json()["data"]
    assert cdata["certified"] is False
    assert cdata["status"] != "CERTIFIED"
    assert len(cdata["blocking_reasons"]) >= 5

    # 4. Character asset integrity endpoint
    asset_resp = client.get(f"/api/v1/projects/{project_id}/characters/asset-integrity", headers=auth_headers)
    assert asset_resp.status_code == 200
    assert asset_resp.json()["data"]["all_verified"] is False

    # 5. Providers readiness endpoint
    prov_resp = client.get("/api/v1/settings/providers/readiness", headers=auth_headers)
    assert prov_resp.status_code == 200
    assert "providers" in prov_resp.json()["data"]
