"""Contract tests for the Meta Model API (dev.meta.ai) Muse Image provider.

Covers routing to the OpenAI-compatible Muse endpoints, reference-image editing,
credential guards, and auth/transient failures (no silent cross-provider fallback).
"""

import asyncio
import base64
import json
from pathlib import Path

import pytest
from PIL import Image

from backend.app.infrastructure.universal_image_adapter import (
    UniversalImageAdapter,
    UniversalImageRequest,
    get_provider_2k_capability,
    supports_native_2k_upscale,
)


def _png_bytes(color: tuple[int, int, int] = (12, 34, 56)) -> bytes:
    import io

    buf = io.BytesIO()
    Image.new("RGB", (32, 32), color).save(buf, format="PNG")
    return buf.getvalue()


class _FakeResponse:
    def __init__(self, payload: dict, status_code: int = 200, text: str | None = None):
        self._payload = payload
        self.status_code = status_code
        self.text = text if text is not None else json.dumps(payload)

    def json(self) -> dict:
        return self._payload


class _FakeAsyncClient:
    """Minimal httpx.AsyncClient stand-in that records outbound calls."""

    calls: list[dict] = []
    response_status: int = 200
    response_text: str | None = None

    def __init__(self, *args, **kwargs):
        pass

    async def __aenter__(self):
        return self

    async def __aexit__(self, exc_type, exc, tb):
        return False

    async def post(self, url, headers=None, json=None):
        _FakeAsyncClient.calls.append({"url": url, "headers": headers, "json": json})
        payload = {
            "created": 0,
            "data": [{"b64_json": base64.b64encode(_png_bytes()).decode("utf-8")}],
            "output_format": "png",
        }
        return _FakeResponse(payload, _FakeAsyncClient.response_status, _FakeAsyncClient.response_text)

    async def get(self, url, headers=None):
        _FakeAsyncClient.calls.append({"url": url, "headers": headers, "json": None})
        return _FakeResponse({"data": [{"id": "muse-image-1.0"}]})


@pytest.fixture()
def adapter(tmp_path: Path) -> UniversalImageAdapter:
    _FakeAsyncClient.calls = []
    _FakeAsyncClient.response_status = 200
    _FakeAsyncClient.response_text = None
    return UniversalImageAdapter(
        storage_path=tmp_path / "previews",
        public_url_prefix="/api/v1/assets/previews",
    )


def _patch_client(monkeypatch):
    monkeypatch.setattr(
        "backend.app.infrastructure.universal_image_adapter.httpx.AsyncClient",
        _FakeAsyncClient,
    )


def test_capability_table_declares_reference_support_without_native_2k():
    cap = get_provider_2k_capability("meta-muse", model_id="muse-image-1.0")
    assert cap["image_reference"] is True
    assert cap["direct_http_api"] is True
    assert cap["native_2k"] is False

    ok, reason = supports_native_2k_upscale("meta-muse", model_id="muse-image-1.0")
    assert ok is False
    assert "native 2K" in reason

    cap_muse = get_provider_2k_capability("muse_image", model_id="muse-image-1.0")
    assert cap_muse["image_reference"] is True
    assert cap_muse["direct_http_api"] is True
    assert cap_muse["native_2k"] is False


def test_text_to_image_hits_muse_generations_endpoint(adapter, monkeypatch, tmp_path):
    _patch_client(monkeypatch)

    result = asyncio.run(
        adapter.generate_image(
            UniversalImageRequest(
                provider_id="meta-muse",
                model_id="muse-image-1.0",
                prompt="Cinematic portrait of a sea captain, 35mm, golden hour",
                aspect_ratio="16:9",
                api_key_override="MODEL_API_KEY_TEST",
            )
        )
    )

    assert len(_FakeAsyncClient.calls) == 1
    call = _FakeAsyncClient.calls[0]
    assert call["url"] == "https://api.meta.ai/v1/images/generations"
    assert call["headers"]["Authorization"] == "Bearer MODEL_API_KEY_TEST"
    assert call["json"]["model"] == "muse-image-1.0"
    assert call["json"]["n"] == 1
    assert call["json"]["response_format"] == "b64_json"
    assert "images" not in call["json"]
    assert call["json"]["size"] == "1024x576"

    assert result.provider_id == "muse_image"
    assert result.model_id == "muse-image-1.0"
    assert Path(result.local_path).exists()
    assert result.local_url.startswith("/api/v1/assets/previews/")


def test_reference_images_route_to_muse_edit_endpoint(adapter, monkeypatch, tmp_path):
    _patch_client(monkeypatch)

    ref_path = tmp_path / "character_dna.png"
    ref_path.write_bytes(_png_bytes((200, 120, 40)))

    asyncio.run(
        adapter.generate_image(
            UniversalImageRequest(
                provider_id="meta-muse",
                prompt="Same character, now standing in a rain-soaked alley",
                aspect_ratio="9:16",
                reference_image_paths=[str(ref_path)],
                api_key_override="MODEL_API_KEY_TEST",
            )
        )
    )

    call = _FakeAsyncClient.calls[0]
    assert call["url"] == "https://api.meta.ai/v1/images/edits"
    assert isinstance(call["json"]["images"], list)
    assert call["json"]["images"][0]["image_url"].startswith("data:image/")
    assert call["json"]["size"] == "576x1024"


def test_provider_alias_is_normalized_to_muse_image(adapter, monkeypatch):
    _patch_client(monkeypatch)

    result = asyncio.run(
        adapter.generate_image(
            UniversalImageRequest(
                provider_id="muse_image",
                prompt="Wide establishing shot of a desert temple",
                api_key_override="MODEL_API_KEY_TEST",
            )
        )
    )

    assert result.provider_id == "muse_image"
    assert result.model_id == "muse-image-1.0"
    assert _FakeAsyncClient.calls[0]["url"] == "https://api.meta.ai/v1/images/generations"


def test_missing_api_key_raises_without_network_call(adapter, monkeypatch):
    _patch_client(monkeypatch)
    monkeypatch.setattr(adapter.settings, "muse_image_api_key", "")
    monkeypatch.setattr(adapter.settings, "meta_api_key", "")

    with pytest.raises(ValueError, match="Meta Muse Image"):
        asyncio.run(
            adapter.generate_image(
                UniversalImageRequest(provider_id="muse_image", prompt="Anything")
            )
        )

    assert _FakeAsyncClient.calls == []


def test_auth_failure_surfaces_instead_of_falling_back(adapter, monkeypatch):
    _patch_client(monkeypatch)
    _FakeAsyncClient.response_status = 401
    _FakeAsyncClient.response_text = '{"error": {"message": "invalid api key"}}'

    with pytest.raises(RuntimeError) as excinfo:
        asyncio.run(
            adapter.generate_image(
                UniversalImageRequest(
                    provider_id="meta-muse",
                    prompt="Any prompt",
                    api_key_override="BAD_KEY",
                    enable_fallback=True,
                )
            )
        )

    assert "401" in str(excinfo.value)
    # Only the Muse call was attempted; no fallback request was issued.
    assert len(_FakeAsyncClient.calls) == 1
    assert "api.meta.ai" in _FakeAsyncClient.calls[0]["url"]


def test_missing_base_url_raises_without_network_call(adapter, monkeypatch):
    _patch_client(monkeypatch)
    monkeypatch.setattr(adapter.settings, "muse_image_base_url", "")
    monkeypatch.setattr(adapter.settings, "meta_api_base_url", "")

    with pytest.raises(ValueError, match="base_url"):
        asyncio.run(
            adapter.generate_image(
                UniversalImageRequest(
                    provider_id="muse_image",
                    prompt="Anything",
                    api_key_override="MODEL_API_KEY_TEST",
                )
            )
        )

    assert _FakeAsyncClient.calls == []


def test_transient_failure_does_not_fall_back(adapter, monkeypatch):
    _patch_client(monkeypatch)
    _FakeAsyncClient.response_status = 500
    _FakeAsyncClient.response_text = '{"error": {"message": "upstream temporary outage"}}'

    with pytest.raises(RuntimeError, match="500"):
        asyncio.run(
            adapter.generate_image(
                UniversalImageRequest(
                    provider_id="muse_image",
                    prompt="Any prompt",
                    api_key_override="MODEL_API_KEY_TEST",
                    enable_fallback=True,
                )
            )
        )

    # Exactly one Muse call; a transient failure must not silently
    # fall back to any other provider.
    assert len(_FakeAsyncClient.calls) == 1
    assert "api.meta.ai" in _FakeAsyncClient.calls[0]["url"]
