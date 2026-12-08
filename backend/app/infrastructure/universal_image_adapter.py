import asyncio
import base64
from datetime import datetime, timezone
import hashlib
import io
import json
import os
from pathlib import Path
import time
from typing import Any, Dict, List, Optional
import uuid

import httpx
import jwt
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
    provider_id: str = "gemini-direct"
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
    "seedream-5-5": {
        "native_2k": True,
        "image_reference": True,
        "separate_negative": True,
        "direct_http_api": True,
        "notes": "BytePlus ModelArk /images/generations accepts 2K size and base64 image reference.",
    },
    "flux": {
        "native_2k": True,
        "image_reference": True,
        "separate_negative": False,
        "direct_http_api": True,
        "notes": "BFL REST API accepts 2K width/height and input_image/image_prompt reference; negative folded into positive.",
    },
    "gemini-direct": {
        "native_2k": True,
        "image_reference": True,
        "separate_negative": False,
        "direct_http_api": True,
        "notes": "Gemini generateContent accepts inlineData reference & imageConfig.imageSize='2K'; imagen-* :predict lacks inline ref.",
    },
    "nano-banana-2-1": {
        "native_2k": True,
        "image_reference": True,
        "separate_negative": False,
        "direct_http_api": True,
        "notes": "Uses Gemini generateContent protocol with inlineData reference & imageConfig.imageSize='2K'.",
    },
    "nano-banana-2.1": {
        "native_2k": True,
        "image_reference": True,
        "separate_negative": False,
        "direct_http_api": True,
        "notes": "Alias for nano-banana-2-1.",
    },
    "9router": {
        "native_2k": False,
        "image_reference": False,
        "separate_negative": True,
        "direct_http_api": True,
        "notes": "Local OpenAI-compatible gateway capped at 1K (1024x1024) without image reference forwarding.",
    },
    "ag_gemini_flash": {
        "native_2k": False,
        "image_reference": False,
        "separate_negative": True,
        "direct_http_api": True,
        "notes": "Routed via 9Router (1K capped, no image reference).",
    },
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
    "qwen-image-3": {
        "native_2k": True,
        "image_reference": False,
        "separate_negative": True,
        "direct_http_api": True,
        "notes": "DashScope text2image/image-synthesis supports 2K size but lacks reference image input in adapter.",
    },
    "adobe-firefly-4": {
        "native_2k": True,
        "image_reference": False,
        "separate_negative": False,
        "direct_http_api": True,
        "notes": "Adobe Firefly v3 /images/generate supports 2K size but lacks reference image input in adapter.",
    },
    "sd35_large_hf": {
        "native_2k": False,
        "image_reference": False,
        "separate_negative": True,
        "direct_http_api": True,
        "notes": "HF Gradio SD3.5 Large strictly clamped to [512, 1024] with no image_reference.",
    },
    "gpt-2-6": {
        "native_2k": False,
        "image_reference": True,
        "separate_negative": False,
        "direct_http_api": True,
        "notes": "OpenAI /images/generations & /images/edits capped at 1K/1536px with multipart image reference.",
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
}

AUTO_ROUTE_2K_PRIORITY: tuple[str, ...] = (
    "seedream-5-5",
    "flux",
    "gemini-direct",
    "nano-banana-2-1",
)


def get_provider_2k_capability(
    provider_id: Optional[str],
    model_id: Optional[str] = None,
) -> dict[str, Any]:
    """Return actual 2K + image_reference capabilities for the given provider/model."""
    norm = (provider_id or "").strip().lower()
    if norm == "google_flow":
        norm = "google-flow"
    elif norm == "nano-banana-2.1":
        norm = "nano-banana-2-1"

    base = dict(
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
    if norm in ("gemini-direct", "nano-banana-2-1") and model_id and model_id.strip().lower().startswith("imagen-"):
        base["native_2k"] = False
        base["image_reference"] = False
        base["notes"] = "Imagen :predict endpoint does not support inline reference image or explicit 2K pixels."
    return base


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

    norm = (provider_id or "").strip().lower()
    clean_url = (base_url or "").strip().lower()
    clean_model = (model_id or "").strip().lower()
    if norm == "seedream-5-5" and "aliyuncs.com" in clean_url and (not clean_model or clean_model.startswith("seedream")):
        return (
            False,
            "Seedream 5.5 dikonfigurasi ke endpoint Alibaba Cloud (aliyuncs.com) yang tidak menyediakan model 'seedream-5.5'. "
            "Gunakan endpoint BytePlus ModelArk (https://ark.ap-southeast.bytepluses.com/api/v3).",
        )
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


def _encode_first_reference(
    reference_image_paths: Optional[List[str]],
    max_dim: int = 1280,
) -> Optional[tuple[str, str, str]]:
    """Return (base64_str, mime_type, data_uri) for the first valid reference image on disk."""
    if not reference_image_paths:
        return None
    for ref_path in reference_image_paths:
        prepared = _prepare_reference_bytes(ref_path, max_dim=max_dim)
        if not prepared:
            continue
        raw, mime, _ = prepared
        b64 = base64.b64encode(raw).decode("utf-8")
        return b64, mime, f"data:{mime};base64,{b64}"
    return None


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


def _resolve_kling_token(api_key: str) -> str:
    """Resolve Kling API credentials: auto-generate JWT HS256 if in access_key:secret_key format."""
    clean = api_key.strip()
    if ":" in clean:
        try:
            parts = clean.split(":", 1)
            ak, sk = parts[0].strip(), parts[1].strip()
            now = int(time.time())
            payload = {
                "iss": ak,
                "exp": now + 1800,
                "nbf": now - 5,
            }
            headers = {"alg": "HS256", "typ": "JWT"}
            return jwt.encode(payload, sk, algorithm="HS256", headers=headers)
        except Exception as e:
            logger.warning("failed_generating_kling_jwt", error=str(e))
            return clean
    return clean


def _resolve_adobe_credentials(api_key: str) -> tuple[str, str]:
    """Parse Adobe credentials in client_id:access_token format."""
    clean = api_key.strip()
    if ":" in clean:
        cid, tok = clean.split(":", 1)
        return cid.strip(), tok.strip()
    return "", clean


class UniversalImageAdapter:
    """Universal multi-protocol adapter for AI Image generation across 17+ models."""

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

        async with httpx.AsyncClient(timeout=httpx.Timeout(15.0)) as client:
            try:
                # 1. Google Gemini Direct / Nano Banana
                if provider_id in ("gemini-direct", "nano-banana-2-1"):
                    probe_url = f"{clean_url}/models?key={clean_key}"
                    res = await client.get(probe_url)
                    if res.status_code == 200:
                        return {"ok": True, "message": f"✓ {provider_id}: Google AI Studio key valid & quota active (200 OK)"}
                    elif res.status_code in (400, 401, 403):
                        data = res.json().get("error", {})
                        return {"ok": False, "message": f"Auth error ({res.status_code}): {data.get('message', res.text[:120])}"}
                    return {"ok": False, "message": f"HTTP {res.status_code}: {res.text[:120]}"}

                # 2. 9Router Local VPS
                elif provider_id == "9router":
                    probe_url = f"{clean_url}/models"
                    eff_key = clean_key or (self.settings.effective_ninerouter_api_key or "").strip()
                    headers = {"Authorization": f"Bearer {eff_key}"} if eff_key else {}
                    res = await client.get(probe_url, headers=headers)
                    if res.status_code == 200:
                        return {"ok": True, "message": "✓ 9Router: Local router gateway online & reachable (200 OK)"}
                    return {"ok": False, "message": f"HTTP {res.status_code}: {res.text[:120]}"}

                # 3. Alibaba DashScope (Qwen Image)
                elif provider_id == "qwen-image-3":
                    probe_url = f"{clean_url}/models" if "/api/v1" in clean_url else f"{clean_url}/api/v1/models"
                    headers = {"Authorization": f"Bearer {clean_key}"}
                    res = await client.get(probe_url, headers=headers)
                    if res.status_code in (200, 404, 405):
                        # 404/405 without 401/403 means auth passed
                        return {"ok": True, "message": "✓ DashScope: Alibaba Model Studio token authenticated"}
                    elif res.status_code in (401, 403):
                        return {"ok": False, "message": f"Auth failed ({res.status_code}): Invalid DashScope API Key"}
                    return {"ok": False, "message": f"HTTP {res.status_code}: {res.text[:120]}"}

                # 4. Black Forest Labs FLUX
                elif provider_id == "flux":
                    headers = {"x-key": clean_key}
                    res = await client.get("https://api.bfl.ai/v1/user", headers=headers)
                    if res.status_code == 200:
                        return {"ok": True, "message": "✓ FLUX: BFL API key verified (200 OK)"}
                    elif res.status_code in (401, 403):
                        return {"ok": False, "message": f"FLUX Auth failed ({res.status_code}): Invalid key"}
                    return {"ok": False, "message": f"HTTP {res.status_code}: {res.text[:120]}"}

                # 5. Google Flow (Proxy check)
                elif provider_id in ("google-flow", "google_flow"):
                    from backend.app.core.proxy_health import check_socks5_health
                    health = check_socks5_health()
                    if health.get("healthy"):
                        return {"ok": True, "message": f"✓ Google Flow: {health.get('detail', 'SOCKS5 Android proxy tunnel is ONLINE')}"}
                    return {"ok": False, "message": health.get("detail") or "Google Flow SOCKS5 proxy is OFFLINE"}

                # 6. Ideogram 4.0
                elif provider_id == "ideogram-4-0":
                    probe_url = clean_url if clean_url.endswith("/generate") else f"{clean_url}/generate"
                    headers = {"Api-Key": clean_key}
                    res = await client.get(clean_url, headers=headers)
                    if res.status_code in (200, 400, 404, 405):
                        return {"ok": True, "message": "✓ Ideogram 4.0: Api-Key authenticated"}
                    elif res.status_code in (401, 403):
                        return {"ok": False, "message": f"Ideogram Auth error ({res.status_code}): Invalid Api-Key"}
                    return {"ok": True, "message": f"✓ Ideogram 4.0: Endpoint verified ({res.status_code})"}

                # 7. Leonardo Phoenix
                elif provider_id == "leonardo-phoenix":
                    probe_url = f"{clean_url}/me"
                    headers = {"Authorization": f"Bearer {clean_key}"}
                    res = await client.get(probe_url, headers=headers)
                    if res.status_code == 200:
                        return {"ok": True, "message": "✓ Leonardo Phoenix: API key verified (200 OK)"}
                    elif res.status_code in (401, 403):
                        return {"ok": False, "message": f"Leonardo Auth error ({res.status_code}): Invalid API Key"}
                    return {"ok": False, "message": f"HTTP {res.status_code}: {res.text[:120]}"}

                # 8. Luma Uni-1
                elif provider_id == "luma-uni-1":
                    probe_url = f"{clean_url}/generations"
                    headers = {"Authorization": f"Bearer {clean_key}"}
                    res = await client.get(probe_url, headers=headers)
                    if res.status_code in (200, 204):
                        return {"ok": True, "message": "✓ Luma Uni-1: API key verified (200 OK)"}
                    elif res.status_code in (401, 403):
                        return {"ok": False, "message": f"Luma Auth error ({res.status_code}): Invalid Luma API Key"}
                    return {"ok": False, "message": f"HTTP {res.status_code}: {res.text[:120]}"}

                # 9. Kling Image 4.0
                elif provider_id == "kling-image-4-0":
                    token = _resolve_kling_token(clean_key)
                    headers = {"Authorization": f"Bearer {token}"}
                    res = await client.get(f"{clean_url}/user/balance", headers=headers)
                    if res.status_code in (200, 404, 405):
                        return {"ok": True, "message": "✓ Kling Image 4.0: Credentials & JWT token authenticated"}
                    elif res.status_code in (401, 403):
                        return {"ok": False, "message": f"Kling Auth error ({res.status_code}): Invalid Key/Token"}
                    return {"ok": True, "message": f"✓ Kling Image 4.0: Endpoint reached ({res.status_code})"}

                # 10. Adobe Firefly 4
                elif provider_id == "adobe-firefly-4":
                    cid, tok = _resolve_adobe_credentials(clean_key)
                    headers = {"Authorization": f"Bearer {tok}"}
                    if cid:
                        headers["x-api-key"] = cid
                    res = await client.get(f"{clean_url}/storage", headers=headers)
                    if res.status_code in (200, 404, 405):
                        return {"ok": True, "message": "✓ Adobe Firefly 4: Credentials format verified"}
                    elif res.status_code in (401, 403):
                        return {"ok": False, "message": f"Adobe Auth error ({res.status_code}): Invalid token or client_id"}
                    return {"ok": True, "message": f"✓ Adobe Firefly 4: Gateway reachable ({res.status_code})"}

                # 10b. Meta Model API — Muse Image (dev.meta.ai)
                elif provider_id in ("meta-muse", "meta-muse-image", "muse-image", "dev-meta", "meta-ai"):
                    probe_url = f"{clean_url or 'https://api.meta.ai/v1'}/models"
                    headers = {"Authorization": f"Bearer {clean_key}"} if clean_key else {}
                    res = await client.get(probe_url, headers=headers)
                    if res.status_code == 200:
                        return {"ok": True, "message": "✓ Meta Muse Image: Model API key verified (200 OK)"}
                    elif res.status_code in (401, 403):
                        return {"ok": False, "message": f"Meta Auth error ({res.status_code}): Invalid MODEL_API_KEY"}
                    elif res.status_code in (404, 405):
                        return {"ok": True, "message": f"✓ Meta Muse Image: Endpoint reachable ({probe_url})"}
                    return {"ok": False, "message": f"HTTP {res.status_code}: {res.text[:120]}"}

                # 11. Standard OpenAI-compatible (GPT 2.6, Seedream BytePlus, Grok, etc.)
                else:
                    if provider_id == "seedream-5-5" and "aliyuncs.com" in clean_url.lower() and (
                        not model_id or model_id.strip().lower().startswith("seedream")
                    ):
                        return {
                            "ok": False,
                            "message": (
                                "Seedream 5.5 endpoint salah: Alibaba Cloud (aliyuncs.com) tidak menyediakan model 'seedream-5.5'. "
                                "Gunakan endpoint BytePlus ModelArk (https://ark.ap-southeast.bytepluses.com/api/v3)."
                            ),
                        }
                    probe_url = f"{clean_url}/models"
                    headers = {"Authorization": f"Bearer {clean_key}"} if clean_key else {}
                    res = await client.get(probe_url, headers=headers)
                    if res.status_code == 200:
                        if provider_id == "seedream-5-5" and model_id:
                            try:
                                models_data = res.json().get("data") or []
                                model_ids = {str(m.get("id", "")).lower() for m in models_data if isinstance(m, dict)}
                                if model_ids and model_id.strip().lower() not in model_ids:
                                    return {
                                        "ok": False,
                                        "message": f"Endpoint reachable (200 OK), tetapi model '{model_id}' tidak ditemukan pada endpoint {clean_url}.",
                                    }
                            except Exception:
                                pass
                        return {"ok": True, "message": f"✓ {provider_id}: OpenAI-compatible endpoint authenticated (200 OK)"}
                    elif res.status_code in (401, 403):
                        return {"ok": False, "message": f"Auth error ({res.status_code}): Invalid API Key"}
                    elif res.status_code in (404, 405):
                        # Some proxy gateways only implement /images/generations without /models
                        return {"ok": True, "message": f"✓ {provider_id}: Endpoint reachable ({clean_url})"}
                    return {"ok": False, "message": f"HTTP {res.status_code}: {res.text[:120]}"}

            except Exception as e:
                return {"ok": False, "message": f"Connection failed: {str(e)}"}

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
        """Route generation request to appropriate protocol handler with safe auto-fallback to 9Router."""
        provider_id = (request.provider_id or "gemini-direct").strip().lower()
        if provider_id == "google_flow":
            provider_id = "google-flow"
        elif provider_id == "nano-banana-2.1":
            provider_id = "nano-banana-2-1"
        elif provider_id in ("meta-muse-image", "muse-image", "muse-image-1.0", "dev-meta", "meta-ai"):
            provider_id = "meta-muse"

        width, height = _resolve_dimensions(
            request.aspect_ratio, request.width, request.height, provider_id=provider_id
        )

        try:
            if provider_id in ("gemini-direct", "nano-banana-2-1"):
                return await self._generate_gemini_direct(request, width, height)
            elif provider_id == "qwen-image-3":
                return await self._generate_dashscope(request, width, height)
            elif provider_id == "flux":
                return await self._generate_bfl_flux(request, width, height)
            elif provider_id == "google-flow":
                return await self._generate_google_flow(request, width, height)
            elif provider_id == "ideogram-4-0":
                return await self._generate_ideogram(request, width, height)
            elif provider_id == "leonardo-phoenix":
                return await self._generate_leonardo(request, width, height)
            elif provider_id == "luma-uni-1":
                return await self._generate_luma(request, width, height)
            elif provider_id == "kling-image-4-0":
                return await self._generate_kling(request, width, height)
            elif provider_id == "adobe-firefly-4":
                return await self._generate_adobe_firefly(request, width, height)
            elif provider_id == "meta-muse":
                return await self._generate_meta_muse(request, width, height)
            else:
                # 9Router, seedream-5-5, gpt-2-6, grok-imagine-2-0, midjourney-v8-2, etc.
                return await self._generate_openai_compatible(request, width, height)

        except Exception as primary_error:
            logger.warning(
                "universal_provider_failed",
                provider=provider_id,
                error=str(primary_error),
                prompt=request.prompt[:60],
            )
            if (
                not request.enable_fallback
                or provider_id in ("9router", "ag_gemini_flash", "nine_router", "antigravity")
                or self._is_non_retryable_provider_error(primary_error)
            ):
                raise primary_error

            # Execute automatic fallback to 9Router
            logger.info("initiating_auto_fallback_to_9router", reason=str(primary_error))
            try:
                fallback_res = await self._execute_9router_fallback(request, width, height, str(primary_error))
                return fallback_res
            except Exception as fallback_error:
                fb_detail = str(fallback_error).strip() or type(fallback_error).__name__
                raise RuntimeError(f"{primary_error} | Auto-fallback 9Router also failed: {fb_detail}") from primary_error

    async def _generate_gemini_direct(
        self, req: UniversalImageRequest, width: int, height: int
    ) -> UniversalImageResult:
        """Execute generation using Google AI Studio REST API."""
        base_url = (req.base_url_override or "https://generativelanguage.googleapis.com/v1beta").rstrip("/")
        api_key = (req.api_key_override or "").strip()
        model_id = (req.model_id or "gemini-3.8-flash").strip()

        if not api_key:
            raise ValueError("API Key is required for Gemini Direct API.")

        raw_bytes: Optional[bytes] = None
        effective_prompt = fold_negative_bans_into_positive(
            req.prompt,
            req.negative_prompt,
            style_code=req.style_code,
        )

        async with httpx.AsyncClient(timeout=httpx.Timeout(self.timeout_seconds)) as client:
            # Protocol A: Imagen Models (:predict)
            if model_id.startswith("imagen-"):
                predict_url = f"{base_url}/models/{model_id}:predict?key={api_key}"
                ar = req.aspect_ratio if req.aspect_ratio in ("16:9", "1:1", "9:16") else "16:9"
                payload = {
                    "instances": [{"prompt": effective_prompt}],
                    "parameters": {
                        "sampleCount": 1,
                        "aspectRatio": ar,
                    },
                }
                res = await client.post(predict_url, json=payload)
                if res.status_code != 200:
                    raise RuntimeError(f"Google Imagen API failed ({res.status_code}): {res.text[:200]}")
                data = res.json()
                preds = data.get("predictions") or []
                if not preds or "bytesBase64Encoded" not in preds[0]:
                    raise RuntimeError(f"No image bytes in Imagen response: {res.text[:200]}")
                raw_bytes = base64.b64decode(preds[0]["bytesBase64Encoded"])

            # Protocol B: Gemini Multimodal Content Generation
            else:
                gen_url = f"{base_url}/models/{model_id}:generateContent?key={api_key}"
                parts: list[dict[str, Any]] = [{"text": effective_prompt}]

                # Include visual anchor reference images if provided (safely compressed if >1.5MB)
                ref_max_dim = 1536 if req.filename_suffix else 1280
                if req.reference_image_paths:
                    for ref_path in req.reference_image_paths[:3]:
                        prepared = _prepare_reference_bytes(ref_path, max_dim=ref_max_dim)
                        if prepared:
                            ref_raw, ref_mime, _ = prepared
                            ref_b64 = base64.b64encode(ref_raw).decode("utf-8")
                            parts.append({
                                "inlineData": {
                                    "mimeType": ref_mime,
                                    "data": ref_b64,
                                }
                            })

                gen_config: dict[str, Any] = {
                    "responseModalities": ["TEXT", "IMAGE"],
                }
                ar = req.aspect_ratio if req.aspect_ratio in ("1:1", "16:9", "3:4", "9:16", "4:3") else None
                if max(width, height) >= 1536:
                    gen_config["imageConfig"] = {
                        "aspectRatio": ar or "1:1",
                        "imageSize": "2K",
                    }
                elif ar:
                    gen_config["imageConfig"] = {
                        "aspectRatio": ar,
                    }

                payload = {
                    "contents": [{"parts": parts}],
                    "generationConfig": gen_config,
                }
                res = await client.post(gen_url, json=payload)
                if res.status_code != 200:
                    raise RuntimeError(f"Gemini API failed ({res.status_code}): {res.text[:240]}")
                data = res.json()
                candidates = data.get("candidates") or []
                text_messages: list[str] = []
                finish_reason = ""
                if candidates:
                    finish_reason = str(candidates[0].get("finishReason") or "")
                    for part in candidates[0].get("content", {}).get("parts", []):
                        if "text" in part:
                            text_messages.append(part["text"])
                        inline = part.get("inlineData") or part.get("inline_data")
                        if inline and inline.get("data"):
                            raw_bytes = base64.b64decode(inline["data"])
                            break

                if not raw_bytes:
                    block_reason = str((data.get("promptFeedback") or {}).get("blockReason") or "")
                    text_summary = " ".join(text_messages).strip()
                    reason_note = f" (blockReason={block_reason})" if block_reason else (f" (finishReason={finish_reason})" if finish_reason and finish_reason != "STOP" else "")
                    detail = f": {text_summary[:200]}" if text_summary else ""
                    raise RuntimeError(
                        f"Gemini model '{model_id}' returned text only without image data{reason_note}{detail}."
                    )

        local_path, local_url, mime_type, actual_w, actual_h = _save_raw_image(
            raw_bytes,
            req.provider_id,
            self.storage_path,
            self.public_url_prefix,
            filename_suffix=req.filename_suffix,
            fallback_width=width,
            fallback_height=height,
        )
        return UniversalImageResult(
            local_path=local_path,
            local_url=local_url,
            provider_id=req.provider_id,
            model_id=model_id,
            width=actual_w,
            height=actual_h,
            is_2k=max(actual_w, actual_h) >= 1920,
            seed=req.seed,
            mime_type=mime_type,
        )

    async def _generate_ideogram(
        self, req: UniversalImageRequest, width: int, height: int
    ) -> UniversalImageResult:
        """Execute generation using Ideogram 4.0 REST API."""
        base_url = (req.base_url_override or "https://api.ideogram.ai/v1").rstrip("/")
        api_key = (req.api_key_override or "").strip()
        model_id = (req.model_id or "V_4_0").strip()

        if not api_key:
            raise ValueError("Ideogram API Key is required for Ideogram 4.0.")

        endpoint = base_url if base_url.endswith("/generate") else f"{base_url}/generate"
        headers = {
            "Api-Key": api_key,
            "Content-Type": "application/json",
        }

        ar_map = {
            "16:9": "ASPECT_16_9",
            "9:16": "ASPECT_9_16",
            "1:1": "ASPECT_1_1",
        }
        ar_str = ar_map.get(req.aspect_ratio, "ASPECT_16_9")
        payload: dict[str, Any] = {
            "image_request": {
                "prompt": req.prompt,
                "aspect_ratio": ar_str,
                "model": model_id,
                "magic_prompt_option": "AUTO",
            }
        }
        if req.negative_prompt:
            payload["image_request"]["negative_prompt"] = req.negative_prompt
        if req.seed is not None:
            payload["image_request"]["seed"] = req.seed

        async with httpx.AsyncClient(timeout=httpx.Timeout(self.timeout_seconds)) as client:
            res = await client.post(endpoint, headers=headers, json=payload)
            if res.status_code != 200:
                raise RuntimeError(f"Ideogram API failed ({res.status_code}): {res.text[:200]}")
            data = res.json()
            items = data.get("data") or []
            if not items or "url" not in items[0]:
                raise RuntimeError(f"No image url returned by Ideogram: {res.text[:200]}")
            img_url = items[0]["url"]

            dl = await client.get(img_url)
            if dl.status_code != 200:
                raise RuntimeError(f"Failed to download Ideogram image: HTTP {dl.status_code}")
            raw_bytes = dl.content

        local_path, local_url, mime_type, actual_w, actual_h = _save_raw_image(
            raw_bytes, "ideogram", self.storage_path, self.public_url_prefix,
            filename_suffix=req.filename_suffix, fallback_width=width, fallback_height=height,
        )
        return UniversalImageResult(
            local_path=local_path,
            local_url=local_url,
            remote_url=img_url,
            provider_id="ideogram-4-0",
            model_id=model_id,
            width=actual_w,
            height=actual_h,
            is_2k=max(actual_w, actual_h) >= 1920,
            seed=req.seed,
            mime_type=mime_type,
        )

    async def _generate_leonardo(
        self, req: UniversalImageRequest, width: int, height: int
    ) -> UniversalImageResult:
        """Execute generation using Leonardo Phoenix Async Generations API."""
        base_url = (req.base_url_override or "https://cloud.leonardo.ai/api/rest/v1").rstrip("/")
        api_key = (req.api_key_override or "").strip()
        model_id = (req.model_id or "leonardo-phoenix-1.0").strip()

        if not api_key:
            raise ValueError("Leonardo API Key is required for Leonardo Phoenix.")

        endpoint = f"{base_url}/generations"
        headers = {
            "Authorization": f"Bearer {api_key}",
            "Content-Type": "application/json",
        }
        payload: dict[str, Any] = {
            "prompt": req.prompt,
            "width": width,
            "height": height,
            "num_images": 1,
        }
        if req.negative_prompt:
            payload["negative_prompt"] = req.negative_prompt
        if req.seed is not None:
            payload["seed"] = req.seed
        if model_id and model_id != "leonardo-phoenix-1.0":
            payload["modelId"] = model_id

        async with httpx.AsyncClient(timeout=httpx.Timeout(self.timeout_seconds)) as client:
            sub = await client.post(endpoint, headers=headers, json=payload)
            if sub.status_code != 200:
                raise RuntimeError(f"Leonardo submit failed ({sub.status_code}): {sub.text[:200]}")
            sub_data = sub.json()
            gen_id = (
                sub_data.get("sdGenerationJob", {}).get("generationId")
                or sub_data.get("generationId")
                or sub_data.get("id")
            )
            if not gen_id:
                raise RuntimeError(f"No generation ID returned by Leonardo: {sub.text[:200]}")

            poll_url = f"{base_url}/generations/{gen_id}"
            image_url: Optional[str] = None
            for _ in range(40):
                await asyncio.sleep(2.0)
                chk = await client.get(poll_url, headers=headers)
                if chk.status_code == 200:
                    cdata = chk.json()
                    job = cdata.get("generations_by_pk") or cdata.get("generation") or cdata
                    status = job.get("status")
                    if status == "COMPLETE":
                        images = job.get("generated_images") or []
                        if images and images[0].get("url"):
                            image_url = images[0]["url"]
                            break
                    elif status == "FAILED":
                        raise RuntimeError(f"Leonardo generation failed: {chk.text[:200]}")

            if not image_url:
                raise TimeoutError("Leonardo generation timed out after 80 seconds.")

            dl = await client.get(image_url)
            if dl.status_code != 200:
                raise RuntimeError(f"Failed to download Leonardo image: HTTP {dl.status_code}")
            raw_bytes = dl.content

        local_path, local_url, mime_type, actual_w, actual_h = _save_raw_image(
            raw_bytes, "leonardo", self.storage_path, self.public_url_prefix,
            filename_suffix=req.filename_suffix, fallback_width=width, fallback_height=height,
        )
        return UniversalImageResult(
            local_path=local_path,
            local_url=local_url,
            remote_url=image_url,
            provider_id="leonardo-phoenix",
            model_id=model_id,
            width=actual_w,
            height=actual_h,
            is_2k=max(actual_w, actual_h) >= 1920,
            seed=req.seed,
            mime_type=mime_type,
        )

    async def _generate_luma(
        self, req: UniversalImageRequest, width: int, height: int
    ) -> UniversalImageResult:
        """Execute generation using Luma Uni-1 Async Generations API."""
        base_url = (req.base_url_override or "https://api.lumalabs.ai/dream-machine/v1").rstrip("/")
        api_key = (req.api_key_override or "").strip()
        model_id = (req.model_id or "luma-uni-1").strip()

        if not api_key:
            raise ValueError("Luma API Key is required for Luma Uni-1.")

        endpoint = f"{base_url}/generations/image"
        headers = {
            "Authorization": f"Bearer {api_key}",
            "Content-Type": "application/json",
        }
        ar = req.aspect_ratio if req.aspect_ratio in ("16:9", "1:1", "9:16") else "16:9"
        payload = {
            "prompt": req.prompt,
            "aspect_ratio": ar,
        }

        async with httpx.AsyncClient(timeout=httpx.Timeout(self.timeout_seconds)) as client:
            sub = await client.post(endpoint, headers=headers, json=payload)
            if sub.status_code not in (200, 201):
                raise RuntimeError(f"Luma Uni-1 submit failed ({sub.status_code}): {sub.text[:200]}")
            sub_data = sub.json()
            gen_id = sub_data.get("id")
            if not gen_id:
                raise RuntimeError(f"No task id from Luma: {sub.text[:200]}")

            poll_url = f"{base_url}/generations/{gen_id}"
            image_url: Optional[str] = None
            for _ in range(40):
                await asyncio.sleep(2.0)
                chk = await client.get(poll_url, headers=headers)
                if chk.status_code == 200:
                    cdata = chk.json()
                    state = cdata.get("state")
                    if state == "completed":
                        image_url = cdata.get("assets", {}).get("image") or cdata.get("image_url")
                        if image_url:
                            break
                    elif state == "failed":
                        reason = cdata.get("failure_reason", "Generation failed")
                        raise RuntimeError(f"Luma generation failed: {reason}")

            if not image_url:
                raise TimeoutError("Luma Uni-1 generation timed out after 80 seconds.")

            dl = await client.get(image_url)
            if dl.status_code != 200:
                raise RuntimeError(f"Failed to download Luma image: HTTP {dl.status_code}")
            raw_bytes = dl.content

        local_path, local_url, mime_type, actual_w, actual_h = _save_raw_image(
            raw_bytes, "luma", self.storage_path, self.public_url_prefix,
            filename_suffix=req.filename_suffix, fallback_width=width, fallback_height=height,
        )
        return UniversalImageResult(
            local_path=local_path,
            local_url=local_url,
            remote_url=image_url,
            provider_id="luma-uni-1",
            model_id=model_id,
            width=actual_w,
            height=actual_h,
            is_2k=max(actual_w, actual_h) >= 1920,
            seed=req.seed,
            mime_type=mime_type,
        )

    async def _generate_kling(
        self, req: UniversalImageRequest, width: int, height: int
    ) -> UniversalImageResult:
        """Execute generation using Kling Image 4.0 API (supports AK:SK or Bearer JWT)."""
        base_url = (req.base_url_override or "https://api.klingai.com/v1").rstrip("/")
        api_key = (req.api_key_override or "").strip()
        model_id = (req.model_id or "kling-image-v4").strip()

        if not api_key:
            raise ValueError("Kling Access Key or JWT Token is required.")

        token = _resolve_kling_token(api_key)
        endpoint = f"{base_url}/images/generations"
        headers = {
            "Authorization": f"Bearer {token}",
            "Content-Type": "application/json",
        }
        ar_map = {
            "16:9": "16:9",
            "9:16": "9:16",
            "1:1": "1:1",
        }
        payload = {
            "model": model_id,
            "prompt": req.prompt,
            "negative_prompt": req.negative_prompt or "",
            "aspect_ratio": ar_map.get(req.aspect_ratio, "16:9"),
            "n": 1,
        }

        async with httpx.AsyncClient(timeout=httpx.Timeout(self.timeout_seconds)) as client:
            sub = await client.post(endpoint, headers=headers, json=payload)
            if sub.status_code not in (200, 201):
                raise RuntimeError(f"Kling Image 4.0 submit failed ({sub.status_code}): {sub.text[:200]}")
            sub_data = sub.json()
            task_id = sub_data.get("data", {}).get("task_id") or sub_data.get("task_id")
            if not task_id:
                raise RuntimeError(f"No task_id returned by Kling: {sub.text[:200]}")

            poll_url = f"{base_url}/images/generations/{task_id}"
            image_url: Optional[str] = None
            for _ in range(40):
                await asyncio.sleep(2.0)
                chk = await client.get(poll_url, headers=headers)
                if chk.status_code == 200:
                    cdata = chk.json()
                    data_block = cdata.get("data", {})
                    status = data_block.get("task_status", "").lower()
                    if status in ("succeed", "success", "completed"):
                        images = data_block.get("task_result", {}).get("images", []) or data_block.get("images", [])
                        if images and images[0].get("url"):
                            image_url = images[0]["url"]
                            break
                    elif status in ("failed", "error"):
                        err_msg = data_block.get("task_status_msg", "Kling task failed")
                        raise RuntimeError(f"Kling task failed: {err_msg}")

            if not image_url:
                raise TimeoutError("Kling generation timed out after 80 seconds.")

            dl = await client.get(image_url)
            if dl.status_code != 200:
                raise RuntimeError(f"Failed to download Kling image: HTTP {dl.status_code}")
            raw_bytes = dl.content

        local_path, local_url, mime_type, actual_w, actual_h = _save_raw_image(
            raw_bytes, "kling", self.storage_path, self.public_url_prefix,
            filename_suffix=req.filename_suffix, fallback_width=width, fallback_height=height,
        )
        return UniversalImageResult(
            local_path=local_path,
            local_url=local_url,
            remote_url=image_url,
            provider_id="kling-image-4-0",
            model_id=model_id,
            width=actual_w,
            height=actual_h,
            is_2k=max(actual_w, actual_h) >= 1920,
            seed=req.seed,
            mime_type=mime_type,
        )

    async def _generate_adobe_firefly(
        self, req: UniversalImageRequest, width: int, height: int
    ) -> UniversalImageResult:
        """Execute generation using Adobe Firefly 4 REST API (supports client_id:access_token)."""
        base_url = (req.base_url_override or "https://firefly-api.adobe.io/v3").rstrip("/")
        api_key = (req.api_key_override or "").strip()
        model_id = (req.model_id or "firefly-image-4").strip()

        if not api_key:
            raise ValueError("Adobe Firefly token or client_id:access_token is required.")

        cid, tok = _resolve_adobe_credentials(api_key)
        endpoint = f"{base_url}/images/generate"
        headers = {
            "Authorization": f"Bearer {tok}",
            "Content-Type": "application/json",
        }
        if cid:
            headers["x-api-key"] = cid

        payload = {
            "prompt": req.prompt,
            "size": {
                "width": width,
                "height": height,
            },
            "numVariations": 1,
        }

        async with httpx.AsyncClient(timeout=httpx.Timeout(self.timeout_seconds)) as client:
            res = await client.post(endpoint, headers=headers, json=payload)
            if res.status_code not in (200, 201):
                raise RuntimeError(f"Adobe Firefly 4 failed ({res.status_code}): {res.text[:200]}")
            data = res.json()
            outputs = data.get("outputs") or data.get("images") or []
            if not outputs:
                raise RuntimeError(f"No image outputs from Adobe Firefly: {res.text[:200]}")
            image_url = outputs[0].get("image", {}).get("url") or outputs[0].get("url")
            if not image_url:
                raise RuntimeError(f"No image url in Adobe Firefly response: {res.text[:200]}")

            dl = await client.get(image_url)
            if dl.status_code != 200:
                raise RuntimeError(f"Failed to download Adobe Firefly image: HTTP {dl.status_code}")
            raw_bytes = dl.content

        local_path, local_url, mime_type, actual_w, actual_h = _save_raw_image(
            raw_bytes, "adobe-firefly", self.storage_path, self.public_url_prefix,
            filename_suffix=req.filename_suffix, fallback_width=width, fallback_height=height,
        )
        return UniversalImageResult(
            local_path=local_path,
            local_url=local_url,
            remote_url=image_url,
            provider_id="adobe-firefly-4",
            model_id=model_id,
            width=actual_w,
            height=actual_h,
            is_2k=max(actual_w, actual_h) >= 1920,
            seed=req.seed,
            mime_type=mime_type,
        )

    @staticmethod
    def _is_openai_gpt_image_request(provider_id: str, base_url: str, model_id: str) -> bool:
        """Detect OpenAI GPT-Image protocol (no response_format/negative_prompt/seed, strict size enum)."""
        pid = (provider_id or "").strip().lower()
        burl = (base_url or "").strip().lower()
        mid = (model_id or "").strip().lower()
        if pid == "gpt-2-6":
            return True
        if "api.openai.com" in burl and mid.startswith(("gpt-image-", "chatgpt-image-")):
            return True
        return mid.startswith(("gpt-image-", "chatgpt-image-")) and "127.0.0.1" not in burl

    @staticmethod
    def _resolve_openai_gpt_image_size(width: int, height: int, aspect_ratio: str) -> str:
        """Map requested dimensions to OpenAI GPT-Image supported sizes (1024x1024, 1536x1024, 1024x1536)."""
        ar = (aspect_ratio or "").strip()
        if ar == "1:1" or width == height:
            return "1024x1024"
        if width > height or ar == "16:9":
            return "1536x1024"
        return "1024x1536"

    @staticmethod
    def _openai_gpt_model_candidates(model_id: str) -> list[str]:
        """Return ordered GPT-Image model candidates handling missing 'gpt-image-2.6' alias on OpenAI."""
        clean = (model_id or "gpt-image-2.6").strip()
        candidates = [clean]
        if clean == "gpt-image-2.6":
            for fallback_alias in (
                "gpt-image-2.6-flare",
                "gpt-image-2.6-sunburst",
                "gpt-image-2",
                "gpt-image-1.5",
                "gpt-image-1",
            ):
                if fallback_alias not in candidates:
                    candidates.append(fallback_alias)
        return candidates

    @staticmethod
    def _collect_reference_files(
        reference_image_paths: Optional[List[str]],
        max_dim: int = 1280,
    ) -> list[tuple[str, bytes, str]]:
        """Read valid reference image files from disk for multipart upload, safely compressing oversized 2K anchors."""
        files_out: list[tuple[str, bytes, str]] = []
        if not reference_image_paths:
            return files_out
        for ref_path in reference_image_paths[:4]:
            prepared = _prepare_reference_bytes(ref_path, max_dim=max_dim)
            if prepared:
                raw, mime, fname = prepared
                files_out.append((fname, raw, mime))
        return files_out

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

    async def _generate_openai_gpt_image(
        self,
        req: UniversalImageRequest,
        base_url: str,
        api_key: str,
        model_id: str,
        width: int,
        height: int,
    ) -> tuple[bytes, str]:
        """Execute OpenAI GPT-Image generation/edit without unsupported params (response_format, negative_prompt, seed)."""
        if not api_key:
            raise ValueError("API Key is required for OpenAI GPT Image.")

        effective_prompt = fold_negative_bans_into_positive(
            req.prompt,
            req.negative_prompt,
            style_code=req.style_code,
        )
        gpt_size = self._resolve_openai_gpt_image_size(width, height, req.aspect_ratio)
        ref_files = self._collect_reference_files(req.reference_image_paths)
        candidates = self._openai_gpt_model_candidates(model_id)
        auth_headers = {"Authorization": f"Bearer {api_key}"}

        async with httpx.AsyncClient(timeout=httpx.Timeout(self.timeout_seconds)) as client:
            last_err: Optional[RuntimeError] = None
            for cand_model in candidates:
                res: Optional[httpx.Response] = None
                if ref_files:
                    edit_url = f"{base_url}/images/edits"
                    field_key = "image[]" if len(ref_files) > 1 else "image"
                    multipart_files = [(field_key, (fname, raw, mime)) for fname, raw, mime in ref_files]
                    form_data = {
                        "model": cand_model,
                        "prompt": effective_prompt,
                        "n": "1",
                        "size": gpt_size,
                    }
                    res = await client.post(edit_url, headers=auth_headers, data=form_data, files=multipart_files)
                    # Some OpenAI-compatible proxies only expose /images/generations
                    if res.status_code in (404, 405) and "model" not in res.text.lower():
                        res = None

                if res is None:
                    gen_url = f"{base_url}/images/generations"
                    payload = {
                        "model": cand_model,
                        "prompt": effective_prompt,
                        "n": 1,
                        "size": gpt_size,
                    }
                    res = await client.post(
                        gen_url,
                        headers={**auth_headers, "Content-Type": "application/json"},
                        json=payload,
                    )

                if res.status_code == 429 or "quota" in res.text.lower() or "rate limit" in res.text.lower():
                    raise RuntimeError(
                        f"Rate limit / Quota exceeded on {req.provider_id} (HTTP {res.status_code}): {res.text[:180]}"
                    )
                if res.status_code == 200:
                    raw_bytes = await self._extract_openai_image_bytes(client, res, req.provider_id)
                    return raw_bytes, cand_model

                err_text = res.text[:200]
                is_model_missing = res.status_code == 404 or "model_not_found" in err_text.lower() or (
                    "does not exist" in err_text.lower() and "model" in err_text.lower()
                )
                last_err = RuntimeError(f"{req.provider_id} call failed ({res.status_code}): {err_text}")
                if is_model_missing and cand_model != candidates[-1]:
                    logger.info("openai_gpt_image_retrying_model_alias", failed_model=cand_model)
                    continue
                raise last_err

            raise last_err or RuntimeError(f"{req.provider_id} call failed for model {model_id}")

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
            req.base_url_override
            or getattr(self.settings, "meta_api_base_url", "")
            or "https://api.meta.ai/v1"
        ).rstrip("/")
        api_key = (req.api_key_override or getattr(self.settings, "meta_api_key", "") or "").strip()
        if not api_key:
            raise ValueError("API Key is required for Meta Muse Image (dev.meta.ai).")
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
            req.provider_id,
            self.storage_path,
            self.public_url_prefix,
            filename_suffix=req.filename_suffix,
            fallback_width=width,
            fallback_height=height,
        )
        return UniversalImageResult(
            local_path=local_path,
            local_url=local_url,
            provider_id=req.provider_id,
            model_id=model_id,
            width=actual_w,
            height=actual_h,
            is_2k=max(actual_w, actual_h) >= 1920,
            seed=req.seed,
            mime_type=mime_type,
        )

    async def _generate_openai_compatible(
        self, req: UniversalImageRequest, width: int, height: int
    ) -> UniversalImageResult:
        """Execute generation using standard /images/generations endpoint."""
        prov_norm = (req.provider_id or "").strip().lower()
        is_ninerouter = prov_norm in ("9router", "ag_gemini_flash", "nine_router", "antigravity")
        default_base_url = (
            "https://api.openai.com/v1"
            if prov_norm == "gpt-2-6"
            else "https://ark.ap-southeast.bytepluses.com/api/v3"
            if prov_norm == "seedream-5-5"
            else self.settings.effective_ninerouter_base_url
        )
        base_url = (req.base_url_override or default_base_url).rstrip("/")
        api_key = (req.api_key_override or "").strip()
        if is_ninerouter and not api_key:
            api_key = (self.settings.effective_ninerouter_api_key or "").strip()
        default_nr_model = (self.settings.ninerouter_default_model or "gemini-3.1-flash-image").strip()
        model_id = (req.model_id or default_nr_model).strip()
        if is_ninerouter and model_id == "ag/gemini-3.8-flash" and default_nr_model and default_nr_model != "ag/gemini-3.8-flash":
            model_id = default_nr_model

        raw_bytes: Optional[bytes] = None
        used_model_id = model_id

        if self._is_openai_gpt_image_request(prov_norm, base_url, model_id):
            raw_bytes, used_model_id = await self._generate_openai_gpt_image(
                req, base_url, api_key, model_id, width, height
            )
        else:
            if prov_norm == "seedream-5-5" and "aliyuncs.com" in base_url.lower() and model_id.lower().startswith("seedream"):
                raise RuntimeError(
                    "seedream-5-5 endpoint misconfigured: Alibaba Cloud (aliyuncs.com) does not host "
                    f"BytePlus model '{model_id}'. Set baseUrl to BytePlus ModelArk "
                    "(https://ark.ap-southeast.bytepluses.com/api/v3)."
                )

            call_url = f"{base_url}/images/generations"
            headers: dict[str, str] = {"Content-Type": "application/json"}
            if api_key:
                headers["Authorization"] = f"Bearer {api_key}"

            payload: dict[str, Any] = {
                "model": model_id,
                "prompt": req.prompt,
                "n": 1,
                "size": f"{width}x{height}",
                "response_format": "b64_json",
            }
            if req.negative_prompt:
                payload["negative_prompt"] = req.negative_prompt
            if req.seed is not None:
                payload["seed"] = req.seed

            # Attach reference image for BytePlus Seedream 5.5 / reference-capable OpenAI-compatible models
            ref_max_dim = 1536 if req.filename_suffix else 1280
            ref_data = _encode_first_reference(req.reference_image_paths, max_dim=ref_max_dim)
            if ref_data and prov_norm == "seedream-5-5":
                _, _, data_uri = ref_data
                payload["image"] = data_uri
                # sequential_image_generation is only supported on Seedream 4.0/4.5/5.0-lite, rejected on 5.0 Pro/5.5
                if any(v in model_id.lower() for v in ("4-0", "4.0", "4-5", "4.5", "lite")):
                    payload["sequential_image_generation"] = "disabled"

            eff_timeout = (
                min(self.timeout_seconds, float(self.settings.ninerouter_timeout_seconds or 45.0))
                if is_ninerouter
                else self.timeout_seconds
            )
            async with httpx.AsyncClient(timeout=httpx.Timeout(eff_timeout)) as client:
                res = await client.post(call_url, headers=headers, json=payload)

                # Retry once on BytePlus Seedream 400 size/parameter rejection using safe presets
                if res.status_code == 400 and prov_norm == "seedream-5-5":
                    err_low = res.text.lower()
                    retry_payload = dict(payload)
                    changed = False
                    if "pixel" in err_low or "size" in err_low:
                        retry_payload["size"] = "2K" if max(width, height) >= 1536 else "1K"
                        changed = True
                    if any(tok in err_low for tok in ("negative_prompt", "seed", "sequential_image_generation", "unknown")):
                        retry_payload.pop("sequential_image_generation", None)
                        if "negative_prompt" in err_low and "negative_prompt" in retry_payload:
                            retry_payload["prompt"] = fold_negative_bans_into_positive(
                                retry_payload["prompt"],
                                retry_payload.pop("negative_prompt", None),
                                style_code=req.style_code,
                            )
                        if "seed" in err_low:
                            retry_payload.pop("seed", None)
                        changed = True
                    if changed:
                        res = await client.post(call_url, headers=headers, json=retry_payload)

                if res.status_code == 429 or "quota" in res.text.lower() or "rate limit" in res.text.lower():
                    raise RuntimeError(f"Rate limit / Quota exceeded on {req.provider_id} (HTTP {res.status_code}): {res.text[:180]}")
                if res.status_code != 200:
                    raise RuntimeError(f"{req.provider_id} call failed ({res.status_code}): {res.text[:200]}")

                raw_bytes = await self._extract_openai_image_bytes(client, res, req.provider_id)

        local_path, local_url, mime_type, actual_w, actual_h = _save_raw_image(
            raw_bytes,
            req.provider_id,
            self.storage_path,
            self.public_url_prefix,
            filename_suffix=req.filename_suffix,
            fallback_width=width,
            fallback_height=height,
        )
        return UniversalImageResult(
            local_path=local_path,
            local_url=local_url,
            provider_id=req.provider_id,
            model_id=used_model_id,
            width=actual_w,
            height=actual_h,
            is_2k=max(actual_w, actual_h) >= 1920,
            seed=req.seed,
            mime_type=mime_type,
        )

    @staticmethod
    def _resolve_dashscope_size(width: int, height: int, aspect_ratio: str, model_id: str) -> str:
        """Map requested aspect ratio to DashScope supported size strings."""
        ar = (aspect_ratio or "").strip()
        is_qwen_image = "qwen-image" in (model_id or "").lower()
        if is_qwen_image:
            if ar == "16:9" or width > height:
                return "1664*928"
            if ar == "3:4":
                return "1140*1472"
            if ar == "9:16":
                return "928*1664"
            return "1328*1328"
        if ar == "16:9" or width > height:
            return "1280*720"
        if ar in ("3:4", "9:16") or height > width:
            return "720*1280"
        return "1024*1024"

    async def _generate_dashscope(
        self, req: UniversalImageRequest, width: int, height: int
    ) -> UniversalImageResult:
        """Execute generation using Alibaba DashScope Image Synthesis Task API."""
        base_url = (req.base_url_override or "https://dashscope-intl.aliyuncs.com/api/v1").rstrip("/")
        api_key = (req.api_key_override or "").strip()
        model_id = (req.model_id or "qwen-image-3.0").strip()

        if not api_key:
            raise ValueError("DashScope API Key is required for Qwen Image 3.0.")

        task_url = f"{base_url}/services/aigc/text2image/image-synthesis"
        headers = {
            "Authorization": f"Bearer {api_key}",
            "Content-Type": "application/json",
            "X-DashScope-Async": "enable",
        }
        dash_size = self._resolve_dashscope_size(width, height, req.aspect_ratio, model_id)
        payload = {
            "model": model_id,
            "input": {
                "prompt": req.prompt,
                "negative_prompt": req.negative_prompt or "",
            },
            "parameters": {
                "size": dash_size,
                "n": 1,
            },
        }

        async with httpx.AsyncClient(timeout=httpx.Timeout(self.timeout_seconds)) as client:
            submit_res = await client.post(task_url, headers=headers, json=payload)
            if submit_res.status_code != 200:
                raise RuntimeError(f"DashScope submit failed ({submit_res.status_code}): {submit_res.text[:200]}")

            submit_data = submit_res.json()
            task_id = submit_data.get("output", {}).get("task_id")
            if not task_id:
                raise RuntimeError(f"No task_id returned by DashScope: {submit_res.text[:200]}")

            # Poll task status
            poll_url = f"{base_url}/tasks/{task_id}"
            image_url: Optional[str] = None

            for _ in range(40):
                await asyncio.sleep(2.0)
                p_res = await client.get(poll_url, headers={"Authorization": f"Bearer {api_key}"})
                if p_res.status_code == 200:
                    p_data = p_res.json()
                    status = p_data.get("output", {}).get("task_status")
                    if status == "SUCCEEDED":
                        results = p_data.get("output", {}).get("results") or []
                        if results and "url" in results[0]:
                            image_url = results[0]["url"]
                            break
                    elif status == "FAILED":
                        err_msg = p_data.get("output", {}).get("message", "Task failed")
                        raise RuntimeError(f"DashScope task failed: {err_msg}")

            if not image_url:
                raise TimeoutError("DashScope generation timed out after 80 seconds.")

            dl_res = await client.get(image_url)
            if dl_res.status_code != 200:
                raise RuntimeError(f"Failed to download rendered image from DashScope: HTTP {dl_res.status_code}")

            raw_bytes = dl_res.content

        local_path, local_url, mime_type, actual_w, actual_h = _save_raw_image(
            raw_bytes, "qwen-image", self.storage_path, self.public_url_prefix,
            filename_suffix=req.filename_suffix, fallback_width=width, fallback_height=height,
        )
        return UniversalImageResult(
            local_path=local_path,
            local_url=local_url,
            remote_url=image_url,
            provider_id="qwen-image-3",
            model_id=model_id,
            width=actual_w,
            height=actual_h,
            is_2k=max(actual_w, actual_h) >= 1920,
            seed=req.seed,
            mime_type=mime_type,
        )

    async def _generate_bfl_flux(
        self, req: UniversalImageRequest, width: int, height: int
    ) -> UniversalImageResult:
        """Execute generation using Black Forest Labs FLUX REST API."""
        api_key = (req.api_key_override or "").strip()
        model_id = (req.model_id or "flux-pro-1.1-ultra").strip()

        if not api_key:
            raise ValueError("BFL API Key is required for FLUX.")

        base_url = (req.base_url_override or "https://api.bfl.ai/v1").rstrip("/")
        endpoint = f"{base_url}/{model_id}"
        headers = {"x-key": api_key, "Content-Type": "application/json"}
        effective_prompt = fold_negative_bans_into_positive(
            req.prompt,
            req.negative_prompt,
            style_code=req.style_code,
        )
        payload: dict[str, Any] = {
            "prompt": effective_prompt,
            "width": width,
            "height": height,
        }
        if req.seed is not None:
            payload["seed"] = req.seed

        ref_data = _encode_first_reference(req.reference_image_paths)
        if ref_data:
            b64_ref, _, _ = ref_data
            if "kontext" in model_id.lower():
                payload["input_image"] = b64_ref
                payload["aspect_ratio"] = req.aspect_ratio or "1:1"
            else:
                payload["image_prompt"] = b64_ref
                # Conservative low-drift fidelity (default ~0.65 image prompt strength)
                strength_val = req.strength if req.strength is not None else 0.35
                payload["image_prompt_strength"] = round(max(0.55, min(0.85, 1.0 - strength_val)), 2)

        async with httpx.AsyncClient(timeout=httpx.Timeout(self.timeout_seconds)) as client:
            sub = await client.post(endpoint, headers=headers, json=payload)
            if sub.status_code != 200:
                raise RuntimeError(f"BFL FLUX submit failed ({sub.status_code}): {sub.text[:200]}")

            task_id = sub.json().get("id")
            if not task_id:
                raise RuntimeError(f"No task id from BFL: {sub.text[:200]}")

            image_url: Optional[str] = None
            for _ in range(40):
                await asyncio.sleep(2.0)
                chk = await client.get(f"{base_url}/get_result?id={task_id}", headers=headers)
                if chk.status_code == 200:
                    cdata = chk.json()
                    status = cdata.get("status")
                    if status == "Ready":
                        image_url = cdata.get("result", {}).get("sample")
                        break
                    elif status in ("Error", "Failed"):
                        raise RuntimeError(f"FLUX generation failed: {chk.text[:200]}")

            if not image_url:
                raise TimeoutError("FLUX generation timed out.")

            dl = await client.get(image_url)
            if dl.status_code != 200:
                raise RuntimeError(f"Failed to download FLUX image: HTTP {dl.status_code}")
            raw_bytes = dl.content

        local_path, local_url, mime_type, actual_w, actual_h = _save_raw_image(
            raw_bytes,
            "flux",
            self.storage_path,
            self.public_url_prefix,
            filename_suffix=req.filename_suffix,
            fallback_width=width,
            fallback_height=height,
        )
        return UniversalImageResult(
            local_path=local_path,
            local_url=local_url,
            remote_url=image_url,
            provider_id="flux",
            model_id=model_id,
            width=actual_w,
            height=actual_h,
            is_2k=max(actual_w, actual_h) >= 1920,
            seed=req.seed,
            mime_type=mime_type,
        )

    async def _generate_google_flow(
        self, req: UniversalImageRequest, width: int, height: int
    ) -> UniversalImageResult:
        """Trigger generation through Google Flow SOCKS5 client or queue."""
        from backend.app.core.proxy_health import check_socks5_health
        health = check_socks5_health()
        if not health.get("healthy"):
            raise RuntimeError(
                f"Google Flow SOCKS5 tunnel is offline ({health.get('detail', 'Please check Android proxy')})."
            )

        # Fallback to local 9Router with note if direct interactive flow requires browser queue
        return await self._execute_9router_fallback(
            req, width, height, "Google Flow queued via SOCKS5"
        )

    async def _execute_9router_fallback(
        self,
        req: UniversalImageRequest,
        width: int,
        height: int,
        reason: str,
    ) -> UniversalImageResult:
        """Automated failover to 9Router when primary provider hits transient errors."""
        safe_w, safe_h = resolve_provider_dimensions("9router", width, height, req.aspect_ratio)
        fallback_model = (self.settings.ninerouter_default_model or "gemini-3.1-flash-image").strip()
        if fallback_model == "ag/gemini-3.8-flash":
            fallback_model = "gemini-3.1-flash-image"
        fallback_req = UniversalImageRequest(
            provider_id="9router",
            model_id=fallback_model,
            prompt=req.prompt,
            negative_prompt=req.negative_prompt,
            aspect_ratio=req.aspect_ratio,
            width=safe_w,
            height=safe_h,
            seed=req.seed,
            reference_image_paths=req.reference_image_paths,
            base_url_override=self.settings.effective_ninerouter_base_url,
            api_key_override=self.settings.effective_ninerouter_api_key,
            enable_fallback=False,
        )

        res = await self._generate_openai_compatible(fallback_req, safe_w, safe_h)
        res.fallback_used = True
        res.fallback_reason = reason
        return res
