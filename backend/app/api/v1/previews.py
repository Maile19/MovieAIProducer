from datetime import datetime, timedelta, timezone
import time
import hashlib
import os
from pathlib import Path
from typing import Any
import uuid

from fastapi import APIRouter, Depends, HTTPException, status
from fastapi.responses import FileResponse
from pydantic import BaseModel, Field
from sqlalchemy import func, select
from sqlalchemy.orm.attributes import flag_modified
from sqlalchemy.ext.asyncio import AsyncSession
import structlog

from backend.app.api.deps import get_current_user, get_session
from backend.app.core.config import get_settings
from backend.app.core.media_cleanup import safe_delete_old_media_file_async
from backend.app.domain.screenwriter import PolyaScreenwriterEngine, sanitize_negative_prompts_for_style
from backend.app.domain.transpiler import LivePromptTranspiler
from backend.app.domain.flow_image_prompt_compiler import (
    compile_flow_image_prompt,
    flow_job_provenance_fields,
    resolve_flow_seed,
)
from backend.app.services.flow_observability import record_flow_metric
from backend.app.infrastructure.database.models.auth import UserModel
from backend.app.infrastructure.database.models.character import CharacterModel, CharacterStateModel
from backend.app.core.proxy_health import DEFAULT_SOCKS5_URL, get_cached_socks5_health
from backend.app.infrastructure.database.models.flow import FlowAccountModel, FlowImageJobModel, FlowSettingModel
from backend.app.services.scene_batch_orchestrator import resolve_target_background_candidate
from backend.app.infrastructure.database.models.pipeline import AssetModel
from backend.app.infrastructure.database.models.project import MasterProductionBibleModel, ProjectModel
from backend.app.infrastructure.database.models.story import SceneModel, ShotModel
from backend.app.domain.character_prompt_compiler import (
    build_scene_character_description,
    resolve_scene_cast,
)
from backend.app.infrastructure.reference_paths import (
    build_cast_reference_paths,
)
from backend.app.infrastructure.sd35_client import (
    ImageGenerationError,
    ImageGenerationRequest,
    RateLimitExceededError,
    ZeroGPUQuotaExceededError,
    get_image_provider,
)
from backend.app.api.v1.render_settings import (
    get_project_render_config,
    decrypt_key,
    normalize_provider_id,
    resolve_effective_render_provider,
)
from backend.app.infrastructure.universal_image_adapter import (
    UniversalImageAdapter,
    UniversalImageRequest,
)

logger = structlog.get_logger(__name__)

router = APIRouter(tags=["Visual Previews & Storyboard"])


# Short-lived idempotency registry for project preview POSTs (Phase 3):
# key -> monotonic timestamp of the last accepted generation request.
_PROJECT_PREVIEW_INFLIGHT: dict[str, float] = {}


async def _assert_socks5_healthy_for_flow(session: AsyncSession) -> None:
    """Pre-flight check before enqueueing Google Flow jobs from previews.

    Mirrors bible._assert_socks5_healthy_for_flow: fails fast with a
    structured 503 instead of letting the job sit queued silently while
    the worker loop is gated off by an unhealthy SOCKS5 tunnel.
    """
    stmt = select(FlowSettingModel).where(FlowSettingModel.key == "socks5_proxy")
    res = await session.execute(stmt)
    setting = res.scalar_one_or_none()
    proxy_url = setting.value if setting and setting.value else DEFAULT_SOCKS5_URL
    health = get_cached_socks5_health(proxy_url, ttl_seconds=3.0)
    if not health["healthy"]:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail={
                "error_code": "SOCKS5_PROXY_OFFLINE",
                "message": f"Proxy SOCKS5 Android ({health['proxy_url']}) sedang offline. Pastikan aplikasi SOCKS5 / reverse tunnel di HP Android sudah aktif.",
                "proxy_detail": health["detail"],
            },
        )

    acc_stmt = select(FlowAccountModel).where(FlowAccountModel.status.in_(["active", "busy", "cooldown"]))
    accounts = (await session.execute(acc_stmt)).scalars().all()
    if not accounts:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail={
                "error_code": "FLOW_NO_ACTIVE_ACCOUNTS",
                "message": "Belum ada akun Google Flow aktif/terdaftar di server. Tambahkan atau aktifkan akun Google Flow terlebih dahulu atau pilih muse_image di Render Provider.",
            },
        )


def _cast_member_payload(entry: dict[str, Any]) -> dict[str, Any]:
    ch = entry["character"]
    st = entry["state"] or {}
    return {
        "name": ch.get("name") or "",
        "character_dna": build_scene_character_description(ch.get("base_prompt")),
        "state_code": st.get("state_code") or "",
        "wardrobe": st.get("wardrobe") or "",
        "physical_damage": st.get("injuries_and_wear") or "",
        "emotional_anchor": st.get("expression_anchor") or "",
    }


def _character_match_payload(resolved: dict[str, Any]) -> dict[str, Any]:
    cast = resolved.get("cast") or []
    return {
        "fallback_first_char": bool(resolved.get("fallback_first_char")),
        "establishing": bool(resolved.get("establishing")),
        "unmatched": bool(resolved.get("unmatched")),
        "resolved_character_ids": [str(e["character"].get("id") or "") for e in cast],
        "ambiguous_characters": list(resolved.get("ambiguous_characters") or []),
        "cast": [
            {
                "character_id": str(e["character"].get("id") or ""),
                "name": e["character"].get("name"),
                "match_source": e.get("match_source"),
                "state_code": (e.get("state") or {}).get("state_code"),
                "state_source": e.get("state_source"),
            }
            for e in cast
        ],
    }


async def _resolve_cast_for_scene(
    session: AsyncSession,
    *,
    scene: SceneModel,
    dialogues: list[Any],
    shot_layers: dict[str, Any] | None,
) -> dict[str, Any]:
    chars = list(
        (
            await session.execute(
                select(CharacterModel)
                .where(CharacterModel.project_id == scene.project_id)
                .order_by(CharacterModel.created_at.asc())
            )
        ).scalars().all()
    )
    chars_dicts = [
        {
            "id": str(c.id),
            "name": c.name,
            "base_prompt": c.base_prompt,
            "closeup_image_url": c.closeup_image_url,
            "front_image_url": c.front_image_url,
            "dna_seed": c.dna_seed,
            "sheet_metadata": c.sheet_metadata if isinstance(c.sheet_metadata, dict) else {},
        }
        for c in chars
    ]
    states_by_char: dict[str, list[dict[str, Any]]] = {}
    all_states: list[CharacterStateModel] = []
    if chars:
        all_states = list(
            (
                await session.execute(
                    select(CharacterStateModel)
                    .where(CharacterStateModel.character_id.in_([c.id for c in chars]))
                    .order_by(CharacterStateModel.state_code.asc())
                )
            ).scalars().all()
        )
        for st in all_states:
            states_by_char.setdefault(str(st.character_id), []).append(
                {
                    "id": str(st.id),
                    "scene_id": str(st.scene_id) if st.scene_id else None,
                    "state_code": st.state_code,
                    "wardrobe": st.wardrobe,
                    "injuries_and_wear": st.injuries_and_wear,
                    "expression_anchor": st.expression_anchor,
                }
            )
    t_num = PolyaScreenwriterEngine._resolve_act_to_state_number(scene.act_number, 4) or 1
    resolved = resolve_scene_cast(
        characters=chars_dicts,
        states_by_char=states_by_char,
        narrative_goal=scene.narrative_goal or "",
        slugline=scene.slugline or "",
        dialogues=dialogues,
        shot_layers=shot_layers or {},
        scene_id=str(scene.id),
        preferred_state_code=f"#State 0{t_num}",
        scene_metadata=scene.scene_metadata if isinstance(scene.scene_metadata, dict) else None,
    )
    cast_entries = resolved["cast"]
    lead_entry = cast_entries[0] if cast_entries else None
    lead_char = None
    lead_state = None
    if lead_entry:
        lead_id = str(lead_entry["character"].get("id") or "")
        lead_char = next((c for c in chars if str(c.id) == lead_id), None)
        if lead_entry.get("state") and lead_entry["state"].get("id"):
            lead_state = next(
                (s for s in all_states if str(s.id) == str(lead_entry["state"]["id"])), None
            )
    lead_member = _cast_member_payload(lead_entry) if lead_entry else None
    return {
        "resolved": resolved,
        "lead_char": lead_char,
        "lead_state": lead_state,
        "lead_member": lead_member,
        "cast_members": [_cast_member_payload(e) for e in cast_entries[1:]],
        "cast_refs": [
            {
                "closeup": e["character"].get("closeup_image_url"),
                "front": (
                    None
                    if (
                        bool((e["character"].get("sheet_metadata") or {}).get("downstream_anchor_stale"))
                        and bool(((e["character"].get("sheet_metadata") or {}).get("front") or {}).get("anchor_stale", True))
                    )
                    else e["character"].get("front_image_url")
                ),
            }
            for e in cast_entries
        ],
        "cast_bindings": [
            {
                "character_id": str(e["character"].get("id") or ""),
                "name": e["character"].get("name"),
                "state_id": str(e["state"]["id"]) if e.get("state") and e["state"].get("id") else None,
                "state_code": (e.get("state") or {}).get("state_code"),
                "match_source": e.get("match_source"),
                "state_source": e.get("state_source"),
            }
            for e in cast_entries
        ],
        "subjectless": bool(resolved["establishing"]),
        "character_match": _character_match_payload(resolved),
        "seed": lead_entry["character"].get("dna_seed") if lead_entry else None,
    }


def _resolve_effective_negative_prompt(
    payload_negative: str | None,
    transpiled_negative: str | None,
    style_code: str,
) -> str:
    """Merge engine negative prompt with caller guidance and strip style-contradicting bans."""
    seen: set[str] = set()
    merged_tokens: list[str] = []
    for source in (transpiled_negative, payload_negative):
        if not source or not isinstance(source, str):
            continue
        for tok in source.split(","):
            t = tok.strip()
            if not t:
                continue
            low = t.lower()
            if low not in seen:
                seen.add(low)
                merged_tokens.append(t)
    if not merged_tokens:
        return ""
    sanitized = sanitize_negative_prompts_for_style([", ".join(merged_tokens)], style_code)
    return sanitized[0] if sanitized else ""


class GeneratePreviewRequest(BaseModel):
    prompt: str | None = Field(default=None, description="Custom prompt override; if omitted, compiled automatically")
    negative_prompt: str = Field(
        default="blurry, distorted, oversaturated, deformed, bad anatomy, lowres, text, watermark",
        description="Negative prompt guidance",
    )
    steps: int | None = Field(default=None, ge=1, le=50, description="Inference steps (default 28)")
    seed: int = Field(default=0, ge=0, le=2147483647, description="Seed for deterministic preview")
    randomize_seed: bool = Field(default=True, description="Whether to randomize seed")
    aspect_ratio: str = Field(default="16:9", description="16:9 (1024x576) or 1:1 (1024x1024)")
    provider: str | None = Field(default=None, description="Provider gambar: 'google_flow', 'muse_image', 'mock' (default mengikuti Settings)")
    model: str | None = Field(default=None, description="Model/combo identifier (e.g. 'gemini-3.1-flash-image')")
    enable_fallback: bool = Field(default=True, description="Enable automated failover on rate limit / quota exhaustion")
    respect_provider_override: bool = Field(
        default=False,
        description="Respect explicit per-request provider over global apply_to_all_scenes setting",
    )
    ignore_existing_preview: bool = Field(
        default=False,
        description="Ignore existing Shot #1 preview_url as reference background anchor during overwrite",
    )
    delete_old_file: bool = Field(
        default=False,
        description="Safely delete old /media/images/ preview file from disk after attaching new result",
    )


@router.get("/previews/providers", status_code=status.HTTP_200_OK)
async def list_preview_providers(
    current_user: UserModel = Depends(get_current_user),
) -> dict[str, Any]:
    """List available image generation providers under the strict scope."""
    settings = get_settings()
    muse_base = settings.effective_muse_image_base_url
    muse_configured = bool(settings.effective_muse_image_api_key)
    return {
        "data": {
            "default_provider": settings.image_provider,
            "fallback_chain": settings.fallback_chain_list,
            "providers": [
                {
                    "id": "google_flow",
                    "name": "Google Flow Studio (Pool Akun PRO)",
                    "status": "online",
                    "endpoint": "/api/flow/images/generate",
                    "features": ["google_flow_pro", "5_account_failover", "virtual_display"],
                },
                {
                    "id": "muse_image",
                    "name": "Muse Image",
                    "status": "online" if (muse_base and muse_configured) else "unconfigured",
                    "default_model": settings.meta_default_model or "muse-image-1.0",
                    "endpoint": f"{muse_base}/images/generations" if muse_base else None,
                    "configured": muse_configured,
                    "requires_api_key": True,
                    "features": ["text_to_image", "reference_image_edit"],
                },
                {
                    "id": "mock",
                    "name": "Local Mock Engine (Internal Testing)",
                    "status": "online",
                    "rate_limits": {"strategy": "unlimited", "rpm": "infinite"},
                    "features": ["deterministic_webp", "network_resilience"],
                },
            ],
        }
    }


def _resolve_preview_resolution(aspect_ratio: str) -> tuple[int, int]:
    """Resolve lightweight 360p draft preview resolution (multiples of 8/16).
    
    GUARDRAIL: Strictly used for rapid preview iteration. Final master
    renders and production packages preserve full 4K / UHD resolution.
    """
    ar = aspect_ratio.strip()
    if ar == "16:9":
        return 640, 360
    elif ar == "9:16":
        return 360, 640
    elif ar == "2.39:1":
        return 864, 360
    return 360, 360


# Alias for backwards compatibility
_resolve_resolution = _resolve_preview_resolution


@router.post("/scenes/{scene_id}/generate-preview", status_code=status.HTTP_200_OK)
@router.post("/previews/scenes/{scene_id}/generate-preview", status_code=status.HTTP_200_OK)
async def generate_scene_preview(
    scene_id: str,
    payload: GeneratePreviewRequest = GeneratePreviewRequest(),
    current_user: UserModel = Depends(get_current_user),
    session: AsyncSession = Depends(get_session),
) -> dict[str, Any]:
    """Generate high-fidelity cinematic keyframe preview for a Scene using SD 3.5 Large."""
    s_uuid = uuid.UUID(scene_id)
    scene_stmt = select(SceneModel).where(SceneModel.id == s_uuid)
    scene = (await session.execute(scene_stmt)).scalar_one_or_none()
    if not scene:
        raise HTTPException(status_code=404, detail="Scene not found")

    # Fetch project style code if available
    proj_stmt = select(ProjectModel).where(ProjectModel.id == scene.project_id)
    project = (await session.execute(proj_stmt)).scalar_one_or_none()
    style_code = project.target_style_code if project else "#Style 01"

    settings = get_settings()

    resolved_render = resolve_effective_render_provider(
        project_id=str(scene.project_id),
        requested_provider=payload.provider,
        requested_model=payload.model,
        ignored_override_values=("sd35_large_hf", "default", None),
        default_provider=settings.image_provider_default,
        respect_request_provider=payload.respect_provider_override,
    )
    effective_provider = resolved_render["provider_id"]
    model_to_use = resolved_render["model_id"]
    base_url_to_use = resolved_render["base_url"]
    api_key_to_use = resolved_render["api_key"]
    use_universal_adapter = resolved_render["use_universal_adapter"]
    if normalize_provider_id(effective_provider) == "mock":
        effective_provider = "mock"
        use_universal_adapter = False
    elif not use_universal_adapter and effective_provider not in (
        "muse_image",
        "mock",
        "google_flow",
        "google-flow",
    ):
        effective_provider = settings.image_provider

    # Load primary shot, bible, and cast character + act-mapped #State DNA before compiling prompt
    primary_shot_stmt = select(ShotModel).where(ShotModel.scene_id == scene.id).order_by(ShotModel.shot_number.asc())
    all_shots = (await session.execute(primary_shot_stmt)).scalars().all()
    primary_shot = all_shots[0] if all_shots else None

    cast_ctx = await _resolve_cast_for_scene(
        session,
        scene=scene,
        dialogues=[primary_shot.dialogue if primary_shot else None],
        shot_layers=primary_shot.fg_bg_layers if (primary_shot and isinstance(primary_shot.fg_bg_layers, dict)) else {},
    )
    lead_member = cast_ctx["lead_member"]
    cast_members = cast_ctx["cast_members"]
    cast_refs = cast_ctx["cast_refs"]
    cast_bindings = cast_ctx["cast_bindings"]
    subjectless = cast_ctx["subjectless"]
    character_match = cast_ctx["character_match"]
    cast_seed = cast_ctx["seed"]

    bible = (
        await session.execute(
            select(MasterProductionBibleModel)
            .where(MasterProductionBibleModel.project_id == scene.project_id)
            .order_by(MasterProductionBibleModel.version.desc())
            .limit(1)
        )
    ).scalar_one_or_none()
    bible_styles = bible.style_parameters if (bible and isinstance(bible.style_parameters, dict)) else {}
    style_code = bible_styles.get("master_style_code") or style_code

    # Build prompt if not overridden using LivePromptTranspiler + full Character/State DNA
    prompt = payload.prompt
    transpiled_negative: str | None = None
    transpile_res: dict[str, Any] = {}
    proj_settings = project.settings if (project and isinstance(project.settings, dict)) else {}
    proj_genre = proj_settings.get("genre") or proj_settings.get("genre_tone")
    scene_meta = scene.scene_metadata if isinstance(scene.scene_metadata, dict) else {}
    shot_layers = primary_shot.fg_bg_layers if (primary_shot and isinstance(primary_shot.fg_bg_layers, dict)) else {}
    cold_open_cfg = (proj_settings.get("treatment") or {}).get("cold_open_30s") if isinstance(proj_settings.get("treatment"), dict) else None
    co_range = (cold_open_cfg or {}).get("scene_range") or [1, 3]
    is_cold_open = bool(scene_meta.get("cold_open")) or bool(
        cold_open_cfg and cold_open_cfg.get("enabled") and len(co_range) >= 2 and int(co_range[0]) <= int(scene.scene_number or 0) <= int(co_range[1])
    )
    dramatic_beat = str(scene_meta.get("dramatic_beat") or shot_layers.get("dramatic_beat") or "").strip()
    subtext_cue = str(shot_layers.get("subtext") or scene_meta.get("subtext") or "").strip()
    env_dna = str(scene_meta.get("env_dna") or scene_meta.get("environment_tone") or "").strip()
    fg_desc = str(shot_layers.get("fg_description") or shot_layers.get("foreground") or "").strip()
    bg_desc = str(shot_layers.get("bg_description") or shot_layers.get("background") or "").strip()
    if not prompt or not prompt.strip():
        transpile_res = await LivePromptTranspiler.transpile_with_rag(
            provider_target=effective_provider,
            style_code=style_code,
            camera_code=primary_shot.camera_code if primary_shot else "#Cam 01",
            lens_code=primary_shot.lens_code if primary_shot else "#Lens 01",
            comp_code=primary_shot.comp_code if primary_shot else "#Comp 01",
            light_code=primary_shot.light_code if primary_shot else "#Light 01",
            act_code=primary_shot.act_code if primary_shot else "#Act 01",
            speed_code=primary_shot.speed_code if primary_shot else "#Speed 01",
            character_dna=lead_member["character_dna"] if lead_member else "",
            character_name=lead_member["name"] if lead_member else "",
            state_code=(lead_member["state_code"] if lead_member else "") or "#State 01",
            wardrobe=lead_member["wardrobe"] if lead_member else "",
            physical_damage=lead_member["physical_damage"] if lead_member else "",
            emotional_anchor=lead_member["emotional_anchor"] if lead_member else "",
            cast_members=cast_members,
            subjectless=subjectless,
            slugline=scene.slugline,
            narrative_goal=scene.narrative_goal,
            env_dna=env_dna,
            fg_description=fg_desc,
            bg_description=bg_desc,
            action_description=str(shot_layers.get("prompt_override") or "").strip() or f"{scene.slugline}, {scene.narrative_goal}",
            dialogue=primary_shot.dialogue if primary_shot else None,
            transition_type=primary_shot.transition_type if primary_shot else "NONE",
            audio_lead_seconds=shot_layers.get("audio_lead_seconds"),
            aspect_ratio=payload.aspect_ratio,
            genre=proj_genre,
            act_number=scene.act_number,
            duration_seconds=primary_shot.duration_seconds if primary_shot else scene.duration_target,
            cold_open=is_cold_open,
            dramatic_beat=dramatic_beat,
            subtext=subtext_cue,
        )
        prompt = transpile_res["positive_prompt"]
        transpiled_negative = transpile_res.get("negative_prompt")
    else:
        transpiled_negative = LivePromptTranspiler.transpile(
            provider_target=effective_provider,
            style_code=style_code,
            model=payload.model,
            duration_seconds=primary_shot.duration_seconds if primary_shot else scene.duration_target,
        ).get("negative_prompt")

    effective_negative = _resolve_effective_negative_prompt(
        payload.negative_prompt,
        transpiled_negative,
        style_code,
    )

    width, height = _resolve_resolution(payload.aspect_ratio)
    steps = payload.steps or settings.sd35_default_steps
    effective_seed = resolve_flow_seed(payload.seed, cast_seed)

    # Validate reference image paths strictly in canonical order for Scene: [background_path, char_face_path, char_front_path]
    primary_layers = (
        primary_shot.fg_bg_layers
        if (primary_shot and isinstance(primary_shot.fg_bg_layers, dict))
        else {}
    )
    bg_cand = resolve_target_background_candidate(
        shot_layers=primary_layers,
        primary_shot_layers=primary_layers,
        is_primary_or_first_shot=True,
        ignore_existing_preview=payload.ignore_existing_preview,
    )

    validated_refs = build_cast_reference_paths(bg_cand, cast_refs)

    if normalize_provider_id(effective_provider) == "google-flow":
        scene_cam_tokens = " ".join(
            tok for tok in (
                primary_shot.camera_code if primary_shot else "",
                primary_shot.lens_code if primary_shot else "",
                primary_shot.comp_code if primary_shot else "",
                primary_shot.light_code if primary_shot else "",
            ) if tok
        )
        scene_rag_refs = ", ".join(
            str(r.get("title") or r.get("technique") or r.get("id") or "")
            for r in (transpile_res.get("rag_references") or []) if isinstance(r, dict)
        )
        flow_compiled = compile_flow_image_prompt(
            raw_prompt=prompt or "",
            negative_prompt=effective_negative,
            scope_mode="single_block",
            scene={"slugline": scene.slugline or "", "narrative_goal": scene.narrative_goal or "", "scene_metadata": scene_meta},
            shot={
                "shot_number": primary_shot.shot_number if primary_shot else None,
                "camera_code": primary_shot.camera_code if primary_shot else None,
                "lens_code": primary_shot.lens_code if primary_shot else None,
                "comp_code": primary_shot.comp_code if primary_shot else None,
                "light_code": primary_shot.light_code if primary_shot else None,
            },
            seed=effective_seed,
            aspect_ratio=payload.aspect_ratio,
            anchors=validated_refs,
            project={"project_id": str(scene.project_id)},
            scene_id=str(scene.id),
            shot_id=str(primary_shot.id) if primary_shot else None,
            source_map={
                "scene_scope": f"{scene.slugline or ''} {scene.narrative_goal or ''}".strip(),
                "camera": scene_cam_tokens,
                "dialogue": (primary_shot.dialogue or "") if primary_shot else "",
                "character_dna": lead_member["character_dna"] if lead_member else "",
                "state": (lead_member["state_code"] if lead_member else "") or "",
                "style": style_code or "",
                "rag": scene_rag_refs,
            },
            dialogue=(primary_shot.dialogue or "") if primary_shot else "",
            camera=scene_cam_tokens,
            character_dna=lead_member["character_dna"] if lead_member else "",
            state=(lead_member["state_code"] if lead_member else "") or "",
            style=style_code or "",
            rag=scene_rag_refs,
            fold_negative=True,
        )
        prompt = flow_compiled["final_prompt"]
    if normalize_provider_id(effective_provider) == "google-flow":
        existing_scene_job = (
            await session.execute(
                select(FlowImageJobModel)
                .where(
                    FlowImageJobModel.project_id == scene.project_id,
                    FlowImageJobModel.scene_id == scene.id,
                    FlowImageJobModel.shot_id == (primary_shot.id if primary_shot else None),
                    FlowImageJobModel.batch_id.is_(None),
                    FlowImageJobModel.status.in_(("queued", "processing")),
                )
                .order_by(FlowImageJobModel.created_at.desc())
                .limit(1)
            )
        ).scalar_one_or_none()
        if existing_scene_job is not None:
            return {
                "status": existing_scene_job.status,
                "job_id": str(existing_scene_job.id),
                "deduplicated": True,
                "provider": "google_flow",
                "trace_id": existing_scene_job.trace_id or existing_scene_job.prompt_trace_id,
                "reference_image_paths": existing_scene_job.reference_image_paths or validated_refs,
                "character_match": character_match,
                "message": "Existing active Google Flow job reused for this scene preview",
                "data": {
                    "scene_id": str(scene.id),
                    "job_id": str(existing_scene_job.id),
                    "provider": "google_flow",
                    "prompt": existing_scene_job.prompt or prompt,
                    "trace_id": existing_scene_job.trace_id or existing_scene_job.prompt_trace_id,
                    "reference_image_paths": existing_scene_job.reference_image_paths or validated_refs,
                    "character_match": character_match,
                    "status": existing_scene_job.status,
                    "deduplicated": True,
                },
            }
        await _assert_socks5_healthy_for_flow(session)
        active_acc_count = (
            await session.execute(
                select(func.count(FlowAccountModel.id)).where(FlowAccountModel.status == "active")
            )
        ).scalar() or 0
        flow_job = FlowImageJobModel(
            id=uuid.uuid4(),
            project_id=scene.project_id,
            scene_id=scene.id,
            shot_id=primary_shot.id if primary_shot else None,
            prompt=prompt,
            **flow_job_provenance_fields(
                flow_compiled, project_id=str(scene.project_id), scene_id=str(scene.id),
                shot_id=str(primary_shot.id) if primary_shot else None,
            ),
            aspect_ratio=flow_compiled["aspect_ratio"],
            reference_image_paths=validated_refs if validated_refs else None,
            status="queued",
            retry_count=0,
            max_retries=max(int(active_acc_count) - 1, 0),
            failed_account_ids=[],
            ignore_existing_preview=payload.ignore_existing_preview,
            delete_old_file=payload.delete_old_file,
            created_at=datetime.now(timezone.utc),
        )
        session.add(flow_job)
        await session.commit()
        await session.refresh(flow_job)
        record_flow_metric("jobs_submitted", 1)
        return {
            "status": "queued",
            "job_id": str(flow_job.id),
            "provider": "google_flow",
            "trace_id": flow_compiled["trace_id"],
            "reference_image_paths": validated_refs,
            "character_match": character_match,
            "message": "Scene preview generation job placed in Google Flow queue",
            "data": {
                "scene_id": str(scene.id),
                "job_id": str(flow_job.id),
                "provider": "google_flow",
                "prompt": prompt,
                "trace_id": flow_compiled["trace_id"],
                "reference_image_paths": validated_refs,
                "character_match": character_match,
                "status": "queued",
            },
        }

    if use_universal_adapter:
        adapter = UniversalImageAdapter()
        req = UniversalImageRequest(
            provider_id=effective_provider,
            model_id=model_to_use,
            prompt=prompt,
            negative_prompt=effective_negative,
            aspect_ratio=payload.aspect_ratio,
            width=width,
            height=height,
            seed=effective_seed,
            reference_image_paths=validated_refs,
            base_url_override=base_url_to_use,
            api_key_override=api_key_to_use,
            enable_fallback=payload.enable_fallback if payload.enable_fallback is not None else True,
        )
        try:
            result = await adapter.generate_image(req)
        except Exception as exc:
            logger.error("scene_preview_failed", scene_id=scene_id, provider=effective_provider, error=str(exc))
            raise HTTPException(
                status_code=status.HTTP_502_BAD_GATEWAY,
                detail=f"Preview generation failed via {effective_provider}: {str(exc)}",
            )
        res_url = result.local_url
        res_path = result.local_path
        res_seed = result.seed
        res_provider = result.provider_id
        res_model = result.model_id
        res_rate_limit = None
        res_mime = result.mime_type
        res_created_at = result.created_at
    else:
        req = ImageGenerationRequest(
            prompt=prompt,
            negative_prompt=effective_negative,
            seed=effective_seed,
            randomize_seed=payload.randomize_seed,
            width=width,
            height=height,
            guidance_scale=4.5,
            num_inference_steps=steps,
            provider=effective_provider if payload.respect_provider_override else payload.provider,
            model=payload.model,
            enable_fallback=payload.enable_fallback,
        )
        provider = get_image_provider()
        try:
            result = await provider.generate(req)
        except ZeroGPUQuotaExceededError as e:
            logger.warning("zerogpu_quota_exceeded", scene_id=scene_id, error=str(e))
            raise HTTPException(
                status_code=status.HTTP_429_TOO_MANY_REQUESTS,
                detail=(
                    f"ZeroGPU Quota Hugging Face habis: {str(e)}. "
                    "Periksa konfigurasi provider gambar di Settings (google_flow atau muse_image)."
                ),
            )
        except RateLimitExceededError as e:
            logger.warning("rate_limit_exceeded", scene_id=scene_id, error=str(e), provider=e.provider, model=e.model)
            raise HTTPException(
                status_code=status.HTTP_429_TOO_MANY_REQUESTS,
                detail=(
                    f"Rate limit / kuota habis pada {e.provider} ({e.model or 'combo'}): {str(e)}. "
                    "Coba model lain dalam combo atau aktifkan provider fallback."
                ),
            )
        except ImageGenerationError as e:
            logger.error("image_generation_failed", scene_id=scene_id, error=str(e))
            raise HTTPException(
                status_code=status.HTTP_502_BAD_GATEWAY,
                detail=f"Gagal generate gambar via visual engine: {str(e)}",
            )
        except Exception as e:
            logger.error("image_generation_unexpected", scene_id=scene_id, error=str(e))
            raise HTTPException(
                status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
                detail=f"Terjadi kesalahan internal saat generate preview scene: {str(e)}",
            )
        res_url = result.local_url
        res_path = result.local_path
        res_seed = result.seed
        res_provider = result.provider
        res_model = result.model
        res_rate_limit = result.rate_limit_info
        res_mime = result.mime_type
        res_created_at = datetime.now(timezone.utc).isoformat()

    # Save reference into first shot if present
    shots_stmt = select(ShotModel).where(ShotModel.scene_id == s_uuid).order_by(ShotModel.shot_number.asc())
    shots = (await session.execute(shots_stmt)).scalars().all()
    primary_shot = shots[0] if shots else None

    old_preview_url = None
    if primary_shot:
        current_layers = dict(primary_shot.fg_bg_layers or {})
        old_preview_url = current_layers.get("preview_url")
        current_layers["preview_url"] = res_url
        current_layers["preview_provider"] = res_provider
        current_layers["preview_seed"] = res_seed
        current_layers["cast_bindings"] = cast_bindings
        current_layers["character_match"] = character_match
        primary_shot.fg_bg_layers = current_layers
        flag_modified(primary_shot, "fg_bg_layers")
    else:
        primary_shot = ShotModel(
            id=uuid.uuid4(),
            scene_id=scene.id,
            shot_number=1,
            duration_seconds=scene.duration_target,
            camera_code="#Cam 01",
            lens_code="#Lens 01",
            comp_code="#Comp 01",
            light_code="#Light 01",
            act_code="#Act 01",
            speed_code="#Speed 01",
            fg_bg_layers={"preview_url": res_url, "preview_provider": res_provider, "preview_seed": res_seed},
            status="PLANNED",
            created_at=datetime.now(timezone.utc),
        )
        session.add(primary_shot)
        await session.flush()

    local_p = Path(res_path)
    sha_ck = hashlib.sha256(local_p.read_bytes()).hexdigest() if local_p.exists() else uuid.uuid4().hex
    file_sz = local_p.stat().st_size if local_p.exists() else 0

    # Register in AssetModel (CAS deduplication)
    asset_stmt = select(AssetModel).where(AssetModel.sha256_checksum == sha_ck)
    asset = (await session.execute(asset_stmt)).scalar_one_or_none()
    if not asset:
        asset = AssetModel(
            project_id=scene.project_id,
            shot_id=primary_shot.id if primary_shot else None,
            asset_type="SCENE_PREVIEW",
            storage_key=res_path,
            sha256_checksum=sha_ck,
            file_size_bytes=file_sz,
            mime_type=res_mime,
            duration_seconds=scene.duration_target,
        )
        session.add(asset)
    elif primary_shot and not asset.shot_id:
        asset.shot_id = primary_shot.id

    await session.commit()

    await safe_delete_old_media_file_async(
        session,
        old_preview_url,
        res_url,
        delete_old_file=payload.delete_old_file,
    )

    return {
        "data": {
            "scene_id": str(scene.id),
            "shot_id": str(primary_shot.id) if primary_shot else None,
            "preview_url": res_url,
            "seed": res_seed,
            "prompt": prompt,
            "width": width,
            "height": height,
            "steps": steps,
            "provider": res_provider,
            "model": res_model,
            "rate_limit_info": res_rate_limit,
            "created_at": res_created_at,
            "character_match": character_match,
        }
    }


@router.post("/projects/{project_id}/generate-preview", status_code=status.HTTP_200_OK)
@router.post("/previews/projects/{project_id}/generate-preview", status_code=status.HTTP_200_OK)
async def generate_project_concept_preview(
    project_id: str,
    payload: GeneratePreviewRequest = GeneratePreviewRequest(),
    current_user: UserModel = Depends(get_current_user),
    session: AsyncSession = Depends(get_session),
) -> dict[str, Any]:
    """Generate rapid 360p cinematic concept preview for Stage 1 or project-level visualization."""
    try:
        p_uuid = uuid.UUID(project_id)
        stmt = select(ProjectModel).where(ProjectModel.id == p_uuid)
    except ValueError:
        stmt = select(ProjectModel).where(ProjectModel.slug == project_id)

    project = (await session.execute(stmt)).scalar_one_or_none()
    if not project:
        raise HTTPException(status_code=404, detail="Project not found")

    settings = get_settings()

    resolved_render = resolve_effective_render_provider(
        project_id=str(project.id),
        requested_provider=payload.provider,
        requested_model=payload.model,
        ignored_override_values=("sd35_large_hf", "default", None),
        default_provider=settings.image_provider_default,
        respect_request_provider=payload.respect_provider_override,
    )
    effective_provider = resolved_render["provider_id"]
    model_to_use = resolved_render["model_id"]
    base_url_to_use = resolved_render["base_url"]
    api_key_to_use = resolved_render["api_key"]
    use_universal_adapter = resolved_render["use_universal_adapter"]
    if normalize_provider_id(effective_provider) == "mock":
        effective_provider = "mock"
        use_universal_adapter = False
    elif not use_universal_adapter and effective_provider not in (
        "muse_image",
        "mock",
        "google_flow",
        "google-flow",
    ):
        effective_provider = settings.image_provider

    # Build prompt if not overridden
    prompt = payload.prompt
    concept_style_code = project.target_style_code or "#Style 01"
    transpiled_negative: str | None = None
    if not prompt or not prompt.strip():
        proj_settings = project.settings if isinstance(project.settings, dict) else {}
        proj_genre = proj_settings.get("genre") or proj_settings.get("genre_tone")
        transpile_res = await LivePromptTranspiler.transpile_with_rag(
            provider_target=effective_provider,
            style_code=concept_style_code,
            action_description=f"Opening concept keyframe still for {project.title}",
            aspect_ratio=payload.aspect_ratio,
            model=payload.model,
            genre=proj_genre,
        )
        prompt = transpile_res["positive_prompt"]
        transpiled_negative = transpile_res.get("negative_prompt")
    else:
        transpiled_negative = LivePromptTranspiler.transpile(
            provider_target=effective_provider,
            style_code=concept_style_code,
            model=payload.model,
        ).get("negative_prompt")

    effective_negative = _resolve_effective_negative_prompt(
        payload.negative_prompt,
        transpiled_negative,
        concept_style_code,
    )

    width, height = _resolve_preview_resolution(payload.aspect_ratio)
    steps = payload.steps or settings.sd35_default_steps

    # --- Idempotency (Phase 3): avoid duplicate project preview jobs -------
    _idem_key = f"{project.id}:{payload.aspect_ratio or '16:9'}:{normalize_provider_id(effective_provider) or effective_provider}"
    _now_mono = time.monotonic()
    for _stale_key in [k for k, v in _PROJECT_PREVIEW_INFLIGHT.items() if _now_mono - v > 30]:
        del _PROJECT_PREVIEW_INFLIGHT[_stale_key]

    if normalize_provider_id(effective_provider) == "google-flow":
        _recent_job = (
            await session.execute(
                select(FlowImageJobModel)
                .where(
                    FlowImageJobModel.project_id == project.id,
                    FlowImageJobModel.scene_id.is_(None),
                    FlowImageJobModel.shot_id.is_(None),
                    FlowImageJobModel.character_id.is_(None),
                    FlowImageJobModel.status.in_(["queued", "processing"]),
                )
                .order_by(FlowImageJobModel.created_at.desc())
                .limit(1)
            )
        ).scalar_one_or_none()
        if _recent_job is not None:
            return {
                "status": _recent_job.status,
                "job_id": str(_recent_job.id),
                "deduplicated": True,
                "provider": "google_flow",
                "trace_id": _recent_job.trace_id or _recent_job.prompt_trace_id,
                "message": "Project preview generation job already active (duplicate request deduplicated)",
                "data": {
                    "project_id": str(project.id),
                    "job_id": str(_recent_job.id),
                    "provider": "google_flow",
                    "prompt": _recent_job.prompt or prompt,
                    "trace_id": _recent_job.trace_id or _recent_job.prompt_trace_id,
                    "status": _recent_job.status,
                    "deduplicated": True,
                },
            }

    _last_seen = _PROJECT_PREVIEW_INFLIGHT.get(_idem_key)
    if _last_seen is not None and _now_mono - _last_seen < 10:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail={
                "error_code": "DUPLICATE_PREVIEW_REQUEST",
                "message": "Permintaan generate preview proyek duplikat terdeteksi. Tunggu proses sebelumnya selesai lalu coba lagi.",
                "project_id": str(project.id),
                "aspect_ratio": payload.aspect_ratio or "16:9",
            },
        )
    _PROJECT_PREVIEW_INFLIGHT[_idem_key] = _now_mono

    if normalize_provider_id(effective_provider) == "google-flow":
        await _assert_socks5_healthy_for_flow(session)
        active_acc_count = (
            await session.execute(
                select(func.count(FlowAccountModel.id)).where(FlowAccountModel.status == "active")
            )
        ).scalar() or 0
        flow_compiled = compile_flow_image_prompt(
            raw_prompt=prompt or "",
            negative_prompt=effective_negative,
            scope_mode="single_block",
            seed=resolve_flow_seed(payload.seed),
            aspect_ratio=payload.aspect_ratio or "16:9",
            project={"project_id": str(project.id)},
            project_id=str(project.id),
            trace_id=uuid.uuid4().hex[:32],
            style=style_code or "",
            fold_negative=True,
        )
        flow_job = FlowImageJobModel(
            id=uuid.uuid4(),
            project_id=project.id,
            scene_id=None,
            shot_id=None,
            prompt=flow_compiled["final_prompt"],
            **flow_job_provenance_fields(
                flow_compiled,
                project_id=str(project.id),
            ),
            aspect_ratio=flow_compiled["aspect_ratio"],
            reference_image_paths=None,
            status="queued",
            retry_count=0,
            max_retries=max(int(active_acc_count) - 1, 0),
            failed_account_ids=[],
            ignore_existing_preview=payload.ignore_existing_preview,
            delete_old_file=payload.delete_old_file,
            created_at=datetime.now(timezone.utc),
        )
        session.add(flow_job)
        await session.commit()
        await session.refresh(flow_job)
        record_flow_metric("jobs_submitted", 1)
        return {
            "status": "queued",
            "job_id": str(flow_job.id),
            "provider": "google_flow",
            "trace_id": flow_compiled["trace_id"],
            "message": "Project preview generation job placed in Google Flow queue",
            "data": {
                "project_id": str(project.id),
                "job_id": str(flow_job.id),
                "provider": "google_flow",
                "prompt": flow_compiled["final_prompt"],
                "trace_id": flow_compiled["trace_id"],
                "status": "queued",
            },
        }

    if use_universal_adapter:
        adapter = UniversalImageAdapter()
        req = UniversalImageRequest(
            provider_id=effective_provider,
            model_id=model_to_use,
            prompt=prompt,
            negative_prompt=effective_negative,
            aspect_ratio=payload.aspect_ratio,
            width=width,
            height=height,
            seed=payload.seed,
            base_url_override=base_url_to_use,
            api_key_override=api_key_to_use,
            enable_fallback=payload.enable_fallback if payload.enable_fallback is not None else True,
        )
        try:
            result = await adapter.generate_image(req)
        except Exception as exc:
            logger.error("project_preview_failed", project_id=str(project.id), error=str(exc))
            raise HTTPException(status_code=500, detail=f"Failed to generate concept preview: {str(exc)}")
        res_url = result.local_url
        res_path = result.local_path
        res_seed = result.seed
        res_provider = result.provider_id
        res_model = result.model_id
        res_mime = result.mime_type
    else:
        req = ImageGenerationRequest(
            prompt=prompt,
            negative_prompt=effective_negative,
            seed=payload.seed,
            randomize_seed=payload.randomize_seed,
            width=width,
            height=height,
            guidance_scale=4.5,
            num_inference_steps=steps,
            provider=effective_provider if payload.respect_provider_override else payload.provider,
            model=payload.model,
            enable_fallback=payload.enable_fallback,
        )
        provider = get_image_provider()
        try:
            result = await provider.generate(req)
        except Exception as exc:
            logger.error("project_preview_failed", project_id=str(project.id), error=str(exc))
            raise HTTPException(status_code=500, detail=f"Failed to generate concept preview: {str(exc)}")
        res_url = result.local_url
        res_path = result.local_path
        res_seed = result.seed
        res_provider = result.provider
        res_model = result.model
        res_mime = result.mime_type

    # Check if scene 1 exists to attach
    scenes_stmt = select(SceneModel).where(SceneModel.project_id == project.id).order_by(SceneModel.scene_number.asc())
    scenes = (await session.execute(scenes_stmt)).scalars().all()
    primary_scene = scenes[0] if scenes else None

    local_p = Path(res_path)
    sha_ck = hashlib.sha256(local_p.read_bytes()).hexdigest() if local_p.exists() else uuid.uuid4().hex
    file_sz = local_p.stat().st_size if local_p.exists() else 0

    # Register in AssetModel (CAS deduplication)
    asset_stmt = select(AssetModel).where(AssetModel.sha256_checksum == sha_ck)
    asset = (await session.execute(asset_stmt)).scalar_one_or_none()
    if not asset:
        asset = AssetModel(
            project_id=project.id,
            shot_id=None,
            asset_type="SCENE_PREVIEW",
            storage_key=res_path,
            sha256_checksum=sha_ck,
            file_size_bytes=file_sz,
            mime_type=res_mime,
            duration_seconds=9.0,
        )
        session.add(asset)

    # Persist preview in project.settings for studio reloads
    current_settings = dict(project.settings or {})
    old_project_preview_url = current_settings.get("preview_url")
    current_settings["preview_url"] = res_url
    current_settings["preview_seed"] = res_seed
    current_settings["preview_provider"] = res_provider
    if res_model:
        current_settings["preview_model"] = res_model
    project.settings = current_settings
    flag_modified(project, "settings")

    await session.commit()

    await safe_delete_old_media_file_async(
        session,
        old_project_preview_url,
        res_url,
        delete_old_file=payload.delete_old_file,
    )

    return {
        "status": "success",
        "preview_url": res_url,
        "seed": res_seed,
        "width": width,
        "height": height,
        "steps": steps,
        "provider": res_provider,
        "model": res_model,
        "rate_limit_info": None,
        "data": {
            "project_id": str(project.id),
            "scene_id": str(primary_scene.id) if primary_scene else None,
            "preview_url": res_url,
            "seed": res_seed,
            "prompt": prompt,
            "width": width,
            "height": height,
            "steps": steps,
            "provider": res_provider,
            "model": res_model,
            "rate_limit_info": None,
            "created_at": datetime.now(timezone.utc).isoformat(),
        },
    }


@router.post("/shots/{shot_id}/generate-preview", status_code=status.HTTP_200_OK)
@router.post("/previews/shots/{shot_id}/generate-preview", status_code=status.HTTP_200_OK)
async def generate_shot_preview(
    shot_id: str,
    payload: GeneratePreviewRequest = GeneratePreviewRequest(),
    current_user: UserModel = Depends(get_current_user),
    session: AsyncSession = Depends(get_session),
) -> dict[str, Any]:
    """Generate high-fidelity optical keyframe preview for a specific cinematographic Shot."""
    sh_uuid = uuid.UUID(shot_id)
    shot_stmt = select(ShotModel).where(ShotModel.id == sh_uuid)
    shot = (await session.execute(shot_stmt)).scalar_one_or_none()
    if not shot:
        raise HTTPException(status_code=404, detail="Shot not found")

    scene_stmt = select(SceneModel).where(SceneModel.id == shot.scene_id)
    scene = (await session.execute(scene_stmt)).scalar_one_or_none()

    slugline = scene.slugline if scene else "EXT. SCENE - DAY"
    narrative_goal = scene.narrative_goal if scene else ""

    settings = get_settings()

    resolved_render = resolve_effective_render_provider(
        project_id=str(scene.project_id) if scene else None,
        requested_provider=payload.provider,
        requested_model=payload.model,
        ignored_override_values=("sd35_large_hf", "default", None),
        default_provider=settings.image_provider_default,
        respect_request_provider=payload.respect_provider_override,
    )
    effective_provider = resolved_render["provider_id"]
    model_to_use = resolved_render["model_id"]
    base_url_to_use = resolved_render["base_url"]
    api_key_to_use = resolved_render["api_key"]
    use_universal_adapter = resolved_render["use_universal_adapter"]
    if normalize_provider_id(effective_provider) == "mock":
        effective_provider = "mock"
        use_universal_adapter = False
    elif not use_universal_adapter and effective_provider not in (
        "muse_image",
        "mock",
        "google_flow",
        "google-flow",
    ):
        effective_provider = settings.image_provider

    # Resolve scene cast (DNA/state/anchors) before compiling shot prompt
    cast_ctx: dict[str, Any] = {
        "lead_char": None,
        "lead_state": None,
        "lead_member": None,
        "cast_members": [],
        "cast_refs": [],
        "cast_bindings": [],
        "subjectless": False,
        "character_match": {"fallback_first_char": False, "establishing": False, "cast": []},
        "seed": None,
    }
    if scene:
        cast_ctx = await _resolve_cast_for_scene(
            session,
            scene=scene,
            dialogues=[shot.dialogue],
            shot_layers=shot.fg_bg_layers if isinstance(shot.fg_bg_layers, dict) else {},
        )
    lead_member = cast_ctx["lead_member"]
    cast_members = cast_ctx["cast_members"]
    cast_refs = cast_ctx["cast_refs"]
    cast_bindings = cast_ctx["cast_bindings"]
    subjectless = cast_ctx["subjectless"]
    character_match = cast_ctx["character_match"]
    cast_seed = cast_ctx["seed"]

    # Resolve active project/bible style for both positive transpilation and style-safe negative guidance
    project = None
    bible = None
    if scene:
        proj_stmt = select(ProjectModel).where(ProjectModel.id == scene.project_id)
        project = (await session.execute(proj_stmt)).scalar_one_or_none()
        bible = (
            await session.execute(
                select(MasterProductionBibleModel)
                .where(MasterProductionBibleModel.project_id == scene.project_id)
                .order_by(MasterProductionBibleModel.version.desc())
                .limit(1)
            )
        ).scalar_one_or_none()
    bible_styles = bible.style_parameters if (bible and isinstance(bible.style_parameters, dict)) else {}
    shot_style_code = bible_styles.get("master_style_code") or (project.target_style_code if project else None) or "#Style 01"

    # Build prompt if not provided using LivePromptTranspiler + full Character/State DNA
    prompt = payload.prompt
    transpiled_negative: str | None = None
    transpile_res: dict[str, Any] = {}
    proj_settings = project.settings if (project and isinstance(project.settings, dict)) else {}
    proj_genre = proj_settings.get("genre") or proj_settings.get("genre_tone")
    scene_meta = (scene.scene_metadata if (scene and isinstance(scene.scene_metadata, dict)) else {})
    shot_layers_in = shot.fg_bg_layers if isinstance(shot.fg_bg_layers, dict) else {}
    cold_open_cfg = (proj_settings.get("treatment") or {}).get("cold_open_30s") if isinstance(proj_settings.get("treatment"), dict) else None
    co_range = (cold_open_cfg or {}).get("scene_range") or [1, 3]
    is_cold_open = bool(scene_meta.get("cold_open")) or bool(
        scene and cold_open_cfg and cold_open_cfg.get("enabled") and len(co_range) >= 2 and int(co_range[0]) <= int(scene.scene_number or 0) <= int(co_range[1])
    )
    dramatic_beat = str(shot_layers_in.get("dramatic_beat") or scene_meta.get("dramatic_beat") or "").strip()
    subtext_cue = str(shot_layers_in.get("subtext") or scene_meta.get("subtext") or "").strip()
    env_dna = str(scene_meta.get("env_dna") or scene_meta.get("environment_tone") or "").strip()
    fg_desc = str(shot_layers_in.get("fg_description") or shot_layers_in.get("foreground") or "").strip()
    bg_desc = str(shot_layers_in.get("bg_description") or shot_layers_in.get("background") or "").strip()
    if not prompt or not prompt.strip():
        transpile_res = await LivePromptTranspiler.transpile_with_rag(
            provider_target=effective_provider,
            style_code=shot_style_code,
            camera_code=shot.camera_code or "#Cam 01",
            lens_code=shot.lens_code or "#Lens 01",
            comp_code=shot.comp_code or "#Comp 01",
            light_code=shot.light_code or "#Light 01",
            act_code=shot.act_code or "#Act 01",
            speed_code=shot.speed_code or "#Speed 01",
            character_dna=lead_member["character_dna"] if lead_member else "",
            character_name=lead_member["name"] if lead_member else "",
            state_code=(lead_member["state_code"] if lead_member else "") or "#State 01",
            wardrobe=lead_member["wardrobe"] if lead_member else "",
            physical_damage=lead_member["physical_damage"] if lead_member else "",
            emotional_anchor=lead_member["emotional_anchor"] if lead_member else "",
            cast_members=cast_members,
            subjectless=subjectless,
            slugline=slugline,
            narrative_goal=narrative_goal,
            env_dna=env_dna,
            fg_description=fg_desc,
            bg_description=bg_desc,
            action_description=str(shot_layers_in.get("prompt_override") or "").strip() or f"{slugline}, {narrative_goal}",
            dialogue=shot.dialogue,
            transition_type=shot.transition_type or "NONE",
            audio_lead_seconds=shot_layers_in.get("audio_lead_seconds"),
            aspect_ratio=payload.aspect_ratio,
            genre=proj_genre,
            act_number=scene.act_number if scene else None,
            duration_seconds=shot.duration_seconds,
            cold_open=is_cold_open,
            dramatic_beat=dramatic_beat,
            subtext=subtext_cue,
        )
        prompt = transpile_res["positive_prompt"]
        transpiled_negative = transpile_res.get("negative_prompt")
    else:
        transpiled_negative = LivePromptTranspiler.transpile(
            provider_target=effective_provider,
            style_code=shot_style_code,
            model=payload.model,
            duration_seconds=shot.duration_seconds,
        ).get("negative_prompt")

    effective_negative = _resolve_effective_negative_prompt(
        payload.negative_prompt,
        transpiled_negative,
        shot_style_code,
    )

    width, height = _resolve_resolution(payload.aspect_ratio)
    steps = payload.steps or settings.sd35_default_steps
    effective_seed = resolve_flow_seed(payload.seed, cast_seed)

    # Validate reference image paths strictly in canonical order for Shot: [background_path, char_face_path, char_front_path]
    shot_layers = dict(shot.fg_bg_layers or {}) if isinstance(shot.fg_bg_layers, dict) else {}

    primary_shot_stmt = select(ShotModel).where(ShotModel.scene_id == shot.scene_id).order_by(ShotModel.shot_number.asc())
    all_shots = (await session.execute(primary_shot_stmt)).scalars().all()
    primary_shot = all_shots[0] if all_shots else None
    primary_layers = (
        dict(primary_shot.fg_bg_layers or {})
        if (primary_shot and isinstance(primary_shot.fg_bg_layers, dict))
        else {}
    )
    is_first_shot = (primary_shot is not None and shot.id == primary_shot.id) or (
        primary_shot is None and shot.shot_number == 1
    )

    bg_cand = resolve_target_background_candidate(
        shot_layers=shot_layers,
        primary_shot_layers=primary_layers,
        is_primary_or_first_shot=is_first_shot,
        ignore_existing_preview=payload.ignore_existing_preview,
    )

    validated_refs = build_cast_reference_paths(bg_cand, cast_refs)

    if normalize_provider_id(effective_provider) == "google-flow":
        shot_cam_tokens = " ".join(
            tok for tok in (shot.camera_code, shot.lens_code, shot.comp_code, shot.light_code) if tok
        )
        shot_rag_refs = ", ".join(
            str(r.get("title") or r.get("technique") or r.get("id") or "")
            for r in (transpile_res.get("rag_references") or []) if isinstance(r, dict)
        )
        flow_compiled = compile_flow_image_prompt(
            raw_prompt=prompt or "",
            negative_prompt=effective_negative,
            scope_mode="single_block",
            scene={"slugline": slugline or "", "narrative_goal": narrative_goal or "", "scene_metadata": scene_meta},
            shot={"shot_number": shot.shot_number, "camera_code": shot.camera_code, "lens_code": shot.lens_code,
                  "comp_code": shot.comp_code, "light_code": shot.light_code,
                  "action_description": str(shot_layers.get("prompt_override") or "").strip() or shot.dialogue},
            seed=effective_seed,
            aspect_ratio=payload.aspect_ratio,
            anchors=validated_refs,
            project={"project_id": str(scene.project_id)} if scene else {},
            scene_id=str(scene.id) if scene else None,
            shot_id=str(shot.id),
            source_map={
                "scene_scope": f"{slugline or ''} {narrative_goal or ''}".strip(),
                "camera": shot_cam_tokens,
                "dialogue": shot.dialogue or "",
                "character_dna": lead_member["character_dna"] if lead_member else "",
                "state": (lead_member["state_code"] if lead_member else "") or "",
                "style": shot_style_code or "",
                "rag": shot_rag_refs,
            },
            dialogue=shot.dialogue or "",
            camera=shot_cam_tokens,
            character_dna=lead_member["character_dna"] if lead_member else "",
            state=(lead_member["state_code"] if lead_member else "") or "",
            style=shot_style_code or "",
            rag=shot_rag_refs,
            fold_negative=True,
        )
        prompt = flow_compiled["final_prompt"]
    if normalize_provider_id(effective_provider) == "google-flow":
        existing_shot_job = (
            await session.execute(
                select(FlowImageJobModel)
                .where(
                    FlowImageJobModel.shot_id == shot.id,
                    FlowImageJobModel.batch_id.is_(None),
                    FlowImageJobModel.status.in_(("queued", "processing")),
                )
                .order_by(FlowImageJobModel.created_at.desc())
                .limit(1)
            )
        ).scalar_one_or_none()
        if existing_shot_job is not None:
            return {
                "status": existing_shot_job.status,
                "job_id": str(existing_shot_job.id),
                "deduplicated": True,
                "provider": "google_flow",
                "trace_id": existing_shot_job.trace_id or existing_shot_job.prompt_trace_id,
                "reference_image_paths": existing_shot_job.reference_image_paths or validated_refs,
                "character_match": character_match,
                "message": "Existing active Google Flow job reused for this shot preview",
                "data": {
                    "shot_id": str(shot.id),
                    "scene_id": str(shot.scene_id),
                    "job_id": str(existing_shot_job.id),
                    "provider": "google_flow",
                    "prompt": existing_shot_job.prompt or prompt,
                    "trace_id": existing_shot_job.trace_id or existing_shot_job.prompt_trace_id,
                    "reference_image_paths": existing_shot_job.reference_image_paths or validated_refs,
                    "character_match": character_match,
                    "status": existing_shot_job.status,
                    "deduplicated": True,
                },
            }
        await _assert_socks5_healthy_for_flow(session)
        active_acc_count = (
            await session.execute(
                select(func.count(FlowAccountModel.id)).where(FlowAccountModel.status == "active")
            )
        ).scalar() or 0
        flow_job = FlowImageJobModel(
            id=uuid.uuid4(),
            project_id=scene.project_id if scene else None,
            scene_id=scene.id if scene else None,
            shot_id=shot.id,
            prompt=prompt,
            **flow_job_provenance_fields(
                flow_compiled, project_id=str(scene.project_id) if scene else None,
                scene_id=str(scene.id) if scene else None, shot_id=str(shot.id),
            ),
            aspect_ratio=flow_compiled["aspect_ratio"],
            reference_image_paths=validated_refs if validated_refs else None,
            status="queued",
            retry_count=0,
            max_retries=max(int(active_acc_count) - 1, 0),
            failed_account_ids=[],
            ignore_existing_preview=payload.ignore_existing_preview,
            delete_old_file=payload.delete_old_file,
            created_at=datetime.now(timezone.utc),
        )
        session.add(flow_job)
        await session.commit()
        await session.refresh(flow_job)
        record_flow_metric("jobs_submitted", 1)
        return {
            "status": "queued",
            "job_id": str(flow_job.id),
            "provider": "google_flow",
            "trace_id": flow_compiled["trace_id"],
            "reference_image_paths": validated_refs,
            "character_match": character_match,
            "message": "Shot visual keyframe generation job placed in Google Flow queue",
            "data": {
                "shot_id": str(shot.id),
                "scene_id": str(shot.scene_id),
                "job_id": str(flow_job.id),
                "provider": "google_flow",
                "prompt": prompt,
                "trace_id": flow_compiled["trace_id"],
                "reference_image_paths": validated_refs,
                "character_match": character_match,
                "status": "queued",
            },
        }

    if use_universal_adapter:
        adapter = UniversalImageAdapter()
        req = UniversalImageRequest(
            provider_id=effective_provider,
            model_id=model_to_use,
            prompt=prompt,
            negative_prompt=effective_negative,
            aspect_ratio=payload.aspect_ratio,
            width=width,
            height=height,
            seed=effective_seed,
            reference_image_paths=validated_refs,
            base_url_override=base_url_to_use,
            api_key_override=api_key_to_use,
            enable_fallback=payload.enable_fallback if payload.enable_fallback is not None else True,
        )
        try:
            result = await adapter.generate_image(req)
        except Exception as exc:
            logger.error("shot_preview_failed", shot_id=shot_id, provider=effective_provider, error=str(exc))
            raise HTTPException(
                status_code=status.HTTP_502_BAD_GATEWAY,
                detail=f"Preview generation failed via {effective_provider}: {str(exc)}",
            )
        res_url = result.local_url
        res_path = result.local_path
        res_seed = result.seed
        res_provider = result.provider_id
        res_model = result.model_id
        res_rate_limit = None
        res_mime = result.mime_type
        res_created_at = result.created_at
    else:
        req = ImageGenerationRequest(
            prompt=prompt,
            negative_prompt=effective_negative,
            seed=effective_seed,
            randomize_seed=payload.randomize_seed,
            width=width,
            height=height,
            guidance_scale=4.5,
            num_inference_steps=steps,
            provider=effective_provider if payload.respect_provider_override else payload.provider,
            model=payload.model,
            enable_fallback=payload.enable_fallback,
        )
        provider = get_image_provider()
        try:
            result = await provider.generate(req)
        except ZeroGPUQuotaExceededError as e:
            logger.warning("zerogpu_quota_exceeded", shot_id=shot_id, error=str(e))
            raise HTTPException(
                status_code=status.HTTP_429_TOO_MANY_REQUESTS,
                detail=(
                    f"ZeroGPU Quota Hugging Face habis: {str(e)}. "
                    "Silakan beralih ke provider 9Router atau masukkan HF_TOKEN PRO."
                ),
            )
        except RateLimitExceededError as e:
            logger.warning("rate_limit_exceeded", shot_id=shot_id, error=str(e), provider=e.provider, model=e.model)
            raise HTTPException(
                status_code=status.HTTP_429_TOO_MANY_REQUESTS,
                detail=(
                    f"Rate limit / kuota habis pada {e.provider} ({e.model or 'combo'}): {str(e)}. "
                    "Coba model lain dalam combo atau aktifkan provider fallback."
                ),
            )
        except ImageGenerationError as e:
            logger.error("image_generation_failed", shot_id=shot_id, error=str(e))
            raise HTTPException(
                status_code=status.HTTP_502_BAD_GATEWAY,
                detail=f"Gagal generate gambar via visual engine: {str(e)}",
            )
        except Exception as e:
            logger.error("image_generation_unexpected", shot_id=shot_id, error=str(e))
            raise HTTPException(
                status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
                detail=f"Terjadi kesalahan internal saat generate preview shot: {str(e)}",
            )
        res_url = result.local_url
        res_path = result.local_path
        res_seed = result.seed
        res_provider = result.provider
        res_model = result.model
        res_rate_limit = result.rate_limit_info
        res_mime = result.mime_type
        res_created_at = datetime.now(timezone.utc).isoformat()

    # Update shot
    current_layers = dict(shot.fg_bg_layers or {})
    old_shot_preview_url = current_layers.get("preview_url")
    current_layers["preview_url"] = res_url
    current_layers["preview_provider"] = res_provider
    current_layers["preview_seed"] = res_seed
    current_layers["cast_bindings"] = cast_bindings
    current_layers["character_match"] = character_match
    shot.fg_bg_layers = current_layers
    flag_modified(shot, "fg_bg_layers")

    # Register in AssetModel (CAS deduplication)
    if scene:
        local_p = Path(res_path)
        sha_ck = hashlib.sha256(local_p.read_bytes()).hexdigest() if local_p.exists() else uuid.uuid4().hex
        file_sz = local_p.stat().st_size if local_p.exists() else 0

        asset_stmt = select(AssetModel).where(AssetModel.sha256_checksum == sha_ck)
        asset = (await session.execute(asset_stmt)).scalar_one_or_none()
        if not asset:
            asset = AssetModel(
                project_id=scene.project_id,
                shot_id=shot.id,
                asset_type="SHOT_PREVIEW",
                storage_key=res_path,
                sha256_checksum=sha_ck,
                file_size_bytes=file_sz,
                mime_type=res_mime,
                duration_seconds=shot.duration_seconds,
            )
            session.add(asset)
        elif not asset.shot_id:
            asset.shot_id = shot.id

    await session.commit()

    await safe_delete_old_media_file_async(
        session,
        old_shot_preview_url,
        res_url,
        delete_old_file=payload.delete_old_file,
    )

    return {
        "data": {
            "shot_id": str(shot.id),
            "scene_id": str(shot.scene_id),
            "preview_url": res_url,
            "seed": res_seed,
            "prompt": prompt,
            "width": width,
            "height": height,
            "steps": steps,
            "provider": res_provider,
            "model": res_model,
            "rate_limit_info": res_rate_limit,
            "created_at": res_created_at,
            "character_match": character_match,
        }
    }


@router.get("/assets/previews/{filename}", status_code=status.HTTP_200_OK)
@router.head("/assets/previews/{filename}", status_code=status.HTTP_200_OK)
async def get_preview_asset(filename: str):
    """Serve downloaded preview images safely."""
    # Defend against directory traversal
    clean_filename = Path(filename).name
    if clean_filename != filename or ".." in filename:
        raise HTTPException(status_code=400, detail="Invalid filename")

    settings = get_settings()
    file_path = settings.effective_preview_storage_path / clean_filename

    if not file_path.is_file() or not file_path.exists():
        raise HTTPException(status_code=404, detail="Preview image not found")

    ext = file_path.suffix.lower()
    media_type = "image/webp"
    if ext == ".png":
        media_type = "image/png"
    elif ext in (".jpg", ".jpeg"):
        media_type = "image/jpeg"

    return FileResponse(file_path, media_type=media_type)
