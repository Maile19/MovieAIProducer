"""Stable Diffusion 3.5 Large Image Generation Client.

Provides an async client adapter to interface with Hugging Face Space
(stabilityai-stable-diffusion-3-5-large.hf.space) via Gradio REST/SSE API,
with extensible provider architecture for future multi-provider fallbacks (Fal.ai, Together AI).
"""

from abc import ABC, abstractmethod
from dataclasses import dataclass, field
import hashlib
import json
from pathlib import Path
from typing import Any
import uuid

import httpx
import structlog

logger = structlog.get_logger(__name__)


class ImageGenerationError(Exception):
    """Base exception for visual generation errors."""
    pass


class ZeroGPUQuotaExceededError(ImageGenerationError):
    """Raised specifically when Hugging Face ZeroGPU quota is exhausted."""
    def __init__(self, message: str, details: dict[str, Any] | None = None):
        super().__init__(message)
        self.details = details or {}


class RateLimitExceededError(ImageGenerationError):
    """Raised when an AI provider's rate limit or quota is exceeded (HTTP 429)."""
    def __init__(
        self,
        message: str,
        provider: str = "unknown",
        model: str | None = None,
        retry_after: float | None = None,
        details: dict[str, Any] | None = None,
    ):
        super().__init__(message)
        self.provider = provider
        self.model = model
        self.retry_after = retry_after
        self.details = details or {}


@dataclass
class ImageGenerationRequest:
    prompt: str
    negative_prompt: str = ""
    seed: int = 0
    randomize_seed: bool = True
    width: int = 1024
    height: int = 1024
    guidance_scale: float = 4.5
    num_inference_steps: int = 28
    provider: str | None = None
    model: str | None = None
    enable_fallback: bool = True
    reference_image_paths: list[str] = field(default_factory=list)


@dataclass
class ImageGenerationResult:
    local_path: str
    local_url: str
    remote_url: str | None
    seed: int
    width: int
    height: int
    steps: int
    file_size_bytes: int
    mime_type: str
    sha256_checksum: str
    provider: str = "sd35_large_hf"
    model: str | None = None
    rate_limit_info: dict[str, Any] | None = None


class ImageGenerationProvider(ABC):
    """Abstract provider interface for multi-engine visual storyboard generation."""

    @abstractmethod
    async def generate(self, request: ImageGenerationRequest) -> ImageGenerationResult:
        """Generate an image from prompt and return local storage reference."""
        raise NotImplementedError


def clamp_sd35_dimensions(width: int, height: int) -> tuple[int, int]:
    """Snap width and height to SD 3.5 Large constraints:
    - Multiples of 64
    - Clamped strictly within [512, 1024]
    - Proportional scaling for both landscape and portrait (including 9:16)
    """
    if width <= 0 or height <= 0:
        return 1024, 1024

    gen_width = width
    gen_height = height

    if gen_width < 512 or gen_height < 512:
        if gen_width >= gen_height:
            # Landscape or Square
            aspect = gen_width / gen_height
            if abs(aspect - 16 / 9) < 0.03:
                # 16:9 standard: 1024x576
                gen_width, gen_height = 1024, 576
            elif aspect > 2.0:
                # 2.39:1 scope: 1024x512
                gen_width, gen_height = 1024, 512
            elif aspect == 1.0:
                gen_width, gen_height = 512, 512
            else:
                scale = 512.0 / gen_height
                scaled_w = gen_width * scale
                if scaled_w > 1024.0:
                    scaled_w = 1024.0
                    scaled_h = max(512.0, 1024.0 / aspect)
                else:
                    scaled_h = 512.0
                gen_width = int(round(scaled_w / 64.0) * 64)
                gen_height = int(round(scaled_h / 64.0) * 64)
        else:
            # Portrait (e.g. 9:16)
            inv_aspect = gen_height / gen_width
            if abs(inv_aspect - 16 / 9) < 0.03:
                # 9:16 vertical standard: 576x1024
                gen_width, gen_height = 576, 1024
            elif inv_aspect > 2.0:
                gen_width, gen_height = 512, 1024
            else:
                scale = 512.0 / gen_width
                scaled_h = gen_height * scale
                if scaled_h > 1024.0:
                    scaled_h = 1024.0
                    scaled_w = max(512.0, 1024.0 / inv_aspect)
                else:
                    scaled_w = 512.0
                gen_width = int(round(scaled_w / 64.0) * 64)
                gen_height = int(round(scaled_h / 64.0) * 64)

    # Strictly clamp both dimensions within [512, 1024] and ensure step of 64
    gen_width = max(512, min(1024, int(round(gen_width / 64.0) * 64)))
    gen_height = max(512, min(1024, int(round(gen_height / 64.0) * 64)))
    return gen_width, gen_height


MUSE_IMAGE_ALIASES = frozenset(
    {
        "muse_image",
        "muse-image",
        "meta-muse",
        "meta_muse",
        "muse-image-1.0",
        "meta-muse-image",
        "dev-meta",
        "meta-ai",
    }
)


def resolve_provider_name(name: str | None) -> str | None:
    """Normalize provider aliases to canonical image provider names.

    Strict image scope: only ``google_flow``, ``muse_image``, and the
    internal ``mock`` provider are active. Legacy names such as
    Legacy provider names are returned unchanged so callers can reject
    them explicitly instead of silently routing to them.
    """
    if not name:
        return None
    n = name.lower().strip()
    if n in MUSE_IMAGE_ALIASES:
        return "muse_image"
    if n in ("google_flow", "google-flow", "googleflow"):
        return "google_flow"
    if n in ("mock", "offline", "local"):
        return "mock"
    if n in ("router", "dynamic", "auto"):
        return None
    return n


class SD35HuggingFaceProvider(ImageGenerationProvider):
    """Client for stabilityai/stable-diffusion-3.5-large hosted on Hugging Face Spaces."""

    def __init__(
        self,
        space_url: str = "https://stabilityai-stable-diffusion-3-5-large.hf.space",
        token: str = "",
        default_steps: int = 28,
        storage_path: Path = Path("./data/assets/previews"),
        public_url_prefix: str = "/api/v1/assets/previews",
        timeout_seconds: float = 180.0,
    ):
        self.space_url = space_url.rstrip("/")
        self.token = token.strip() if token else ""
        self.default_steps = default_steps
        self.storage_path = storage_path
        self.public_url_prefix = public_url_prefix.rstrip("/")
        self.timeout_seconds = timeout_seconds

    def _get_headers(self) -> dict[str, str]:
        headers = {
            "Content-Type": "application/json",
            "User-Agent": "MovieAIProducer/1.0",
        }
        if self.token:
            headers["Authorization"] = f"Bearer {self.token}"
        return headers

    async def generate(self, request: ImageGenerationRequest) -> ImageGenerationResult:
        self.storage_path.mkdir(parents=True, exist_ok=True)
        headers = self._get_headers()

        steps = request.num_inference_steps if request.num_inference_steps > 0 else self.default_steps
        gen_width, gen_height = clamp_sd35_dimensions(request.width, request.height)

        # Payload structure according to /gradio_api/info
        payload = {
            "data": [
                request.prompt,
                request.negative_prompt,
                request.seed,
                request.randomize_seed,
                gen_width,
                gen_height,
                request.guidance_scale,
                steps,
            ]
        }

        call_url = f"{self.space_url}/gradio_api/call/infer"
        logger.info("sd35_initiating_call", prompt=request.prompt[:60], steps=steps, width=gen_width, height=gen_height, space_url=self.space_url)

        async with httpx.AsyncClient(timeout=httpx.Timeout(self.timeout_seconds)) as client:
            try:
                res = await client.post(call_url, headers=headers, json=payload)
            except Exception as e:
                logger.error("sd35_connection_failed", error=str(e), url=call_url)
                raise ImageGenerationError(f"Failed to connect to Hugging Face Space: {str(e)}") from e

            if res.status_code != 200:
                text_err = res.text[:300]
                logger.error("sd35_call_rejected", status_code=res.status_code, body=text_err)
                if "quota" in text_err.lower() or res.status_code == 429:
                    raise ZeroGPUQuotaExceededError(
                        f"ZeroGPU quota exceeded on Hugging Face: {text_err}"
                    )
                raise ImageGenerationError(f"Hugging Face Space rejected request ({res.status_code}): {text_err}")

            try:
                event_data = res.json()
                event_id = event_data.get("event_id")
            except Exception:
                raise ImageGenerationError(f"Invalid JSON response from Hugging Face Space: {res.text[:200]}")

            if not event_id:
                raise ImageGenerationError(f"No event_id returned by Hugging Face Space: {res.text[:200]}")

            # Now stream SSE from /gradio_api/call/infer/{event_id}
            poll_url = f"{self.space_url}/gradio_api/call/infer/{event_id}"
            logger.info("sd35_polling_sse", event_id=event_id)

            try:
                async with client.stream("GET", poll_url, headers=headers) as stream_resp:
                    if stream_resp.status_code != 200:
                        err_body = (await stream_resp.aread()).decode("utf-8", errors="ignore")[:300]
                        if "quota" in err_body.lower() or stream_resp.status_code == 429:
                            raise ZeroGPUQuotaExceededError(f"ZeroGPU quota exceeded: {err_body}")
                        raise ImageGenerationError(f"Failed to stream SSE ({stream_resp.status_code}): {err_body}")

                    current_event = None
                    async for raw_line in stream_resp.aiter_lines():
                        line = raw_line.strip()
                        if not line:
                            continue

                        if line.startswith("event:"):
                            current_event = line[6:].strip()
                            continue

                        if line.startswith("data:"):
                            data_str = line[5:].strip()
                            if current_event == "error":
                                self._handle_error_event(data_str)

                            elif current_event == "complete":
                                return await self._handle_complete_event(
                                    data_str,
                                    client=client,
                                    headers=headers,
                                    request=request,
                                    steps=steps,
                                )

                    # If stream ended without complete event:
                    raise ImageGenerationError("Hugging Face Space SSE stream ended unexpectedly without complete result.")
            except (ImageGenerationError, ZeroGPUQuotaExceededError):
                raise
            except Exception as e:
                logger.error("sd35_sse_stream_exception", error=str(e))
                raise ImageGenerationError(f"Error during SSE streaming from Hugging Face: {str(e)}") from e

    def _handle_error_event(self, data_str: str) -> None:
        try:
            err_obj = json.loads(data_str)
        except Exception:
            err_obj = {"error": data_str}

        err_msg = ""
        if isinstance(err_obj, dict):
            err_msg = err_obj.get("error") or err_obj.get("title") or json.dumps(err_obj)
        else:
            err_msg = str(err_obj)

        logger.error("sd35_sse_error_received", error_msg=err_msg)
        if "zerogpu quota" in err_msg.lower() or "quota" in err_msg.lower():
            raise ZeroGPUQuotaExceededError(
                f"ZeroGPU Quota Terlampaui: {err_msg}. Masukkan HF_TOKEN valid (atau akun Hugging Face PRO) di konfigurasi backend.",
                details=err_obj if isinstance(err_obj, dict) else {},
            )
        raise ImageGenerationError(f"Hugging Face SD 3.5 Generation Error: {err_msg}")

    async def _handle_complete_event(
        self,
        data_str: str,
        client: httpx.AsyncClient,
        headers: dict[str, str],
        request: ImageGenerationRequest,
        steps: int,
    ) -> ImageGenerationResult:
        try:
            complete_data = json.loads(data_str)
        except Exception as e:
            raise ImageGenerationError(f"Failed to parse complete event data: {data_str[:200]}") from e

        # Gradio complete data: [ImageData, seed]
        image_info: dict[str, Any] = {}
        used_seed: int = request.seed
        if isinstance(complete_data, list) and len(complete_data) > 0:
            image_info = complete_data[0] or {}
            if len(complete_data) > 1 and isinstance(complete_data[1], (int, float)):
                used_seed = int(complete_data[1])
        elif isinstance(complete_data, dict):
            image_info = complete_data

        remote_url = image_info.get("url")
        remote_path = image_info.get("path")

        download_url = remote_url
        if not download_url:
            if remote_path:
                download_url = f"{self.space_url}/gradio_api/file={remote_path}"
            else:
                raise ImageGenerationError("No image URL or path returned in complete event.")

        if not download_url.startswith("http"):
            download_url = f"{self.space_url}/{download_url.lstrip('/')}"

        logger.info("sd35_downloading_image", url=download_url)
        img_res = await client.get(download_url, headers=headers)
        if img_res.status_code != 200:
            raise ImageGenerationError(
                f"Failed to download generated image from {download_url} ({img_res.status_code})"
            )

        image_bytes = img_res.content
        file_size = len(image_bytes)
        sha256 = hashlib.sha256(image_bytes).hexdigest()

        mime_type = image_info.get("mime_type") or img_res.headers.get("content-type") or "image/webp"
        ext = "webp"
        if "png" in mime_type:
            ext = "png"
        elif "jpeg" in mime_type or "jpg" in mime_type:
            ext = "jpg"

        file_id = f"sd35_{uuid.uuid4().hex[:12]}_{sha256[:8]}.{ext}"
        target_path = self.storage_path / file_id
        target_path.write_bytes(image_bytes)

        local_url = f"{self.public_url_prefix}/{file_id}"
        logger.info("sd35_saved_locally", local_path=str(target_path), local_url=local_url, size=file_size)

        gen_width, gen_height = clamp_sd35_dimensions(request.width, request.height)
        return ImageGenerationResult(
            local_path=str(target_path),
            local_url=local_url,
            remote_url=download_url,
            seed=used_seed,
            width=gen_width,
            height=gen_height,
            steps=steps,
            file_size_bytes=file_size,
            mime_type=mime_type,
            sha256_checksum=sha256,
            provider="sd35_large_hf",
        )


class MuseImageProvider(ImageGenerationProvider):
    """Client for the Muse Image OpenAI-compatible ``/images/generations`` API.

    Used on the synchronous preview path when no per-project DB render
    config exists. When a DB config exists, callers route through
    ``UniversalImageAdapter._generate_meta_muse`` instead, which also
    supports reference-image editing via ``/images/edits``. This sync
    provider handles text-to-image only and fails loudly when its
    ``base_url`` or ``api_key`` (Settings ``muse_image_*`` / legacy
    ``meta_api_*``) is missing or invalid — it never falls back to
    another provider.
    """

    def __init__(
        self,
        base_url: str = "",
        api_key: str = "",
        default_model: str = "muse-image-1.0",
        storage_path: Path = Path("./data/assets/previews"),
        public_url_prefix: str = "/api/v1/assets/previews",
        timeout_seconds: float = 60.0,
    ):
        self.base_url = (base_url or "").strip().rstrip("/")
        self.api_key = api_key.strip() if api_key else ""
        self.default_model = (default_model or "muse-image-1.0").strip()
        self.storage_path = storage_path
        self.public_url_prefix = public_url_prefix.rstrip("/")
        self.timeout_seconds = timeout_seconds

    def _get_headers(self) -> dict[str, str]:
        return {
            "Content-Type": "application/json",
            "Authorization": f"Bearer {self.api_key}",
            "User-Agent": "MovieAIProducer-MuseImage/1.0",
        }

    def _assert_configured(self) -> None:
        if not self.base_url:
            raise ImageGenerationError(
                "Muse Image base_url belum dikonfigurasi. Isi muse_image_base_url "
                "di Settings (mis. https://api.meta.ai/v1) atau pilih google_flow."
            )
        if not (
            self.base_url.startswith("http://") or self.base_url.startswith("https://")
        ):
            raise ImageGenerationError(
                f"Muse Image base_url tidak valid: '{self.base_url}'. "
                "Gunakan URL http/https yang mengarah ke base API /v1."
            )
        if not self.api_key:
            raise ImageGenerationError(
                "Muse Image API key belum dikonfigurasi. Isi muse_image_api_key "
                "di Settings atau pilih google_flow."
            )

    @staticmethod
    def _raster_mime(raw: bytes) -> str | None:
        if raw.startswith(b"\x89PNG\r\n\x1a\n"):
            return "image/png"
        if raw.startswith(b"\xff\xd8\xff"):
            return "image/jpeg"
        if raw.startswith(b"RIFF") and len(raw) >= 12 and raw[8:12] == b"WEBP":
            return "image/webp"
        return None

    async def generate(self, request: ImageGenerationRequest) -> ImageGenerationResult:
        import base64

        self._assert_configured()
        self.storage_path.mkdir(parents=True, exist_ok=True)
        if request.reference_image_paths:
            logger.warning(
                "muse_image_sync_reference_ignored",
                reference_count=len(request.reference_image_paths),
                detail="Sync Muse path is text-to-image only; reference edits run via UniversalImageAdapter.",
            )

        model_id = (request.model or "").strip() or self.default_model
        call_url = f"{self.base_url}/images/generations"
        payload: dict[str, Any] = {
            "model": model_id,
            "prompt": request.prompt,
            "n": 1,
            "size": f"{request.width}x{request.height}",
            "response_format": "b64_json",
        }
        if request.negative_prompt:
            payload["negative_prompt"] = request.negative_prompt
        if request.seed:
            payload["seed"] = request.seed

        logger.info("muse_image_attempting", model=model_id, prompt=request.prompt[:60])
        async with httpx.AsyncClient(timeout=httpx.Timeout(self.timeout_seconds)) as client:
            try:
                res = await client.post(call_url, headers=self._get_headers(), json=payload)
            except Exception as net_err:
                logger.warning("muse_image_connection_error", model=model_id, error=str(net_err))
                raise ImageGenerationError(
                    f"Muse Image connection failed for model '{model_id}': {net_err}"
                ) from net_err

            if res.status_code in (401, 403):
                raise ImageGenerationError(
                    f"Muse Image auth failed ({res.status_code}): {res.text[:200]}"
                )
            if res.status_code == 429 or "quota" in res.text.lower() or "rate limit" in res.text.lower():
                raise RateLimitExceededError(
                    f"Muse Image rate limit/quota exceeded for model '{model_id}': {res.text[:200]}",
                    provider="muse_image",
                    model=model_id,
                    details={"status_code": res.status_code, "error": res.text[:200]},
                )
            if res.status_code != 200:
                raise ImageGenerationError(
                    f"Muse Image rejected request with model '{model_id}' ({res.status_code}): {res.text[:200]}"
                )

            try:
                data = res.json()
            except Exception as json_err:
                raise ImageGenerationError(
                    f"Failed to parse Muse Image JSON: {res.text[:200]}"
                ) from json_err

            items = data.get("data") if isinstance(data, dict) else None
            if not items or not isinstance(items, list) or len(items) == 0:
                raise ImageGenerationError(f"No image data returned from Muse Image: {res.text[:200]}")

            first_item = items[0]
            b64 = first_item.get("b64_json") if isinstance(first_item, dict) else None
            remote_url = first_item.get("url") if isinstance(first_item, dict) else None

            raw_image_bytes: bytes | None = None
            mime_type = "image/png"
            if b64 and str(b64).strip():
                try:
                    decoded_bytes = base64.b64decode(b64)
                except Exception as b64_err:
                    raise ImageGenerationError(f"Failed to decode Muse Image base64: {b64_err}") from b64_err
                detected = self._raster_mime(decoded_bytes)
                if detected is None:
                    raise ImageGenerationError(f"Model '{model_id}' returned non-raster binary data.")
                mime_type = detected
                raw_image_bytes = decoded_bytes
            elif remote_url and str(remote_url).startswith("http"):
                try:
                    img_res = await client.get(remote_url)
                except Exception as dl_err:
                    raise ImageGenerationError(
                        f"Failed to download image from {remote_url}: {dl_err}"
                    ) from dl_err
                if img_res.status_code != 200:
                    raise ImageGenerationError(
                        f"Failed to fetch remote image from {remote_url}: HTTP {img_res.status_code}"
                    )
                detected = self._raster_mime(img_res.content)
                if detected is None:
                    raise ImageGenerationError(
                        f"Downloaded asset from '{model_id}' is not a valid raster image."
                    )
                mime_type = detected
                raw_image_bytes = img_res.content
            else:
                raise ImageGenerationError(
                    f"Model '{model_id}' did not return binary image data (b64_json or url)."
                )

        sha256 = hashlib.sha256(raw_image_bytes).hexdigest()
        file_size = len(raw_image_bytes)
        ext = "png" if "png" in mime_type else "webp" if "webp" in mime_type else "jpg" if "jpeg" in mime_type else "png"
        file_id = f"muse_image_{uuid.uuid4().hex[:12]}_{sha256[:8]}.{ext}"
        target_path = self.storage_path / file_id
        target_path.write_bytes(raw_image_bytes)

        local_url = f"{self.public_url_prefix}/{file_id}"
        logger.info("muse_image_generated", model=model_id, local_path=str(target_path), size=file_size)

        return ImageGenerationResult(
            local_path=str(target_path),
            local_url=local_url,
            remote_url=None,
            seed=request.seed,
            width=request.width,
            height=request.height,
            steps=request.num_inference_steps,
            file_size_bytes=file_size,
            mime_type=mime_type,
            sha256_checksum=sha256,
            provider="muse_image",
            model=model_id,
            rate_limit_info=None,
        )

class MockImageProvider(ImageGenerationProvider):
    """Deterministic local mock provider for tests, CI, and zero-downtime offline fallback."""

    def __init__(
        self,
        storage_path: Path = Path("./data/assets/previews"),
        public_url_prefix: str = "/api/v1/assets/previews",
    ):
        self.storage_path = storage_path
        self.public_url_prefix = public_url_prefix.rstrip("/")

    async def generate(self, request: ImageGenerationRequest) -> ImageGenerationResult:
        self.storage_path.mkdir(parents=True, exist_ok=True)
        # Valid small WebP byte stream
        mock_bytes = b"RIFF\x1a\x00\x00\x00WEBPVP8 \x0e\x00\x00\x00\xb0\x01\x00\x9d\x01*\x01\x00\x01\x00\x00\x01\x08\x00\x00\x00"
        sha256 = hashlib.sha256(mock_bytes).hexdigest()
        file_id = f"mock_{uuid.uuid4().hex[:12]}_{sha256[:8]}.webp"
        target_path = self.storage_path / file_id
        target_path.write_bytes(mock_bytes)
        local_url = f"{self.public_url_prefix}/{file_id}"

        return ImageGenerationResult(
            local_path=str(target_path),
            local_url=local_url,
            remote_url=None,
            seed=request.seed,
            width=request.width,
            height=request.height,
            steps=request.num_inference_steps,
            file_size_bytes=len(mock_bytes),
            mime_type="image/webp",
            sha256_checksum=sha256,
            provider="mock",
            model="mock_local_engine",
        )


class DynamicImageProviderRouter(ImageGenerationProvider):
    """Strict-scope router: executes exactly one approved provider.

    Approved synchronous providers are ``muse_image`` and the internal
    ``mock``. ``google_flow`` is executed asynchronously through the
    Google Flow worker queue at the API layer, so reaching this router
    with ``google_flow`` is a structured error. There is deliberately
    no cross-provider fallback: a failed primary provider surfaces its
    error instead of silently generating through another provider.
    """

    def __init__(
        self,
        providers: dict[str, ImageGenerationProvider],
        default_provider: str = "google_flow",
        fallback_chain: list[str] | None = None,
    ):
        self.providers = providers
        self.default_provider = default_provider
        # Accepted for signature compatibility; strict scope disables
        # cross-provider fallback regardless of this value.
        self.fallback_chain = fallback_chain or []

    async def generate(self, request: ImageGenerationRequest) -> ImageGenerationResult:
        req_provider_raw = request.provider or self.default_provider
        req_provider = resolve_provider_name(req_provider_raw) or (
            req_provider_raw.lower().strip() if req_provider_raw else self.default_provider
        )

        if req_provider == "google_flow":
            raise ImageGenerationError(
                "Google Flow tidak dijalankan pada jalur sinkron. Kirim job melalui "
                "antrean worker Google Flow (POST /api/flow/images/generate) "
                "atau pilih muse_image di Settings."
            )

        provider = self.providers.get(req_provider) if req_provider else None
        if provider is None:
            raise ImageGenerationError(
                f"Provider gambar '{req_provider_raw}' tidak didukung. "
                "Gunakan google_flow atau muse_image."
            )

        logger.info("router_executing_provider", provider=req_provider, prompt=request.prompt[:50])
        return await provider.generate(request)


def get_image_provider(
    provider_type: str | None = None,
    space_url: str | None = None,
    token: str | None = None,
    default_steps: int | None = None,
    storage_path: Path | None = None,
    public_url_prefix: str | None = None,
) -> ImageGenerationProvider:
    """Factory creating the strict-scope image provider (muse_image/mock/router).

    ``space_url``, ``token``, and ``default_steps`` are accepted for
    backwards-compatible call sites but no longer select a provider:
    SD3.5 and every other legacy cloud provider were removed from the
    active image path.
    """
    from backend.app.core.config import get_settings

    settings = get_settings()
    effective_storage = storage_path or settings.effective_preview_storage_path
    effective_prefix = public_url_prefix or "/api/v1/assets/previews"

    muse_provider = MuseImageProvider(
        base_url=settings.effective_muse_image_base_url,
        api_key=settings.effective_muse_image_api_key,
        default_model=settings.meta_default_model or "muse-image-1.0",
        storage_path=effective_storage,
        public_url_prefix=effective_prefix,
        timeout_seconds=settings.muse_image_timeout_seconds,
    )

    mock_provider = MockImageProvider(
        storage_path=effective_storage,
        public_url_prefix=effective_prefix,
    )

    router = DynamicImageProviderRouter(
        providers={
            "muse_image": muse_provider,
            "mock": mock_provider,
        },
        default_provider=settings.image_provider,
        fallback_chain=settings.fallback_chain_list,
    )

    if provider_type:
        pt = resolve_provider_name(provider_type) or provider_type.lower().strip()
        if pt == "muse_image":
            return muse_provider
        elif pt == "mock":
            return mock_provider
        elif pt in ("google_flow", "router", "dynamic", "auto"):
            return router
        raise ImageGenerationError(
            f"Provider gambar '{provider_type}' tidak didukung. "
            "Gunakan google_flow atau muse_image."
        )

    return router
