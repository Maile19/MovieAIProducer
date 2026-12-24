from __future__ import annotations

import json
import shutil
from pathlib import Path
from typing import Any, Dict, List, Literal, Optional

from fastapi import APIRouter, BackgroundTasks, Depends, File, HTTPException, Request, UploadFile, status
from fastapi.responses import FileResponse
from pydantic import BaseModel, Field
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from backend.app.api.deps import get_current_user, get_session, require_manager_role
from backend.app.api.v1.projects import verify_project_access
from backend.app.domain.isolated_training_catalog import normalize_style_key
from backend.app.infrastructure.database.models.auth import UserModel
from backend.app.services.chain_orchestrator import ChainOrchestrator
from backend.app.services.continuous_compiler import ContinuousCompiler
from backend.app.services.ffmpeg_chainer import FFmpegChainer
from backend.app.services.worker_pool import WorkerPoolService

router = APIRouter(tags=["Continuous Chains & Workers"])


class ChainCompileRequest(BaseModel):
    project_id: str
    placement: str = "PRE_SCENE_1"
    mode: str = "SEQUENTIAL"
    total_segments: int = Field(default=5, ge=1, le=12)
    dialogue_script: str = ""
    custom_bg_path: Optional[str] = None
    initial_keyframe_path: Optional[str] = None
    parallel_keyframes: Optional[List[str]] = None
    j_cut_offset_sec: float = 0.75
    l_cut_offset_sec: float = 0.75
    prompt_strategy: Literal["SEAMLESS_TEMPLATE", "ISOLATED_TRAINING_DB"] = "SEAMLESS_TEMPLATE"
    technique_allowlist: List[str] = Field(default_factory=lambda: ["continuous_flow"])


class WorkerUpsertRequest(BaseModel):
    worker_id: str
    provider: str = "google_flow"
    proxy_url: Optional[str] = None
    status: str = "IDLE"


async def _verify_chain_access(
    chain_id: str,
    current_user: UserModel,
    db: AsyncSession,
    *,
    require_manage: bool = False,
) -> str:
    row = (
        await db.execute(
            text("SELECT project_id FROM continuous_chains WHERE chain_id = :chain_id"),
            {"chain_id": chain_id},
        )
    ).fetchone()
    if row is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=f"Chain '{chain_id}' not found.",
        )
    await verify_project_access(str(row[0]), current_user, db, require_manage=require_manage)
    return str(row[0])


@router.post("/chains/compile")
async def compile_chain(
    payload: ChainCompileRequest,
    request: Request,
    current_user: UserModel = Depends(get_current_user),
    db: AsyncSession = Depends(get_session),
) -> Dict[str, Any]:
    await verify_project_access(payload.project_id, current_user, db, require_manage=True)
    db_engine = request.app.state.db_engine
    compiler = ContinuousCompiler(db_engine)
    allowlist: List[str] = []
    for entry in payload.technique_allowlist or ["continuous_flow"]:
        key = normalize_style_key(entry)
        if key is None:
            raise HTTPException(
                status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
                detail=f"Unknown technique key '{entry}'.",
            )
        if key not in allowlist:
            allowlist.append(key)
    if not allowlist:
        allowlist = ["continuous_flow"]
    try:
        return await compiler.compile_manifest(
            project_id=payload.project_id,
            placement=payload.placement,
            mode=payload.mode,
            total_segments=payload.total_segments,
            dialogue_script=payload.dialogue_script,
            custom_bg_path=payload.custom_bg_path,
            initial_keyframe_path=payload.initial_keyframe_path,
            parallel_keyframes=payload.parallel_keyframes,
            j_cut_offset_sec=payload.j_cut_offset_sec,
            l_cut_offset_sec=payload.l_cut_offset_sec,
            prompt_strategy=payload.prompt_strategy,
            technique_allowlist=allowlist,
        )
    except ValueError as exc:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=str(exc),
        ) from exc




@router.get("/chains/strategy-status")
async def get_strategy_status(
    current_user: UserModel = Depends(get_current_user),
) -> Dict[str, Any]:
    import sqlite3
    template_path = Path("/home/ubuntu/MovieAIProducer/backend/app/templates/seamless_ai_video_prompt_template.json")
    seamless_ready = template_path.exists()
    template = {}
    if seamless_ready:
        try:
            with open(template_path, "r") as f:
                template = json.load(f)
        except:
            pass

    iso_db_path = Path("/home/ubuntu/MovieAIProducer/data/isolated_training.db")
    by_namespace: Dict[str, Any] = {
        key: {"count": 0, "samples": []} for key in ("continuous_flow", "cold_open")
    }
    if iso_db_path.exists():
        try:
            conn = sqlite3.connect(f"file:{iso_db_path}?mode=ro", uri=True, timeout=2.0)
            cursor = conn.cursor()
            cursor.execute("SELECT name FROM sqlite_master WHERE type='table' AND name='isolated_training_chunks'")
            if cursor.fetchone():
                for key in by_namespace:
                    rows = conn.execute(
                        "SELECT title FROM isolated_training_chunks "
                        "WHERE LOWER(namespace) = ? ORDER BY created_at DESC",
                        (key,),
                    ).fetchall()
                    by_namespace[key] = {"count": len(rows), "samples": [r[0] for r in rows[:5]]}
            conn.close()
        except Exception:
            pass
    trained_count = by_namespace["continuous_flow"]["count"]
    samples = by_namespace["continuous_flow"]["samples"]

    return {
        "SEAMLESS_TEMPLATE": {
            "ready": seamless_ready,
            "source_file": str(template_path) if seamless_ready else None,
            "source_repo": template.get("source_repo"),
            "commit_sha": template.get("commit_sha")
        },
        "ISOLATED_TRAINING_DB": {
            "trained_records_count": trained_count,
            "samples": samples,
            "by_namespace": by_namespace,
        }
    }


@router.get("/chains/{chain_id}")
async def get_chain(
    chain_id: str,
    current_user: UserModel = Depends(get_current_user),
    db: AsyncSession = Depends(get_session),
) -> Dict[str, Any]:
    await _verify_chain_access(chain_id, current_user, db)
    chain_row = (
        await db.execute(
            text(
                "SELECT chain_id, project_id, placement, mode, total_segments, "
                "audio_track_path, final_video_path, status, prompt_strategy, created_at, updated_at "
                "FROM continuous_chains WHERE chain_id = :chain_id"
            ),
            {"chain_id": chain_id},
        )
    ).fetchone()

    if chain_row is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=f"Chain '{chain_id}' not found.",
        )

    seg_rows = (
        await db.execute(
            text(
                "SELECT segment_id, segment_index, assigned_worker_id, provider_used, "
                "compiled_prompt, negative_prompt, start_frame_path, end_frame_path, "
                "custom_bg_path, dna_anchor_refs, audio_start_sec, audio_end_sec, "
                "output_video_path, status, retry_count, max_retries, error_log "
                "FROM chain_segments WHERE chain_id = :chain_id ORDER BY segment_index ASC"
            ),
            {"chain_id": chain_id},
        )
    ).fetchall()

    segments: List[Dict[str, Any]] = []
    done_count = 0
    for r in seg_rows:
        seg_dict = {
            "segment_id": r[0],
            "segment_index": r[1],
            "assigned_worker_id": r[2],
            "provider_used": r[3],
            "compiled_prompt": r[4],
            "negative_prompt": r[5],
            "start_frame_path": r[6],
            "end_frame_path": r[7],
            "custom_bg_path": r[8],
            "dna_anchor_refs": json.loads(r[9]) if r[9] else [],
            "audio_start_sec": r[10],
            "audio_end_sec": r[11],
            "output_video_path": r[12],
            "status": r[13],
            "retry_count": r[14],
            "max_retries": r[15],
            "error_log": r[16],
        }
        seg_dict["skip_existing"] = WorkerPoolService.should_skip_segment(seg_dict)
        if seg_dict["status"] == "DONE":
            done_count += 1
        segments.append(seg_dict)

    total = chain_row[4] or len(segments)
    return {
        "chain_id": chain_row[0],
        "project_id": chain_row[1],
        "placement": chain_row[2],
        "mode": chain_row[3],
        "total_segments": total,
        "completed_segments": done_count,
        "progress_pct": round((done_count / total) * 100.0, 2) if total else 0.0,
        "audio_track_path": chain_row[5],
        "final_video_path": chain_row[6],
        "status": chain_row[7],
        "prompt_strategy": chain_row[8],
        "segments": segments,
    }


@router.get("/workers")
async def list_workers(
    current_user: UserModel = Depends(get_current_user),
    db: AsyncSession = Depends(get_session),
) -> Dict[str, Any]:
    rows = (
        await db.execute(
            text(
                "SELECT worker_id, provider, proxy_url, status, cooldown_until, "
                "daily_quota_used, last_used_at, updated_at "
                "FROM worker_accounts ORDER BY worker_id ASC"
            )
        )
    ).fetchall()
    workers = [
        {
            "worker_id": r[0],
            "provider": r[1],
            "proxy_url": r[2],
            "status": r[3],
            "cooldown_until": str(r[4]) if r[4] else None,
            "daily_quota_used": r[5],
            "last_used_at": str(r[6]) if r[6] else None,
            "updated_at": str(r[7]) if r[7] else None,
        }
        for r in rows
    ]
    return {"count": len(workers), "workers": workers}


@router.post("/workers/upsert")
async def upsert_worker(
    payload: WorkerUpsertRequest,
    current_user: UserModel = Depends(get_current_user),
    db: AsyncSession = Depends(get_session),
) -> Dict[str, Any]:
    require_manager_role(current_user)
    await db.execute(
        text(
            "INSERT INTO worker_accounts (worker_id, provider, proxy_url, status, updated_at) "
            "VALUES (:worker_id, :provider, :proxy_url, :status, CURRENT_TIMESTAMP) "
            "ON CONFLICT(worker_id) DO UPDATE SET "
            "provider = excluded.provider, "
            "proxy_url = excluded.proxy_url, "
            "status = excluded.status, "
            "updated_at = CURRENT_TIMESTAMP"
        ),
        {
            "worker_id": payload.worker_id,
            "provider": payload.provider,
            "proxy_url": payload.proxy_url,
            "status": payload.status,
        },
    )
    await db.commit()
    return {
        "worker_id": payload.worker_id,
        "provider": payload.provider,
        "proxy_url": payload.proxy_url,
        "status": payload.status,
    }


@router.post("/workers/recover-leases")
async def recover_leases(
    request: Request,
    current_user: UserModel = Depends(get_current_user),
) -> Dict[str, Any]:
    require_manager_role(current_user)
    pool = WorkerPoolService(request.app.state.db_engine)
    recovered = await pool.recover_expired_leases()
    return {"recovered_segments": recovered}


@router.post("/chains/{chain_id}/run", status_code=status.HTTP_202_ACCEPTED)
async def run_chain_endpoint(
    chain_id: str,
    background_tasks: BackgroundTasks,
    request: Request,
    skip_existing: bool = True,
    current_user: UserModel = Depends(get_current_user),
    db: AsyncSession = Depends(get_session),
) -> Dict[str, Any]:
    await _verify_chain_access(chain_id, current_user, db, require_manage=True)
    orch = ChainOrchestrator(request.app.state.db_engine)
    background_tasks.add_task(orch.run_chain, chain_id, skip_existing)
    return {"chain_id": chain_id, "status": "RUNNING", "skip_existing": skip_existing}


@router.post("/chains/{chain_id}/segments/{segment_index}/upload-override")
async def upload_segment_override(
    chain_id: str,
    segment_index: int,
    request: Request,
    file: UploadFile = File(...),
    current_user: UserModel = Depends(get_current_user),
    db: AsyncSession = Depends(get_session),
) -> Dict[str, Any]:
    await _verify_chain_access(chain_id, current_user, db, require_manage=True)
    db_engine = request.app.state.db_engine
    upload_dir = Path("./data/assets/chains") / chain_id
    upload_dir.mkdir(parents=True, exist_ok=True)
    video_path = upload_dir / f"seg_{segment_index:02d}_override.mp4"
    with open(video_path, "wb") as buf:
        shutil.copyfileobj(file.file, buf)

    frame_path = upload_dir / f"seg_{segment_index:02d}_last.png"
    if not FFmpegChainer.extract_last_frame(video_path, frame_path):
        raise HTTPException(status_code=400, detail="Failed to extract last frame from uploaded clip.")

    qc = FFmpegChainer.validate_clip_and_frame(video_path, frame_path)
    if not qc.get("passed"):
        raise HTTPException(status_code=400, detail=f"Micro-QC rejected uploaded clip: {qc.get('reason')}")

    async with db_engine.begin() as conn:
        await conn.execute(
            text(
                "UPDATE chain_segments SET status = 'DONE', provider_used = 'manual_override', "
                "output_video_path = :vpath, last_frame_extracted_path = :fpath, qc_passed = 1 "
                "WHERE chain_id = :cid AND segment_index = :idx"
            ),
            {"vpath": str(video_path), "fpath": str(frame_path), "cid": chain_id, "idx": segment_index},
        )
        await conn.execute(
            text(
                "UPDATE chain_segments SET start_frame_path = :fpath "
                "WHERE chain_id = :cid AND segment_index = :next_idx"
            ),
            {"fpath": str(frame_path), "cid": chain_id, "next_idx": segment_index + 1},
        )

    return {
        "chain_id": chain_id,
        "segment_index": segment_index,
        "status": "DONE",
        "output_video_path": str(video_path),
        "last_frame_extracted_path": str(frame_path),
        "qc": {
            "passed": bool(qc.get("passed")),
            "duration_sec": qc.get("duration_sec"),
            "luma_mean": qc.get("luma_mean"),
            "sharpness_score": qc.get("sharpness_score"),
        },
    }


@router.post("/chains/{chain_id}/stitch")
async def stitch_chain_endpoint(
    chain_id: str,
    request: Request,
    current_user: UserModel = Depends(get_current_user),
    db: AsyncSession = Depends(get_session),
) -> Dict[str, Any]:
    await _verify_chain_access(chain_id, current_user, db, require_manage=True)
    orch = ChainOrchestrator(request.app.state.db_engine)
    try:
        final_path = await orch.stitch_chain(chain_id)
        return {"chain_id": chain_id, "status": "DONE", "final_video_path": final_path}
    except (ValueError, RuntimeError) as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


@router.get("/chains/{chain_id}/segments/{segment_index}/start-frame")
async def download_segment_start_frame(
    chain_id: str,
    segment_index: int,
    current_user: UserModel = Depends(get_current_user),
    db: AsyncSession = Depends(get_session),
):
    await _verify_chain_access(chain_id, current_user, db)
    row = (
        await db.execute(
            text(
                "SELECT start_frame_path FROM chain_segments "
                "WHERE chain_id = :cid AND segment_index = :idx"
            ),
            {"cid": chain_id, "idx": segment_index},
        )
    ).fetchone()
    if not row or not row[0] or not Path(row[0]).is_file():
        raise HTTPException(status_code=404, detail="start_frame not found for this segment.")
    return FileResponse(row[0], media_type="image/png", filename=Path(row[0]).name)
