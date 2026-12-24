import sqlite3
from types import SimpleNamespace
from unittest.mock import AsyncMock

from fastapi.testclient import TestClient

from backend.app.api.deps import get_current_user
from backend.app.api.v1 import render_jobs as render_jobs_api
from backend.app.db import init_db as init_db_module
from backend.app.main import create_app
from backend.app.services import elevenlabs_service, provider_vault, video_orchestrator
from backend.app.services.video_adapters.base_adapter import BaseVideoAdapter


def _isolated_vault(tmp_path, monkeypatch):
    db_path = str(tmp_path / "storage.sqlite")
    monkeypatch.setattr(init_db_module, "DB_PATH", db_path)
    monkeypatch.setattr(provider_vault, "DB_PATH", db_path)
    monkeypatch.setattr(provider_vault, "SECRET_KEY_PATH", str(tmp_path / "secret.key"))
    monkeypatch.setattr(video_orchestrator, "DB_PATH", db_path)
    init_db_module.init_db()
    return db_path


def _authed_app():
    app = create_app()
    app.dependency_overrides[get_current_user] = lambda: SimpleNamespace(
        id="00000000-0000-0000-0000-000000000001", role="SUPERADMIN", is_active=True
    )
    return app


def test_provider_schema_enrichment():
    with TestClient(_authed_app()) as client:
        response = client.get("/api/v1/settings/providers")
    assert response.status_code == 200
    data = response.json()

    provider = data["magi_2"]["providers"][0]
    assert {"base_url", "portal_url", "tier", "discount_badge", "estimated_cost_per_10s"} <= set(provider)
    assert provider["tier"] in {"official", "aggregator"}
    assert "masked_api_key" not in provider

    audio = data["audio_providers"]["elevenlabs"]
    assert {"key", "name", "base_url", "portal_url", "configured", "extra_config"} <= set(audio)
    assert audio["base_url"] == "https://api.elevenlabs.io/v1"
    assert audio["extra_config"]["default_model_id"] == "eleven_multilingual_v2"
    assert audio["extra_config"]["default_voice_id"]


def test_elevenlabs_put_stores_encrypted_config_and_masks_key(tmp_path, monkeypatch):
    _isolated_vault(tmp_path, monkeypatch)

    with TestClient(_authed_app()) as client:
        saved = client.put(
            "/api/v1/settings/providers/elevenlabs",
            json={
                "api_key": "sk-elevenlabs-secret-9876543210",
                "base_url_override": "https://api.elevenlabs.io/v1",
                "extra_config": {"default_voice_id": "voice-custom-123", "default_model_id": "eleven_turbo_v2_5"},
            },
        )
        assert saved.status_code == 200
        data = client.get("/api/v1/settings/providers").json()

    audio = data["audio_providers"]["elevenlabs"]
    assert audio["configured"] is True
    assert audio["masked_api_key"] != "sk-elevenlabs-secret-9876543210"
    assert audio["masked_api_key"].startswith("sk-e")
    assert audio["extra_config"]["default_voice_id"] == "voice-custom-123"
    assert audio["extra_config"]["default_model_id"] == "eleven_turbo_v2_5"
    assert provider_vault.get_provider_credential("elevenlabs")["api_key"] == "sk-elevenlabs-secret-9876543210"


class CapturingAdapter(BaseVideoAdapter):
    last_payload = None

    def trigger_job(self, payload):
        CapturingAdapter.last_payload = payload
        return "cloud-auto-1"

    def get_job_status(self, cloud_job_id):
        return {"status": "cloud_rendering", "progress": 40.0}


def test_auto_best_reports_missing_keys(tmp_path, monkeypatch):
    _isolated_vault(tmp_path, monkeypatch)
    monkeypatch.setattr(video_orchestrator, "list_configured_provider_keys", lambda: [])
    monkeypatch.setattr(render_jobs_api, "verify_project_access", AsyncMock())

    with TestClient(_authed_app()) as client:
        response = client.post(
            "/api/v1/projects/p1/scenes/s1/render-video",
            json={"provider_key": "auto_best", "prompt": "test"},
        )
    assert response.status_code == 400
    body = response.json()["error"]
    assert body["missing_provider_keys"]
    assert body["portal_url"].startswith("https://")


def test_auto_best_selects_configured_cheapest(tmp_path, monkeypatch):
    _isolated_vault(tmp_path, monkeypatch)
    monkeypatch.setattr(
        video_orchestrator,
        "list_configured_provider_keys",
        lambda: ["wavespeed", "fal_ai", "kie_ai"],
    )
    monkeypatch.setattr(
        video_orchestrator,
        "get_provider_credential",
        lambda key: {"api_key": "k", "base_url_override": None, "extra_config_json": "{}"},
    )
    monkeypatch.setitem(video_orchestrator.ADAPTERS, "wavespeed", CapturingAdapter)
    monkeypatch.setattr(render_jobs_api, "verify_project_access", AsyncMock())

    with TestClient(_authed_app()) as client:
        response = client.post(
            "/api/v1/projects/p1/scenes/s1/render-video",
            json={"provider_key": "auto_best", "prompt": "test"},
        )
    assert response.status_code == 202, response.text
    assert response.json()["provider_key"] == "wavespeed"


def test_scene_context_fallback_and_elevenlabs_audio(tmp_path, monkeypatch):
    _isolated_vault(tmp_path, monkeypatch)
    main_db = str(tmp_path / "main.sqlite")
    connection = sqlite3.connect(main_db)
    connection.executescript(
        """
        CREATE TABLE scenes (id TEXT, project_id TEXT, narrative_goal TEXT);
        CREATE TABLE shots (
            id TEXT, scene_id TEXT, shot_number INTEGER, camera_code TEXT, lens_code TEXT,
            comp_code TEXT, light_code TEXT, speed_code TEXT, dialogue TEXT
        );
        CREATE TABLE flow_image_jobs (
            shot_id TEXT, scene_id TEXT, image_url TEXT, status TEXT, created_at TEXT
        );
        """
    )
    connection.execute(
        "INSERT INTO scenes VALUES ('s1', 'p1', 'narrative goal')"
    )
    for number in (1, 2, 3):
        connection.execute(
            "INSERT INTO shots VALUES (?, 's1', ?, '#Cam 01', '#Lens 01', '#Comp 01', '#Light 01', '#Speed 01', ?)",
            (f"shot-{number}", number, f"dialogue {number}"),
        )
        connection.execute(
            "INSERT INTO flow_image_jobs VALUES (?, 's1', ?, 'completed', '2026-01-01')",
            (f"shot-{number}", f"https://images.test/{number}.png"),
        )
    connection.commit()
    connection.close()

    monkeypatch.setattr(video_orchestrator, "MAIN_DB_PATH", main_db)
    monkeypatch.setattr(
        video_orchestrator,
        "get_provider_credential",
        lambda key: {"api_key": "k", "base_url_override": None, "extra_config_json": "{}"},
    )
    monkeypatch.setitem(video_orchestrator.ADAPTERS, "sand_ai", CapturingAdapter)
    monkeypatch.setattr(render_jobs_api, "verify_project_access", AsyncMock())
    monkeypatch.setattr(
        elevenlabs_service,
        "generate_elevenlabs_audio",
        lambda text, project_id, scene_id: "/tmp/scene_audio.mp3",
    )

    with TestClient(_authed_app()) as client:
        response = client.post(
            "/api/v1/projects/p1/scenes/s1/render-video",
            json={"engine": "magi_2", "provider_key": "sand_ai"},
        )
    assert response.status_code == 202, response.text

    payload = CapturingAdapter.last_payload
    assert "dialogue 1" in payload["prompt"]
    assert "#Cam 01" in payload["prompt"]
    assert payload["start_frame"] == "https://images.test/1.png"
    assert payload["mid_frame"] == "https://images.test/2.png"
    assert payload["end_frame"] == "https://images.test/3.png"
    assert payload["audio_input_url"].endswith(
        "/api/v1/projects/p1/scenes/s1/audio/stream"
    )
