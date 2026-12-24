import inspect
import json
from types import SimpleNamespace
from unittest.mock import AsyncMock

from fastapi.testclient import TestClient

from backend.app.api.deps import get_current_user
from backend.app.api.v1 import export as export_api
from backend.app.api.v1 import render_jobs as render_jobs_api
from backend.app.db import init_db as init_db_module
from backend.app.main import create_app
from backend.app.services import provider_vault
from backend.app.services import video_orchestrator
from backend.app.services.video_adapters.base_adapter import BaseVideoAdapter

REQUIRED_ROUTES = {
    ("GET", "/api/v1/settings/providers"),
    ("PUT", "/api/v1/settings/providers/{provider_key}"),
    ("POST", "/api/v1/projects/{project_id}/scenes/{scene_id}/render-video"),
    ("GET", "/api/v1/projects/{project_id}/scenes/{scene_id}/video-status"),
    ("GET", "/api/v1/projects/{project_id}/scenes/{scene_id}/video/stream"),
    ("POST", "/api/v1/projects/{project_id}/export-full-movie"),
    ("GET", "/api/v1/projects/{project_id}/export-full-movie/status"),
}

EXPECTED_ADAPTERS = {
    "sand_ai",
    "byteplus_modelark",
    "wavespeed",
    "kie_ai",
    "fal_ai",
}


def test_required_routes_registered():
    paths = create_app().openapi()["paths"]
    for method, path in REQUIRED_ROUTES:
        assert path in paths, f"missing path {path}"
        assert method.lower() in paths[path], f"missing {method} {path}"


def test_all_five_adapters_are_concrete():
    assert EXPECTED_ADAPTERS <= set(video_orchestrator.ADAPTERS)
    for key in EXPECTED_ADAPTERS:
        cls = video_orchestrator.ADAPTERS[key]
        assert issubclass(cls, BaseVideoAdapter)
        assert not inspect.isabstract(cls), f"{key} is still abstract"


def test_providers_catalog_shape():
    app = create_app()
    app.dependency_overrides[get_current_user] = lambda: SimpleNamespace(
        id="00000000-0000-0000-0000-000000000001", role="SUPERADMIN", is_active=True
    )
    with TestClient(app) as client:
        response = client.get("/api/v1/settings/providers")
    assert response.status_code == 200
    data = response.json()
    assert {"magi_2", "seedance_2_5"} <= set(data)
    for engine in data.values():
        assert {"name", "providers", "best_recommendation"} <= set(engine)
        for provider in engine["providers"]:
            assert {"key", "name", "configured"} <= set(provider)


def test_provider_credential_roundtrip(tmp_path, monkeypatch):
    db_path = str(tmp_path / "storage.sqlite")
    monkeypatch.setattr(init_db_module, "DB_PATH", db_path)
    monkeypatch.setattr(provider_vault, "DB_PATH", db_path)
    monkeypatch.setattr(provider_vault, "SECRET_KEY_PATH", str(tmp_path / "secret.key"))
    init_db_module.init_db()

    app = create_app()
    app.dependency_overrides[get_current_user] = lambda: SimpleNamespace(
        id="00000000-0000-0000-0000-000000000001", role="SUPERADMIN", is_active=True
    )
    with TestClient(app) as client:
        response = client.put(
            "/api/v1/settings/providers/sand_ai",
            json={
                "api_key": "sk-test-123",
                "base_url_override": "https://example.test/v1",
                "extra_config": {"model_id": "magi-2-base"},
            },
        )
    assert response.status_code == 200
    assert response.json() == {"status": "updated", "provider_key": "sand_ai"}

    credential = provider_vault.get_provider_credential("sand_ai")
    assert credential["api_key"] == "sk-test-123"
    assert credential["base_url_override"] == "https://example.test/v1"
    assert json.loads(credential["extra_config_json"])["model_id"] == "magi-2-base"


class FakeAdapter(BaseVideoAdapter):
    def trigger_job(self, payload):
        self.triggered = payload
        return "cloud-test-1"

    def get_job_status(self, cloud_job_id):
        return {
            "status": "completed",
            "progress": 100.0,
            "result_url": "https://example.test/video.mp4",
        }

    def download_result(self, result_url, output_path):
        with open(output_path, "wb") as handle:
            handle.write(b"fake-mp4-bytes")


def test_render_status_and_stream_lifecycle(tmp_path, monkeypatch):
    db_path = str(tmp_path / "storage.sqlite")
    monkeypatch.setattr(init_db_module, "DB_PATH", db_path)
    monkeypatch.setattr(video_orchestrator, "DB_PATH", db_path)
    init_db_module.init_db()
    monkeypatch.setattr(
        video_orchestrator,
        "get_provider_credential",
        lambda key: {"api_key": "k", "base_url_override": None, "extra_config_json": "{}"},
    )
    monkeypatch.setitem(video_orchestrator.ADAPTERS, "sand_ai", FakeAdapter)
    monkeypatch.setattr(render_jobs_api, "verify_project_access", AsyncMock())

    app = create_app()
    app.dependency_overrides[get_current_user] = lambda: SimpleNamespace(
        id="00000000-0000-0000-0000-000000000001", role="SUPERADMIN", is_active=True
    )
    with TestClient(app) as client:
        started = client.post(
            "/api/v1/projects/p1/scenes/s1/render-video",
            json={
                "engine": "magi_2",
                "provider_key": "sand_ai",
                "shot1_action": "A",
                "shot2_action": "B",
                "shot3_action": "C",
                "flow_images": {"shot1_image_url": "https://example.test/a.png"},
            },
        )
        assert started.status_code == 202, started.text
        assert started.json()["cloud_job_id"] == "cloud-test-1"

        status = client.get("/api/v1/projects/p1/scenes/s1/video-status")
        assert status.status_code == 200, status.text
        assert status.json()["status"] == "completed"
        assert status.json()["progress"] == 100.0

        stream = client.get("/api/v1/projects/p1/scenes/s1/video/stream")
        assert stream.status_code == 200, stream.text
        assert stream.content == b"fake-mp4-bytes"


def test_export_without_completed_scenes_returns_409(tmp_path, monkeypatch):
    db_path = str(tmp_path / "storage.sqlite")
    monkeypatch.setattr(init_db_module, "DB_PATH", db_path)
    monkeypatch.setattr(video_orchestrator, "DB_PATH", db_path)
    init_db_module.init_db()

    monkeypatch.setattr(export_api, "_resolve_project", AsyncMock())
    app = create_app()
    app.dependency_overrides[get_current_user] = lambda: SimpleNamespace(
        id="00000000-0000-0000-0000-000000000001", role="SUPERADMIN", is_active=True
    )
    with TestClient(app) as client:
        response = client.post("/api/v1/projects/empty/export-full-movie")
    assert response.status_code == 409, response.text
