"""Tests for .mp4 multimodal ingestion across all 23 isolated-training cards."""

from __future__ import annotations

import subprocess
from pathlib import Path
from types import SimpleNamespace

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from backend.app.api.deps import get_current_user
from backend.app.api.v1 import isolated_training as api
from backend.app.services import isolated_training_store as store_mod
from backend.app.services import video_multimodal as vm
from backend.app.services.isolated_training_store import IsolatedTrainingStore, validate_upload

VIDEO_ANALYSIS_MARKDOWN = """# Analisis Multimodal Klip — Cold Open

## SCREENWRITER DATASET — Polya AI Screenwriter

### Hook Mechanics
- Hook visual langsung pada frame pertama: subjek berjalan ke arah kamera.

### Pacing & Tension
- [00:12] Ketegangan naik saat ruang menyempit dan tempo potongan memendek.

## DIRECTOR DATASET — Polya AI Director

### Camera Language
- Camera tracking maju stabil dengan lensa 35mm, tanpa hard cut.

### Lighting & Color
- Lighting backlight kuat, color grade teal-orange, kontras tinggi.
"""


def _make_clip(path: Path, seconds: int = 3) -> Path:
    command = [
        vm.ffmpeg_bin(),
        "-y",
        "-loglevel",
        "error",
        "-f",
        "lavfi",
        "-i",
        "testsrc=size=320x180:rate=12",
        "-f",
        "lavfi",
        "-i",
        "sine=frequency=440",
        "-t",
        str(seconds),
        "-c:v",
        "libx264",
        "-pix_fmt",
        "yuv420p",
        "-c:a",
        "aac",
        "-movflags",
        "+faststart",
        str(path),
    ]
    subprocess.run(command, check=True, capture_output=True, timeout=120)
    return path


class _FakeResponse:
    status_code = 200
    text = "ok"

    def json(self):
        return {"status": "completed", "job_id": "job-test"}


class _FakeBridgeClient:
    """Stands in for the Director/Screenwriter RAG bridges during tests."""

    calls: list[tuple[str, dict]] = []

    def __init__(self, *args, **kwargs):
        pass

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False

    def post(self, url, json=None, headers=None, **kwargs):
        _FakeBridgeClient.calls.append((url, json or {}))
        return _FakeResponse()

    def delete(self, url, params=None, headers=None, **kwargs):
        return _FakeResponse()

    def get(self, url, headers=None, **kwargs):
        return _FakeResponse()


@pytest.fixture
def media_env(tmp_path: Path, monkeypatch):
    """A store, a scratch video dir, and a fake Muse analysis — all isolated."""
    clip_dir = tmp_path / "video_tmp"
    clip_dir.mkdir()
    monkeypatch.setattr(store_mod, "VIDEO_TMP_DIR", clip_dir)
    store = IsolatedTrainingStore(db_path=tmp_path / "video.db")
    monkeypatch.setattr(api, "_store", lambda: store)

    def fake_analyze(video_path, *, clip_name, style_name, max_frames=None):
        return {
            "probe": {
                "duration_sec": 3.0,
                "width": 320,
                "height": 180,
                "fps": 12.0,
                "has_audio": True,
                "audio_codec": "aac",
            },
            "frames": [{"index": 1, "timestamp": 0.5, "label": "00:00.5", "path": "", "bytes": 1}],
            "audio_cues": [],
            "transcript": None,
            "analysis": {"clip": {"logline": "test"}, "screenwriter": {}, "director": {}},
            "markdown": VIDEO_ANALYSIS_MARKDOWN,
        }

    monkeypatch.setattr(api, "analyze_video_file", fake_analyze)
    monkeypatch.setattr(api.httpx, "Client", _FakeBridgeClient)
    _FakeBridgeClient.calls = []
    app = FastAPI()
    app.dependency_overrides[get_current_user] = lambda: SimpleNamespace(
        id="00000000-0000-0000-0000-000000000001", role="SUPERADMIN", is_active=True
    )
    app.include_router(api.router)
    return SimpleEnv(store=store, clip_dir=clip_dir, client=TestClient(app))


class SimpleEnv:
    def __init__(self, *, store, clip_dir, client):
        self.store = store
        self.clip_dir = clip_dir
        self.client = client


def test_probe_samples_real_frames_and_audio(tmp_path: Path):
    clip = _make_clip(tmp_path / "clip.mp4", seconds=3)
    probe = vm.probe_video(clip)
    assert 2.5 <= probe["duration_sec"] <= 4.5
    assert probe["width"] == 320 and probe["height"] == 180
    assert probe["has_audio"] is True

    frames = vm.extract_frames(
        clip,
        tmp_path / "frames",
        duration_sec=probe["duration_sec"],
        max_frames=6,
    )
    assert len(frames) >= 4
    assert all(Path(frame["path"]).is_file() for frame in frames)
    assert frames[0]["timestamp"] <= 1.0
    assert [frame["timestamp"] for frame in frames] == sorted(
        frame["timestamp"] for frame in frames
    )

    cues = vm.extract_audio_cues(clip)
    assert isinstance(cues, list)
    for cue in cues:
        assert cue["end"] >= cue["start"]


def test_frame_plan_is_front_loaded_for_long_clips():
    stamps = vm.plan_frame_timestamps(180, 14)
    assert len(stamps) == 14
    assert stamps[0] <= 1.0
    assert stamps[-1] > 160
    assert stamps == sorted(stamps)
    assert len(set(stamps)) == len(stamps)


def test_upload_validation_limits():
    assert validate_upload("rules.txt", 10) == "document"
    assert validate_upload("clip.mp4", 10) == "video"
    with pytest.raises(ValueError):
        validate_upload("clip.mp4", 151 * 1024 * 1024)
    with pytest.raises(ValueError):
        validate_upload("rules.txt", 26 * 1024 * 1024)
    with pytest.raises(ValueError):
        validate_upload("clip.mov", 10)


def test_mp4_upload_becomes_trainable_dataset_and_clip_is_cleaned(media_env):
    clip = _make_clip(Path(media_env.clip_dir.parent) / "upload.mp4", seconds=3)
    payload = clip.read_bytes()

    response = media_env.client.post(
        "/isolated-training/cold_open/files",
        files={"file": ("cold_open_ref.mp4", payload, "video/mp4")},
        data={"target_agents": "screenwriter,director"},
    )
    assert response.status_code == 202
    body = response.json()
    assert body["status"] == "ANALYZING"
    assert "multimodal_model" in body

    item = media_env.store.get_item("cold_open", "file", int(body["id"]))
    assert item is not None
    # Analysis ran inside the request -> row is ready for training, with text.
    assert item["status"] == "queued"
    assert item["media_type"] == "video/mp4"
    assert item["duration_sec"] == 3.0
    assert item["frame_count"] == 1
    assert VIDEO_ANALYSIS_MARKDOWN.splitlines()[0] in item["extracted_text"]
    assert item["target_agents"] == ["director"]

    # Temporary clip removed once ingestion succeeded.
    assert item["stored_path"] == ""
    assert list(media_env.clip_dir.iterdir()) == []

    listed = media_env.client.get("/isolated-training/cold_open/datasets").json()
    entry = next(row for row in listed["items"] if row["id"] == body["id"])
    assert entry["has_analysis"] is True
    assert entry["media_type"] == "video/mp4"
    assert "extracted_text" not in entry
    assert "analysis_json" not in entry


def test_mp4_accepted_on_style_and_special_genre_cards(media_env):
    """Decision A: .mp4 opens on all 23 cards, isolated by style_key."""
    clip = _make_clip(Path(media_env.clip_dir.parent) / "universal.mp4", seconds=2)
    payload = clip.read_bytes()
    for style_key in ("style_01", "gacha_life_movie", "roblox_movie", "minecraft_movie"):
        response = media_env.client.post(
            f"/isolated-training/{style_key}/files",
            files={"file": ("clip.mp4", payload, "video/mp4")},
            data={"target_agents": "screenwriter,director"},
        )
        assert response.status_code == 202, (style_key, response.text[:300])
        item = media_env.store.get_item(style_key, "file", int(response.json()["id"]))
        assert item is not None
        assert item["style_key"] == style_key
        assert item["status"] == "queued"
        assert item["media_type"] == "video/mp4"
    # Isolation: a dataset listed under style_01 must not leak into another card.
    listed = media_env.client.get("/isolated-training/style_01/datasets").json()
    assert listed["count"] == 1
    assert listed["items"][0]["style_key"] == "style_01"


def test_oversized_mp4_is_refused(media_env):
    oversized = b"\x00" * (150 * 1024 * 1024 + 1)
    response = media_env.client.post(
        "/isolated-training/continuous_flow/files",
        files={"file": ("huge.mp4", oversized, "video/mp4")},
        data={"target_agents": "both"},
    )
    assert response.status_code == 413


def test_muse_failure_is_loud_and_cleans_clip(media_env, monkeypatch):
    def boom(*args, **kwargs):
        raise ValueError("Muse unreachable")

    monkeypatch.setattr(api, "analyze_video_file", boom)
    clip = _make_clip(Path(media_env.clip_dir.parent) / "fail.mp4", seconds=3)
    response = media_env.client.post(
        "/isolated-training/cold_open/files",
        files={"file": ("fail.mp4", clip.read_bytes(), "video/mp4")},
        data={"target_agents": "both"},
    )
    assert response.status_code == 202
    item = media_env.store.get_item("cold_open", "file", int(response.json()["id"]))
    assert item["status"] == "failed"
    assert "Muse unreachable" in item["error_message"]
    assert "extracted_text" not in item or not item["extracted_text"]
    assert list(media_env.clip_dir.iterdir()) == []

    train = media_env.client.post(
        "/isolated-training/cold_open/train",
        json={"item_ids": [f"file:{item['id']}"], "target_agents": ["both"]},
    )
    assert train.status_code == 202
    post_train = media_env.store.get_item("cold_open", "file", int(item["id"]))
    assert post_train["status"] == "failed"
    assert "Unggah ulang" in post_train["error_message"]
    assert media_env.store.chunks_by_namespace("cold_open", "screenwriter") == []
    assert media_env.store.chunks_by_namespace("cold_open", "director") == []


def test_training_feeds_director_track_only(media_env):
    clip = _make_clip(Path(media_env.clip_dir.parent) / "train.mp4", seconds=3)
    upload = media_env.client.post(
        "/isolated-training/cold_open/files",
        files={"file": ("train.mp4", clip.read_bytes(), "video/mp4")},
        data={"target_agents": "screenwriter,director"},
    )
    assert upload.status_code == 202
    item_id = int(upload.json()["id"])

    train = media_env.client.post(
        "/isolated-training/cold_open/train",
        json={"item_ids": [f"file:{item_id}"], "target_agents": ["screenwriter"]},
    )
    assert train.status_code == 202
    # Screenwriter agent removed: selection filters to director only.
    assert train.json()["agents"] == ["director"]
    assert train.json()["video_count"] == 1

    trained = media_env.store.get_item("cold_open", "file", item_id)
    assert trained["status"] == "trained"
    assert trained["director_status"] == "completed"
    assert trained["chunk_count"] > 0

    screenwriter_chunks = media_env.store.chunks_by_namespace("cold_open", "screenwriter")
    director_chunks = media_env.store.chunks_by_namespace("cold_open", "director")
    assert director_chunks
    assert all(chunk["namespace"] == "cold_open" for chunk in director_chunks)
    assert screenwriter_chunks == []

    ingested = [call for call in _FakeBridgeClient.calls if "ingest" in call[0]]
    assert len(ingested) == 1
    tracks = {chunk["track"] for chunk in ingested[0][1]["chunks"]}
    assert tracks == {"director"}
