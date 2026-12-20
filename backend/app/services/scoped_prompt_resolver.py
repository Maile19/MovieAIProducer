"""Authoritative Scene Scope & Shot Scope Prompt Resolver.

Enforces Scene Scope as the single parent context for image generation, preventing
face and environment drift across shots while applying precise per-shot framing deltas.
Complies with ADR-0008, CDA-0003, and CDA-0005 (structured failure envelopes).
"""

from __future__ import annotations

import uuid
from typing import Any, Dict, List, Optional
import structlog
from fastapi import HTTPException, status

from backend.app.domain.character_prompt_compiler import (
    LAYER_1_QUALITY_AND_SKIN_DNA,
    FROZEN_NEGATIVE_PROMPT,
)

logger = structlog.get_logger(__name__)


def resolve_scoped_image_prompt(
    *,
    project_id: str,
    scene_id: Optional[str] = None,
    shot_id: Optional[str] = None,
    scope_mode: str = "scene_scope",
    raw_prompt: str = "",
    negative_prompt: Optional[str] = None,
    timecode_window: Optional[Dict[str, Any]] = None,
    db_session: Optional[Any] = None,
    scene_record: Optional[Dict[str, Any]] = None,
    shot_record: Optional[Dict[str, Any]] = None,
) -> Dict[str, Any]:
    """Resolve and compile the final authoritative prompt and negative prompt.

    Guarantees:
    1. Scene Scope authority for environment, lighting, and overarching tone.
    2. Character & Continuity DNA integration (LAYER_1_QUALITY_AND_SKIN_DNA + FROZEN_NEGATIVE_PROMPT).
    3. Per-shot framing/camera/action delta inheritance without background drift.
    4. Strict validation (CDA-0005 422 error) if required Scene Scope data is missing.
    """
    trace_id = str(uuid.uuid4())
    logger.info(
        "resolving_scoped_image_prompt_start",
        trace_id=trace_id,
        project_id=project_id,
        scene_id=scene_id,
        shot_id=shot_id,
        scope_mode=scope_mode,
    )

    scene_data: Dict[str, Any] = dict(scene_record or {})
    shot_data: Dict[str, Any] = dict(shot_record or {})

    # Resolve through the synchronous SQLAlchemy Session contract. Do not accept
    # raw sqlite connections: callers must use ORM Session or pass records.
    if db_session is not None:
        from sqlalchemy.orm import Session
        from backend.app.infrastructure.database.models.story import SceneModel, ShotModel

        if not isinstance(db_session, Session):
            raise TypeError("db_session must be a synchronous SQLAlchemy Session")
        if scene_id and not scene_data:
            scene = db_session.get(SceneModel, scene_id)
            if scene is not None:
                scene_data = {
                    "id": scene.id, "project_id": scene.project_id,
                    "slugline": scene.slugline, "narrative_goal": scene.narrative_goal,
                    "scene_metadata": scene.scene_metadata,
                }
        if shot_id and not shot_data:
            shot = db_session.get(ShotModel, shot_id)
            if shot is not None:
                shot_data = {
                    "id": shot.id, "scene_id": shot.scene_id,
                    "shot_number": shot.shot_number, "camera_code": shot.camera_code,
                    "lens_code": shot.lens_code, "comp_code": shot.comp_code,
                    "light_code": shot.light_code,
                    "action_description": getattr(shot, "action_description", ""),
                }

    if shot_id and not shot_data:
        raise HTTPException(status_code=422, detail={
            "error_code": "SHOT_SCOPE_MISSING", "message": "Shot record required for scoped prompt resolution.",
            "shot_id": shot_id, "trace_id": trace_id,
        })
    if shot_data and scene_id and shot_data.get("scene_id") is not None and str(shot_data["scene_id"]) != str(scene_id):
        raise HTTPException(status_code=422, detail={"error_code": "SHOT_SCENE_MISMATCH", "shot_id": shot_id})
    if shot_id and not scene_id:
        raise HTTPException(status_code=422, detail={"error_code": "SHOT_SCENE_MISMATCH", "shot_id": shot_id})

    if scene_id and not scene_data:
        raise HTTPException(status_code=422, detail={
            "error_code": "SCENE_SCOPE_MISSING", "message": "Scene record required for scoped prompt resolution.",
            "scene_id": scene_id, "trace_id": trace_id,
        })
    if scene_id and (scene_data.get("project_id") is None or str(scene_data["project_id"]) != str(project_id)):
        raise HTTPException(status_code=422, detail={"error_code": "SCENE_PROJECT_MISMATCH", "scene_id": scene_id})
    if shot_data.get("scene_id") is not None and str(shot_data["scene_id"]) != str(scene_id):
        raise HTTPException(status_code=422, detail={"error_code": "SHOT_SCENE_MISMATCH", "shot_id": shot_id})
    if scene_id and shot_id and not shot_data:
        raise HTTPException(status_code=422, detail={"error_code": "SHOT_SCOPE_MISSING", "shot_id": shot_id})


    if scene_id and not scene_data:
        raise HTTPException(status_code=422, detail={
            "error_code": "SCENE_SCOPE_MISSING", "message": "Scene record required for scoped prompt resolution.",
            "scene_id": scene_id, "trace_id": trace_id,
        })
    if shot_id and not shot_data:
        raise HTTPException(status_code=422, detail={
            "error_code": "SHOT_SCOPE_MISSING", "message": "Shot record required for scoped prompt resolution.",
            "shot_id": shot_id, "trace_id": trace_id,
        })
    if scene_id and (scene_data.get("project_id") is None or str(scene_data["project_id"]) != str(project_id)):
        raise HTTPException(status_code=422, detail={"error_code": "SCENE_PROJECT_MISMATCH", "scene_id": scene_id})
    if shot_data.get("scene_id") is not None and str(shot_data["scene_id"]) != str(scene_id):
        raise HTTPException(status_code=422, detail={"error_code": "SHOT_SCENE_MISMATCH", "shot_id": shot_id})

    # Strict validation if scope_mode is scene_scope but data is missing and no raw prompt fallback
    if scope_mode == "scene_scope" and not scene_data and not raw_prompt.strip():
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
            detail={
                "error_code": "SCENE_SCOPE_DATA_MISSING",
                "message": "Scene Scope diwajibkan tetapi data adegan atau prompt dasar tidak tersedia.",
                "trace_id": trace_id,
            },
        )

    # Compile environmental base from Scene Scope
    slugline = scene_data.get("slugline", "EXT. CINEMATIC SCENE - DAY")
    narrative_goal = scene_data.get("narrative_goal", "Cinematic dramatic action sequence.")
    meta = scene_data.get("scene_metadata", {})
    environment_tone = meta.get("environment_tone", "Cinematic atmospheric lighting, highly detailed production design.")

    # Base building blocks
    prompt_parts: List[str] = []

    if scope_mode in ("scene_scope", "time_coded"):
        prompt_parts.append(f"Scene Slugline: {slugline}.")
        prompt_parts.append(f"Narrative Goal & Environment: {narrative_goal} {environment_tone}")
        if timecode_window:
            prompt_parts.append(f"Timecode Window: {timecode_window.get('start', '00:00')} - {timecode_window.get('end', '00:10')}.")
    
    if scope_mode == "shot_scope" and shot_data:
        shot_num = shot_data.get("shot_number", 1)
        cam = shot_data.get("camera_code", "Camera Frame")
        lens = shot_data.get("lens_code", "Cinematic Lens")
        comp = shot_data.get("comp_code", "Composition")
        light = shot_data.get("light_code", "Studio Lighting")
        action = shot_data.get("action_description", "")
        
        prompt_parts.append(f"Shot #{shot_num} [{cam} | {lens} | {comp} | {light}]: {action}")
        if scene_data:
            prompt_parts.append(f"Inherited Scene Context ({slugline}): {narrative_goal}")
    elif raw_prompt.strip():
        prompt_parts.append(raw_prompt.strip())
    else:
        prompt_parts.append(f"{slugline}. {narrative_goal}")

    # Inject mandatory DNA & micro-texture quality layer
    prompt_parts.append(LAYER_1_QUALITY_AND_SKIN_DNA)

    final_prompt = " ".join(p.strip() for p in prompt_parts if p.strip())

    # Negative prompt assembly
    neg_parts = [FROZEN_NEGATIVE_PROMPT]
    if negative_prompt:
        neg_parts.append(negative_prompt)
    final_negative = ", ".join(neg_parts)

    logger.info(
        "resolved_scoped_image_prompt_success",
        trace_id=trace_id,
        final_prompt_length=len(final_prompt),
        scope_mode=scope_mode,
    )

    return {
        "trace_id": trace_id,
        "prompt": final_prompt,
        "negative_prompt": final_negative,
        "scope_mode": scope_mode,
        "scene_id": scene_id,
        "shot_id": shot_id,
    }
