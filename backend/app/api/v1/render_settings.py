import base64
from datetime import datetime, timezone
import hashlib
import json
from pathlib import Path
import sqlite3
from typing import Any, Dict, List, Literal, Optional
from urllib.parse import urlparse
import uuid

from cryptography.fernet import Fernet, InvalidToken
from fastapi import APIRouter, Depends, HTTPException, status
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from backend.app.api.deps import get_current_user, get_session
from backend.app.api.v1.projects import verify_project_access
from backend.app.infrastructure.database.models.project import ProjectModel
from backend.app.infrastructure.database.models.auth import UserModel
from pydantic import BaseModel, Field
import structlog

from backend.app.core.config import get_settings
from backend.app.infrastructure.universal_image_adapter import (
    UniversalImageAdapter,
    UniversalImageRequest,
)

logger = structlog.get_logger(__name__)

router = APIRouter(prefix="/projects", tags=["Render Settings"])


def _get_db_path() -> Path:
    settings = get_settings()
    if settings.database_path.is_absolute():
        return settings.database_path
    project_root = Path(__file__).resolve().parent.parent.parent.parent.parent
    candidate = project_root / settings.database_path
    if candidate.parent.exists():
        return candidate
    return Path("movieai_producer.db")


def get_db():
    db_path = _get_db_path()
    db_path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(str(db_path))
    conn.row_factory = sqlite3.Row
    conn.execute("""
        CREATE TABLE IF NOT EXISTS project_render_settings (
            project_id TEXT PRIMARY KEY,
            active_provider_id TEXT NOT NULL,
            apply_to_all_scenes INTEGER NOT NULL DEFAULT 1,
            provider_configs_json TEXT NOT NULL,
            free_portals_json TEXT NOT NULL,
            video_portals_json TEXT NOT NULL DEFAULT '[]',
            updated_at DATETIME DEFAULT CURRENT_TIMESTAMP
        )
    """)
    try:
        conn.execute("ALTER TABLE project_render_settings ADD COLUMN video_portals_json TEXT NOT NULL DEFAULT '[]'")
        conn.commit()
    except sqlite3.OperationalError:
        pass  # Column already exists
    return conn


def _get_fernet() -> Fernet:
    settings = get_settings()
    secret = (settings.jwt_secret_key or "default-secret-key-32-chars-long!").encode("utf-8")
    derived = base64.urlsafe_b64encode(hashlib.sha256(secret).digest())
    return Fernet(derived)


def encrypt_key(plain_key: str) -> str:
    if not plain_key or not plain_key.strip():
        return ""
    clean = plain_key.strip()
    if clean.startswith("enc:"):
        return clean
    f = _get_fernet()
    cipher = f.encrypt(clean.encode("utf-8")).decode("utf-8")
    return f"enc:{cipher}"


def decrypt_key(stored_key: str) -> str:
    if not stored_key or not stored_key.strip():
        return ""
    clean = stored_key.strip()
    if not clean.startswith("enc:"):
        return clean
    f = _get_fernet()
    try:
        raw_cipher = clean[4:]
        return f.decrypt(raw_cipher.encode("utf-8")).decode("utf-8")
    except InvalidToken:
        logger.warning("invalid_fernet_token_cannot_decrypt_key", detail="Fernet token invalid or key changed")
        return ""
    except Exception as e:
        logger.warning("failed_decrypting_api_key", error=str(e))
        return ""


LEGACY_IMAGE_PROVIDERS = frozenset(
    {"9router", "nine_router", "ag_gemini_flash", "antigravity"}
)

_MUSE_IMAGE_ALIASES = frozenset(
    {
        "muse_image",
        "meta-muse",
        "meta_muse",
        "muse-image",
        "muse-image-1.0",
        "meta-muse-image",
        "dev-meta",
        "meta-ai",
    }
)

SUPPORTED_IMAGE_PROVIDERS = ("google_flow", "muse_image")


def normalize_provider_id(provider_id: Optional[str]) -> Optional[str]:
    """Normalize provider ID aliases for consistent comparisons.

    Canonical forms: ``google-flow`` (Google Flow) and ``muse_image``
    (all Muse Image aliases, including the legacy ``meta-muse`` id).
    """
    if not provider_id:
        return None
    clean = provider_id.strip().lower()
    if clean in ("google_flow", "googleflow"):
        return "google-flow"
    if clean in _MUSE_IMAGE_ALIASES:
        return "muse_image"
    return clean


def is_legacy_image_provider(provider_id: Optional[str]) -> bool:
    if not provider_id:
        return False
    return provider_id.strip().lower() in LEGACY_IMAGE_PROVIDERS


def remap_legacy_active_provider(provider_id: Optional[str]) -> Optional[str]:
    """Remap a stored DB active provider to the strict scope.

    Legacy ``9router``/``ag_gemini_flash`` rows become ``google-flow``
    so existing projects keep working; Muse aliases become
    ``muse_image``. Other values pass through normalized.
    """
    if not provider_id:
        return provider_id
    if is_legacy_image_provider(provider_id):
        return "google-flow"
    return normalize_provider_id(provider_id) or provider_id


def legacy_provider_rejection(provider_id: str) -> HTTPException:
    return HTTPException(
        status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
        detail={
            "error_code": "LEGACY_IMAGE_PROVIDER_REJECTED",
            "message": (
                f"Provider gambar '{provider_id}' sudah tidak didukung. "
                "Gunakan google_flow atau muse_image."
            ),
            "received_provider": provider_id,
            "supported_providers": list(SUPPORTED_IMAGE_PROVIDERS),
        },
    )


def _lookup_provider_config(
    configs: Dict[str, Any], provider_id: Optional[str]
) -> tuple[Optional[str], Optional[Dict[str, Any]]]:
    """Find matching key and config dict in provider_configs_json, handling alias variants."""
    if not provider_id or not isinstance(configs, dict):
        return None, None
    if provider_id in configs:
        return provider_id, configs[provider_id]
    norm_target = normalize_provider_id(provider_id)
    for key, cfg in configs.items():
        if normalize_provider_id(key) == norm_target:
            return key, cfg
    return None, None


def get_project_render_config(project_id: str) -> Optional[dict]:
    """Retrieve project render configuration with active provider, decrypted API key, and settings."""
    try:
        conn = get_db()
        row = conn.execute(
            "SELECT * FROM project_render_settings WHERE project_id = ?",
            (str(project_id),),
        ).fetchone()
        conn.close()
        if not row:
            return None
        raw_configs = {}
        try:
            raw_configs = json.loads(row["provider_configs_json"])
        except Exception:
            raw_configs = {}

        active_prov = remap_legacy_active_provider(row["active_provider_id"])
        _, cfg = _lookup_provider_config(raw_configs, active_prov)
        cfg = cfg or {}
        stored_key = cfg.get("apiKey", "")
        decrypted_key = decrypt_key(stored_key) if stored_key else ""
        return {
            "project_id": row["project_id"],
            "active_provider_id": active_prov,
            "apply_to_all_scenes": bool(row["apply_to_all_scenes"]),
            "base_url": cfg.get("baseUrl"),
            "api_key": decrypted_key,
            "model_id": cfg.get("modelId"),
            "custom_model_id": cfg.get("customModelId"),
            "configs": raw_configs,
        }
    except Exception as e:
        logger.warning("failed_reading_project_render_config", project_id=project_id, error=str(e))
        return None


def _resolve_effective_render_provider_inner(
    project_id: Optional[str],
    requested_provider: Optional[str],
    requested_model: Optional[str] = None,
    ignored_override_values: tuple[Optional[str], ...] = ("default", None),
    default_provider: str = "google_flow",
    default_model: Optional[str] = None,
    respect_request_provider: bool = False,
) -> dict[str, Any]:
    """Resolve effective render provider & model respecting global apply_to_all_scenes precedence.

    When project_render_settings has apply_to_all_scenes=True and an active_provider_id,
    the saved global provider takes precedence over stale/implicit per-request provider values
    (e.g. a stale frontend sending a legacy provider/model pair), unless
    ``respect_request_provider=True`` is explicitly requested (e.g. Add Character modal selector).
    """
    render_cfg = get_project_render_config(str(project_id)) if project_id else None
    active_prov_id = render_cfg.get("active_provider_id") if render_cfg else None
    apply_all = bool(render_cfg.get("apply_to_all_scenes", True)) if render_cfg else False

    req_prov_clean = requested_provider.strip() if isinstance(requested_provider, str) and requested_provider.strip() else None
    ignored_norms = {normalize_provider_id(v) for v in ignored_override_values if v is not None}
    req_prov_norm = normalize_provider_id(req_prov_clean)
    is_ignored_req = (req_prov_clean is None) or (req_prov_clean in ignored_override_values) or (req_prov_norm in ignored_norms)

    # Explicit legacy image providers on new API requests are rejected,
    # unless the endpoint declared them as ignored legacy defaults
    # (e.g. bible character preview's historical ag_gemini_flash default).
    if (
        req_prov_clean is not None
        and is_legacy_image_provider(req_prov_clean)
        and req_prov_norm not in ignored_norms
        and req_prov_clean.lower() not in {str(v).lower() for v in ignored_override_values if v is not None}
    ):
        raise legacy_provider_rejection(req_prov_clean)

    if respect_request_provider and not is_ignored_req and req_prov_clean is not None:
        if render_cfg:
            matched_key, cfg_override = _lookup_provider_config(render_cfg.get("configs", {}), req_prov_clean)
            if cfg_override is not None and matched_key is not None:
                stored_key = cfg_override.get("apiKey", "")
                return {
                    "provider_id": matched_key,
                    "model_id": requested_model or cfg_override.get("modelId"),
                    "base_url": cfg_override.get("baseUrl"),
                    "api_key": decrypt_key(stored_key) if stored_key else "",
                    "use_universal_adapter": True,
                    "render_cfg": render_cfg,
                    "apply_all": apply_all,
                }
        return {
            "provider_id": req_prov_norm or req_prov_clean,
            "model_id": requested_model,
            "base_url": None,
            "api_key": "",
            "use_universal_adapter": True,
            "render_cfg": render_cfg,
            "apply_all": apply_all,
        }

    if render_cfg and apply_all and active_prov_id:
        # Global Acuan is locked across the project; only reuse requested_model if the request
        # actually targeted the same provider (or omitted provider).
        same_provider = (req_prov_clean is None) or (req_prov_norm == normalize_provider_id(active_prov_id))
        model_to_use = (requested_model if same_provider and requested_model else None) or render_cfg.get("model_id")
        return {
            "provider_id": active_prov_id,
            "model_id": model_to_use,
            "base_url": render_cfg.get("base_url"),
            "api_key": render_cfg.get("api_key"),
            "use_universal_adapter": True,
            "render_cfg": render_cfg,
            "apply_all": True,
        }

    if render_cfg and not is_ignored_req:
        matched_key, cfg_override = _lookup_provider_config(render_cfg.get("configs", {}), req_prov_clean)
        if cfg_override is not None and matched_key is not None:
            stored_key = cfg_override.get("apiKey", "")
            return {
                "provider_id": matched_key,
                "model_id": requested_model or cfg_override.get("modelId"),
                "base_url": cfg_override.get("baseUrl"),
                "api_key": decrypt_key(stored_key) if stored_key else "",
                "use_universal_adapter": True,
                "render_cfg": render_cfg,
                "apply_all": apply_all,
            }

    if render_cfg and active_prov_id:
        return {
            "provider_id": active_prov_id,
            "model_id": requested_model or render_cfg.get("model_id"),
            "base_url": render_cfg.get("base_url"),
            "api_key": render_cfg.get("api_key"),
            "use_universal_adapter": True,
            "render_cfg": render_cfg,
            "apply_all": apply_all,
        }

    fallback_prov = (req_prov_clean or default_provider).lower().strip()
    return {
        "provider_id": fallback_prov,
        "model_id": requested_model or default_model,
        "base_url": None,
        "api_key": None,
        "use_universal_adapter": False,
        "render_cfg": render_cfg,
        "apply_all": False,
    }



def resolve_effective_render_provider(
    project_id: Optional[str],
    requested_provider: Optional[str],
    requested_model: Optional[str] = None,
    ignored_override_values: tuple[Optional[str], ...] = ("default", None),
    default_provider: str = "google_flow",
    default_model: Optional[str] = None,
    respect_request_provider: bool = False,
) -> dict[str, Any]:
    """Resolve provider, then guard against a non-explicit ``mock`` default.

    Mock remains available only when a caller explicitly requests it
    (``requested_provider="mock"``). When mock would otherwise come from
    a stored DB row or env default, it is remapped to ``muse_image``
    (the primary Regen provider) using the project's Muse config when
    present, so generation never silently lands on Offline Fallback.
    """
    resolved = _resolve_effective_render_provider_inner(
        project_id=project_id,
        requested_provider=requested_provider,
        requested_model=requested_model,
        ignored_override_values=ignored_override_values,
        default_provider=default_provider,
        default_model=default_model,
        respect_request_provider=respect_request_provider,
    )
    if normalize_provider_id(resolved.get("provider_id")) != "mock":
        return resolved
    if normalize_provider_id(requested_provider) == "mock":
        return resolved

    render_cfg = resolved.get("render_cfg") or {}
    _, muse_cfg = _lookup_provider_config(render_cfg.get("configs", {}), "muse_image")
    muse_cfg = muse_cfg or {}
    stored_muse_key = muse_cfg.get("apiKey", "")
    return {
        "provider_id": "muse_image",
        "model_id": requested_model or muse_cfg.get("modelId"),
        "base_url": muse_cfg.get("baseUrl"),
        "api_key": decrypt_key(stored_muse_key) if stored_muse_key else "",
        "use_universal_adapter": True,
        "render_cfg": render_cfg,
        "apply_all": resolved.get("apply_all", False),
    }

def mask_key(key: str) -> str:
    if not key or len(key) < 6:
        return ""
    return f"{key[:4]}••••{key[-4:]}"


class ProviderConfig(BaseModel):
    baseUrl: str
    apiKey: str = ""
    modelId: str
    customModelId: Optional[str] = None


class FreePortal(BaseModel):
    id: str
    name: str
    url: str
    note: Optional[str] = None


class RenderSettingsPayload(BaseModel):
    activeProviderId: str
    applyToAllScenes: bool = True
    configs: Dict[str, ProviderConfig]
    freePortals: List[FreePortal] = []
    videoPortals: List[FreePortal] = []


class TestKeyPayload(BaseModel):
    providerId: str
    baseUrl: str
    apiKey: Optional[str] = ""
    modelId: Optional[str] = None


class UniversalGeneratePayload(BaseModel):
    prompt: str = ""
    negative_prompt: Optional[str] = None
    aspect_ratio: str = "16:9"
    width: Optional[int] = None
    height: Optional[int] = None
    seed: Optional[int] = None
    reference_image_paths: Optional[List[str]] = None
    provider_id_override: Optional[str] = None
    model_id_override: Optional[str] = None
    project_id: Optional[str] = None
    scene_id: Optional[str] = None
    shot_id: Optional[str] = None
    scope_mode: Literal["scene_scope", "shot_scope", "single_block", "time_coded"] = "scene_scope"
    timecode_window: Optional[Dict[str, Any]] = None
    trace_id: Optional[str] = None


@router.put("/{project_id}/render-provider", status_code=status.HTTP_200_OK)
async def save_render_settings(
    project_id: str,
    payload: RenderSettingsPayload,
    current_user: UserModel = Depends(get_current_user),
    session: AsyncSession = Depends(get_session),
):
    """Save global AI render provider settings with Fernet key encryption and mask preservation."""
    await verify_project_access(project_id, current_user, session, require_manage=True)
    conn = get_db()
    row = conn.execute(
        "SELECT provider_configs_json FROM project_render_settings WHERE project_id = ?",
        (project_id,),
    ).fetchone()

    existing_configs: Dict[str, Any] = {}
    if row and row["provider_configs_json"]:
        try:
            existing_configs = json.loads(row["provider_configs_json"])
        except Exception:
            existing_configs = {}

    # --- Strict-scope validation of the active image provider -------------------
    if is_legacy_image_provider(payload.activeProviderId):
        raise legacy_provider_rejection(payload.activeProviderId)

    canonical_active_provider = normalize_provider_id(payload.activeProviderId) or payload.activeProviderId
    if canonical_active_provider not in ("google-flow", "muse_image"):
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
            detail={
                "error_code": "UNSUPPORTED_IMAGE_PROVIDER",
                "message": (
                    f"Provider gambar aktif '{payload.activeProviderId}' tidak didukung. "
                    "Gunakan google_flow atau muse_image."
                ),
                "received_provider": payload.activeProviderId,
                "supported_providers": list(SUPPORTED_IMAGE_PROVIDERS),
            },
        )

    # Normalize incoming config keys to canonical ids (meta-muse -> muse_image).
    incoming_configs: Dict[str, Any] = {}
    for raw_pid, cfg in payload.configs.items():
        canon_pid = normalize_provider_id(raw_pid) or raw_pid
        incoming_configs[canon_pid] = cfg.model_dump()

    if canonical_active_provider == "muse_image":
        muse_cfg = incoming_configs.get("muse_image") or {}
        _, existing_muse_cfg = _lookup_provider_config(existing_configs, "muse_image")
        existing_muse_cfg = existing_muse_cfg or {}
        field_errors: Dict[str, str] = {}
        parsed = urlparse((muse_cfg.get("baseUrl") or "").strip())
        if parsed.scheme not in ("http", "https") or not parsed.netloc:
            field_errors["baseUrl"] = (
                "Muse Image base_url wajib berupa URL http/https yang valid "
                "(mis. https://api.meta.ai/v1)."
            )
        incoming_key = (muse_cfg.get("apiKey") or "").strip()
        has_existing_key = bool((existing_muse_cfg.get("apiKey") or "").strip())
        if has_existing_key:
            key_ok = bool(incoming_key)  # masked preserve or a fresh key
        else:
            key_ok = bool(incoming_key) and "••••" not in incoming_key
        if not key_ok:
            field_errors["apiKey"] = (
                "Muse Image API key wajib diisi saat provider muse_image aktif."
            )
        if field_errors:
            raise HTTPException(
                status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
                detail={
                    "error_code": "MUSE_IMAGE_CONFIG_INVALID",
                    "message": "Konfigurasi Muse Image tidak valid.",
                    "fields": field_errors,
                },
            )

    merged_configs: Dict[str, Any] = dict(existing_configs)
    for pid, cfg_dict in incoming_configs.items():
        input_key = (cfg_dict.get("apiKey") or "").strip()
        _, existing_cfg = _lookup_provider_config(existing_configs, pid)
        existing_cfg = existing_cfg or {}

        # Preserve existing encrypted key if user passed back a masked string,
        # or (Muse Image only) left the field empty while a stored key exists.
        if "••••" in input_key and existing_cfg.get("apiKey"):
            cfg_dict["apiKey"] = existing_cfg.get("apiKey", "")
        elif not input_key and pid == "muse_image" and existing_cfg.get("apiKey"):
            cfg_dict["apiKey"] = existing_cfg.get("apiKey", "")
        elif input_key:
            # Encrypt new API key
            cfg_dict["apiKey"] = encrypt_key(input_key)
        else:
            cfg_dict["apiKey"] = ""

        merged_configs[pid] = cfg_dict

    conn.execute(
        """
        INSERT INTO project_render_settings
            (project_id, active_provider_id, apply_to_all_scenes, provider_configs_json, free_portals_json, video_portals_json, updated_at)
        VALUES (?, ?, ?, ?, ?, ?, CURRENT_TIMESTAMP)
        ON CONFLICT(project_id) DO UPDATE SET
            active_provider_id = excluded.active_provider_id,
            apply_to_all_scenes = excluded.apply_to_all_scenes,
            provider_configs_json = excluded.provider_configs_json,
            free_portals_json = excluded.free_portals_json,
            video_portals_json = excluded.video_portals_json,
            updated_at = CURRENT_TIMESTAMP
        """,
        (
            project_id,
            canonical_active_provider,
            int(payload.applyToAllScenes),
            json.dumps(merged_configs),
            json.dumps([p.model_dump() for p in payload.freePortals]),
            json.dumps([p.model_dump() for p in payload.videoPortals]),
        ),
    )
    conn.commit()
    conn.close()

    return {
        "status": "saved",
        "projectId": project_id,
        "activeProviderId": canonical_active_provider,
        "applyToAllScenes": payload.applyToAllScenes,
    }


@router.get("/{project_id}/render-provider", status_code=status.HTTP_200_OK)
async def get_render_settings(
    project_id: str,
    current_user: UserModel = Depends(get_current_user),
    session: AsyncSession = Depends(get_session),
):
    """Retrieve global AI render provider settings with masked API keys."""
    await verify_project_access(project_id, current_user, session)
    conn = get_db()
    row = conn.execute(
        "SELECT * FROM project_render_settings WHERE project_id = ?",
        (project_id,),
    ).fetchone()
    conn.close()

    if not row:
        return {"configured": False, "projectId": project_id}

    raw_configs: Dict[str, Any] = {}
    try:
        raw_configs = json.loads(row["provider_configs_json"])
    except Exception:
        raw_configs = {}

    masked_configs: Dict[str, Any] = {}
    for pid, cfg in raw_configs.items():
        stored_key = cfg.get("apiKey", "")
        decrypted = decrypt_key(stored_key) if stored_key else ""
        canon_pid = remap_legacy_active_provider(pid) or pid
        masked_configs[canon_pid] = {
            **cfg,
            "apiKey": mask_key(decrypted),
        }

    free_portals: List[Any] = []
    try:
        free_portals = json.loads(row["free_portals_json"])
    except Exception:
        free_portals = []

    video_portals: List[Any] = []
    try:
        video_portals = json.loads(row["video_portals_json"])
    except Exception:
        video_portals = []

    return {
        "configured": True,
        "projectId": row["project_id"],
        "activeProviderId": remap_legacy_active_provider(row["active_provider_id"]),
        "applyToAllScenes": bool(row["apply_to_all_scenes"]),
        "configs": masked_configs,
        "freePortals": free_portals,
        "videoPortals": video_portals,
        "updatedAt": row["updated_at"],
    }


@router.post("/{project_id}/render-provider/test-key", status_code=status.HTTP_200_OK)
async def test_render_provider_key(
    project_id: str,
    payload: TestKeyPayload,
    current_user: UserModel = Depends(get_current_user),
    session: AsyncSession = Depends(get_session),
):
    """Probe / ping the provider API key & base URL to verify credentials before batch rendering."""
    await verify_project_access(project_id, current_user, session, require_manage=True)
    key_to_use = (payload.apiKey or "").strip()

    # If incoming key is masked or empty, lookup decrypted stored key
    if not key_to_use or "••••" in key_to_use:
        conn = get_db()
        row = conn.execute(
            "SELECT provider_configs_json FROM project_render_settings WHERE project_id = ?",
            (project_id,),
        ).fetchone()
        conn.close()
        if row and row["provider_configs_json"]:
            try:
                configs = json.loads(row["provider_configs_json"])
                _, matched_cfg = _lookup_provider_config(configs, payload.providerId)
                stored_key = (matched_cfg or {}).get("apiKey", "")
                key_to_use = decrypt_key(stored_key)
            except Exception:
                pass

    adapter = UniversalImageAdapter()
    result = await adapter.ping_connection(
        provider_id=payload.providerId,
        base_url=payload.baseUrl,
        api_key=key_to_use,
        model_id=payload.modelId,
    )
    return result


@router.post("/{project_id}/render-provider/generate", status_code=status.HTTP_200_OK)
async def generate_universal_render(
    project_id: str,
    payload: UniversalGeneratePayload,
    current_user: UserModel = Depends(get_current_user),
    session: AsyncSession = Depends(get_session),
):
    """Execute image generation using the project's persistent global render provider settings."""
    try:
        project_uuid = uuid.UUID(project_id)
    except (ValueError, TypeError):
        raise HTTPException(status_code=422, detail="Invalid project_id")
    await verify_project_access(str(project_uuid), current_user, session, require_manage=True)
    if payload.project_id and payload.project_id != project_id:
        raise HTTPException(status_code=422, detail="Payload project_id must match URL project_id")
    scene = None
    ShotModel = None
    if payload.scene_id:
        from backend.app.infrastructure.database.models.story import SceneModel, ShotModel
        try:
            scene_uuid = uuid.UUID(payload.scene_id)
        except (ValueError, TypeError):
            raise HTTPException(status_code=422, detail="Invalid scene_id")
        scene_result = await session.execute(select(SceneModel).where(
            SceneModel.id == scene_uuid, SceneModel.project_id == project_uuid
        ))
        scene = scene_result.scalar_one_or_none()
        if scene is None:
            raise HTTPException(status_code=404, detail="Scene not found in project")
        if payload.shot_id:
            try:
                shot_uuid = uuid.UUID(payload.shot_id)
            except (ValueError, TypeError):
                raise HTTPException(status_code=422, detail="Invalid shot_id")
            shot_result = await session.execute(select(ShotModel).where(
                ShotModel.id == shot_uuid, ShotModel.scene_id == scene_uuid
            ))
            if shot_result.scalar_one_or_none() is None:
                raise HTTPException(status_code=404, detail="Shot not found in scene")
    elif payload.shot_id:
        raise HTTPException(status_code=422, detail="shot_id requires scene_id")
    elif payload.scope_mode in ("scene_scope", "shot_scope", "time_coded"):
        raise HTTPException(status_code=422, detail="This scope_mode requires scene_id")
    if payload.trace_id:
        try:
            uuid.UUID(payload.trace_id)
        except ValueError:
            raise HTTPException(status_code=422, detail="trace_id must be a UUID")
    if payload.scope_mode in ("scene_scope", "shot_scope", "time_coded"):
        if not payload.scene_id:
            raise HTTPException(status_code=422, detail="scene_id required for scoped generation")
        if payload.shot_id is None and payload.scope_mode == "shot_scope":
            raise HTTPException(status_code=422, detail="shot_id required for shot_scope")
        if not payload.prompt.strip() and payload.scope_mode == "single_block":
            raise HTTPException(status_code=422, detail="prompt required")

    conn = get_db()
    row = conn.execute(
        "SELECT * FROM project_render_settings WHERE project_id = ?",
        (project_id,),
    ).fetchone()
    conn.close()

    if payload.provider_id_override and is_legacy_image_provider(payload.provider_id_override):
        raise legacy_provider_rejection(payload.provider_id_override)
    raw_provider_id = payload.provider_id_override or (
        row["active_provider_id"] if row else "google_flow"
    )
    provider_id = remap_legacy_active_provider(raw_provider_id) or raw_provider_id
    model_id = payload.model_id_override
    base_url = None
    decrypted_key = ""

    if row and row["provider_configs_json"]:
        try:
            configs = json.loads(row["provider_configs_json"])
            _, prov_cfg = _lookup_provider_config(configs, provider_id)
            prov_cfg = prov_cfg or {}
            base_url = prov_cfg.get("baseUrl")
            if not model_id:
                model_id = prov_cfg.get("modelId")
            stored_key = prov_cfg.get("apiKey", "")
            decrypted_key = decrypt_key(stored_key) if stored_key else ""
        except Exception:
            pass

    adapter = UniversalImageAdapter()
    # No scene_id keeps legacy unscoped prompt behavior. If scope is explicit,
    # use the validated authoritative records (resolution fails closed).
    resolved_prompt = payload.prompt
    resolved_negative = payload.negative_prompt
    effective_trace_id = payload.trace_id or str(uuid.uuid4())
    if payload.scene_id:
        from backend.app.services.scoped_prompt_resolver import resolve_scoped_image_prompt
        shot = None
        if payload.shot_id:
            shot = (await session.execute(select(ShotModel).where(
                ShotModel.id == uuid.UUID(payload.shot_id), ShotModel.scene_id == uuid.UUID(payload.scene_id)
            ))).scalar_one()
        resolved = resolve_scoped_image_prompt(
            project_id=str(project_uuid), scene_id=payload.scene_id, shot_id=payload.shot_id,
            scope_mode=payload.scope_mode, raw_prompt=payload.prompt,
            negative_prompt=payload.negative_prompt, timecode_window=payload.timecode_window,
            scene_record={"slugline": scene.slugline, "narrative_goal": scene.narrative_goal,
                          "scene_metadata": scene.scene_metadata or {}, "duration_target": scene.duration_target},
            shot_record=({"shot_number": shot.shot_number, "camera_code": shot.camera_code,
                          "lens_code": shot.lens_code, "comp_code": shot.comp_code,
                          "light_code": shot.light_code, "act_code": shot.act_code,
                          "speed_code": shot.speed_code,
                          "action_description": getattr(shot, "action_description", "")} if shot else None),
        )
        resolved_prompt = resolved["prompt"]
        resolved_negative = resolved["negative_prompt"]
        effective_trace_id = resolved["trace_id"]
    logger.info("executing_universal_render_with_scope", trace_id=effective_trace_id,
                project_id=project_id, scene_id=payload.scene_id, shot_id=payload.shot_id,
                scope_mode=payload.scope_mode, prompt_length=len(resolved_prompt))

    req = UniversalImageRequest(
        provider_id=provider_id,
        model_id=model_id,
        prompt=resolved_prompt,
        negative_prompt=resolved_negative,
        aspect_ratio=payload.aspect_ratio,
        width=payload.width,
        height=payload.height,
        seed=payload.seed,
        reference_image_paths=payload.reference_image_paths,
        base_url_override=base_url,
        api_key_override=decrypted_key,
        enable_fallback=False,
    )

    try:
        gen_res = await adapter.generate_image(req)
        return {
            "status": "success",
            "projectId": project_id,
            "data": gen_res.model_dump(),
        }
    except Exception as exc:
        raise HTTPException(
            status_code=status.HTTP_502_BAD_GATEWAY,
            detail=f"Generation failed via {provider_id}: {str(exc)}",
        )
