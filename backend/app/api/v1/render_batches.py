"""API endpoints for persistent Render All Scenes (Google Flow) batch orchestration."""

from __future__ import annotations

from datetime import datetime, timezone
from typing import Any
import uuid

from fastapi import APIRouter, BackgroundTasks, Body, Depends, HTTPException, Query, status
from pydantic import BaseModel
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession
import structlog

from backend.app.api.deps import get_current_user, get_session
from backend.app.core.proxy_health import (
    DEFAULT_SOCKS5_URL,
    check_socks5_health,
    get_cached_socks5_health,
)
from backend.app.infrastructure.database.models.auth import ProjectMemberModel, UserModel
from backend.app.infrastructure.database.models.flow import (
    FlowAccountModel,
    FlowImageJobModel,
    FlowSettingModel,
    SceneRenderBatchModel,
)
from backend.app.infrastructure.database.models.project import ProjectModel
from backend.app.infrastructure.database.models.story import SceneModel, ShotModel
from backend.app.services.scene_batch_orchestrator import (
    compile_target_flow_job_inputs_async,
    enqueue_full_batch_async,
    is_scene_completed_for_skip,
    process_muse_batch_async,
)

logger = structlog.get_logger(__name__)

router = APIRouter(tags=["Scene Render Batches"])


class RenderAllScenesRequest(BaseModel):
    """Optional request payload for starting a Render All Scenes batch."""

    skip_completed_scenes: bool = False
    provider: str = "google_flow" 


async def _resolve_project_with_access(
    project_id: str,
    current_user: UserModel,
    session: AsyncSession,
) -> ProjectModel:
    try:
        p_uuid = uuid.UUID(project_id)
        stmt = select(ProjectModel).where(ProjectModel.id == p_uuid)
    except ValueError:
        stmt = select(ProjectModel).where(ProjectModel.slug == project_id)

    project = (await session.execute(stmt)).scalar_one_or_none()
    if not project:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Project not found")

    if project.owner_id == current_user.id or current_user.role == "SUPERADMIN":
        return project

    member = (
        await session.execute(
            select(ProjectMemberModel).where(
                (ProjectMemberModel.project_id == project.id)
                & (ProjectMemberModel.user_id == current_user.id)
            )
        )
    ).scalar_one_or_none()
    if not member:
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="Not authorized for this project")
    return project


async def _get_socks5_proxy_url(session: AsyncSession) -> str:
    row = (
        await session.execute(
            select(FlowSettingModel).where(FlowSettingModel.key == "socks5_proxy")
        )
    ).scalar_one_or_none()
    return row.value if row and row.value else DEFAULT_SOCKS5_URL


async def _build_batch_status_payload(
    session: AsyncSession,
    batch: SceneRenderBatchModel | None,
    proxy_health: dict[str, Any],
) -> dict[str, Any]:
    if not batch:
        return {
            "data": {
                "has_batch": False,
                "status": "idle",
                "provider": "google_flow",
                "overwrite": True,
                "delete_old_files": True,
                "total_scenes": 0,
                "completed_scenes": 0,
                "total_shots": 0,
                "completed_shots": 0,
                "failed_shots": 0,
                "processing_shots": 0,
                "queued_shots": 0,
                "muse_queued_shots": 0,
                "waiting_parent_shots": 0,
                "current_scene_index": 0,
                "current_scene_id": None,
                "current_scene_number": None,
                "current_shot_index": 0,
                "current_shot_id": None,
                "current_shot_number": None,
                "active_flow_job_id": None,
                "active_account_id": None,
                "active_account_label": None,
                "active_job_status": None,
                "active_jobs": [],
                "active_accounts": [],
                "last_error": None,
                "proxy_online": bool(proxy_health.get("healthy")),
                "proxy_detail": proxy_health.get("detail"),
                "created_at": None,
                "updated_at": None,
                "completed_at": None,
            }
        }

    batch_jobs = list(
        (
            await session.execute(
                select(FlowImageJobModel)
                .where(FlowImageJobModel.batch_id == batch.id)
                .order_by(FlowImageJobModel.created_at.asc())
            )
        ).scalars().all()
    )

    completed_shots = batch.completed_shots
    failed_shots = int(getattr(batch, "failed_shots", 0) or 0)
    completed_scenes = batch.completed_scenes
    processing_shots = 0
    queued_shots = 0
    waiting_parent_shots = 0
    muse_queued_shots = 0

    active_account_id: int | None = None
    active_account_label: str | None = None
    active_job_status: str | None = None
    active_flow_job_id: str | None = str(batch.active_flow_job_id) if batch.active_flow_job_id else None
    current_scene_id = str(batch.current_scene_id) if batch.current_scene_id else None
    current_scene_number = batch.current_scene_number
    current_shot_id = str(batch.current_shot_id) if batch.current_shot_id else None
    current_shot_number = batch.current_shot_number
    active_jobs_payload: list[dict[str, Any]] = []
    active_accounts_payload: list[dict[str, Any]] = []

    if batch_jobs:
        completed_shots = sum(1 for j in batch_jobs if j.status == "completed")
        failed_shots = sum(1 for j in batch_jobs if j.status in ("failed", "cancelled"))
        processing_jobs = [j for j in batch_jobs if j.status == "processing"]
        queued_jobs = [j for j in batch_jobs if j.status == "queued"]
        waiting_jobs = [j for j in batch_jobs if j.status == "waiting_parent"]
        muse_queued_jobs = [j for j in batch_jobs if j.status == "muse_queued"]

        processing_shots = len(processing_jobs)
        # Muse batches park pending shots in muse_queued (never seen by the Flow
        # worker); fold them into queued_shots so UI/progress never reads 0 pending.
        queued_shots = len(queued_jobs) + len(muse_queued_jobs)
        waiting_parent_shots = len(waiting_jobs)
        muse_queued_shots = len(muse_queued_jobs)

        if len(batch_jobs) >= max(1, batch.total_shots):
            jobs_by_scene: dict[uuid.UUID, list[FlowImageJobModel]] = {}
            for j in batch_jobs:
                if j.scene_id is not None:
                    jobs_by_scene.setdefault(j.scene_id, []).append(j)
            completed_scenes = sum(
                1
                for sc_jobs in jobs_by_scene.values()
                if sc_jobs and all(j.status == "completed" for j in sc_jobs)
            )

        running_or_queued = processing_jobs or queued_jobs
        acc_ids = sorted({j.assigned_account_id for j in processing_jobs if j.assigned_account_id is not None})
        acc_map: dict[int, str] = {}
        if acc_ids:
            acc_rows = (
                await session.execute(
                    select(FlowAccountModel).where(FlowAccountModel.id.in_(acc_ids))
                )
            ).scalars().all()
            acc_map = {a.id: a.label for a in acc_rows}

        scene_ids = sorted({j.scene_id for j in running_or_queued if j.scene_id is not None}, key=str)
        scene_num_map: dict[uuid.UUID, int] = {}
        if scene_ids:
            sc_rows = (
                await session.execute(
                    select(SceneModel.id, SceneModel.scene_number).where(SceneModel.id.in_(scene_ids))
                )
            ).all()
            scene_num_map = {sid: snum for sid, snum in sc_rows}

        shot_ids = sorted({j.shot_id for j in running_or_queued if j.shot_id is not None}, key=str)
        shot_num_map: dict[uuid.UUID, int] = {}
        if shot_ids:
            sh_rows = (
                await session.execute(
                    select(ShotModel.id, ShotModel.shot_number).where(ShotModel.id.in_(shot_ids))
                )
            ).all()
            shot_num_map = {shid: shnum for shid, shnum in sh_rows}

        seen_acc_ids: set[int] = set()
        for pj in processing_jobs:
            acc_id = pj.assigned_account_id
            acc_lbl = acc_map.get(acc_id) if acc_id is not None else None
            if acc_id is not None and acc_id not in seen_acc_ids:
                seen_acc_ids.add(acc_id)
                active_accounts_payload.append(
                    {
                        "account_id": acc_id,
                        "label": acc_lbl or f"Akun #{acc_id}",
                    }
                )
            active_jobs_payload.append(
                {
                    "job_id": str(pj.id),
                    "scene_id": str(pj.scene_id) if pj.scene_id else None,
                    "scene_number": scene_num_map.get(pj.scene_id) if pj.scene_id else None,
                    "shot_id": str(pj.shot_id) if pj.shot_id else None,
                    "shot_number": shot_num_map.get(pj.shot_id) if pj.shot_id else None,
                    "account_id": acc_id,
                    "account_label": acc_lbl,
                    "status": pj.status,
                }
            )

        lead_job = processing_jobs[0] if processing_jobs else (queued_jobs[0] if queued_jobs else None)
        if lead_job:
            active_flow_job_id = str(lead_job.id)
            active_job_status = lead_job.status
            active_account_id = lead_job.assigned_account_id
            if active_accounts_payload:
                active_account_label = ", ".join(a["label"] for a in active_accounts_payload)
            elif active_account_id is not None:
                active_account_label = acc_map.get(active_account_id)
            if lead_job.scene_id is not None:
                current_scene_id = str(lead_job.scene_id)
                current_scene_number = scene_num_map.get(lead_job.scene_id, current_scene_number)
            if lead_job.shot_id is not None:
                current_shot_id = str(lead_job.shot_id)
                current_shot_number = shot_num_map.get(lead_job.shot_id, current_shot_number)
    elif batch.active_flow_job_id:
        job = (
            await session.execute(
                select(FlowImageJobModel).where(FlowImageJobModel.id == batch.active_flow_job_id)
            )
        ).scalar_one_or_none()
        if job:
            active_account_id = job.assigned_account_id
            active_job_status = job.status
            if active_account_id is not None:
                acc = (
                    await session.execute(
                        select(FlowAccountModel).where(FlowAccountModel.id == active_account_id)
                    )
                ).scalar_one_or_none()
                if acc:
                    active_account_label = acc.label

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
        "data": {
            "has_batch": True,
            "id": str(batch.id),
            "project_id": str(batch.project_id),
            "status": batch.status,
            "provider": batch.provider,
            "overwrite": bool(batch.overwrite),
            "delete_old_files": bool(batch.delete_old_files),
            "total_scenes": batch.total_scenes,
            "completed_scenes": completed_scenes,
            "total_shots": batch.total_shots,
            "completed_shots": completed_shots,
            "failed_shots": failed_shots,
            "processing_shots": processing_shots,
            "queued_shots": queued_shots,
            "muse_queued_shots": muse_queued_shots,
            "waiting_parent_shots": waiting_parent_shots,
            "current_scene_index": batch.current_scene_index,
            "current_scene_id": current_scene_id,
            "current_scene_number": current_scene_number,
            "current_shot_index": batch.current_shot_index,
            "current_shot_id": current_shot_id,
            "current_shot_number": current_shot_number,
            "active_flow_job_id": active_flow_job_id,
            "active_account_id": active_account_id,
            "active_account_label": active_account_label,
            "active_job_status": active_job_status,
            "active_jobs": active_jobs_payload,
            "active_accounts": active_accounts_payload,
            "account_pool": account_pool,
            "last_error": batch.last_error,
            "proxy_online": bool(proxy_health.get("healthy")),
            "proxy_detail": proxy_health.get("detail"),
            "created_at": batch.created_at.isoformat() if batch.created_at else None,
            "updated_at": batch.updated_at.isoformat() if batch.updated_at else None,
            "completed_at": batch.completed_at.isoformat() if batch.completed_at else None,
        }
    }


@router.post("/projects/{project_id}/render-all-scenes", status_code=status.HTTP_201_CREATED)
async def start_render_all_scenes(
    project_id: str,
    background_tasks: BackgroundTasks,
    payload: RenderAllScenesRequest | None = Body(default=None),
    current_user: UserModel = Depends(get_current_user),
    session: AsyncSession = Depends(get_session),
) -> dict[str, Any]:
    """Start a persistent scene-level parallel Google Flow render batch across scenes & shots."""
    request = payload or RenderAllScenesRequest()
    project = await _resolve_project_with_access(project_id, current_user, session)

    # Muse Image (Meta Model API via UniversalImageAdapter) does not use the
    # SOCKS5 Android tunnel; skip proxy health entirely for that provider.
    if request.provider != "muse_image":
        proxy_url = await _get_socks5_proxy_url(session)
        health = check_socks5_health(proxy_url)
        if not health.get("healthy"):
            raise HTTPException(
                status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
                detail={
                    "error_code": "SOCKS5_PROXY_OFFLINE",
                    "message": (
                        f"Proxy SOCKS5 Android ({health.get('proxy_url')}) sedang offline. "
                        "Pastikan aplikasi SOCKS5 / reverse tunnel di HP Android sudah aktif."
                    ),
                    "proxy_detail": health.get("detail"),
                },
            )
    else:
        health = {"healthy": True, "detail": "Muse Image does not use SOCKS5"}

    existing_running = (
        await session.execute(
            select(SceneRenderBatchModel)
            .where(
                SceneRenderBatchModel.project_id == project.id,
                SceneRenderBatchModel.status == "running",
            )
            .limit(1)
        )
    ).scalar_one_or_none()
    if existing_running:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail={
                "error_code": "BATCH_ALREADY_RUNNING",
                "message": "Batch Render All Scenes sedang berjalan untuk project ini.",
            },
        )

    scenes = list(
        (
            await session.execute(
                select(SceneModel)
                .where(SceneModel.project_id == project.id)
                .order_by(SceneModel.scene_number.asc(), SceneModel.created_at.asc())
            )
        ).scalars().all()
    )
    if not scenes:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Project belum memiliki scene untuk di-render.",
        )

    scene_ids = [s.id for s in scenes]
    all_shots = list(
        (
            await session.execute(
                select(ShotModel)
                .where(ShotModel.scene_id.in_(scene_ids))
                .order_by(ShotModel.shot_number.asc(), ShotModel.created_at.asc())
            )
        ).scalars().all()
    )
    shots_by_scene: dict[uuid.UUID, list[ShotModel]] = {sid: [] for sid in scene_ids}
    for sh in all_shots:
        shots_by_scene.setdefault(sh.scene_id, []).append(sh)

    effective_skip_completed = bool(
        request.skip_completed_scenes
    )
    if effective_skip_completed:
        scenes_to_render = [
            s for s in scenes if not is_scene_completed_for_skip(s, shots_by_scene.get(s.id, []))
        ]
        if not scenes_to_render:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail="Semua scene pada project ini sudah selesai di-render.",
            )
    else:
        scenes_to_render = scenes

    total_scenes = len(scenes_to_render)
    total_shots = sum(max(1, len(shots_by_scene.get(s.id, []))) for s in scenes_to_render)

    first_scene = scenes_to_render[0]
    first_scene_shots = shots_by_scene.get(first_scene.id, [])
    first_shot = first_scene_shots[0] if first_scene_shots else None

    now_utc = datetime.now(timezone.utc)
    batch = SceneRenderBatchModel(
        id=uuid.uuid4(),
        project_id=project.id,
        status="running",
        provider=request.provider,
        overwrite=True,
        delete_old_files=True,
        total_scenes=total_scenes,
        completed_scenes=0,
        total_shots=total_shots,
        completed_shots=0,
        failed_shots=0,
        current_scene_index=0,
        current_scene_id=first_scene.id,
        current_scene_number=first_scene.scene_number,
        current_shot_index=0,
        current_shot_id=first_shot.id if first_shot else None,
        current_shot_number=first_shot.shot_number if first_shot else 1,
        active_flow_job_id=None,
        last_error=None,
        created_at=now_utc,
        updated_at=now_utc,
        completed_at=None,
    )
    session.add(batch)
    await session.flush()

    created_jobs = await enqueue_full_batch_async(
        session,
        batch_id=batch.id,
        project_id=project.id,
        scenes=scenes_to_render,
        shots_by_scene=shots_by_scene,
        ignore_existing_preview=True,
        delete_old_file=True,
        provider=request.provider,
    )
    batch.active_flow_job_id = created_jobs[0].id if created_jobs else None
    await session.commit()
    await session.refresh(batch)
    if request.provider == "muse_image":
        background_tasks.add_task(process_muse_batch_async, batch.id)

    logger.info(
        "render_all_scenes_started",
        project_id=str(project.id),
        batch_id=str(batch.id),
        total_scenes=total_scenes,
        total_shots=total_shots,
        skipped_scenes=len(scenes) - len(scenes_to_render),
        queued_jobs=sum(1 for j in created_jobs if j.status == "queued"),
        waiting_jobs=sum(1 for j in created_jobs if j.status == "waiting_parent"),
        first_job_id=str(created_jobs[0].id) if created_jobs else None,
    )

    return await _build_batch_status_payload(session, batch, health)


@router.post("/projects/{project_id}/render-all-scenes/resume", status_code=status.HTTP_200_OK)
async def resume_render_all_scenes(
    project_id: str,
    background_tasks: BackgroundTasks,
    current_user: UserModel = Depends(get_current_user),
    session: AsyncSession = Depends(get_session),
) -> dict[str, Any]:
    """Resume the latest failed or cancelled Render All Scenes batch without re-rendering completed shots."""
    project = await _resolve_project_with_access(project_id, current_user, session)

    batch = (
        await session.execute(
            select(SceneRenderBatchModel)
            .where(SceneRenderBatchModel.project_id == project.id)
            .order_by(SceneRenderBatchModel.created_at.desc())
            .limit(1)
        )
    ).scalar_one_or_none()
    if not batch:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Belum ada batch render untuk project ini.")

    # Muse Image (Meta Model API) does not use the SOCKS5 Android tunnel; only
    # gate Google Flow batches behind the proxy health check (mirrors /start).
    if batch.provider == "muse_image":
        health = {"healthy": True, "detail": "Muse Image does not use SOCKS5"}
    else:
        proxy_url = await _get_socks5_proxy_url(session)
        health = check_socks5_health(proxy_url)
        if not health.get("healthy"):
            raise HTTPException(
                status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
                detail={
                    "error_code": "SOCKS5_PROXY_OFFLINE",
                    "message": (
                        f"Proxy SOCKS5 Android ({health.get('proxy_url')}) sedang offline. "
                        "Pastikan aplikasi SOCKS5 / reverse tunnel di HP Android sudah aktif."
                    ),
                    "proxy_detail": health.get("detail"),
                },
            )

    existing_running = (
        await session.execute(
            select(SceneRenderBatchModel)
            .where(
                SceneRenderBatchModel.project_id == project.id,
                SceneRenderBatchModel.status == "running",
            )
            .limit(1)
        )
    ).scalar_one_or_none()
    if existing_running:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail={
                "error_code": "BATCH_ALREADY_RUNNING",
                "message": "Batch Render All Scenes sudah berjalan.",
            },
        )

    if batch.status not in ("failed", "cancelled"):
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=f"Batch berstatus '{batch.status}' tidak dapat di-resume.",
        )

    scenes = list(
        (
            await session.execute(
                select(SceneModel)
                .where(SceneModel.project_id == project.id)
                .order_by(SceneModel.scene_number.asc(), SceneModel.created_at.asc())
            )
        ).scalars().all()
    )
    if not scenes:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="Project tidak memiliki scene.")

    scene_ids = [s.id for s in scenes]
    all_shots = list(
        (
            await session.execute(
                select(ShotModel)
                .where(ShotModel.scene_id.in_(scene_ids))
                .order_by(ShotModel.shot_number.asc(), ShotModel.created_at.asc())
            )
        ).scalars().all()
    )
    scenes_by_id = {s.id: s for s in scenes}
    shots_by_id = {sh.id: sh for sh in all_shots}
    shots_by_scene: dict[uuid.UUID, list[ShotModel]] = {sid: [] for sid in scene_ids}
    for sh in all_shots:
        shots_by_scene.setdefault(sh.scene_id, []).append(sh)

    existing_jobs = list(
        (
            await session.execute(
                select(FlowImageJobModel)
                .where(FlowImageJobModel.batch_id == batch.id)
                .order_by(FlowImageJobModel.created_at.asc())
            )
        ).scalars().all()
    )

    now_utc = datetime.now(timezone.utc)
    resumed_first_job: FlowImageJobModel | None = None

    if existing_jobs and len(existing_jobs) >= max(1, batch.total_shots):
        job_by_id = {j.id: j for j in existing_jobs}
        for job in existing_jobs:
            if job.status == "completed":
                continue
            parent_job = job_by_id.get(job.depends_on_job_id) if job.depends_on_job_id else None
            if parent_job is not None and parent_job.status != "completed":
                # Muse jobs have no parent dependency (all run sequentially); never park as waiting_parent.
                job.status = "muse_queued" if batch.provider == "muse_image" else "waiting_parent"
            else:
                if parent_job is not None and parent_job.status == "completed" and job.scene_id:
                    sc_obj = scenes_by_id.get(job.scene_id)
                    if sc_obj is not None:
                        sc_shots = shots_by_scene.get(sc_obj.id, [])
                        sh_obj = shots_by_id.get(job.shot_id) if job.shot_id else None
                        primary_sh = sc_shots[0] if sc_shots else None
                        compiled = await compile_target_flow_job_inputs_async(
                            session,
                            scene=sc_obj,
                            shot=sh_obj,
                            primary_shot=primary_sh,
                            ignore_existing_preview=bool(batch.overwrite),
                        )
                        job.reference_image_paths = compiled["reference_image_paths"] or None
                job.status = "muse_queued" if batch.provider == "muse_image" else "queued"
                if resumed_first_job is None:
                    resumed_first_job = job

            job.assigned_account_id = None
            job.started_at = None
            job.completed_at = None
            job.error_message = None
            job.retry_count = 0
            job.failed_account_ids = []
            if job.scene_id and job.scene_id in scenes_by_id:
                scenes_by_id[job.scene_id].status = "GENERATING"
    else:
        # Legacy partial batch recovery: reset non-completed jobs and enqueue remaining scenes
        completed_scene_ids = {
            j.scene_id
            for j in existing_jobs
            if j.scene_id is not None and j.status == "completed"
        }
        for job in existing_jobs:
            if job.status in ("failed", "cancelled", "processing", "queued", "muse_queued", "waiting_parent"):
                job.status = "muse_queued" if batch.provider == "muse_image" else "queued"
                job.assigned_account_id = None
                job.started_at = None
                job.completed_at = None
                job.error_message = None
                job.retry_count = 0
                job.failed_account_ids = []
                if resumed_first_job is None:
                    resumed_first_job = job
                if job.scene_id and job.scene_id in scenes_by_id:
                    scenes_by_id[job.scene_id].status = "GENERATING"

        start_idx = max(0, min(int(batch.current_scene_index or 0), len(scenes) - 1))
        existing_job_keys = {
            (j.scene_id, j.shot_id) for j in existing_jobs if j.scene_id is not None
        }
        remaining_scenes: list[SceneModel] = []
        remaining_shots_by_scene: dict[uuid.UUID, list[ShotModel]] = {}
        for sc in scenes[start_idx:]:
            if sc.id in completed_scene_ids and is_scene_completed_for_skip(sc, shots_by_scene.get(sc.id, [])):
                continue
            sc_shots = shots_by_scene.get(sc.id, [])
            unscheduled_shots = [
                sh for sh in sc_shots if (sc.id, sh.id) not in existing_job_keys
            ]
            if sc_shots and not unscheduled_shots:
                continue
            if not sc_shots and (sc.id, None) in existing_job_keys:
                continue
            remaining_scenes.append(sc)
            remaining_shots_by_scene[sc.id] = unscheduled_shots

        if remaining_scenes:
            new_jobs = await enqueue_full_batch_async(
                session,
                batch_id=batch.id,
                project_id=project.id,
                scenes=remaining_scenes,
                shots_by_scene=remaining_shots_by_scene,
                ignore_existing_preview=bool(batch.overwrite),
                delete_old_file=bool(batch.delete_old_files),
                provider=batch.provider,
            )
            if resumed_first_job is None and new_jobs:
                resumed_first_job = new_jobs[0]

    batch.status = "running"
    batch.last_error = None
    batch.completed_at = None
    batch.failed_shots = 0
    batch.updated_at = now_utc
    batch.active_flow_job_id = resumed_first_job.id if resumed_first_job else None
    if resumed_first_job and resumed_first_job.scene_id and resumed_first_job.scene_id in scenes_by_id:
        res_scene = scenes_by_id[resumed_first_job.scene_id]
        batch.current_scene_id = res_scene.id
        batch.current_scene_number = res_scene.scene_number
        res_shot = shots_by_id.get(resumed_first_job.shot_id) if resumed_first_job.shot_id else None
        batch.current_shot_id = res_shot.id if res_shot else None
        batch.current_shot_number = res_shot.shot_number if res_shot else 1

    await session.commit()
    await session.refresh(batch)

    # Muse batches execute in-process; relaunch the runner (mirrors /start).
    # Google Flow batches are picked up by the flow_image_worker daemon.
    if batch.provider == "muse_image":
        background_tasks.add_task(process_muse_batch_async, batch.id)

    logger.info(
        "render_all_scenes_resumed",
        project_id=str(project.id),
        batch_id=str(batch.id),
        scene_number=batch.current_scene_number,
        shot_number=batch.current_shot_number,
        job_id=str(batch.active_flow_job_id) if batch.active_flow_job_id else None,
    )

    return await _build_batch_status_payload(session, batch, health)


@router.post("/projects/{project_id}/render-all-scenes/cancel", status_code=status.HTTP_200_OK)
async def cancel_render_all_scenes(
    project_id: str,
    current_user: UserModel = Depends(get_current_user),
    session: AsyncSession = Depends(get_session),
) -> dict[str, Any]:
    """Cancel an active Render All Scenes batch and its queued/processing/waiting Flow jobs."""
    project = await _resolve_project_with_access(project_id, current_user, session)

    batch = (
        await session.execute(
            select(SceneRenderBatchModel)
            .where(SceneRenderBatchModel.project_id == project.id)
            .order_by(SceneRenderBatchModel.created_at.desc())
            .limit(1)
        )
    ).scalar_one_or_none()
    if not batch:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Belum ada batch render untuk project ini.")

    now_utc = datetime.now(timezone.utc)
    if batch.status == "running":
        batch.status = "cancelled"
        batch.last_error = "Dibatalkan oleh pengguna."
        batch.updated_at = now_utc

        active_jobs = list(
            (
                await session.execute(
                    select(FlowImageJobModel).where(
                        FlowImageJobModel.batch_id == batch.id,
                        FlowImageJobModel.status.in_(("queued", "processing", "waiting_parent", "muse_queued")),
                    )
                )
            ).scalars().all()
        )
        for job in active_jobs:
            job.status = "cancelled"
            job.error_message = "Batch cancelled by user"
            job.completed_at = now_utc

        if batch.active_flow_job_id:
            active_job = (
                await session.execute(
                    select(FlowImageJobModel).where(FlowImageJobModel.id == batch.active_flow_job_id)
                )
            ).scalar_one_or_none()
            if active_job and active_job.status in ("queued", "processing", "waiting_parent", "muse_queued"):
                active_job.status = "cancelled"
                active_job.error_message = "Batch cancelled by user"
                active_job.completed_at = now_utc

        batch.active_flow_job_id = None
        await session.commit()
        await session.refresh(batch)

    proxy_url = await _get_socks5_proxy_url(session)
    health = get_cached_socks5_health(proxy_url, ttl_seconds=5.0)
    return await _build_batch_status_payload(session, batch, health)


@router.get("/projects/{project_id}/render-all-scenes/status", status_code=status.HTTP_200_OK)
async def get_render_all_scenes_status(
    project_id: str,
    current_user: UserModel = Depends(get_current_user),
    session: AsyncSession = Depends(get_session),
) -> dict[str, Any]:
    """Retrieve latest Render All Scenes batch status, progress, active account, and SOCKS5 health."""
    project = await _resolve_project_with_access(project_id, current_user, session)

    proxy_url = await _get_socks5_proxy_url(session)
    health = get_cached_socks5_health(proxy_url, ttl_seconds=5.0)

    batch = (
        await session.execute(
            select(SceneRenderBatchModel)
            .where(SceneRenderBatchModel.project_id == project.id)
            .order_by(SceneRenderBatchModel.created_at.desc())
            .limit(1)
        )
    ).scalar_one_or_none()

    return await _build_batch_status_payload(session, batch, health)
