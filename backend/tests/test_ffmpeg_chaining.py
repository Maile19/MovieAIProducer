import pytest
import os
import subprocess
from pathlib import Path
from backend.app.services.ffmpeg_chainer import FFmpegChainer

def test_ffmpeg_extraction_and_qc(tmp_path: Path):
    # Generate a dummy video using ffmpeg
    video_path = tmp_path / "test.mp4"
    subprocess.run(["ffmpeg", "-f", "lavfi", "-i", "testsrc2=s=720x480:d=10", "-c:v", "libx264", str(video_path)], check=True)
    
    frame_path = tmp_path / "last_frame.png"
    assert FFmpegChainer.extract_last_frame(video_path, frame_path)
    assert frame_path.exists()
    
    qc_result = FFmpegChainer.validate_clip_and_frame(video_path, frame_path)
    assert bool(qc_result["passed"]) is True

def test_stitch_chain(tmp_path: Path):
    clip1 = tmp_path / "clip1.mp4"
    clip2 = tmp_path / "clip2.mp4"
    subprocess.run(["ffmpeg", "-f", "lavfi", "-i", "testsrc2=s=720x480:d=10", "-c:v", "libx264", str(clip1)], check=True)
    subprocess.run(["ffmpeg", "-f", "lavfi", "-i", "testsrc2=s=720x480:d=10", "-c:v", "libx264", str(clip2)], check=True)
    
    output = tmp_path / "final.mp4"
    assert FFmpegChainer.stitch_chain_clips([clip1, clip2], output)
    assert output.exists()


def test_manual_upload_override_and_start_frame(tmp_path: Path, monkeypatch):
    import sqlite3
    import uuid
    from fastapi.testclient import TestClient
    from backend.app.core.config import get_settings
    from backend.app.main import create_app

    db_file = tmp_path / "override_test.db"
    monkeypatch.setenv("DATABASE_PATH", str(db_file))
    monkeypatch.setenv("APP_ENV", "test")
    get_settings.cache_clear()
    app = create_app()

    with TestClient(app) as client:
        proj_id = str(uuid.uuid4())
        char_id = str(uuid.uuid4())
        conn = sqlite3.connect(db_file)
        conn.execute(
            "INSERT INTO projects (id, title, slug, status, aspect_ratio, target_style_code, operational_stage, settings, created_at, updated_at, visual_style_mode) "
            "VALUES (?, 'Override Test', 'override-test', 'active', '16:9', 'CINE_NOIR', 3, '{}', CURRENT_TIMESTAMP, CURRENT_TIMESTAMP, 'hollywood_style')",
            (proj_id,),
        )
        conn.execute(
            "INSERT INTO characters (id, project_id, name, role, base_prompt, closeup_image_url, dna_seed, sheet_metadata, sheet_overrides, created_at) "
            "VALUES (?, ?, 'Aria Vance', 'Lead', '30yo female detective', '/assets/dna/aria.png', 12345, '{}', '{}', CURRENT_TIMESTAMP)",
            (char_id, proj_id),
        )
        conn.commit()
        conn.close()

        comp = client.post(
            "/api/v1/chains/compile",
            json={"project_id": proj_id, "placement": "PRE_SCENE_1", "total_segments": 2},
        )
        assert comp.status_code == 200
        chain_id = comp.json()["chain_id"]

        synth_mp4 = tmp_path / "manual_seg1.mp4"
        subprocess.run(
            ["ffmpeg", "-y", "-f", "lavfi", "-i", "testsrc2=s=720x480:d=10", "-c:v", "libx264", str(synth_mp4)],
            check=True,
            capture_output=True,
        )
        with open(synth_mp4, "rb") as f:
            up = client.post(
                f"/api/v1/chains/{chain_id}/segments/1/upload-override",
                files={"file": ("manual_seg1.mp4", f, "video/mp4")},
            )
        assert up.status_code == 200
        assert up.json()["status"] == "DONE"

        sf = client.get(f"/api/v1/chains/{chain_id}/segments/2/start-frame")
        assert sf.status_code == 200
        assert sf.headers["content-type"].startswith("image/png")
