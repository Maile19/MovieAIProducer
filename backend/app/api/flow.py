from datetime import datetime, timezone
import subprocess
from typing import Any, Literal
import uuid

from fastapi import APIRouter, Depends, HTTPException, Query, status
from pydantic import BaseModel, Field
from sqlalchemy import func, select, update
from sqlalchemy.ext.asyncio import AsyncSession
import structlog

from backend.app.api.deps import get_current_user, get_session
from backend.app.core.proxy_health import (
    DEFAULT_SOCKS5_URL,
    get_cached_socks5_health,
    resolve_egress_mode,
)
from backend.app.infrastructure.database.models.auth import ProjectMemberModel, UserModel
from backend.app.infrastructure.database.models.project import ProjectModel
from backend.app.infrastructure.database.models.story import SceneModel, ShotModel
from backend.app.domain.flow_image_prompt_compiler import (
    ALLOWED_ASPECT_RATIOS,
    COMPILER_VERSION,
    compile_flow_image_prompt,
    flow_job_provenance_fields,
    resolve_flow_seed,
)
from backend.app.services.flow_observability import (
    build_flow_attempt_event,
    emit_flow_attempt_log,
    extract_source_fields_used,
    get_flow_metrics_snapshot,
    record_flow_metric,
    sanitize_provider_error,
)
from backend.app.services.prompt_audit import write_prompt_audit
from backend.app.infrastructure.database.models.flow import (
    FlowAccountModel,
    FlowImageJobModel,
    FlowSettingModel,
)

logger = structlog.get_logger(__name__)

router = APIRouter(prefix="/api/flow", tags=["Google Flow Automation Pool"])


# ==============================================================================
# Request / Response Schemas
# ==============================================================================
class FlowJobCreateRequest(BaseModel):
    prompt: str = Field(..., min_length=1, description="Prompt visual scene untuk di-generate Google Flow")
    aspect_ratio: str = Field(
        default="16:9",
        description=f"Rasio aspek: {', '.join(sorted(ALLOWED_ASPECT_RATIOS))} (atau rasio sinematik 2.39:1)",
    )
    reference_image_paths: list[str] | None = Field(default=None, description="Path lokal gambar referensi")
    project_id: uuid.UUID | None = Field(default=None, description="Project ID konteks")
    scene_id: uuid.UUID | None = Field(default=None, description="Scene ID konteks")
    shot_id: uuid.UUID | None = Field(default=None, description="Shot ID konteks spesifik")
    preferred_account_id: int | None = Field(default=None, ge=1, le=12, description="Nomor akun spesifik (1-12)")
    seed: int | None = Field(default=None, ge=0, le=2147483647, description="Seed deterministik opsional")


class FlowAccountPatchRequest(BaseModel):
    label: str | None = Field(default=None, max_length=64)
    status: str | None = Field(default=None, description="'active' atau 'disabled'")


class FlowSettingsUpdateRequest(BaseModel):
    socks5_proxy: str | None = None
    batch_size_per_account: int | None = Field(default=None, ge=1, le=20)
    min_delay_sec: int | None = Field(default=None, ge=1, le=60)
    max_delay_sec: int | None = Field(default=None, ge=2, le=120)
    cooldown_minutes: int | None = Field(default=None, ge=1, le=1440)
    worker_enabled: bool | None = None
    target_resolution: Literal["1k", "2k", "4k"] | None = None


def _normalize_target_resolution(value: str | None) -> str:
    norm = (value or "2k").strip().lower()
    return norm if norm in ("1k", "2k", "4k") else "2k"


# ==============================================================================
# Helper functions
# ==============================================================================
async def _require_project_access(session: AsyncSession, project_id: uuid.UUID, user: UserModel) -> ProjectModel:
    project = (await session.execute(select(ProjectModel).where(ProjectModel.id == project_id))).scalar_one_or_none()
    if not project:
        raise HTTPException(status_code=404, detail="Project not found")
    if project.owner_id == user.id or user.role == "SUPERADMIN":
        return project
    member = (await session.execute(select(ProjectMemberModel).where(
        ProjectMemberModel.project_id == project_id, ProjectMemberModel.user_id == user.id
    ))).scalar_one_or_none()
    if not member:
        raise HTTPException(status_code=403, detail="Not authorized for this project")
    return project


async def _require_job_access(session: AsyncSession, job: FlowImageJobModel, user: UserModel) -> None:
    if job.project_id is None:
        raise HTTPException(status_code=404, detail="Job not found")
    try:
        await _require_project_access(session, job.project_id, user)
    except HTTPException as exc:
        if exc.status_code in (403, 404):
            raise HTTPException(status_code=404, detail="Job not found") from exc
        raise


def get_worker_service_status() -> str:
    """Check systemd status of flow-image-worker.service."""
    try:
        res = subprocess.run(
            ["systemctl", "is-active", "flow-image-worker.service"],
            capture_output=True,
            text=True,
            timeout=2.0,
        )
        return res.stdout.strip() or "inactive"
    except Exception:
        return "unknown"


# ==============================================================================
# Endpoints
# ==============================================================================
@router.get("/proxy/status", status_code=status.HTTP_200_OK)
async def get_proxy_status(
    session: AsyncSession = Depends(get_session),
    current_user: UserModel = Depends(get_current_user),
) -> dict[str, Any]:
    """Report SOCKS5 tunnel health for the configured single egress path."""
    stmt = select(FlowSettingModel).where(FlowSettingModel.key == "socks5_proxy")
    res = await session.execute(stmt)
    setting = res.scalar_one_or_none()
    proxy_url = setting.value if setting and setting.value else DEFAULT_SOCKS5_URL
    health = get_cached_socks5_health(proxy_url, ttl_seconds=5.0)
    health["egress_mode"] = resolve_egress_mode(proxy_url)
    return health


def _clean_field(value: Any) -> str:
    if value is None:
        return ""
    text = " ".join(str(value).split())
    return "" if text.lower() in ("none", "null", "undefined") else text


@router.post("/images/generate", status_code=status.HTTP_201_CREATED)
async def create_flow_job(
    request: FlowJobCreateRequest,
    session: AsyncSession = Depends(get_session),
    current_user: UserModel = Depends(get_current_user),
) -> dict[str, Any]:
    """Enqueue a new image generation job for Google Flow worker."""
    if request.project_id is None:
        raise HTTPException(status_code=422, detail="project_id is required")
    await _require_project_access(session, request.project_id, current_user)
    scene = None
    shot = None
    if request.scene_id:
        scene = (await session.execute(select(SceneModel).where(SceneModel.id == request.scene_id, SceneModel.project_id == request.project_id))).scalar_one_or_none()
        if not scene:
            raise HTTPException(status_code=422, detail="scene_id does not belong to project")
    if request.shot_id:
        shot = (await session.execute(select(ShotModel).where(ShotModel.id == request.shot_id))).scalar_one_or_none()
        if not shot or not request.scene_id or shot.scene_id != request.scene_id:
            raise HTTPException(status_code=422, detail="shot_id does not belong to scene")
    scene_data = ({
        "slugline": _clean_field(getattr(scene, "slugline", None)),
        "narrative_goal": _clean_field(getattr(scene, "narrative_goal", None)),
        "scene_metadata": getattr(scene, "scene_metadata", None) or {},
    } if scene else {})
    shot_data = ({
        "shot_number": _clean_field(getattr(shot, "shot_number", None)),
        "camera_code": _clean_field(getattr(shot, "camera_code", None)),
        "lens_code": _clean_field(getattr(shot, "lens_code", None)),
        "comp_code": _clean_field(getattr(shot, "comp_code", None)),
        "light_code": _clean_field(getattr(shot, "light_code", None)),
        "action_description": _clean_field(getattr(shot, "action_description", None)),
    } if shot else {})
    references = request.reference_image_paths or []
    camera_tokens = " ".join(
        tok for tok in (shot_data.get(k, "") for k in ("camera_code", "lens_code", "comp_code", "light_code")) if tok
    )
    scene_scope_text = " ".join(
        part for part in (scene_data.get("slugline", ""), scene_data.get("narrative_goal", "")) if part
    )
    effective_seed = resolve_flow_seed(request.seed)
    compiled = compile_flow_image_prompt(
        raw_prompt=request.prompt,
        scope_mode="shot_scope" if shot else "scene_scope",
        scene=scene_data,
        shot=shot_data,
        seed=effective_seed,
        aspect_ratio=request.aspect_ratio,
        anchors=references,
        project={"project_id": str(request.project_id)},
        scene_id=str(request.scene_id) if scene else None,
        shot_id=str(request.shot_id) if shot else None,
        source_map={"scene_scope": scene_scope_text, "camera": camera_tokens},
        camera=camera_tokens,
        character_dna="",
        state="",
        style="",
        rag="",
        dialogue=_clean_field(getattr(shot, "dialogue", None)) if shot else "",
        trace_id=uuid.uuid4().hex[:32],
        fold_negative=True,
    )
    # Pre-Flight SOCKS5 Fail-Fast Check (with 3s cache to prevent contention)
    stmt_proxy = select(FlowSettingModel).where(FlowSettingModel.key == "socks5_proxy")
    res_proxy = await session.execute(stmt_proxy)
    setting_proxy = res_proxy.scalar_one_or_none()
    proxy_url = setting_proxy.value if setting_proxy and setting_proxy.value else DEFAULT_SOCKS5_URL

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

    active_acc_count = (
        await session.execute(
            select(func.count(FlowAccountModel.id)).where(FlowAccountModel.status == "active")
        )
    ).scalar() or 0

    job = FlowImageJobModel(
        id=uuid.uuid4(),
        project_id=request.project_id,
        scene_id=request.scene_id,
        shot_id=request.shot_id,
        prompt=compiled["final_prompt"],
        **flow_job_provenance_fields(
            compiled, project_id=str(request.project_id),
            scene_id=str(request.scene_id) if scene else None,
            shot_id=str(request.shot_id) if shot else None,
        ),
        aspect_ratio=compiled["aspect_ratio"],
        reference_image_paths=references or None,
        preferred_account_id=request.preferred_account_id,
        status="queued",
        retry_count=0,
        max_retries=max(int(active_acc_count) - 1, 0),
        failed_account_ids=[],
        created_at=datetime.now(timezone.utc),
    )

    try:
        write_prompt_audit(job, compiled)
    except Exception as audit_exc:
        logger.warning("flow_prompt_audit_write_failed", error_type=type(audit_exc).__name__)

    try:
        session.add(job)
        await session.commit()
        await session.refresh(job)
    except Exception as exc:
        await session.rollback()
        logger.error("flow_job_enqueue_failed", error_type=type(exc).__name__, project_id=str(request.project_id))
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail={
                "error_code": "ENQUEUE_FAILED",
                "message": f"Gagal memasukkan job ke antrean Flow: {str(exc)}",
            },
        )

    egress_mode = resolve_egress_mode(proxy_url)
    enqueue_event = build_flow_attempt_event(
        trace_id=compiled["trace_id"],
        job_id=str(job.id),
        scene_id=str(job.scene_id) if job.scene_id else None,
        shot_id=str(job.shot_id) if job.shot_id else None,
        attempt=0,
        provider="google_flow",
        prompt=compiled["final_prompt"],
        prompt_hash=compiled["final_prompt_sha256"],
        source_fields_used=extract_source_fields_used(compiled),
        egress_mode=egress_mode,
        http_status=status.HTTP_201_CREATED,
        duration_ms=0.0,
    )
    emit_flow_attempt_log(logger, enqueue_event)
    record_flow_metric("jobs_submitted", 1)

    logger.info(
        "flow_job_enqueued",
        job_id=str(job.id),
        user_id=str(current_user.id),
        project_id=str(job.project_id),
        prompt_hash=compiled["snapshot_hash"],
        trace_id=compiled["trace_id"],
        egress_mode=egress_mode,
    )

    return {
        "status": "success",
        "job_id": str(job.id),
        "job_status": job.status,
        "trace_id": compiled["trace_id"],
        "aspect_ratio": job.aspect_ratio,
        "message": "Job successfully placed into Google Flow queue.",
    }


@router.get("/images/jobs/{job_id}", status_code=status.HTTP_200_OK)
async def get_flow_job(
    job_id: uuid.UUID,
    session: AsyncSession = Depends(get_session),
    current_user: UserModel = Depends(get_current_user),
) -> dict[str, Any]:
    """Get current status, output image URL, and debug info of a specific flow job."""
    stmt = select(FlowImageJobModel).where(FlowImageJobModel.id == job_id)
    result = await session.execute(stmt)
    job = result.scalar_one_or_none()

    if not job:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=f"Job {job_id} not found.",
        )

    await _require_job_access(session, job, current_user)

    pool_rows = (
        await session.execute(
            select(FlowAccountModel.status, func.count(FlowAccountModel.id))
            .group_by(FlowAccountModel.status)
        )
    ).all()
    pool_counts = {str(st): int(cnt) for st, cnt in pool_rows}
    account_pool = {
        "active": pool_counts.get("active", 0),
        "busy": pool_counts.get("busy", 0),
        "cooldown": pool_counts.get("cooldown", 0),
        "need_relogin": pool_counts.get("need_relogin", 0),
        "disabled": pool_counts.get("disabled", 0),
        "total": sum(pool_counts.values()),
    }

    return {
        "id": str(job.id),
        "project_id": str(job.project_id) if job.project_id else None,
        "scene_id": str(job.scene_id) if job.scene_id else None,
        "prompt": job.prompt,
        "final_prompt_sha256": job.final_prompt_sha256 or job.prompt_final_sha256,
        "aspect_ratio": job.aspect_ratio,
        "status": job.status,
        "assigned_account_id": job.assigned_account_id,
        "output_filename": job.output_filename,
        "image_url": job.image_url,
        "debug_screenshot_url": job.debug_screenshot_url,
        "error_message": sanitize_provider_error(job.error_message),
        "retry_count": job.retry_count,
        "max_retries": job.max_retries,
        "trace_id": job.trace_id or job.prompt_trace_id,
        "artifact_checksum": job.artifact_checksum,
        "reference_image_paths": job.reference_image_paths,
        "anchor_status_json": job.anchor_status_json,
        "runtime_anchor_status_json": job.runtime_anchor_status_json,
        "account_pool": account_pool,
        "created_at": job.created_at.isoformat() if job.created_at else None,
        "started_at": job.started_at.isoformat() if job.started_at else None,
        "completed_at": job.completed_at.isoformat() if job.completed_at else None,
    }


@router.post("/images/jobs/{job_id}/cancel", status_code=status.HTTP_200_OK)
async def cancel_flow_job(
    job_id: uuid.UUID,
    session: AsyncSession = Depends(get_session),
    current_user: UserModel = Depends(get_current_user),
) -> dict[str, Any]:
    """Cancel a flow job in queue or processing state to prevent zombie jobs."""
    stmt = select(FlowImageJobModel).where(FlowImageJobModel.id == job_id)
    result = await session.execute(stmt)
    job = result.scalar_one_or_none()

    if not job:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=f"Job {job_id} not found.",
        )

    await _require_job_access(session, job, current_user)

    if job.status in ("completed", "failed", "cancelled"):
        return {
            "status": job.status,
            "message": f"Job {job_id} is already in terminal state '{job.status}'.",
        }

    job.status = "cancelled"
    job.error_message = "Cancelled by client timeout or user abort"
    job.completed_at = datetime.now(timezone.utc)
    await session.commit()

    logger.info(
        "flow_job_cancelled",
        job_id=str(job.id),
        user_id=str(current_user.id),
    )

    return {
        "status": "cancelled",
        "job_id": str(job.id),
        "message": "Job successfully cancelled.",
    }


@router.get("/images/jobs", status_code=status.HTTP_200_OK)
async def list_recent_jobs(
    limit: int = Query(default=30, ge=1, le=100),
    project_id: uuid.UUID = Query(...),
    session: AsyncSession = Depends(get_session),
    current_user: UserModel = Depends(get_current_user),
) -> dict[str, Any]:
    """List recent flow generation jobs for monitoring."""
    await _require_project_access(session, project_id, current_user)
    stmt = (
        select(FlowImageJobModel)
        .where(FlowImageJobModel.project_id == project_id)
        .order_by(FlowImageJobModel.created_at.desc())
        .limit(limit)
    )
    result = await session.execute(stmt)
    jobs = result.scalars().all()

    return {
        "jobs": [
            {
                "id": str(j.id),
                "project_id": str(j.project_id) if j.project_id else None,
                "scene_id": str(j.scene_id) if j.scene_id else None,
                "prompt": j.prompt,
                "aspect_ratio": j.aspect_ratio,
                "status": j.status,
                "assigned_account_id": j.assigned_account_id,
                "image_url": j.image_url,
                "debug_screenshot_url": j.debug_screenshot_url,
                "error_message": sanitize_provider_error(j.error_message),
                "retry_count": j.retry_count,
                "created_at": j.created_at.isoformat() if j.created_at else None,
                "completed_at": j.completed_at.isoformat() if j.completed_at else None,
            }
            for j in jobs
        ]
    }


@router.get("/accounts", status_code=status.HTTP_200_OK)
async def list_accounts(
    session: AsyncSession = Depends(get_session),
    current_user: UserModel = Depends(get_current_user),
) -> dict[str, Any]:
    """List all accounts in the Google Flow pool with their real-time state."""
    stmt = select(FlowAccountModel).order_by(FlowAccountModel.id.asc())
    result = await session.execute(stmt)
    accounts = result.scalars().all()

    worker_status = get_worker_service_status()

    return {
        "worker_service": {
            "name": "flow-image-worker.service",
            "status": worker_status,
            "healthy": worker_status == "active",
        },
        "accounts": [
            {
                "id": a.id,
                "label": a.label,
                "profile_dir": a.profile_dir,
                "status": a.status,
                "cooldown_until": a.cooldown_until.isoformat() if a.cooldown_until else None,
                "daily_count": a.daily_count,
                "total_count": a.total_count,
                "consecutive_failures": a.consecutive_failures,
                "last_error": sanitize_provider_error(a.last_error),
                "last_used_at": a.last_used_at.isoformat() if a.last_used_at else None,
                "updated_at": a.updated_at.isoformat() if a.updated_at else None,
            }
            for a in accounts
        ],
    }


@router.patch("/accounts/{account_id}", status_code=status.HTTP_200_OK)
async def update_account(
    account_id: int,
    patch: FlowAccountPatchRequest,
    session: AsyncSession = Depends(get_session),
    current_user: UserModel = Depends(get_current_user),
) -> dict[str, Any]:
    """Update label or toggle active/disabled for an account."""
    stmt = select(FlowAccountModel).where(FlowAccountModel.id == account_id)
    result = await session.execute(stmt)
    account = result.scalar_one_or_none()

    if not account:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=f"Account #{account_id} not found.",
        )

    if patch.label is not None:
        account.label = patch.label.strip()

    if patch.status is not None:
        if patch.status in ["active", "disabled"]:
            account.status = patch.status
            if patch.status == "active":
                account.consecutive_failures = 0
                account.cooldown_until = None
        else:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail="Status only accepts 'active' or 'disabled'.",
            )

    account.updated_at = datetime.now(timezone.utc)
    await session.commit()
    await session.refresh(account)

    return {
        "status": "success",
        "account": {
            "id": account.id,
            "label": account.label,
            "status": account.status,
            "daily_count": account.daily_count,
            "total_count": account.total_count,
        },
    }


@router.post("/accounts/{account_id}/reset", status_code=status.HTTP_200_OK)
async def reset_account(
    account_id: int,
    session: AsyncSession = Depends(get_session),
    current_user: UserModel = Depends(get_current_user),
) -> dict[str, Any]:
    """Reset account back to 'active' status and clear failures/cooldown (used after relogin)."""
    stmt = select(FlowAccountModel).where(FlowAccountModel.id == account_id)
    result = await session.execute(stmt)
    account = result.scalar_one_or_none()

    if not account:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=f"Account #{account_id} not found.",
        )

    account.status = "active"
    account.cooldown_until = None
    account.consecutive_failures = 0
    account.last_error = None
    account.updated_at = datetime.now(timezone.utc)

    await session.commit()
    await session.refresh(account)

    return {
        "status": "success",
        "message": f"Account #{account_id} reset to active successfully.",
        "account": {
            "id": account.id,
            "label": account.label,
            "status": account.status,
        },
    }


@router.post("/accounts/{account_id}/test", status_code=status.HTTP_201_CREATED)
async def test_account_generate(
    account_id: int,
    project_id: uuid.UUID | None = None,
    session: AsyncSession = Depends(get_session),
    current_user: UserModel = Depends(get_current_user),
) -> dict[str, Any]:
    """Submit a lightweight test job assigned specifically to this account."""
    if project_id is not None:
        await _require_project_access(session, project_id, current_user)
    # Pre-Flight SOCKS5 Fail-Fast Check
    stmt_proxy = select(FlowSettingModel).where(FlowSettingModel.key == "socks5_proxy")
    res_proxy = await session.execute(stmt_proxy)
    setting_proxy = res_proxy.scalar_one_or_none()
    proxy_url = setting_proxy.value if setting_proxy and setting_proxy.value else DEFAULT_SOCKS5_URL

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

    stmt = select(FlowAccountModel).where(FlowAccountModel.id == account_id)
    result = await session.execute(stmt)
    account = result.scalar_one_or_none()

    if not account:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=f"Account #{account_id} not found.",
        )

    if account.status == "need_relogin":
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail={
                "error_code": "ACCOUNT_NEEDS_LOGIN",
                "message": f"{account.label} belum login (Needs Login). Jalankan ./scripts/login_flow_profile.sh {account_id} terlebih dahulu.",
            },
        )
    if account.status == "disabled":
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail={
                "error_code": "ACCOUNT_DISABLED",
                "message": f"{account.label} sedang dinonaktifkan (disabled).",
            },
        )

    test_prompt = (
        f"Cinematic keyframe, golden hour lighting on mountain peaks, "
        f"8k resolution photorealistic test render for {account.label}."
    )

    compiled = compile_flow_image_prompt(
        raw_prompt=test_prompt,
        scope_mode="single_block",
        seed=resolve_flow_seed(),
        aspect_ratio="16:9",
        project_id=str(project_id) if project_id else None,
        trace_id=uuid.uuid4().hex[:32],
    )

    job = FlowImageJobModel(
        id=uuid.uuid4(),
        project_id=project_id,
        prompt=compiled["final_prompt"],
        aspect_ratio=compiled["aspect_ratio"],
        preferred_account_id=account_id,
        status="queued",
        retry_count=0,
        max_retries=2,
        created_at=datetime.now(timezone.utc),
        **flow_job_provenance_fields(compiled, project_id=str(project_id) if project_id else None),
    )

    try:
        write_prompt_audit(job, compiled)
    except Exception as audit_exc:
        logger.warning("flow_prompt_audit_write_failed", error_type=type(audit_exc).__name__)

    try:
        session.add(job)
        await session.commit()
        await session.refresh(job)
    except Exception as exc:
        await session.rollback()
        logger.error("flow_job_enqueue_failed", error=str(exc))
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail={
                "error_code": "ENQUEUE_FAILED",
                "message": f"Gagal memasukkan job ke antrean Flow: {str(exc)}",
            },
        )

    egress_mode = resolve_egress_mode(proxy_url)
    enqueue_event = build_flow_attempt_event(
        trace_id=compiled["trace_id"],
        job_id=str(job.id),
        scene_id=None,
        shot_id=None,
        attempt=0,
        provider="google_flow",
        prompt=compiled["final_prompt"],
        prompt_hash=compiled["final_prompt_sha256"],
        source_fields_used=extract_source_fields_used(compiled),
        egress_mode=egress_mode,
        http_status=status.HTTP_201_CREATED,
        duration_ms=0.0,
    )
    emit_flow_attempt_log(logger, enqueue_event)
    record_flow_metric("jobs_submitted", 1)

    logger.info(
        "flow_job_enqueued",
        job_id=str(job.id),
        user_id=str(current_user.id),
        project_id=str(job.project_id) if job.project_id else None,
        trace_id=compiled["trace_id"],
        egress_mode=egress_mode,
    )

    return {
        "status": "success",
        "message": f"Test job enqueued specifically for {account.label}.",
        "job_id": str(job.id),
        "preferred_account_id": account_id,
        "trace_id": compiled["trace_id"],
    }


@router.get("/settings", status_code=status.HTTP_200_OK)
async def get_settings_endpoint(
    session: AsyncSession = Depends(get_session),
    current_user: UserModel = Depends(get_current_user),
) -> dict[str, Any]:
    """Read dynamic key-value settings for Google Flow worker."""
    stmt = select(FlowSettingModel)
    result = await session.execute(stmt)
    settings = result.scalars().all()

    data = {s.key: s.value for s in settings}
    proxy_url = data.get("socks5_proxy") or DEFAULT_SOCKS5_URL
    return {
        "settings": {
            "socks5_proxy": proxy_url,
            "egress_mode": resolve_egress_mode(proxy_url),
            "batch_size_per_account": int(data.get("batch_size_per_account", 1)),
            "min_delay_sec": int(data.get("min_delay_sec", 5)),
            "max_delay_sec": int(data.get("max_delay_sec", 12)),
            "cooldown_minutes": int(data.get("cooldown_minutes", 15)),
            "worker_enabled": data.get("worker_enabled", "true").lower() == "true",
            "target_resolution": _normalize_target_resolution(data.get("target_resolution")),
        }
    }


@router.put("/settings", status_code=status.HTTP_200_OK)
async def update_settings_endpoint(
    patch: FlowSettingsUpdateRequest,
    session: AsyncSession = Depends(get_session),
    current_user: UserModel = Depends(get_current_user),
) -> dict[str, Any]:
    """Update dynamic settings in database for Google Flow worker."""
    updates: dict[str, str] = {}
    if patch.socks5_proxy is not None:
        updates["socks5_proxy"] = patch.socks5_proxy.strip()
    if patch.batch_size_per_account is not None:
        updates["batch_size_per_account"] = str(patch.batch_size_per_account)
    if patch.min_delay_sec is not None:
        updates["min_delay_sec"] = str(patch.min_delay_sec)
    if patch.max_delay_sec is not None:
        updates["max_delay_sec"] = str(patch.max_delay_sec)
    if patch.cooldown_minutes is not None:
        updates["cooldown_minutes"] = str(patch.cooldown_minutes)
    if patch.worker_enabled is not None:
        updates["worker_enabled"] = "true" if patch.worker_enabled else "false"
    if patch.target_resolution is not None:
        updates["target_resolution"] = _normalize_target_resolution(patch.target_resolution)

    for key, value in updates.items():
        stmt = select(FlowSettingModel).where(FlowSettingModel.key == key)
        res = await session.execute(stmt)
        setting = res.scalar_one_or_none()
        if setting:
            setting.value = value
        else:
            session.add(FlowSettingModel(key=key, value=value))

    await session.commit()

    # Return updated values
    stmt = select(FlowSettingModel)
    result = await session.execute(stmt)
    all_settings = result.scalars().all()
    data = {s.key: s.value for s in all_settings}
    proxy_url = data.get("socks5_proxy") or DEFAULT_SOCKS5_URL

    return {
        "status": "success",
        "settings": {
            "socks5_proxy": proxy_url,
            "egress_mode": resolve_egress_mode(proxy_url),
            "batch_size_per_account": int(data.get("batch_size_per_account", 1)),
            "min_delay_sec": int(data.get("min_delay_sec", 5)),
            "max_delay_sec": int(data.get("max_delay_sec", 12)),
            "cooldown_minutes": int(data.get("cooldown_minutes", 15)),
            "worker_enabled": data.get("worker_enabled", "true").lower() == "true",
            "target_resolution": _normalize_target_resolution(data.get("target_resolution")),
        },
    }


@router.get("/metrics", status_code=status.HTTP_200_OK)
async def get_flow_metrics(
    session: AsyncSession = Depends(get_session),
    current_user: UserModel = Depends(get_current_user),
) -> dict[str, Any]:
    """Return live Google Flow queue/account counts and in-process worker telemetry."""
    job_rows = (
        await session.execute(
            select(FlowImageJobModel.status, func.count(FlowImageJobModel.id)).group_by(
                FlowImageJobModel.status
            )
        )
    ).all()
    job_counts = {str(st): int(cnt) for st, cnt in job_rows}

    acc_rows = (
        await session.execute(
            select(FlowAccountModel.status, func.count(FlowAccountModel.id)).group_by(
                FlowAccountModel.status
            )
        )
    ).all()
    account_counts = {str(st): int(cnt) for st, cnt in acc_rows}

    return {
        "job_counts": job_counts,
        "account_counts": account_counts,
        "worker_telemetry": get_flow_metrics_snapshot(),
    }
