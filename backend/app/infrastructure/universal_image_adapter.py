import base64
from datetime import datetime, timezone
import hashlib
import io
from pathlib import Path
from typing import Any, List, Optional
import uuid

import httpx
from PIL import Image
from pydantic import BaseModel, Field
import structlog

from backend.app.core.config import get_settings
from backend.app.domain.character_prompt_compiler import (
    fold_negative_bans_into_positive,
    resolve_provider_dimensions,
)

logger = structlog.get_logger(__name__)


class UniversalImageRequest(BaseModel):
    provider_id: str = "muse_image"
    model_id: Optional[str] = None
    prompt: str
    negative_prompt: Optional[str] = None
    aspect_ratio: str = "16:9"  # 16:9, 1:1, 9:16
    width: Optional[int] = None
    height: Optional[int] = None
    seed: Optional[int] = None
    reference_image_paths: Optional[List[str]] = None
    strength: Optional[float] = None
    filename_suffix: Optional[str] = None
    style_code: Optional[str] = None
    enable_fallback: bool = True
    base_url_override: Optional[str] = None
    api_key_override: Optional[str] = None


class UniversalImageResult(BaseModel):
    status: str = "completed"
    local_path: str
    local_url: str
    remote_url: Optional[str] = None
    provider_id: str
    model_id: str
    width: int
    height: int
    is_2k: bool = False
    seed: Optional[int] = None
    fallback_used: bool = False
    fallback_reason: Optional[str] = None
    mime_type: str = "image/webp"
    created_at: str = Field(default_factory=lambda: datetime.now(timezone.utc).isoformat())


# Auditable provider capability table grounded in actual adapter protocol implementations
PROVIDER_2K_CAPABILITIES: dict[str, dict[str, Any]] = {
    "google-flow": {
        "native_2k": False,
        "image_reference": True,
        "separate_negative": False,
        "direct_http_api": False,
        "notes": "Playwright worker (flow_image_worker.py) uploads reference & downloads =s0 without explicit 2K API control.",
    },
    "google_flow": {
        "native_2k": False,
        "image_reference": True,
        "separate_negative": False,
        "direct_http_api": False,
        "notes": "Alias for google-flow.",
    },
    "meta-muse": {
        "native_2k": False,
        "image_reference": True,
        "separate_negative": False,
        "direct_http_api": True,
        "notes": (
            "Meta Model API (dev.meta.ai) muse-image-1.0: /images/generations & JSON /images/edits "
            "accept reference images; size only selects aspect ratio, generator owns resolution."
        ),
    },
    "muse_image": {
        "native_2k": False,
        "image_reference": True,
        "separate_negative": False,
        "direct_http_api": True,
        "notes": "Canonical id for meta-muse (Muse Image).",
    },
}

AUTO_ROUTE_2K_PRIORITY: tuple[str, ...] = ()


def get_provider_2k_capability(
    provider_id: Optional[str],
    model_id: Optional[str] = None,
) -> dict[str, Any]:
    """Return actual 2K + image_reference capabilities for the given provider/model."""
    norm = (provider_id or "").strip().lower()
    if norm in ("google_flow", "googleflow"):
        norm = "google-flow"
    elif norm in ("meta-muse", "meta-muse-image", "muse-image", "muse-image-1.0", "dev-meta", "meta-ai", "muse_image"):
        norm = "muse_image"

    return dict(
        PROVIDER_2K_CAPABILITIES.get(
            norm,
            {
                "native_2k": False,
                "image_reference": False,
                "separate_negative": True,
                "direct_http_api": True,
                "notes": "Provider lacks verified native 2K + image_reference support in adapter.",
            },
        )
    )

def supports_native_2k_upscale(
    provider_id: Optional[str],
    model_id: Optional[str] = None,
) -> tuple[bool, str]:
    """Check whether provider/model supports direct HTTP native 2K + image_reference upscale."""
    cap = get_provider_2k_capability(provider_id, model_id=model_id)
    if cap["native_2k"] and cap["image_reference"] and cap["direct_http_api"]:
        return True, cap["notes"]
    missing = []
    if not cap["direct_http_api"]:
        missing.append("direct HTTP 2K API")
    if not cap["native_2k"]:
        missing.append("native 2K resolution (>=1920px)")
    if not cap["image_reference"]:
        missing.append("image_reference refinement input")
    return False, f"{provider_id or 'unknown'} does not support {', '.join(missing)}. ({cap['notes']})"


def validate_2k_provider_config(
    provider_id: Optional[str],
    base_url: Optional[str],
    model_id: Optional[str] = None,
    api_key: Optional[str] = None,
) -> tuple[bool, str]:
    """Verify both adapter 2K capability and configured endpoint/credential compatibility."""
    supported, reason = supports_native_2k_upscale(provider_id, model_id=model_id)
    if not supported:
        return False, reason
    if not (api_key or "").strip():
        return False, f"API key untuk provider '{provider_id}' belum dikonfigurasi."
    return True, reason

def _resolve_dimensions(
    aspect_ratio: str,
    width: Optional[int],
    height: Optional[int],
    provider_id: Optional[str] = None,
) -> tuple[int, int]:
    ar = (aspect_ratio or "16:9").strip()
    if width and height:
        w, h = width, height
    elif ar == "1:1":
        w, h = 1024, 1024
    elif ar == "9:16":
        w, h = 576, 1024
    else:  # 16:9 default
        w, h = 1024, 576

    if provider_id:
        return resolve_provider_dimensions(provider_id, w, h, ar)
    return w, h


def _detect_raster_mime(raw: bytes, fallback_suffix: str = ".png") -> str:
    if raw.startswith(b"\xff\xd8\xff"):
        return "image/jpeg"
    if raw.startswith(b"RIFF") and len(raw) >= 12 and raw[8:12] == b"WEBP":
        return "image/webp"
    if raw.startswith(b"\x89PNG\r\n\x1a\n"):
        return "image/png"
    suf = fallback_suffix.lower()
    if suf in (".jpg", ".jpeg"):
        return "image/jpeg"
    if suf == ".webp":
        return "image/webp"
    return "image/png"


def _prepare_reference_bytes(
    ref_path: str,
    max_bytes: int = 1_500_000,
    max_dim: int = 1280,
) -> Optional[tuple[bytes, str, str]]:
    """Load reference image bytes, safely downscaling/compressing oversized 2K files without altering disk originals."""
    if not ref_path:
        return None
    p = Path(ref_path)
    if not (p.exists() and p.is_file() and p.stat().st_size > 0):
        return None
    raw = p.read_bytes()
    mime = _detect_raster_mime(raw, p.suffix)
    if len(raw) <= max_bytes:
        return raw, mime, p.name

    try:
        with Image.open(io.BytesIO(raw)) as img:
            rgb_img = img.convert("RGB")
            orig_w, orig_h = rgb_img.size
            if max(orig_w, orig_h) > max_dim:
                scale = max_dim / float(max(orig_w, orig_h))
                new_w = max(1, int(orig_w * scale))
                new_h = max(1, int(orig_h * scale))
                rgb_img = rgb_img.resize((new_w, new_h), Image.Resampling.LANCZOS)

            for quality in (92, 85, 76):
                buf = io.BytesIO()
                rgb_img.save(buf, format="JPEG", quality=quality, optimize=True)
                compressed = buf.getvalue()
                if len(compressed) <= max_bytes or quality == 76:
                    return compressed, "image/jpeg", f"{p.stem}.jpg"
    except Exception as exc:
        logger.warning("reference_image_compress_failed", path=str(p), error=str(exc))

    return raw, mime, p.name




def _inspect_image_dimensions(raw_bytes: bytes, fallback_w: int, fallback_h: int) -> tuple[int, int]:
    """Read real pixel dimensions via Pillow without resampling."""
    try:
        with Image.open(io.BytesIO(raw_bytes)) as img:
            return img.size
    except Exception:
        return fallback_w, fallback_h


def _save_raw_image(
    raw_bytes: bytes,
    provider_id: str,
    storage_path: Path,
    public_prefix: str,
    filename_suffix: Optional[str] = None,
    fallback_width: int = 0,
    fallback_height: int = 0,
) -> tuple[str, str, str, int, int]:
    storage_path.mkdir(parents=True, exist_ok=True)
    mime_type = "image/webp"
    ext = "webp"

    if raw_bytes.startswith(b"\x89PNG\r\n\x1a\n"):
        mime_type = "image/png"
        ext = "png"
    elif raw_bytes.startswith(b"\xff\xd8\xff"):
        mime_type = "image/jpeg"
        ext = "jpg"
    elif raw_bytes.startswith(b"RIFF") and len(raw_bytes) >= 12 and raw_bytes[8:12] == b"WEBP":
        mime_type = "image/webp"
        ext = "webp"

    out_bytes = raw_bytes
    if filename_suffix:
        ext = "png"
        mime_type = "image/png"
        if not raw_bytes.startswith(b"\x89PNG\r\n\x1a\n"):
            try:
                with Image.open(io.BytesIO(raw_bytes)) as img:
                    buf = io.BytesIO()
                    img.convert("RGB").save(buf, format="PNG")
                    out_bytes = buf.getvalue()
            except Exception:
                pass

    actual_w, actual_h = _inspect_image_dimensions(out_bytes, fallback_width, fallback_height)
    sha = hashlib.sha256(out_bytes).hexdigest()[:8]
    suffix_part = filename_suffix or ""
    filename = f"{provider_id}_{uuid.uuid4().hex[:8]}_{sha}{suffix_part}.{ext}"
    target_path = storage_path / filename
    target_path.write_bytes(out_bytes)

    local_url = f"{public_prefix.rstrip('/')}/{filename}"
    return str(target_path), local_url, mime_type, actual_w, actual_h






class UniversalImageAdapter:
    """Strict-scope image adapter: Muse Image only (Google Flow runs via its worker queue)."""

    def __init__(
        self,
        storage_path: Optional[Path] = None,
        public_url_prefix: Optional[str] = None,
        timeout_seconds: float = 120.0,
    ):
        settings = get_settings()
        self.storage_path = storage_path or settings.effective_preview_storage_path
        self.public_url_prefix = public_url_prefix or "/api/v1/assets/previews"
        self.timeout_seconds = timeout_seconds
        self.settings = settings

    async def ping_connection(
        self,
        provider_id: str,
        base_url: str,
        api_key: str,
        model_id: Optional[str] = None,
    ) -> dict[str, Any]:
        """Perform lightweight health check / ping to verify API credentials and connectivity."""
        clean_url = (base_url or "").rstrip("/")
        clean_key = (api_key or "").strip()
        norm = (provider_id or "").strip().lower()

        if norm in ("google-flow", "google_flow", "googleflow"):
            from backend.app.core.proxy_health import check_socks5_health

            health = check_socks5_health()
            if health.get("healthy"):
                return {"ok": True, "message": f"\u2713 Google Flow: {health.get('detail', 'SOCKS5 Android proxy tunnel is ONLINE')}"}
            return {"ok": False, "message": health.get("detail") or "Google Flow SOCKS5 proxy is OFFLINE"}

        if norm in ("meta-muse", "meta-muse-image", "muse-image", "muse-image-1.0", "dev-meta", "meta-ai", "muse_image"):
            probe_base = clean_url or (getattr(self.settings, "effective_muse_image_base_url", "") or "")
            if not probe_base:
                return {"ok": False, "message": "Muse Image base_url belum dikonfigurasi di Settings."}
            if not clean_key:
                clean_key = getattr(self.settings, "effective_muse_image_api_key", "") or ""
            probe_url = f"{probe_base}/models"
            headers = {"Authorization": f"Bearer {clean_key}"} if clean_key else {}
            try:
                async with httpx.AsyncClient(timeout=httpx.Timeout(15.0)) as client:
                    res = await client.get(probe_url, headers=headers)
            except Exception as exc:
                return {"ok": False, "message": f"Connection failed: {exc}"}
            if res.status_code == 200:
                return {"ok": True, "message": "\u2713 Muse Image: Model API key verified (200 OK)"}
            if res.status_code in (401, 403):
                return {"ok": False, "message": f"Muse Image auth error ({res.status_code}): Invalid API Key"}
            if res.status_code in (404, 405):
                return {"ok": True, "message": f"\u2713 Muse Image: Endpoint reachable ({probe_url})"}
            return {"ok": False, "message": f"HTTP {res.status_code}: {res.text[:120]}"}

        return {
            "ok": False,
            "message": f"Provider gambar '{provider_id}' tidak didukung. Gunakan google_flow atau muse_image.",
        }

    @staticmethod
    def _is_non_retryable_provider_error(exc: Exception) -> bool:
        """Return True for config/auth/billing errors that should surface directly without masking via fallback."""
        if isinstance(exc, ValueError):
            return True
        msg = str(exc).lower()
        return any(
            marker in msg
            for marker in (
                "api key is required",
                "endpoint misconfigured",
                "aliyuncs.com",
                "(401)",
                "(403)",
                "invalid_api_key",
                "accessdenied",
                "unpurchased",
                "no credits remaining",
                "insufficient_quota",
                "billing",
            )
        )

    async def generate_image(self, request: UniversalImageRequest) -> UniversalImageResult:
        """Route generation under the strict two-provider image scope.

        Only ``muse_image`` executes synchronously here. ``google_flow``
        runs through its Playwright worker queue at the API layer, so a
        sync call with ``google_flow`` fails with a clear structured
        error. There is deliberately no cross-provider fallback.
        """
        provider_id = (request.provider_id or "muse_image").strip().lower()
        if provider_id in ("google_flow", "googleflow"):
            provider_id = "google-flow"
        elif provider_id in (
            "meta-muse",
            "meta-muse-image",
            "muse-image",
            "muse-image-1.0",
            "dev-meta",
            "meta-ai",
            "muse_image",
        ):
            provider_id = "muse_image"

        width, height = _resolve_dimensions(
            request.aspect_ratio, request.width, request.height, provider_id=provider_id
        )

        if provider_id == "muse_image":
            return await self._generate_meta_muse(request, width, height)

        if provider_id == "google-flow":
            raise RuntimeError(
                "Google Flow tidak dijalankan lewat adapter sinkron. Gunakan antrean "
                "worker Google Flow (POST /api/flow/images/generate) atau pilih "
                "muse_image di Settings."
            )

        raise ValueError(
            f"Provider gambar '{request.provider_id}' tidak didukung. "
            "Gunakan google_flow atau muse_image."
        )











    async def _extract_openai_image_bytes(
        self, client: httpx.AsyncClient, res: httpx.Response, provider_id: str
    ) -> bytes:
        """Parse OpenAI-compatible image response payload (b64_json or url)."""
        data = res.json()
        items = data.get("data") if isinstance(data, dict) else None
        if not items or not isinstance(items, list) or len(items) == 0:
            raise RuntimeError(f"No image data in response: {res.text[:180]}")

        first = items[0]
        if first.get("b64_json"):
            return base64.b64decode(first["b64_json"])
        if first.get("url") and first["url"].startswith("http"):
            dl_res = await client.get(first["url"])
            if dl_res.status_code == 200:
                return dl_res.content
            raise RuntimeError(f"Failed to download image from {first['url']}: HTTP {dl_res.status_code}")
        raise RuntimeError(f"Could not retrieve raster image from {provider_id}")


    async def _generate_meta_muse(
        self, req: UniversalImageRequest, width: int, height: int
    ) -> UniversalImageResult:
        """Generate (or reference-edit) stills with Meta Model API ``muse-image-1.0``.

        Muse Image is OpenAI-compatible on ``/images/generations`` and ``/images/edits``.
        Text-to-image goes to ``/images/generations``; when reference stills exist
        (character DNA plate, costume, environment) the Meta-specific JSON ``images``
        array is sent to ``/images/edits`` so identity/wardrobe anchors carry through.
        ``size`` only selects the aspect ratio — the generator owns final resolution.
        """
        base_url = (
            (req.base_url_override or "").strip()
            or (getattr(self.settings, "effective_muse_image_base_url", "") or "")
        ).rstrip("/")
        if not base_url or not (
            base_url.startswith("http://") or base_url.startswith("https://")
        ):
            raise ValueError(
                "Muse Image base_url belum dikonfigurasi atau tidak valid. "
                "Isi muse_image_base_url di Settings (mis. https://api.meta.ai/v1)."
            )
        api_key = (
            (req.api_key_override or "").strip()
            or (getattr(self.settings, "effective_muse_image_api_key", "") or "")
        ).strip()
        if not api_key:
            raise ValueError(
                "API Key is required for Meta Muse Image (dev.meta.ai). "
                "Isi muse_image_api_key di Settings."
            )
        model_id = (
            req.model_id
            or getattr(self.settings, "meta_default_model", "")
            or "muse-image-1.0"
        ).strip()

        effective_prompt = fold_negative_bans_into_positive(
            req.prompt,
            req.negative_prompt,
            style_code=req.style_code,
        )

        ref_entries: list[dict[str, str]] = []
        ref_max_dim = 1536 if req.filename_suffix else 1280
        for ref_path in (req.reference_image_paths or [])[:3]:
            prepared = _prepare_reference_bytes(ref_path, max_dim=ref_max_dim)
            if not prepared:
                continue
            ref_raw, ref_mime, _ = prepared
            ref_b64 = base64.b64encode(ref_raw).decode("utf-8")
            ref_entries.append({"image_url": f"data:{ref_mime};base64,{ref_b64}"})

        use_edit_endpoint = bool(ref_entries)
        call_url = (
            f"{base_url}/images/edits"
            if use_edit_endpoint
            else f"{base_url}/images/generations"
        )

        payload: dict[str, Any] = {
            "model": model_id,
            "prompt": effective_prompt,
            "n": 1,
            "size": f"{max(width, 256)}x{max(height, 256)}",
            "response_format": "b64_json",
            "output_format": "png",
        }
        if use_edit_endpoint:
            payload["images"] = ref_entries
        if req.seed is not None:
            payload["seed"] = req.seed

        headers = {
            "Authorization": f"Bearer {api_key}",
            "Content-Type": "application/json",
        }

        async with httpx.AsyncClient(timeout=httpx.Timeout(self.timeout_seconds)) as client:
            res = await client.post(call_url, headers=headers, json=payload)

            # Muse rejects unknown/unsupported knobs with HTTP 400 — retry once without them.
            if res.status_code == 400:
                err_low = res.text.lower()
                retry_payload = dict(payload)
                changed = False
                if "size" in err_low or "aspect" in err_low:
                    retry_payload["size"] = "auto"
                    changed = True
                if "output_format" in err_low:
                    retry_payload.pop("output_format", None)
                    changed = True
                if "seed" in err_low or "unknown" in err_low:
                    retry_payload.pop("seed", None)
                    changed = True
                if changed:
                    res = await client.post(call_url, headers=headers, json=retry_payload)

            if res.status_code in (401, 403):
                raise RuntimeError(
                    f"Meta Muse Image auth failed ({res.status_code}): {res.text[:180]}"
                )
            if (
                res.status_code == 429
                or "rate limit" in res.text.lower()
                or "quota" in res.text.lower()
            ):
                raise RuntimeError(
                    f"Rate limit / Quota exceeded on Meta Muse Image (HTTP {res.status_code}): {res.text[:180]}"
                )
            if res.status_code != 200:
                raise RuntimeError(
                    f"Meta Muse Image call failed ({res.status_code}): {res.text[:200]}"
                )

            raw_bytes = await self._extract_openai_image_bytes(client, res, req.provider_id)

        local_path, local_url, mime_type, actual_w, actual_h = _save_raw_image(
            raw_bytes,
            "muse_image",
            self.storage_path,
            self.public_url_prefix,
            filename_suffix=req.filename_suffix,
            fallback_width=width,
            fallback_height=height,
        )
        return UniversalImageResult(
            local_path=local_path,
            local_url=local_url,
            provider_id="muse_image",
            model_id=model_id,
            width=actual_w,
            height=actual_h,
            is_2k=max(actual_w, actual_h) >= 1920,
            seed=req.seed,
            mime_type=mime_type,
        )
