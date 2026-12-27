"""Regression tests preventing character-sheet leaks into Shot 1 / scene_keyframe slots."""

from __future__ import annotations

import io
import json
import sqlite3
import uuid
from datetime import datetime, timezone
from pathlib import Path

import pytest
from fastapi.testclient import TestClient
from PIL import Image

from backend.app.main import app
from backend.workers import flow_image_worker as fiw


def _make_jpeg_bytes(color: tuple[int, int, int], size: tuple[int, int] = (512, 512)) -> bytes:
    buf = io.BytesIO()
    img = Image.new("RGB", size, color=color)
    px = img.load()
    for y in range(0, size[1], 8):
        for x in range(0, size[0], 8):
            px[x, y] = ((color[0] + x) % 256, (color[1] + y) % 256, color[2])
    img.save(buf, format="JPEG", quality=93)
    return buf.getvalue()


def test_perceptual_clone_rejects_reencoded_character_sheet_even_on_new_post_submit_url(
    tmp_path: Path,
) -> None:
    """Shot 1 must reject a Flow-reencoded character sheet even if its DOM URL appeared post-submit."""
    char_sheet = tmp_path / "char_4806d65d_front_1c2ff380_d6c9fa.jpg"
    raw_sheet = _make_jpeg_bytes((180, 175, 170))
    char_sheet.write_bytes(raw_sheet)

    # Simulate Google Flow re-encoding the uploaded character sheet under a brand-new /asb/ URL
    buf_reencoded = io.BytesIO()
    with Image.open(io.BytesIO(raw_sheet)) as im:
        im.save(buf_reencoded, format="JPEG", quality=85)
    reencoded_bytes = buf_reencoded.getvalue()
    assert reencoded_bytes != raw_sheet

    assert (
        fiw._is_perceptual_clone_of_refs(
            reencoded_bytes,
            [str(char_sheet)],
            candidate_src="https://flow.google.com/asb/new_post_submit_url",
            pre_submit_srcs={"https://flow.google.com/asb/old_url"},
            enforce_perceptual_paths={str(char_sheet)},
        )
        is True
    )

    # A genuinely distinct generated scene keyframe is accepted
    scene_keyframe_bytes = _make_jpeg_bytes((20, 45, 95))
    assert (
        fiw._is_perceptual_clone_of_refs(
            scene_keyframe_bytes,
            [str(char_sheet)],
            candidate_src="https://flow.google.com/asb/real_scene_keyframe",
            pre_submit_srcs={"https://flow.google.com/asb/old_url"},
            enforce_perceptual_paths={str(char_sheet)},
        )
        is False
    )


def test_auto_attach_refuses_character_sheet_job_into_shot_slot(tmp_path: Path, monkeypatch) -> None:
    """SHOT_ASSET_ROLE_MISMATCH: a job with character_id/target_type must never overwrite shot preview_url."""
    db_path = tmp_path / "role_guard.db"
    img_dir = tmp_path / "images"
    img_dir.mkdir(parents=True)
    monkeypatch.setattr(fiw, "MEDIA_DIR", img_dir)

    out_file = img_dir / "char_job.jpg"
    out_file.write_bytes(_make_jpeg_bytes((90, 90, 90), size=(640, 360)))

    conn = sqlite3.connect(str(db_path))
    conn.row_factory = sqlite3.Row
    conn.execute("CREATE TABLE projects (id TEXT PRIMARY KEY)")
    conn.execute("CREATE TABLE scenes (id TEXT PRIMARY KEY, project_id TEXT, status TEXT)")
    conn.execute("CREATE TABLE shots (id TEXT PRIMARY KEY, scene_id TEXT, shot_number INTEGER, fg_bg_layers TEXT, status TEXT)")
    conn.execute("CREATE TABLE characters (id TEXT PRIMARY KEY, project_id TEXT, sheet_metadata TEXT, dna_seed INTEGER)")
    conn.execute(
        """
        CREATE TABLE flow_image_jobs (
            id TEXT PRIMARY KEY, project_id TEXT, scene_id TEXT, shot_id TEXT,
            character_id TEXT, target_type TEXT, asset_slot TEXT, state_id TEXT,
            prompt TEXT, reference_image_paths TEXT, aspect_ratio TEXT,
            batch_id TEXT, delete_old_file INTEGER
        )
        """
    )

    conn.execute("INSERT INTO projects VALUES ('p1')")
    conn.execute("INSERT INTO scenes VALUES ('sc1', 'p1', 'PLANNED')")
    conn.execute("INSERT INTO shots VALUES ('sh1', 'sc1', 1, '{}', 'PLANNED')")
    # Malformed job that has both shot_id AND character_id/target_type
    conn.execute(
        """
        INSERT INTO flow_image_jobs
        (id, project_id, scene_id, shot_id, character_id, target_type, asset_slot, aspect_ratio)
        VALUES ('j-bad', 'p1', 'sc1', 'sh1', 'c1', NULL, NULL, '16:9')
        """
    )
    conn.commit()

    fiw.auto_attach_job_result(conn, "j-bad", "/media/images/char_job.jpg")
    sh = conn.execute("SELECT fg_bg_layers FROM shots WHERE id = 'sh1'").fetchone()
    assert json.loads(sh["fg_bg_layers"]) == {}
    conn.close()


def test_resolve_job_asset_role_mutually_exclusive() -> None:
    assert fiw.resolve_job_asset_role({"scene_id": "s1", "shot_id": "sh1"}) == "scene_keyframe"
    assert fiw.resolve_job_asset_role({"scene_id": "s1", "shot_id": "sh1", "character_id": "c1"}) == "character_sheet"
    assert fiw.resolve_job_asset_role({"target_type": "front", "asset_slot": "front"}) == "character_sheet"
    assert fiw.resolve_job_asset_role({"scene_id": None, "shot_id": None}) == "project_preview"


@pytest.mark.asyncio
async def test_attach_scene_preview_rejects_character_sheet_url_with_422(tmp_path: Path) -> None:
    from types import SimpleNamespace
    from fastapi import HTTPException
    from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine

    from backend.app.api.v1.scenes import SceneAttachPreviewRequest, attach_scene_preview
    from backend.app.infrastructure.database.base import Base
    from backend.app.infrastructure.database.models.flow import FlowImageJobModel
    from backend.app.infrastructure.database.models.project import ProjectModel
    from backend.app.infrastructure.database.models.story import SceneModel

    db_file = tmp_path / "attach_guard.db"
    engine = create_async_engine(f"sqlite+aiosqlite:///{db_file}")
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)

    SessionLocal = async_sessionmaker(engine, class_=AsyncSession, expire_on_commit=False)
    async with SessionLocal() as session:
        now = datetime.now(timezone.utc)
        proj_id = uuid.uuid4()
        sc_id = uuid.uuid4()
        user_id = uuid.uuid4()
        char_job_id = uuid.uuid4()

        session.add(ProjectModel(
            id=proj_id, title="P", slug=f"p-{proj_id.hex[:6]}",
            owner_id=user_id, created_at=now, updated_at=now,
        ))
        session.add(SceneModel(
            id=sc_id, project_id=proj_id, act_number=1, scene_number=1,
            slugline="INT. LAB", narrative_goal="Test", created_at=now,
        ))
        session.add(FlowImageJobModel(
            id=char_job_id, project_id=proj_id, character_id=uuid.uuid4(),
            target_type="front", asset_slot="front", prompt="P", aspect_ratio="16:9",
            status="completed", created_at=now,
        ))
        await session.commit()

        fake_user = SimpleNamespace(id=user_id, role="admin")
        with pytest.raises(HTTPException) as exc1:
            await attach_scene_preview(
                str(sc_id),
                SceneAttachPreviewRequest(
                    preview_url="/media/images/char_4806d65d_front_1c2ff380_d6c9fa.jpg",
                    preview_provider="google_flow",
                ),
                current_user=fake_user,
                session=session,
            )
        assert exc1.value.status_code == 422
        assert "SHOT_ASSET_ROLE_MISMATCH" in str(exc1.value.detail)

        with pytest.raises(HTTPException) as exc2:
            await attach_scene_preview(
                str(sc_id),
                SceneAttachPreviewRequest(
                    preview_url="/media/images/some_output.jpg",
                    preview_provider="google_flow",
                    job_id=str(char_job_id),
                ),
                current_user=fake_user,
                session=session,
            )
        assert exc2.value.status_code == 422
        assert "SHOT_ASSET_ROLE_MISMATCH" in str(exc2.value.detail)

    await engine.dispose()


def test_video_orchestrator_excludes_character_sheet_jobs_from_shot_frames(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Video orchestrator must read scene_keyframe jobs for frame_urls and never character_sheet jobs."""
    from backend.app.services import video_orchestrator as vo

    db_path = tmp_path / "video_ctx.db"
    conn = sqlite3.connect(str(db_path))
    now_iso = datetime.now(timezone.utc).isoformat()
    conn.execute("CREATE TABLE scenes (id TEXT PRIMARY KEY, project_id TEXT, narrative_goal TEXT, duration_target REAL)")
    conn.execute(
        "CREATE TABLE shots (id TEXT PRIMARY KEY, scene_id TEXT, shot_number INTEGER, camera_code TEXT, lens_code TEXT, comp_code TEXT, light_code TEXT, act_code TEXT, speed_code TEXT, dialogue TEXT, duration_seconds REAL, transition_type TEXT, fg_bg_layers TEXT)"
    )
    conn.execute(
        "CREATE TABLE flow_image_jobs (id TEXT PRIMARY KEY, scene_id TEXT, shot_id TEXT, character_id TEXT, target_type TEXT, image_url TEXT, status TEXT, created_at TEXT)"
    )
    conn.execute("INSERT INTO scenes VALUES ('sc1', 'p1', 'Test goal', 8.0)")
    conn.execute("INSERT INTO shots VALUES ('sh1', 'sc1', 1, '#Cam 01', '#Lens 01', '#Comp 01', '#Light 01', '#Act 01', '#Speed 01', NULL, 4.0, 'NONE', '{}')")
    conn.execute("INSERT INTO shots VALUES ('sh2', 'sc1', 2, '#Cam 02', '#Lens 01', '#Comp 01', '#Light 01', '#Act 01', '#Speed 01', NULL, 4.0, 'NONE', '{}')")
    # Newer character-sheet job with shot_id should be ignored; older scene_keyframe job should win
    conn.execute(
        "INSERT INTO flow_image_jobs VALUES ('j-char', 'sc1', 'sh1', 'c1', 'front', '/media/images/char_abc_front.jpg', 'completed', ?)",
        ("2026-12-26T12:00:00",),
    )
    conn.execute(
        "INSERT INTO flow_image_jobs VALUES ('j-scene', 'sc1', 'sh1', NULL, NULL, '/media/images/scene_sh1.jpg', 'completed', ?)",
        ("2026-12-26T11:00:00",),
    )
    conn.commit()
    conn.close()

    monkeypatch.setattr(vo, "MAIN_DB_PATH", str(db_path))
    ctx = vo._load_scene_context("p1", "sc1")
    assert ctx["frame_urls"][1] == "/media/images/scene_sh1.jpg"
    assert 2 not in ctx["frame_urls"]  # Shot 2 pending -> no cross-shot bleed from Shot 1
