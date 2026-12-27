from datetime import datetime, timezone
from typing import Any
import uuid

from fastapi import APIRouter, Depends, HTTPException, status
from pydantic import BaseModel, Field
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from backend.app.api.deps import get_current_user, get_session
from backend.app.domain.continuity import ContinuityAuditEngine
from backend.app.domain.qc import QCEvaluationEngine
from backend.app.infrastructure.database.models.auth import ProjectMemberModel, UserModel
from backend.app.infrastructure.database.models.character import CharacterModel, CharacterStateModel
from backend.app.infrastructure.database.models.pipeline import QCReportModel
from backend.app.infrastructure.database.models.project import MasterProductionBibleModel, ProjectModel
from backend.app.infrastructure.database.models.story import SceneModel, ShotModel

router = APIRouter(tags=["Quality Control"])


class QCEvaluateRequest(BaseModel):
    project_id: str | None = Field(default=None, description="Optional project UUID/slug; when set, blueprint QC thresholds from the project snapshot are applied")
    scene_id: str | None = Field(default=None, description="Optional scene UUID for real DB-backed audit")
    shot_id: str | None = Field(default=None, description="Target shot UUID")
    asset_id: str | None = Field(default=None, description="Evaluated asset UUID")
    face_similarity: float | None = Field(
        default=0.88,
        ge=0.0,
        le=1.0,
        description="InsightFace similarity (0.0 - 1.0)",
    )
    clip_score: float | None = Field(
        default=0.85,
        ge=0.0,
        le=1.0,
        description="CLIP semantic alignment score (0.0 - 1.0)",
    )
    aesthetic_score: float | None = Field(
        default=8.5,
        ge=1.0,
        le=10.0,
        description="LAION aesthetic predictor score (1.0 - 10.0)",
    )
    temporal_jitter: float | None = Field(
        default=0.08,
        ge=0.0,
        description="Optical flow temporal jitter variance",
    )
    audio_snr_db: float | None = Field(
        default=32.0,
        description="Audio Signal-to-Noise Ratio (dB)",
    )


async def _load_project_qc_context(project_id: uuid.UUID, session: AsyncSession) -> tuple[Any, Any, list[Any], dict[Any, list[Any]]]:
    project = (await session.execute(select(ProjectModel).where(ProjectModel.id == project_id))).scalar_one_or_none()
    bible = (
        await session.execute(
            select(MasterProductionBibleModel)
            .where(MasterProductionBibleModel.project_id == project_id)
            .order_by(MasterProductionBibleModel.version.desc())
            .limit(1)
        )
    ).scalar_one_or_none()
    chars = list(
        (
            await session.execute(
                select(CharacterModel).where(CharacterModel.project_id == project_id).order_by(CharacterModel.created_at.asc())
            )
        ).scalars().all()
    )
    char_ids = [c.id for c in chars]
    states_by_char: dict[Any, list[Any]] = {}
    if char_ids:
        all_states = (
            await session.execute(
                select(CharacterStateModel)
                .where(CharacterStateModel.character_id.in_(char_ids))
                .order_by(CharacterStateModel.state_code.asc())
            )
        ).scalars().all()
        for st in all_states:
            states_by_char.setdefault(st.character_id, []).append(st)
    return project, bible, chars, states_by_char


async def _execute_scene_audit(scene_id: str, session: AsyncSession) -> dict[str, Any]:
    try:
        s_uuid = uuid.UUID(scene_id)
    except ValueError:
        raise HTTPException(status_code=400, detail="Invalid scene UUID")

    scene = (await session.execute(select(SceneModel).where(SceneModel.id == s_uuid))).scalar_one_or_none()
    if not scene:
        raise HTTPException(status_code=404, detail="Scene not found")

    shots = list(
        (
            await session.execute(
                select(ShotModel).where(ShotModel.scene_id == scene.id).order_by(ShotModel.shot_number.asc())
            )
        ).scalars().all()
    )
    project, bible, chars, states_by_char = await _load_project_qc_context(scene.project_id, session)

    total_acts = 4
    if project and isinstance(project.settings, dict):
        tr = project.settings.get("treatment") or {}
        if isinstance(tr.get("acts"), list) and tr["acts"]:
            total_acts = len(tr["acts"])
        elif tr.get("structure_type") == "3_act":
            total_acts = 3
        elif tr.get("structure_type") == "5_act":
            total_acts = 5

    # Payoff validation is window-based (+/-1 scene), so a single-scene audit
    # must see sibling scenes in the same project. Loading the project scene
    # index keeps audit-scene results consistent with qc/summary; a lone-scene
    # index previously produced false payoff FAILs for scenes 18/20.
    all_scenes = list(
        (
            await session.execute(
                select(SceneModel)
                .where(SceneModel.project_id == scene.project_id)
                .order_by(SceneModel.scene_number.asc())
            )
        ).scalars().all()
    )
    all_ids = [sc.id for sc in all_scenes]
    shots_by_scene: dict[Any, list[Any]] = {}
    if all_ids:
        all_shots = list(
            (
                await session.execute(
                    select(ShotModel)
                    .where(ShotModel.scene_id.in_(all_ids))
                    .order_by(ShotModel.shot_number.asc())
                )
            ).scalars().all()
        )
        for _sh in all_shots:
            shots_by_scene.setdefault(_sh.scene_id, []).append(_sh)
    scene_index: dict[int, dict[str, Any]] = {}
    for sc in all_scenes:
        rec = QCEvaluationEngine._scene_record(sc, shots_by_scene.get(sc.id, []))
        if rec["scene_number"]:
            scene_index[rec["scene_number"]] = rec

    return QCEvaluationEngine.audit_scene(
        scene=scene,
        shots=shots,
        characters=chars,
        states_by_char=states_by_char,
        project=project,
        bible=bible,
        total_acts=total_acts,
        scene_index=scene_index,
        plant_ledger=QCEvaluationEngine._extract_plant_ledger(project),
    )


class ContinuityAuditRequest(BaseModel):
    scene_id: str | None = Field(default=None, description="Optional scene UUID scope within this project")
    act_number: int | None = Field(default=None, ge=1, le=5, description="Optional act number filter (1-5)")
    strict_mode: bool = Field(default=False, description="Escalate HIGH->FAIL and MEDIUM->WARN")


async def _load_project_with_access(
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
        raise HTTPException(status_code=404, detail="Project not found")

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
        raise HTTPException(status_code=403, detail="Not authorized for this project")
    return project


@router.post("/projects/{project_id}/continuity-audit", status_code=status.HTTP_200_OK)
async def audit_project_continuity(
    project_id: str,
    payload: ContinuityAuditRequest = ContinuityAuditRequest(),
    current_user: UserModel = Depends(get_current_user),
    session: AsyncSession = Depends(get_session),
) -> dict[str, Any]:
    """Run deterministic cross-scene and cross-shot Continuity Audit (ADR-0009)."""
    project = await _load_project_with_access(project_id, current_user, session)
    _, bible, chars, states_by_char = await _load_project_qc_context(project.id, session)

    scenes = list(
        (
            await session.execute(
                select(SceneModel)
                .where(SceneModel.project_id == project.id)
                .order_by(SceneModel.act_number.asc(), SceneModel.scene_number.asc())
            )
        ).scalars().all()
    )

    scene_filter_id: str | None = None
    if payload.scene_id:
        try:
            sc_uuid = uuid.UUID(payload.scene_id)
        except ValueError:
            raise HTTPException(status_code=404, detail="Scene not found")
        if not any(sc.id == sc_uuid for sc in scenes):
            raise HTTPException(status_code=404, detail="Scene not found in this project")
        scene_filter_id = str(sc_uuid)

    shots_by_scene: dict[Any, list[Any]] = {}
    if scenes:
        scene_ids = [s.id for s in scenes]
        all_shots = (
            await session.execute(
                select(ShotModel).where(ShotModel.scene_id.in_(scene_ids)).order_by(ShotModel.shot_number.asc())
            )
        ).scalars().all()
        for sh in all_shots:
            shots_by_scene.setdefault(sh.scene_id, []).append(sh)

    result = ContinuityAuditEngine.audit_project(
        project_id=str(project.id),
        scenes=scenes,
        shots_by_scene=shots_by_scene,
        characters=chars,
        states_by_char=states_by_char,
        project=project,
        bible=bible,
        scene_id_filter=scene_filter_id,
        act_number_filter=payload.act_number,
        strict_mode=payload.strict_mode,
    )
    return {"status": "success", "data": result}


@router.post("/qc/audit-scene/{scene_id}", status_code=status.HTTP_200_OK)
async def audit_scene_qc(
    scene_id: str,
    current_user: UserModel = Depends(get_current_user),
    session: AsyncSession = Depends(get_session),
) -> dict[str, Any]:
    """Execute deterministic narrative, continuity, optical, and asset-readiness QC audit for a scene."""
    try:
        s_uuid = uuid.UUID(scene_id)
    except ValueError:
        raise HTTPException(status_code=400, detail="Invalid scene UUID")
    scene = (await session.execute(select(SceneModel).where(SceneModel.id == s_uuid))).scalar_one_or_none()
    if not scene:
        raise HTTPException(status_code=404, detail="Scene not found")
    await _load_project_with_access(str(scene.project_id), current_user, session)
    audit_result = await _execute_scene_audit(scene_id, session)
    return {"data": audit_result}


@router.get("/projects/{project_id}/qc/summary", status_code=status.HTTP_200_OK)
async def get_project_qc_summary(
    project_id: str,
    current_user: UserModel = Depends(get_current_user),
    session: AsyncSession = Depends(get_session),
) -> dict[str, Any]:
    """Compute real project-wide QC Continuum aggregate score and top continuity gaps."""
    project = await _load_project_with_access(project_id, current_user, session)

    _, bible, chars, states_by_char = await _load_project_qc_context(project.id, session)
    scenes = list(
        (
            await session.execute(
                select(SceneModel)
                .where(SceneModel.project_id == project.id)
                .order_by(SceneModel.act_number.asc(), SceneModel.scene_number.asc())
            )
        ).scalars().all()
    )
    shots_by_scene: dict[Any, list[Any]] = {}
    if scenes:
        scene_ids = [s.id for s in scenes]
        all_shots = (
            await session.execute(
                select(ShotModel).where(ShotModel.scene_id.in_(scene_ids)).order_by(ShotModel.shot_number.asc())
            )
        ).scalars().all()
        for sh in all_shots:
            shots_by_scene.setdefault(sh.scene_id, []).append(sh)

    summary = QCEvaluationEngine.summarize_project_qc(
        project_id=str(project.id),
        scenes=scenes,
        shots_by_scene=shots_by_scene,
        characters=chars,
        states_by_char=states_by_char,
        project=project,
        bible=bible,
    )
    return {"data": summary}


@router.post("/qc/evaluate", status_code=status.HTTP_200_OK)
async def evaluate_qc(
    payload: QCEvaluateRequest,
    current_user: UserModel = Depends(get_current_user),
    session: AsyncSession = Depends(get_session),
) -> dict[str, Any]:
    """Execute automated QC evaluation scorecard against cinematic thresholds (or scene audit when scene_id supplied without numeric overrides)."""
    authorized_project_id: uuid.UUID | None = None
    if payload.project_id:
        _auth_proj = await _load_project_with_access(str(payload.project_id), current_user, session)
        authorized_project_id = _auth_proj.id

    if payload.scene_id:
        try:
            _sc_uuid = uuid.UUID(payload.scene_id)
        except ValueError:
            raise HTTPException(status_code=400, detail="Invalid scene UUID")
        _sc_row = (await session.execute(select(SceneModel).where(SceneModel.id == _sc_uuid))).scalar_one_or_none()
        if not _sc_row:
            raise HTTPException(status_code=404, detail="Scene not found")
        if authorized_project_id and _sc_row.project_id != authorized_project_id:
            raise HTTPException(status_code=403, detail="Not authorized for this project")
        await _load_project_with_access(str(_sc_row.project_id), current_user, session)
        authorized_project_id = _sc_row.project_id

    shot_uuid: uuid.UUID | None = None
    if payload.shot_id:
        try:
            shot_uuid = uuid.UUID(payload.shot_id)
        except ValueError:
            raise HTTPException(status_code=400, detail="Invalid shot UUID")
        _sh_row = (await session.execute(select(ShotModel).where(ShotModel.id == shot_uuid))).scalar_one_or_none()
        if not _sh_row:
            raise HTTPException(status_code=404, detail="Shot not found")
        _sh_scene = (await session.execute(select(SceneModel).where(SceneModel.id == _sh_row.scene_id))).scalar_one_or_none()
        if not _sh_scene:
            raise HTTPException(status_code=404, detail="Scene not found")
        if authorized_project_id and _sh_scene.project_id != authorized_project_id:
            raise HTTPException(status_code=403, detail="Not authorized for this project")
        await _load_project_with_access(str(_sh_scene.project_id), current_user, session)

    explicit_numeric = bool(
        payload.model_fields_set
        & {"face_similarity", "clip_score", "aesthetic_score", "temporal_jitter", "audio_snr_db"}
    )
    if payload.scene_id and not explicit_numeric:
        return {"data": await _execute_scene_audit(payload.scene_id, session)}

    # Phase 5: apply the project's blueprint QC thresholds when a project is
    # named; otherwise historical engine defaults apply unchanged.
    _custom_thresholds: dict[str, Any] | None = None
    if payload.project_id:
        _proj, _bible = None, None
        try:
            _pid = uuid.UUID(str(payload.project_id))
        except (ValueError, TypeError):
            _slug_row = (
                await session.execute(select(ProjectModel).where(ProjectModel.slug == str(payload.project_id)))
            ).scalar_one_or_none()
            _pid = _slug_row.id if _slug_row is not None else None
        if _pid is not None:
            _proj, _bible, _chars, _states = await _load_project_qc_context(_pid, session)
        if _proj is not None:
            _settings = _proj.settings if isinstance(_proj.settings, dict) else {}
            _snapshot = _settings.get("blueprint_contract") if isinstance(_settings.get("blueprint_contract"), dict) else {}
            _candidates = [
                _settings.get("qc_gate_thresholds"),
                _snapshot.get("qc_thresholds") if isinstance(_snapshot, dict) else None,
                (getattr(_bible, "world_rules", None) or {}).get("qc_gate_thresholds") if isinstance(getattr(_bible, "world_rules", None), dict) else None,
            ]
            for _cand in _candidates:
                if isinstance(_cand, dict) and _cand:
                    _custom_thresholds = _cand
                    break

    _metric_fields = ("face_similarity", "clip_score", "aesthetic_score", "temporal_jitter", "audio_snr_db")
    _supplied_fields = sorted(payload.model_fields_set & set(_metric_fields))
    _defaulted_fields = [f for f in _metric_fields if f not in payload.model_fields_set]
    _is_mock_only = len(_supplied_fields) == 0
    _calibration_status = "MOCK_ONLY" if _is_mock_only else "UNCALIBRATED"
    _evaluation_method = "placeholder_default" if _is_mock_only else "caller_supplied_metrics"
    _evaluation_source = "QCEvaluateRequest.defaults" if _is_mock_only else "external_caller"

    result = QCEvaluationEngine.evaluate(
        face_similarity=payload.face_similarity,
        clip_score=payload.clip_score,
        aesthetic_score=payload.aesthetic_score,
        temporal_jitter=payload.temporal_jitter,
        audio_snr_db=payload.audio_snr_db,
        custom_thresholds=_custom_thresholds,
    )
    if _is_mock_only:
        result["passed"] = False
    result["calibration_status"] = _calibration_status
    result["certification_eligible"] = False
    result["evaluation_method"] = _evaluation_method
    result["evaluation_source"] = _evaluation_source
    result["evaluated_at"] = datetime.now(timezone.utc).isoformat()
    result["defaulted_fields"] = _defaulted_fields
    from backend.app.services.qc_inference import get_all_inference_readiness

    _inf_readiness = get_all_inference_readiness()["engines"]
    _unavailable_engines = [k for k, v in _inf_readiness.items() if v.get("status") != "READY"]
    result["inference_engines"] = {k: v["status"] for k, v in _inf_readiness.items()}
    result["inference_engine_details"] = _inf_readiness
    result["unavailable_engines"] = _unavailable_engines
    result["scoring_mode"] = "DETERMINISTIC_FALLBACK" if _unavailable_engines else "CALIBRATED_PERCEPTUAL"
    result["non_blocking"] = True
    if isinstance(result.get("findings_json"), dict):
        result["findings_json"] = {
            **result["findings_json"],
            "calibration_status": _calibration_status,
            "certification_eligible": False,
            "evaluation_method": _evaluation_method,
            "evaluation_source": _evaluation_source,
            "evaluated_at": result["evaluated_at"],
            "defaulted_fields": _defaulted_fields,
            "unavailable_engines": _unavailable_engines,
            "scoring_mode": result["scoring_mode"],
            "non_blocking": True,
        }

    asset_uuid: uuid.UUID | None = None
    if payload.asset_id:
        try:
            asset_uuid = uuid.UUID(payload.asset_id)
        except ValueError:
            asset_uuid = None

    # Save to database if shot_id is provided
    if shot_uuid:
        qc_record = QCReportModel(
            id=uuid.uuid4(),
            shot_id=shot_uuid,
            asset_id=asset_uuid,
            overall_score=result["overall_score"],
            passed=result["passed"],
            face_similarity=payload.face_similarity,
            clip_score=payload.clip_score,
            aesthetic_score=payload.aesthetic_score,
            temporal_jitter=payload.temporal_jitter,
            audio_snr_db=payload.audio_snr_db,
            findings_json=result["findings_json"],
            created_at=datetime.now(timezone.utc),
        )
        session.add(qc_record)
        try:
            await session.commit()
            await session.refresh(qc_record)
            result["report_id"] = str(qc_record.id)
        except Exception:
            await session.rollback()

    return {"data": result}


@router.get("/qc/inference-readiness", status_code=status.HTTP_200_OK)
async def get_qc_inference_readiness(
    current_user: UserModel = Depends(get_current_user),
) -> dict[str, Any]:
    """Return honest package/config/validation readiness for perceptual QC engines."""
    from backend.app.services.qc_inference import get_all_inference_readiness

    return {"data": get_all_inference_readiness()}
