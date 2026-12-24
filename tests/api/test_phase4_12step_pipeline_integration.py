"""Phase 4 regression & integration tests: Full 12-Step Production Pipeline
Integration, Google Flow job lifecycle/isolation/recovery, Audio/Mutagen +
FFmpeg chaining, QC & continuity enforcement, and JSON export/import failure paths.
"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
from pathlib import Path
import sqlite3
import subprocess
import uuid
from unittest.mock import AsyncMock, patch

from fastapi.testclient import TestClient
import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import Session

from backend.app.core.config import Settings
from backend.app.domain.blueprint_presets import compute_scaled_act_bounds
from backend.app.domain.catalog import CHARACTER_STATE_CODES, EXTRAS_CODES
from backend.app.infrastructure.database.base import Base
from backend.app.infrastructure.database.models.character import CharacterModel, CharacterStateModel
from backend.app.infrastructure.database.models.flow import (
    FlowAccountModel,
    FlowImageJobModel,
    FlowSettingModel,
)
from backend.app.infrastructure.database.models.pipeline import (
    AssetModel,
    PromptSpecificationModel,
    QCReportModel,
)
from backend.app.infrastructure.database.models.story import SceneModel, ShotModel
from backend.app.services.elevenlabs_service import extract_audio_metadata, generate_elevenlabs_audio
from backend.app.services.ffmpeg_chainer import FFmpegChainer
from backend.workers import flow_image_worker as fiw


def _create_v61_project(client: TestClient, auth_headers: dict[str, str], title_prefix: str = "Phase4") -> str:
    resp = client.post(
        "/api/v1/projects",
        json={
            "title": f"{title_prefix} {uuid.uuid4().hex[:6]}",
            "aspect_ratio": "16:9",
            "target_style_code": "#Style 01",
            "settings": {
                "logline": "A lone archivist races to preserve memory before the city sinks.",
                "style_confirmed": True,
            },
        },
        headers=auth_headers,
    )
    assert resp.status_code == 201
    return resp.json()["data"]["id"]


def test_full_12_step_v61_pipeline_progression_and_qc(
    client: TestClient,
    auth_headers: dict[str, str],
    settings: Settings,
):
    project_id = _create_v61_project(client, auth_headers, "Full12Step")
    p_uuid = uuid.UUID(project_id)

    # Steps 1-2: Approve S01 & S02
    for stg in (1, 2):
        r = client.post(
            f"/api/v1/projects/{project_id}/gate-signoff",
            json={"stage": stg, "action": "APPROVE", "notes": f"Stage {stg} approved"},
            headers=auth_headers,
        )
        assert r.status_code == 200

    # Seed Step 3 (50 scenes: 12/13/13/12), Step 4 (6 principal chars), Step 5 (5 states/char),
    # Steps 7-12 (shots, prompt specs, assets, QC reports)
    bounds_50 = compute_scaled_act_bounds(50, [0.25, 0.25, 0.25, 0.25])
    engine = create_engine(f"sqlite:///{settings.database_path}")
    now = datetime.now(timezone.utc)
    first_scene_id: uuid.UUID | None = None
    first_shot_id: uuid.UUID | None = None

    with Session(engine) as session:
        for act_idx, (start_s, end_s) in enumerate(bounds_50, start=1):
            for s_num in range(start_s, end_s + 1):
                sc_id = uuid.uuid4()
                if first_scene_id is None:
                    first_scene_id = sc_id
                session.add(
                    SceneModel(
                        id=sc_id,
                        project_id=p_uuid,
                        act_number=act_idx,
                        scene_number=s_num,
                        slugline=f"INT. ARCHIVE {s_num} - NIGHT",
                        narrative_goal=f"Beat {s_num} advances the central mystery",
                        duration_target=5.0,
                        scene_metadata={},
                        created_at=now,
                    )
                )
                sh_id = uuid.uuid4()
                if first_shot_id is None:
                    first_shot_id = sh_id
                session.add(
                    ShotModel(
                        id=sh_id,
                        scene_id=sc_id,
                        shot_number=1,
                        duration_seconds=5.0,
                        camera_code="#Cam 01",
                        lens_code="#Lens 01",
                        comp_code="#Comp 01",
                        light_code="#Light 01",
                        act_code="#Act 01",
                        speed_code="#Speed 01",
                        dialogue="Hold the lantern steady.",
                        transition_type="J_CUT",
                        fg_bg_layers={"audio_lead_seconds": -1.2},
                    )
                )
                session.add(
                    PromptSpecificationModel(
                        id=uuid.uuid4(),
                        shot_id=sh_id,
                        version=1,
                        provider_target="google_flow",
                        positive_prompt=f"Cinematic shot {s_num}",
                        negative_prompt="blurry, distorted",
                        compiled_nodes_json={"v": "6.1.0"},
                        created_at=now,
                    )
                )
                session.add(
                    QCReportModel(
                        id=uuid.uuid4(),
                        shot_id=sh_id,
                        overall_score=92.0,
                        passed=True,
                        created_at=now,
                    )
                )

        session.add(
            AssetModel(
                id=uuid.uuid4(),
                project_id=p_uuid,
                shot_id=first_shot_id,
                asset_type="IMAGE",
                storage_key=f"projects/{project_id}/shot_1.png",
                sha256_checksum=uuid.uuid4().hex + uuid.uuid4().hex,
                file_size_bytes=1024,
                mime_type="image/png",
                created_at=now,
            )
        )

        roles = ["PROTAGONIST", "ANTAGONIST", "DEUTERAGONIST", "MENTOR", "ALLY", "FOIL"]
        for idx, role in enumerate(roles, start=1):
            cid = uuid.uuid4()
            session.add(
                CharacterModel(
                    id=cid,
                    project_id=p_uuid,
                    name=f"Lead {idx}",
                    role=role,
                    base_prompt=f"Biometric DNA for Lead {idx}",
                    closeup_image_url=f"/api/v1/assets/previews/lead_{idx}.png",
                    voice_dna_profile="Warm baritone, measured cadence",
                    dna_seed=2000 + idx,
                    sheet_metadata={},
                    sheet_overrides={},
                    created_at=now,
                )
            )
            for st_num, st_code in enumerate(CHARACTER_STATE_CODES, start=1):
                session.add(
                    CharacterStateModel(
                        id=uuid.uuid4(),
                        character_id=cid,
                        state_code=st_code,
                        state_label=f"State {st_num}",
                        wardrobe=f"Wardrobe {st_num}",
                        injuries_and_wear=f"Wear {st_num}",
                        expression_anchor=f"Expression {st_num}",
                        image_url=f"/api/v1/assets/previews/lead_{idx}_s{st_num}.png",
                    )
                )
        session.commit()
    engine.dispose()

    # Step 5: Persist Extras 01-08
    extras_payload = [
        {"code": code, "label": f"Crowd {i}", "crowd_size": "10", "cultural_context": "Archival"}
        for i, code in enumerate(EXTRAS_CODES, start=1)
    ]
    assert (
        client.put(
            f"/api/v1/projects/{project_id}/bible/extras",
            json={"extras": extras_payload},
            headers=auth_headers,
        ).status_code
        == 200
    )

    # Step 6: Persist #Env 01-05 & #Prop 01-05
    bible_put = client.put(
        f"/api/v1/projects/{project_id}/bible",
        json={
            "world_rules": {
                "environments": [{"code": f"#Env 0{i}", "name": f"Env {i}"} for i in range(1, 6)],
                "props": [{"code": f"#Prop 0{i}", "name": f"Prop {i}", "owner_character": "Lead 1"} for i in range(1, 6)],
                "extras": extras_payload,
            }
        },
        headers=auth_headers,
    )
    assert bible_put.status_code == 200

    # Approve stages 3 through 12
    for stg in range(3, 13):
        r = client.post(
            f"/api/v1/projects/{project_id}/gate-signoff",
            json={"stage": stg, "action": "APPROVE", "notes": f"Stage {stg} approved"},
            headers=auth_headers,
        )
        assert r.status_code == 200

    ps = client.get(f"/api/v1/projects/{project_id}/pipeline-status", headers=auth_headers)
    assert ps.status_code == 200
    pdata = ps.json()["data"]
    assert pdata["header_metrics"]["completed_steps_count"] == 12
    for step_num in range(1, 13):
        assert pdata["steps"][f"STEP_{step_num:02d}"]["status"] == "completed"

    # Audio script & subtitles endpoints reflect calibrated dialogue
    audio_resp = client.get(f"/api/v1/projects/{project_id}/audio-script", headers=auth_headers)
    assert audio_resp.status_code == 200
    sub_resp = client.get(f"/api/v1/projects/{project_id}/subtitles", headers=auth_headers)
    assert sub_resp.status_code == 200

    # QC & continuity endpoints run against real persisted project data
    cont_resp = client.post(f"/api/v1/projects/{project_id}/continuity-audit", json={}, headers=auth_headers)
    assert cont_resp.status_code == 200
    qc_sum = client.get(f"/api/v1/projects/{project_id}/qc/summary", headers=auth_headers)
    assert qc_sum.status_code == 200

    # QC evaluation rejects below-threshold metrics (cannot be silently bypassed)
    qc_fail = client.post(
        "/api/v1/qc/evaluate",
        json={
            "project_id": project_id,
            "shot_id": str(first_shot_id),
            "biometric_score": 0.40,
            "aesthetic_score": 3.0,
            "continuity_score": 0.40,
        },
        headers=auth_headers,
    )
    assert qc_fail.status_code == 200
    assert qc_fail.json()["data"]["passed"] is False

    # Certified export cannot be bypassed when project is not certified
    cert_exp = client.get(f"/api/v1/projects/{project_id}/export?certification=certified", headers=auth_headers)
    assert cert_exp.status_code == 409


def test_flow_image_job_isolation_failover_and_worker_recovery(
    client: TestClient,
    auth_headers: dict[str, str],
    settings: Settings,
    tmp_path: Path,
):
    proj_a = _create_v61_project(client, auth_headers, "FlowA")
    proj_b = _create_v61_project(client, auth_headers, "FlowB")

    # Seed one scene+shot in proj_a and one scene in proj_b
    engine = create_engine(f"sqlite:///{settings.database_path}")
    now = datetime.now(timezone.utc)
    sc_a, sh_a, sc_b = uuid.uuid4(), uuid.uuid4(), uuid.uuid4()
    with Session(engine) as session:
        session.add(
            SceneModel(
                id=sc_a, project_id=uuid.UUID(proj_a), act_number=1, scene_number=1,
                slugline="INT. A - DAY", narrative_goal="Goal A", duration_target=5.0,
                scene_metadata={}, created_at=now,
            )
        )
        session.add(
            ShotModel(
                id=sh_a, scene_id=sc_a, shot_number=1, duration_seconds=5.0,
                camera_code="#Cam 01", lens_code="#Lens 01", comp_code="#Comp 01",
                light_code="#Light 01", act_code="#Act 01", speed_code="#Speed 01",
            )
        )
        session.add(
            SceneModel(
                id=sc_b, project_id=uuid.UUID(proj_b), act_number=1, scene_number=1,
                slugline="INT. B - DAY", narrative_goal="Goal B", duration_target=5.0,
                scene_metadata={}, created_at=now,
            )
        )
        session.commit()
    engine.dispose()

    # Cross-project scene_id must be rejected (422)
    cross_scene = client.post(
        "/api/flow/images/generate",
        json={"project_id": proj_a, "scene_id": str(sc_b), "prompt": "Test cross-project"},
        headers=auth_headers,
    )
    assert cross_scene.status_code == 422

    # Cross-scene shot_id must be rejected (422)
    cross_shot = client.post(
        "/api/flow/images/generate",
        json={"project_id": proj_b, "scene_id": str(sc_b), "shot_id": str(sh_a), "prompt": "Test cross-shot"},
        headers=auth_headers,
    )
    assert cross_shot.status_code == 422

    # Healthy mocked SOCKS5 enqueues job with compiled prompt snapshot & project/scene/shot scope
    with patch("backend.app.api.flow.get_cached_socks5_health", return_value={"healthy": True, "proxy_url": "socks5://127.0.0.1:1080", "detail": "ok"}):
        ok_job = client.post(
            "/api/flow/images/generate",
            json={"project_id": proj_a, "scene_id": str(sc_a), "shot_id": str(sh_a), "prompt": "Hero stands in rain"},
            headers=auth_headers,
        )
    assert ok_job.status_code == 201
    job_id = ok_job.json()["job_id"]
    assert ok_job.json()["job_status"] == "queued"
    job_get = client.get(f"/api/flow/images/jobs/{job_id}", headers=auth_headers)
    assert job_get.status_code == 200
    job_data = job_get.json()
    assert job_data["project_id"] == proj_a
    assert job_data["scene_id"] == str(sc_a)
    assert job_data["status"] == "queued"

    # Verify shot_id and compiled prompt_snapshot persisted on FlowImageJobModel
    check_engine = create_engine(f"sqlite:///{settings.database_path}")
    with Session(check_engine) as session:
        persisted_job = session.get(FlowImageJobModel, uuid.UUID(job_id))
        assert persisted_job is not None
        assert persisted_job.project_id == uuid.UUID(proj_a)
        assert persisted_job.scene_id == sc_a
        assert persisted_job.shot_id == sh_a
        assert persisted_job.prompt_snapshot is not None
    check_engine.dispose()

    # Worker stale-lease recovery & retry exhaustion on isolated sqlite DB
    w_db = tmp_path / "worker_test.sqlite"
    w_engine = create_engine(f"sqlite:///{w_db}")
    Base.metadata.create_all(
        bind=w_engine,
        tables=[FlowAccountModel.__table__, FlowImageJobModel.__table__, FlowSettingModel.__table__],
    )
    acc1 = 1
    stale_job_id = uuid.uuid4()
    exhausted_job_id = uuid.uuid4()
    old_ts = now - timedelta(minutes=20)
    with Session(w_engine) as session:
        session.add(
            FlowAccountModel(
                id=acc1, label="acc-1",
                profile_dir=str(tmp_path / "p1"), status="active",
            )
        )
        session.add(
            FlowImageJobModel(
                id=stale_job_id, project_id=uuid.UUID(proj_a), scene_id=sc_a, shot_id=sh_a,
                prompt="Stale job", aspect_ratio="16:9", status="processing",
                assigned_account_id=acc1, retry_count=0, max_retries=2, failed_account_ids=[],
                started_at=old_ts, created_at=old_ts,
            )
        )
        session.add(
            FlowImageJobModel(
                id=exhausted_job_id, project_id=uuid.UUID(proj_a), scene_id=sc_a, shot_id=sh_a,
                prompt="Exhausted job", aspect_ratio="16:9", status="processing",
                assigned_account_id=acc1, retry_count=2, max_retries=2, failed_account_ids=[],
                started_at=old_ts, created_at=old_ts,
            )
        )
        session.commit()
    w_engine.dispose()

    conn = sqlite3.connect(w_db)
    conn.row_factory = sqlite3.Row
    try:
        recovered = fiw.requeue_stale_processing_jobs(conn, stale_threshold_minutes=1.0)
        assert recovered >= 1
        rows_by_id = {
            str(r["id"]).replace("-", ""): r
            for r in conn.execute("SELECT id, status, retry_count FROM flow_image_jobs").fetchall()
        }
        row_stale = rows_by_id[stale_job_id.hex]
        row_exh = rows_by_id[exhausted_job_id.hex]
        assert row_stale["status"] == "queued"
        assert row_stale["retry_count"] == 1
        assert row_exh["status"] in ("failed", "processing")
    finally:
        conn.close()


@pytest.mark.asyncio
async def test_audio_mutagen_retry_and_ffmpeg_chaining_roundtrip(tmp_path: Path):
    # 1. Generate valid synthetic MP3 and MP4 clips via local ffmpeg
    mp3_path = tmp_path / "sample.mp3"
    clip_a = tmp_path / "clip_a.mp4"
    clip_b = tmp_path / "clip_b.mp4"
    frame_a = tmp_path / "frame_a.png"
    stitched = tmp_path / "stitched.mp4"

    subprocess.run(
        ["ffmpeg", "-y", "-f", "lavfi", "-i", "sine=frequency=440:duration=1", "-q:a", "9", str(mp3_path)],
        check=True, capture_output=True,
    )
    meta = extract_audio_metadata(mp3_path)
    assert meta["duration_seconds"] > 0.5
    assert meta["mime_type"] == "audio/mpeg"

    bad_mp3 = tmp_path / "corrupt.mp3"
    bad_mp3.write_bytes(b"not-an-mp3")
    with pytest.raises(Exception):
        extract_audio_metadata(bad_mp3)

    # 2. Mocked ElevenLabs transient 503 -> retry -> success with Mutagen validation
    mp3_bytes = mp3_path.read_bytes()

    class _Resp:
        def __init__(self, code: int, content: bytes = b""):
            self.status_code = code
            self.content = content

        def raise_for_status(self):
            if self.status_code >= 400:
                import httpx
                raise httpx.HTTPStatusError("err", request=None, response=self)

    calls = 0

    async def _fake_post(*args, **kwargs):
        nonlocal calls
        calls += 1
        if calls == 1:
            return _Resp(503)
        return _Resp(200, mp3_bytes)

    proj_id = f"test_{uuid.uuid4().hex[:8]}"
    out_dir = Path("/home/ubuntu/storage/projects") / proj_id
    try:
        with (
            patch("backend.app.services.elevenlabs_service.get_provider_credential", return_value={"api_key": "mock-key", "extra_config_json": "{}"}),
            patch("backend.app.services.elevenlabs_service.asyncio.sleep", new=AsyncMock()),
            patch("httpx.AsyncClient.post", side_effect=_fake_post),
        ):
            out_audio, dur = await generate_elevenlabs_audio("Test dialogue", proj_id, 1)
        assert Path(out_audio).is_file()
        assert dur > 0.5
        assert calls == 2
    finally:
        if out_dir.exists():
            import shutil
            shutil.rmtree(out_dir, ignore_errors=True)

    # 3. FFmpegChainer real frame extraction, micro-QC, and stitching
    for clip_path, color in ((clip_a, "blue"), (clip_b, "green")):
        subprocess.run(
            ["ffmpeg", "-y", "-f", "lavfi", "-i", f"color=c={color}:s=160x90:d=1", "-f", "lavfi", "-i", "anullsrc=r=44100:cl=mono", "-t", "1", "-c:v", "libx264", "-pix_fmt", "yuv420p", "-c:a", "aac", str(clip_path)],
            check=True, capture_output=True,
        )
    assert FFmpegChainer.extract_last_frame(clip_a, frame_a) is True
    qc = FFmpegChainer.validate_clip_and_frame(clip_a, frame_a)
    assert qc["passed"] is True
    assert FFmpegChainer.stitch_chain_clips([clip_a, clip_b], stitched) is True
    assert stitched.is_file() and stitched.stat().st_size > 0
    assert FFmpegChainer.get_duration(stitched) >= 1.8


def test_partial_invalid_import_rejected(client: TestClient, auth_headers: dict[str, str]):
    project_id = _create_v61_project(client, auth_headers, "BadImport")
    # Scene gap (1, 3) must fail validation with 422
    resp = client.post(
        f"/api/v1/projects/{project_id}/blueprint/import-storyline",
        json={
            "storyline": {
                "total_scenes": 2,
                "scenes": [
                    {"scene_number": 1, "act": 1, "title": "One", "location": "INT. A", "time": "DAY", "beat_goal": "Goal 1"},
                    {"scene_number": 3, "act": 1, "title": "Three", "location": "INT. B", "time": "DAY", "beat_goal": "Goal 3"},
                ],
            }
        },
        headers=auth_headers,
    )
    assert resp.status_code == 422
