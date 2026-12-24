import asyncio
import base64
import json
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch
import httpx
import pytest
from fastapi.testclient import TestClient

REAL_ASYNC_CLIENT = httpx.AsyncClient

from backend.app.api.deps import get_current_user
from backend.app.api.v1 import render_settings as render_settings_api
from backend.app.main import create_app


@pytest.fixture(autouse=True)
def _bypass_render_settings_auth(client: TestClient, monkeypatch: pytest.MonkeyPatch):
    """Supply authenticated manager user for render_settings unit tests using synthetic project IDs."""
    client.app.dependency_overrides[get_current_user] = lambda: SimpleNamespace(
        id="00000000-0000-0000-0000-000000000001", role="SUPERADMIN", is_active=True
    )
    monkeypatch.setattr(render_settings_api, "verify_project_access", AsyncMock())
    yield
    client.app.dependency_overrides.pop(get_current_user, None)
from backend.app.api.v1.render_settings import (
    encrypt_key,
    decrypt_key,
    mask_key,
    get_db,
    get_project_render_config,
)
from backend.app.infrastructure.universal_image_adapter import (
    UniversalImageAdapter,
    _resolve_dimensions,
)


def test_encryption_and_masking():
    plain = "AIzaSySecretGeminiAPIKey987654321"
    encrypted = encrypt_key(plain)
    assert encrypted.startswith("enc:")
    assert encrypted != plain

    decrypted = decrypt_key(encrypted)
    assert decrypted == plain

    masked = mask_key(plain)
    assert "••••" in masked
    assert masked.startswith("AIza")
    assert masked.endswith("4321")

    # Already encrypted key shouldn't be re-encrypted
    assert encrypt_key(encrypted) == encrypted
    # Plain key fallback in decrypt_key
    assert decrypt_key("plain_legacy_key") == "plain_legacy_key"


def test_dimension_resolution():
    w, h = _resolve_dimensions("16:9", None, None)
    assert (w, h) == (1024, 576)

    w, h = _resolve_dimensions("1:1", None, None)
    assert (w, h) == (1024, 1024)

    w, h = _resolve_dimensions("9:16", None, None)
    assert (w, h) == (576, 1024)

    w, h = _resolve_dimensions("custom", 1280, 720)
    assert (w, h) == (1280, 720)


@pytest.fixture
def client():
    app = create_app()
    with TestClient(app) as tc:
        yield tc


def test_render_settings_lifecycle_and_masking(client):
    proj_id = "test-project-obsidian-001"

    payload = {
        "activeProviderId": "muse_image",
        "applyToAllScenes": True,
        "configs": {
            "muse_image": {
                "baseUrl": "https://api.meta.ai/v1",
                "apiKey": "sk-muse-secret-key-1234",
                "modelId": "muse-image-1.0",
            },
            "google-flow": {
                "baseUrl": "https://labs.google/fx/api",
                "apiKey": "",
                "modelId": "flow-imagen-anchor-pro",
            },
        },
        "freePortals": [
            {
                "id": "free-whisk",
                "name": "Google Whisk",
                "url": "https://labs.google/fx/tools/whisk",
                "note": "Daily free tier",
            }
        ],
    }

    # 1. Save settings
    put_res = client.put(f"/api/v1/projects/{proj_id}/render-provider", json=payload)
    assert put_res.status_code == 200, put_res.text
    put_data = put_res.json()
    assert put_data["status"] == "saved"
    assert put_data["activeProviderId"] == "muse_image"

    # 2. Check SQLite storage directly: verify encryption at rest
    conn = get_db()
    row = conn.execute(
        "SELECT provider_configs_json FROM project_render_settings WHERE project_id = ?",
        (proj_id,),
    ).fetchone()
    conn.close()
    assert row is not None
    stored_configs = json.loads(row["provider_configs_json"])
    assert stored_configs["muse_image"]["apiKey"].startswith("enc:")
    assert "sk-muse-secret-key-1234" not in stored_configs["muse_image"]["apiKey"]

    # 3. Fetch settings via GET: verify masking
    get_res = client.get(f"/api/v1/projects/{proj_id}/render-provider")
    assert get_res.status_code == 200
    get_data = get_res.json()
    assert get_data["configured"] is True
    assert get_data["activeProviderId"] == "muse_image"
    assert get_data["applyToAllScenes"] is True
    assert len(get_data["freePortals"]) == 1

    # Verify masked key in HTTP response (never the plaintext secret)
    muse_cfg = get_data["configs"]["muse_image"]
    assert "••••" in muse_cfg["apiKey"]
    assert muse_cfg["apiKey"].startswith("sk-m")
    assert muse_cfg["apiKey"].endswith("1234")
    assert muse_cfg["apiKey"] != "sk-muse-secret-key-1234"

    # 4. Save again with masked key: ensure raw encrypted key in DB is preserved
    update_payload = {
        "activeProviderId": "google-flow",
        "applyToAllScenes": False,
        "configs": {
            "muse_image": {
                "baseUrl": "https://api.meta.ai/v1",
                "apiKey": muse_cfg["apiKey"],  # Masked!
                "modelId": "muse-image-1.0",
            },
            "google-flow": {
                "baseUrl": "https://labs.google/fx/api",
                "apiKey": "",
                "modelId": "flow-imagen-anchor-pro",
            },
        },
        "freePortals": get_data["freePortals"],
    }

    put2_res = client.put(f"/api/v1/projects/{proj_id}/render-provider", json=update_payload)
    assert put2_res.status_code == 200, put2_res.text

    # Verify DB still decrypts to the original secret key
    conn2 = get_db()
    row2 = conn2.execute(
        "SELECT provider_configs_json FROM project_render_settings WHERE project_id = ?",
        (proj_id,),
    ).fetchone()
    conn2.close()
    stored2 = json.loads(row2["provider_configs_json"])
    decrypted_muse = decrypt_key(stored2["muse_image"]["apiKey"])
    assert decrypted_muse == "sk-muse-secret-key-1234"


def test_test_key_endpoint_with_stored_credentials(client):
    proj_id = "test-project-obsidian-002"

    payload = {
        "activeProviderId": "muse_image",
        "applyToAllScenes": True,
        "configs": {
            "muse_image": {
                "baseUrl": "http://127.0.0.1:8080/v1",
                "apiKey": "sk-muse-stored-secret",
                "modelId": "muse-image-1.0",
            }
        },
        "freePortals": [],
    }
    put_res = client.put(f"/api/v1/projects/{proj_id}/render-provider", json=payload)
    assert put_res.status_code == 200, put_res.text

    # Call test-key with masked key -> should use decrypted stored key
    test_res = client.post(
        f"/api/v1/projects/{proj_id}/render-provider/test-key",
        json={
            "providerId": "muse_image",
            "baseUrl": "http://127.0.0.1:8080/v1",
            "apiKey": "sk-m••••cret",
            "modelId": "muse-image-1.0",
        },
    )
    assert test_res.status_code == 200
    data = test_res.json()
    assert "ok" in data


TINY_PNG_B64 = "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAYAAAAfFcSJAAAADUlEQVR42mNk+M9QDwADhgGAWjR9awAAAABJRU5ErkJggg=="
TINY_PNG_BYTES = base64.b64decode(TINY_PNG_B64)


def test_invalid_token_handling_graceful(client):
    # 1. Direct decrypt_key handles invalid/corrupted token without crashing
    bad_token = "enc:gAAAAABinvalid_corrupted_fernet_token"
    assert decrypt_key(bad_token) == ""

    # 2. GET endpoint returns 200 (not 500) and provides empty key for re-entry
    proj_id = "test-corrupted-token-proj"
    conn = get_db()
    conn.execute(
        """
        INSERT OR REPLACE INTO project_render_settings 
        (project_id, active_provider_id, apply_to_all_scenes, provider_configs_json, free_portals_json, updated_at)
        VALUES (?, ?, ?, ?, ?, datetime('now'))
        """,
        (
            proj_id,
            "gemini-direct",
            1,
            json.dumps({
                "gemini-direct": {
                    "baseUrl": "https://generativelanguage.googleapis.com/v1beta",
                    "apiKey": bad_token,
                    "modelId": "gemini-3.8-flash",
                }
            }),
            "[]",
        ),
    )
    conn.commit()
    conn.close()

    res = client.get(f"/api/v1/projects/{proj_id}/render-provider")
    assert res.status_code == 200
    data = res.json()
    assert data["configured"] is True
    assert data["configs"]["gemini-direct"]["apiKey"] == ""


def test_get_project_render_config(client):
    # Unconfigured project returns None
    unconf = get_project_render_config("non-existent-proj-999")
    assert unconf is None

    # Configured project returns active config with decrypted key.
    # The legacy 'meta-muse' alias is normalized to canonical 'muse_image'.
    proj_id = "test-render-config-lookup"
    payload = {
        "activeProviderId": "meta-muse",
        "applyToAllScenes": True,
        "configs": {
            "meta-muse": {
                "baseUrl": "https://api.meta.ai/v1",
                "apiKey": "sk-muse-lookup-secret",
                "modelId": "muse-image-1.0",
            }
        },
        "freePortals": [],
    }
    put_res = client.put(f"/api/v1/projects/{proj_id}/render-provider", json=payload)
    assert put_res.status_code == 200, put_res.text

    conf = get_project_render_config(proj_id)
    assert conf is not None
    assert conf["active_provider_id"] == "muse_image"
    assert conf["apply_to_all_scenes"] is True
    assert conf["api_key"] == "sk-muse-lookup-secret"
    assert conf["model_id"] == "muse-image-1.0"

    # Legacy DB row with active '9router' reads back remapped to google-flow.
    legacy_id = "test-legacy-remap-proj"
    conn = get_db()
    conn.execute(
        """
        INSERT OR REPLACE INTO project_render_settings
        (project_id, active_provider_id, apply_to_all_scenes, provider_configs_json, free_portals_json, updated_at)
        VALUES (?, ?, ?, ?, ?, datetime('now'))
        """,
        (
            legacy_id,
            "9router",
            1,
            json.dumps({
                "9router": {
                    "baseUrl": "http://127.0.0.1:8080/v1",
                    "apiKey": encrypt_key("sk-local-legacy"),
                    "modelId": "gemini-3.1-flash-image",
                }
            }),
            "[]",
        ),
    )
    conn.commit()
    conn.close()

    legacy_conf = get_project_render_config(legacy_id)
    assert legacy_conf is not None
    assert legacy_conf["active_provider_id"] == "google-flow"

    get_res = client.get(f"/api/v1/projects/{legacy_id}/render-provider")
    assert get_res.status_code == 200
    assert get_res.json()["activeProviderId"] == "google-flow"










def test_resolve_effective_render_provider_precedence_and_aliases(client):
    from fastapi import HTTPException

    from backend.app.api.v1.render_settings import resolve_effective_render_provider

    proj_id = "test-precedence-proj-001"
    configs = {
        "google-flow": {
            "baseUrl": "https://labs.google/fx/api",
            "apiKey": "",
            "modelId": "flow-imagen-anchor-pro",
        },
        "muse_image": {
            "baseUrl": "https://api.meta.ai/v1",
            "apiKey": "sk-muse-test-secret",
            "modelId": "muse-image-1.0",
        },
    }

    # 1. Global muse_image wins for provider-less requests.
    client.put(
        f"/api/v1/projects/{proj_id}/render-provider",
        json={
            "activeProviderId": "muse_image",
            "applyToAllScenes": True,
            "configs": configs,
            "freePortals": [],
        },
    )
    resolved_muse = resolve_effective_render_provider(
        project_id=proj_id,
        requested_provider=None,
        requested_model=None,
    )
    assert resolved_muse["provider_id"] == "muse_image"
    assert resolved_muse["model_id"] == "muse-image-1.0"
    assert resolved_muse["api_key"] == "sk-muse-test-secret"
    assert resolved_muse["use_universal_adapter"] is True

    # 2. Explicit legacy provider is rejected even against a saved global.
    with pytest.raises(HTTPException) as exc_info:
        resolve_effective_render_provider(
            project_id=proj_id,
            requested_provider="9router",
            requested_model="ag/gemini-3.8-flash",
            ignored_override_values=("sd35_large_hf", "default", None),
        )
    assert exc_info.value.status_code == 422
    assert exc_info.value.detail["error_code"] == "LEGACY_IMAGE_PROVIDER_REJECTED"

    # 3. Global google-flow wins over a muse_image request when applyToAllScenes=True.
    client.put(
        f"/api/v1/projects/{proj_id}/render-provider",
        json={
            "activeProviderId": "google-flow",
            "applyToAllScenes": True,
            "configs": configs,
            "freePortals": [],
        },
    )
    resolved_flow = resolve_effective_render_provider(
        project_id=proj_id,
        requested_provider="muse_image",
        requested_model=None,
    )
    assert resolved_flow["provider_id"] == "google-flow"
    assert resolved_flow["model_id"] == "flow-imagen-anchor-pro"

    # Same-provider alias ('google_flow') preserves explicit model override if supplied
    resolved_flow_same = resolve_effective_render_provider(
        project_id=proj_id,
        requested_provider="google_flow",
        requested_model="flow-custom-model",
    )
    assert resolved_flow_same["provider_id"] == "google-flow"
    assert resolved_flow_same["model_id"] == "flow-custom-model"

    # 4. When apply_to_all_scenes=False, the 'meta-muse' alias resolves to canonical muse_image config.
    client.put(
        f"/api/v1/projects/{proj_id}/render-provider",
        json={
            "activeProviderId": "google-flow",
            "applyToAllScenes": False,
            "configs": configs,
            "freePortals": [],
        },
    )
    resolved_override = resolve_effective_render_provider(
        project_id=proj_id,
        requested_provider="meta-muse",
        requested_model=None,
    )
    assert resolved_override["provider_id"] == "muse_image"
    assert resolved_override["model_id"] == "muse-image-1.0"
    assert resolved_override["api_key"] == "sk-muse-test-secret"
    assert resolved_override["use_universal_adapter"] is True






def test_ping_connection_google_flow_and_muse_validation(tmp_path):
    """Verify google-flow SOCKS ping and muse_image /models ping under strict scope."""
    adapter = UniversalImageAdapter(storage_path=tmp_path)

    with patch("backend.app.core.proxy_health.check_socks5_health", return_value={"healthy": False, "detail": "Proxy offline"}):
        res_off = asyncio.run(adapter.ping_connection("google-flow", "https://labs.google/fx/api", ""))
        assert res_off["ok"] is False
        assert "Proxy offline" in res_off["message"]

    with patch("backend.app.core.proxy_health.check_socks5_health", return_value={"healthy": True, "detail": "SOCKS5 handshake ok"}):
        res_on = asyncio.run(adapter.ping_connection("google_flow", "https://labs.google/fx/api", ""))
        assert res_on["ok"] is True
        assert "SOCKS5" in res_on["message"]

    def handler(request: httpx.Request) -> httpx.Response:
        if request.headers.get("Authorization") == "Bearer sk-muse-test":
            return httpx.Response(200, json={"data": [{"id": "muse-image-1.0"}]})
        return httpx.Response(401, json={"error": {"message": "invalid api key"}})

    with patch(
        "backend.app.infrastructure.universal_image_adapter.httpx.AsyncClient",
        side_effect=lambda **kwargs: REAL_ASYNC_CLIENT(transport=httpx.MockTransport(handler)),
    ):
        res_ok = asyncio.run(
            adapter.ping_connection("muse_image", "https://api.meta.ai/v1", "sk-muse-test")
        )
        assert res_ok["ok"] is True
        assert "Muse Image" in res_ok["message"]

    res_unsupported = asyncio.run(adapter.ping_connection("flux", "https://api.bfl.ai/v1", "sk-test"))
    assert res_unsupported["ok"] is False
    assert "tidak didukung" in res_unsupported["message"]




def test_oversized_2k_anchor_compressed_without_modifying_disk_file(tmp_path):
    """Oversized >1.5MB 2K PNG anchors are safely downscaled/compressed in memory without modifying disk originals."""
    import random
    from PIL import Image
    from backend.app.infrastructure.universal_image_adapter import _prepare_reference_bytes

    rng = random.Random(42)
    img = Image.new("RGB", (2048, 2048))
    # High-entropy noise guarantees raw PNG > 1.5MB
    raw_rgb = rng.randbytes(2048 * 2048 * 3)
    img = Image.frombytes("RGB", (2048, 2048), raw_rgb)
    big_png = tmp_path / "card1_2k.png"
    img.save(big_png, format="PNG")
    orig_bytes = big_png.read_bytes()
    assert len(orig_bytes) > 1_500_000

    prepared = _prepare_reference_bytes(str(big_png), max_bytes=1_500_000, max_dim=1280)
    assert prepared is not None
    comp_bytes, mime, fname = prepared
    assert mime == "image/jpeg"
    assert fname.endswith(".jpg")
    assert len(comp_bytes) <= 1_500_000
    # Original 2K file on disk must remain 100% untouched
    assert big_png.read_bytes() == orig_bytes


def test_put_muse_image_validation_and_legacy_rejection(client):
    proj_id = "test-muse-validation-proj"

    def put(active, muse_cfg):
        return client.put(
            f"/api/v1/projects/{proj_id}/render-provider",
            json={
                "activeProviderId": active,
                "applyToAllScenes": True,
                "configs": {"muse_image": muse_cfg},
                "freePortals": [],
            },
        )

    # Invalid base URL + empty API key -> structured 422 with field errors.
    bad = put("muse_image", {"baseUrl": "not-a-url", "apiKey": "", "modelId": "muse-image-1.0"})
    assert bad.status_code == 422, bad.text
    detail = bad.json()["error"]
    assert detail["error_code"] == "MUSE_IMAGE_CONFIG_INVALID"
    assert "baseUrl" in detail["fields"]
    assert "apiKey" in detail["fields"]

    # Valid base URL but empty API key -> 422 on apiKey only.
    no_key = put("muse_image", {"baseUrl": "https://api.meta.ai/v1", "apiKey": "", "modelId": "muse-image-1.0"})
    assert no_key.status_code == 422, no_key.text
    assert "apiKey" in no_key.json()["error"]["fields"]
    assert "baseUrl" not in no_key.json()["error"]["fields"]

    # Valid configuration saves.
    good = put("muse_image", {"baseUrl": "https://api.meta.ai/v1", "apiKey": "sk-muse-valid-secret", "modelId": "muse-image-1.0"})
    assert good.status_code == 200, good.text

    # Masked key round-trip preserves the stored secret.
    masked = client.get(f"/api/v1/projects/{proj_id}/render-provider").json()["configs"]["muse_image"]["apiKey"]
    assert "••••" in masked
    again = put("muse_image", {"baseUrl": "https://api.meta.ai/v1", "apiKey": masked, "modelId": "muse-image-1.0"})
    assert again.status_code == 200, again.text
    conf = get_project_render_config(proj_id)
    assert conf is not None
    assert conf["api_key"] == "sk-muse-valid-secret"

    # Explicit legacy / unsupported active providers are rejected on new saves.
    legacy = client.put(
        f"/api/v1/projects/{proj_id}/render-provider",
        json={"activeProviderId": "9router", "applyToAllScenes": True, "configs": {}, "freePortals": []},
    )
    assert legacy.status_code == 422, legacy.text
    assert legacy.json()["error"]["error_code"] == "LEGACY_IMAGE_PROVIDER_REJECTED"

    unsupported = client.put(
        f"/api/v1/projects/{proj_id}/render-provider",
        json={"activeProviderId": "flux", "applyToAllScenes": True, "configs": {}, "freePortals": []},
    )
    assert unsupported.status_code == 422, unsupported.text
    assert unsupported.json()["error"]["error_code"] == "UNSUPPORTED_IMAGE_PROVIDER"


def test_resolve_mock_default_remapped_to_muse_image(client):
    """A stored mock active provider must not leak into Regen: non-explicit mock resolves to muse_image."""
    from backend.app.api.v1.render_settings import resolve_effective_render_provider

    proj_id = "test-mock-guard-proj"
    conn = get_db()
    conn.execute(
        """
        INSERT OR REPLACE INTO project_render_settings
        (project_id, active_provider_id, apply_to_all_scenes, provider_configs_json, free_portals_json, updated_at)
        VALUES (?, ?, ?, ?, ?, datetime('now'))
        """,
        (
            proj_id,
            "mock",
            1,
            json.dumps({
                "mock": {"baseUrl": "", "apiKey": "", "modelId": ""},
                "muse_image": {
                    "baseUrl": "https://api.meta.ai/v1",
                    "apiKey": encrypt_key("sk-muse-guard-secret"),
                    "modelId": "muse-image-1.0",
                },
            }),
            "[]",
        ),
    )
    conn.commit()
    conn.close()

    resolved = resolve_effective_render_provider(project_id=proj_id, requested_provider=None)
    assert resolved["provider_id"] == "muse_image"
    assert resolved["api_key"] == "sk-muse-guard-secret"
    assert resolved["model_id"] == "muse-image-1.0"
    assert resolved["use_universal_adapter"] is True

    # Explicit mock requests stay mock (internal testing path only).
    explicit = resolve_effective_render_provider(
        project_id=proj_id,
        requested_provider="mock",
        respect_request_provider=True,
    )
    assert explicit["provider_id"] == "mock"
