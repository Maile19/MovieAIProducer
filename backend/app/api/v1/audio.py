from typing import Any
import uuid

from fastapi import APIRouter, Depends, HTTPException, Query, status
from fastapi.responses import PlainTextResponse
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from backend.app.api.deps import get_current_user, get_session
from backend.app.domain.audio_script import AudioScriptCompiler
from backend.app.infrastructure.database.models.auth import UserModel
from backend.app.infrastructure.database.models.character import CharacterModel, CharacterStateModel
from backend.app.infrastructure.database.models.project import ProjectModel
from backend.app.infrastructure.database.models.screenwriter_blueprint import (
    BLUEPRINT_READINESS_LABELS,
)
from backend.app.infrastructure.database.models.story import SceneModel, ShotModel
from backend.app.services.screenwriter_blueprint_service import get_active_blueprint_row

router = APIRouter(tags=["Stage S13-S15 Audio & Subtitles"])


async def _active_blueprint_review_block(session: AsyncSession) -> dict[str, Any] | None:
    """Active Master Blueprint identity + evaluation refs for .srt review.

    Read-only and failure-tolerant: subtitle export must never break because
    the registry table is missing or empty.
    """
    try:
        row = await get_active_blueprint_row(session)
    except Exception:
        return None
    if row is None:
        return None
    status_value = str(row.readiness_status or "draft")
    return {
        "id": str(row.id),
        "slug": row.slug,
        "name": row.name,
        "version": row.version,
        "readiness_status": status_value,
        "readiness_label": BLUEPRINT_READINESS_LABELS.get(status_value, status_value),
        "evaluation_srt_refs": [dict(r) for r in (row.evaluation_srt_refs or []) if isinstance(r, dict)],
        "is_active": bool(row.is_active),
    }


def _dialogue_calibration_from_project(project: Any) -> dict[str, Any] | None:
    """Blueprint dialogue calibration from the project snapshot (Phase 5)."""
    settings = getattr(project, "settings", None)
    if not isinstance(settings, dict):
        return None
    snapshot = settings.get("blueprint_contract")
    if not isinstance(snapshot, dict):
        return None
    cfg = snapshot.get("screenwriter_config")
    if isinstance(cfg, dict) and isinstance(cfg.get("dialogue_calibration"), dict):
        return cfg["dialogue_calibration"]
    return None


def _blueprint_provenance_headers(
    project: ProjectModel,
    active_block: dict[str, Any] | None,
) -> dict[str, str]:
    """ASCII-safe response headers naming the active blueprint + stored snapshot."""
    headers: dict[str, str] = {}
    if isinstance(active_block, dict):
        headers["X-Blueprint-Id"] = str(active_block.get("id") or "")
        headers["X-Blueprint-Slug"] = str(active_block.get("slug") or "")
        headers["X-Blueprint-Version"] = str(active_block.get("version") or "")
        headers["X-Blueprint-Readiness"] = str(active_block.get("readiness_status") or "")
    settings = project.settings if isinstance(project.settings, dict) else {}
    snapshot = settings.get("blueprint_contract")
    if isinstance(snapshot, dict):
        headers["X-Blueprint-Snapshot-Slug"] = str(
            snapshot.get("blueprint_slug") or snapshot.get("preset_id") or ""
        )
        headers["X-Blueprint-Snapshot-Version"] = str(snapshot.get("preset_version") or "")
    return headers


async def _load_project_audio_context(
    project_id: str,
    session: AsyncSession,
) -> tuple[ProjectModel, list[SceneModel], dict[uuid.UUID, list[ShotModel]], list[CharacterModel], dict[uuid.UUID, list[CharacterStateModel]], int]:
    try:
        p_uuid = uuid.UUID(project_id)
        stmt = select(ProjectModel).where(ProjectModel.id == p_uuid)
    except ValueError:
        stmt = select(ProjectModel).where(ProjectModel.slug == project_id)

    project = (await session.execute(stmt)).scalar_one_or_none()
    if not project:
        raise HTTPException(status_code=404, detail="Project not found")

    scenes = list(
        (
            await session.execute(
                select(SceneModel)
                .where(SceneModel.project_id == project.id)
                .order_by(SceneModel.act_number.asc(), SceneModel.scene_number.asc())
            )
        ).scalars().all()
    )

    scene_shots: dict[uuid.UUID, list[ShotModel]] = {sc.id: [] for sc in scenes}
    if scenes:
        all_shots = (
            await session.execute(
                select(ShotModel)
                .where(ShotModel.scene_id.in_([sc.id for sc in scenes]))
                .order_by(ShotModel.shot_number.asc())
            )
        ).scalars().all()
        for sh in all_shots:
            scene_shots.setdefault(sh.scene_id, []).append(sh)

    characters = list(
        (
            await session.execute(
                select(CharacterModel)
                .where(CharacterModel.project_id == project.id)
                .order_by(CharacterModel.created_at.asc())
            )
        ).scalars().all()
    )
    char_states: dict[uuid.UUID, list[CharacterStateModel]] = {c.id: [] for c in characters}
    if characters:
        all_states = (
            await session.execute(
                select(CharacterStateModel)
                .where(CharacterStateModel.character_id.in_([c.id for c in characters]))
                .order_by(CharacterStateModel.state_code.asc())
            )
        ).scalars().all()
        for st in all_states:
            char_states.setdefault(st.character_id, []).append(st)

    total_acts = 4
    if isinstance(project.settings, dict):
        tr = project.settings.get("treatment") or {}
        if isinstance(tr.get("acts"), list) and tr["acts"]:
            total_acts = len(tr["acts"])
        elif tr.get("structure_type") == "3_act":
            total_acts = 3
        elif tr.get("structure_type") == "5_act":
            total_acts = 5

    return project, scenes, scene_shots, characters, char_states, total_acts


@router.get("/projects/{project_id}/audio-script", status_code=status.HTTP_200_OK)
async def get_project_audio_script(
    project_id: str,
    script_format: str = Query(default="json", alias="format", description="Output format: json | ssml | markdown"),
    current_user: UserModel = Depends(get_current_user),
    session: AsyncSession = Depends(get_session),
):
    """Compile Screenwriter TTS/Voiceover Delivery Script with Voice DNA, #State emotion, SSML, and J/L-Cut offsets."""
    project, scenes, scene_shots, characters, char_states, total_acts = await _load_project_audio_context(
        project_id, session
    )
    compiled = AudioScriptCompiler.compile_audio_script(
        project=project,
        scenes=scenes,
        scene_shots=scene_shots,
        characters=characters,
        char_states=char_states,
        total_acts=total_acts,
        dialogue_calibration=_dialogue_calibration_from_project(project),
    )

    fmt = script_format.lower().strip()
    if fmt == "ssml":
        ssml_xml = AudioScriptCompiler.render_full_ssml(compiled)
        return PlainTextResponse(
            content=ssml_xml,
            media_type="application/ssml+xml; charset=utf-8",
            headers={"Content-Disposition": f'attachment; filename="{project.slug}-tts-script.ssml"'},
        )
    if fmt in ("markdown", "md"):
        md_text = AudioScriptCompiler.render_markdown(compiled)
        return PlainTextResponse(
            content=md_text,
            media_type="text/markdown; charset=utf-8",
            headers={"Content-Disposition": f'attachment; filename="{project.slug}-audio-script.md"'},
        )

    return {"data": compiled}


@router.get("/projects/{project_id}/subtitles", status_code=status.HTTP_200_OK)
async def get_project_subtitles(
    project_id: str,
    subtitle_format: str = Query(default="srt", alias="format", description="Subtitle format: srt | vtt"),
    include_sfx: bool = Query(default=False, description="Include [SFX]/[NON-VERBAL] SDH cues"),
    current_user: UserModel = Depends(get_current_user),
    session: AsyncSession = Depends(get_session),
):
    """Generate downloadable .srt or .vtt subtitles honoring cumulative shot timing and J/L-Cut offsets."""
    project, scenes, scene_shots, characters, char_states, total_acts = await _load_project_audio_context(
        project_id, session
    )
    compiled = AudioScriptCompiler.compile_audio_script(
        project=project,
        scenes=scenes,
        scene_shots=scene_shots,
        characters=characters,
        char_states=char_states,
        total_acts=total_acts,
        dialogue_calibration=_dialogue_calibration_from_project(project),
    )
    fmt = subtitle_format.lower().strip()
    if fmt not in ("srt", "vtt"):
        raise HTTPException(status_code=400, detail="Unsupported subtitle format. Use 'srt' or 'vtt'.")

    subtitle_text = AudioScriptCompiler.export_clean_srt(compiled, fmt=fmt, include_sfx=include_sfx)
    media_type = "text/vtt; charset=utf-8" if fmt == "vtt" else "application/x-subrip; charset=utf-8"
    active_block = await _active_blueprint_review_block(session)
    headers = {"Content-Disposition": f'attachment; filename="{project.slug}-subtitles.{fmt}"'}
    headers.update(_blueprint_provenance_headers(project, active_block))
    return PlainTextResponse(
        content=subtitle_text,
        media_type=media_type,
        headers=headers,
    )


@router.get("/projects/{project_id}/subtitles/review", status_code=status.HTTP_200_OK)
async def review_project_subtitles(
    project_id: str,
    subtitle_format: str = Query(default="srt", alias="format", description="Subtitle format: srt | vtt"),
    include_sfx: bool = Query(default=False, description="Include [SFX]/[NON-VERBAL] SDH cues"),
    current_user: UserModel = Depends(get_current_user),
    session: AsyncSession = Depends(get_session),
) -> dict[str, Any]:
    """Inspect the current subtitle output against the active Master Blueprint.

    Returns the compiled subtitle text plus the active blueprint identity and
    its stored ``evaluation_srt_refs`` so a reviewer can check the render and
    then record the outcome via POST /screenwriter-blueprints/{id}/evaluation-srt.
    """
    project, scenes, scene_shots, characters, char_states, total_acts = await _load_project_audio_context(
        project_id, session
    )
    compiled = AudioScriptCompiler.compile_audio_script(
        project=project,
        scenes=scenes,
        scene_shots=scene_shots,
        characters=characters,
        char_states=char_states,
        total_acts=total_acts,
        dialogue_calibration=_dialogue_calibration_from_project(project),
    )
    fmt = subtitle_format.lower().strip()
    if fmt not in ("srt", "vtt"):
        raise HTTPException(status_code=400, detail="Unsupported subtitle format. Use 'srt' or 'vtt'.")

    subtitle_text = AudioScriptCompiler.export_clean_srt(compiled, fmt=fmt, include_sfx=include_sfx)
    cues = [block for block in subtitle_text.split("\n\n") if block.strip()]
    active_block = await _active_blueprint_review_block(session)

    settings = project.settings if isinstance(project.settings, dict) else {}
    snapshot = settings.get("blueprint_contract")
    snapshot_block: dict[str, Any] | None = None
    if isinstance(snapshot, dict):
        snapshot_block = {
            "slug": snapshot.get("blueprint_slug") or snapshot.get("preset_id"),
            "version": snapshot.get("preset_version"),
            "readiness_status": snapshot.get("blueprint_readiness_status"),
            "is_active": bool(snapshot.get("blueprint_is_active", False)),
        }
    drift = bool(
        isinstance(snapshot_block, dict)
        and isinstance(active_block, dict)
        and (
            str(snapshot_block.get("slug") or "") != str(active_block.get("slug") or "")
            or str(snapshot_block.get("version") or "") != str(active_block.get("version") or "")
        )
    )

    return {
        "data": {
            "project_id": str(project.id),
            "format": fmt,
            "include_sfx": include_sfx,
            "cue_count": len(cues),
            "character_count": len(subtitle_text),
            "scene_count": len(scenes),
            "shot_count": sum(len(v) for v in scene_shots.values()),
            "subtitle_text": subtitle_text,
            "active_blueprint": active_block,
            "project_snapshot": snapshot_block,
            "snapshot_drift": drift,
            "review_endpoint": "POST /api/v1/screenwriter-blueprints/{blueprint_id}/evaluation-srt",
        }
    }
