from datetime import datetime, timezone
from typing import Any
import uuid

from fastapi import APIRouter, Depends, HTTPException, status
from pydantic import BaseModel, Field, ValidationInfo, field_validator
from sqlalchemy import select
from sqlalchemy.orm.attributes import flag_modified
from sqlalchemy.ext.asyncio import AsyncSession

import logging

logger = logging.getLogger(__name__)
from backend.app.api.deps import get_current_user, get_session
from backend.app.services.scene_batch_orchestrator import stamp_shot_cast_bindings_async
from backend.app.domain.catalog import validate_matrix_code
from backend.app.domain.time_segments import is_oner_marker, normalize_time_segments
from backend.app.infrastructure.database.models.auth import UserModel
from backend.app.infrastructure.database.models.story import SceneModel, ShotModel

router = APIRouter(tags=["Cinematography Shots"])

VALID_SHOT_STATUSES = {"PLANNED", "COMPILED", "GENERATING", "APPROVED", "COMPLETED"}


def _parse_uuid(raw_id: str, label: str) -> uuid.UUID:
    try:
        return uuid.UUID(raw_id)
    except ValueError:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=f"Invalid {label} UUID")


def _resolve_is_oner(
    layers: dict[str, Any],
    payload_is_oner: bool | None,
    payload_coverage_style: str | None,
) -> bool:
    if payload_is_oner is not None:
        return bool(payload_is_oner)
    if payload_coverage_style:
        return str(payload_coverage_style).strip().lower() == "visceral_oner"
    return is_oner_marker(layers)


def _validated_time_segments(
    segments: Any, duration_seconds: float, *, is_oner: bool
) -> list[dict[str, Any]]:
    """Normalize segments for storage in fg_bg_layers; raises HTTP 422."""
    try:
        normalized = normalize_time_segments(segments, duration_seconds, is_oner=is_oner)
    except ValueError as exc:
        # A shot requested at exactly 10.0s is clamped to 9.0s by the payload
        # validator, but its time segments still end at 10.0s. Re-scale the
        # segment end to the clamped duration instead of rejecting the shot:
        # the strict <10s ceiling is a normalization rule, not a client error.
        if duration_seconds == 9.0:
            rescaled = _rescale_segment_ends_to_duration(segments, 9.0)
            if rescaled is not None:
                try:
                    normalized = normalize_time_segments(rescaled, 9.0, is_oner=is_oner)
                except ValueError:
                    pass
                else:
                    return [seg.model_dump() for seg in normalized]
        raise HTTPException(status_code=status.HTTP_422_UNPROCESSABLE_ENTITY, detail=str(exc))
    return [seg.model_dump() for seg in normalized]


def _rescale_segment_ends_to_duration(segments: Any, duration_seconds: float) -> Any:
    """Scale all segment times so the last segment ends at ``duration_seconds``.

    Returns a deep-copied segment list, or None when the input cannot be
    rescaled (non-list, empty, missing/non-numeric bounds, non-positive span).
    Only the endpoint relationship matters to normalize_time_segments, which
    re-validates contiguity and minimum durations afterwards.
    """
    if not isinstance(segments, list) or not segments:
        return None
    spans: list[tuple[Any, Any]] = []
    for seg in segments:
        if not isinstance(seg, dict):
            return None
        try:
            spans.append((float(seg.get("start_sec")), float(seg.get("end_sec"))))
        except (TypeError, ValueError):
            return None
    source_end = spans[-1][1]
    if source_end != 10.0:
        # Only the clamp-originated case (segments authored for the raw 10.0s
        # request) is rescaled; genuinely mismatched segment spans stay errors.
        return None
    factor = float(duration_seconds) / source_end
    rescaled: list[dict[str, Any]] = []
    for seg, (start, end) in zip(segments, spans):
        item = dict(seg)
        item["start_sec"] = round(start * factor, 4)
        item["end_sec"] = round(end * factor, 4)
        for bound in ("dialogue_start_sec", "dialogue_end_sec"):
            if isinstance(item.get(bound), (int, float)):
                item[bound] = round(float(item[bound]) * factor, 4)
        rescaled.append(item)
    return rescaled


def _apply_time_segments(
    layers: dict[str, Any],
    segments: Any,
    duration_seconds: float,
    *,
    is_oner: bool,
) -> None:
    if segments is None:
        return
    validated = _validated_time_segments(segments, duration_seconds, is_oner=is_oner)
    if validated:
        layers["time_segments"] = validated
    else:
        layers.pop("time_segments", None)


def _segments_payload(layers: dict[str, Any]) -> dict[str, Any]:
    stored = layers.get("time_segments") if isinstance(layers, dict) else None
    return {
        "time_segments": stored if isinstance(stored, list) else [],
        "is_oner": is_oner_marker(layers if isinstance(layers, dict) else {}),
    }


def _normalize_shot_status(value: str | None) -> str | None:
    if value is None:
        return None
    normalized = value.strip().upper()
    if not normalized or normalized not in VALID_SHOT_STATUSES:
        allowed = ", ".join(sorted(VALID_SHOT_STATUSES))
        raise ValueError(f"Invalid shot status '{value}'. Allowed values: {allowed}")
    return normalized



def _clamp_shot_duration(value: Any) -> Any:
    """Strict <10s: durations >=10s clamp to 9.0 (dynamic ceiling)."""
    if isinstance(value, bool) or value is None:
        return value
    try:
        numeric = float(value)  # type: ignore[arg-type]
    except (TypeError, ValueError):
        return value
    return 9.0 if numeric == 10.0 else value  # >10 keeps le=10.0 -> 422


class ShotCreateRequest(BaseModel):
    shot_number: int = Field(default=1, description="Sequential shot order in scene")
    duration_seconds: float = Field(default=5.0, ge=1.0, le=10.0, description="Duration in seconds (e.g. 5.0, 10.0; max 10.0)")
    camera_code: str = Field(default="#Cam 01", description="#Cam 01 to #Cam 34")
    lens_code: str = Field(default="#Lens 01", description="#Lens 01 to #Lens 06")
    comp_code: str = Field(default="#Comp 01", description="#Comp 01 to #Comp 08")
    light_code: str = Field(default="#Light 01", description="#Light 01 to #Light 14")
    act_code: str = Field(default="#Act 01", description="#Act 01 to #Act 24")
    speed_code: str = Field(default="#Speed 01", description="#Speed 01 to #Speed 05")
    # Frontend compatibility aliases
    composition_code: str | None = None
    lighting_code: str | None = None
    action_code: str | None = None
    prompt_override: str | None = None
    fg_bg_layers: dict[str, Any] = Field(default_factory=dict, description="Foreground/Background staging")
    dialogue: str | None = Field(default=None, description="Calibrated dialogue string")
    transition_type: str = Field(default="NONE", description="NONE, J_CUT, L_CUT, HARD_CUT")
    status: str = Field(default="PLANNED", description="PLANNED, COMPILED, GENERATING, APPROVED")
    time_segments: list[dict[str, Any]] | None = Field(
        default=None,
        description="Intra-shot time-coded beats relative to this shot; stored in fg_bg_layers['time_segments']",
    )
    is_oner: bool | None = Field(default=None, description="Oner shot: segment camera/lens overrides are kept")
    coverage_style: str | None = Field(default=None, description="e.g. visceral_oner marks the shot as Oner")

    @field_validator(
        "camera_code",
        "lens_code",
        "comp_code",
        "light_code",
        "act_code",
        "speed_code",
        "composition_code",
        "lighting_code",
        "action_code",
    )
    @classmethod
    def _validate_shot_matrix_codes(cls, value: str | None, info: ValidationInfo) -> str | None:
        return validate_matrix_code(info.field_name or "", value)

    @field_validator("duration_seconds", mode="before")
    @classmethod
    def _clamp_duration(cls, value: Any) -> Any:
        return _clamp_shot_duration(value)

    @field_validator("status")
    @classmethod
    def _validate_create_status(cls, value: str) -> str:
        return _normalize_shot_status(value) or "PLANNED"


class ShotUpdateRequest(BaseModel):
    shot_number: int | None = None
    duration_seconds: float | None = Field(default=None, ge=1.0, le=10.0)
    camera_code: str | None = None
    lens_code: str | None = None
    comp_code: str | None = None
    light_code: str | None = None
    act_code: str | None = None
    speed_code: str | None = None
    composition_code: str | None = None
    lighting_code: str | None = None
    action_code: str | None = None
    prompt_override: str | None = None
    fg_bg_layers: dict[str, Any] | None = None
    dialogue: str | None = None
    transition_type: str | None = None
    status: str | None = None
    time_segments: list[dict[str, Any]] | None = None
    is_oner: bool | None = None
    coverage_style: str | None = None
    custom_background: str | None = None
    reset_background_override: bool | None = None

    @field_validator(
        "camera_code",
        "lens_code",
        "comp_code",
        "light_code",
        "act_code",
        "speed_code",
        "composition_code",
        "lighting_code",
        "action_code",
    )
    @classmethod
    def _validate_shot_update_matrix_codes(cls, value: str | None, info: ValidationInfo) -> str | None:
        return validate_matrix_code(info.field_name or "", value)

    @field_validator("duration_seconds", mode="before")
    @classmethod
    def _clamp_duration(cls, value: Any) -> Any:
        return _clamp_shot_duration(value)

    @field_validator("status")
    @classmethod
    def _validate_update_status(cls, value: str | None) -> str | None:
        return _normalize_shot_status(value)


class SetCustomBackgroundRequest(BaseModel):
    custom_background: str = Field(..., min_length=1, description="URL or local path of custom background")


@router.get("/scenes/{scene_id}/shots", status_code=status.HTTP_200_OK)
@router.get("/projects/{project_id}/scenes/{scene_id}/shots", status_code=status.HTTP_200_OK)
async def list_scene_shots(
    scene_id: str,
    project_id: str | None = None,
    current_user: UserModel = Depends(get_current_user),
    session: AsyncSession = Depends(get_session),
) -> dict[str, Any]:
    """Retrieve all shots sequenced within a scene."""
    s_uuid = _parse_uuid(scene_id, "scene")
    stmt = select(ShotModel).where(ShotModel.scene_id == s_uuid).order_by(ShotModel.shot_number.asc())
    shots = (await session.execute(stmt)).scalars().all()

    # Determine Scene-level background preview for auto-inheritance
    scene_stmt = select(SceneModel).where(SceneModel.id == s_uuid)
    scene = (await session.execute(scene_stmt)).scalar_one_or_none()
    scene_preview_url = None
    if shots:
        prim = shots[0]
        if isinstance(prim.fg_bg_layers, dict) and prim.fg_bg_layers.get("preview_url"):
            scene_preview_url = prim.fg_bg_layers.get("preview_url")

    data = []
    for s in shots:
        layers = dict(s.fg_bg_layers) if isinstance(s.fg_bg_layers, dict) else {}
        custom_bg = layers.get("custom_background")
        is_custom = bool(custom_bg and str(custom_bg).strip())
        effective_bg = str(custom_bg).strip() if is_custom else (scene_preview_url or layers.get("preview_url"))
        bg_source = "custom" if is_custom else "inherited"

        data.append(
            {
                "id": str(s.id),
                "scene_id": str(s.scene_id),
                "shot_number": s.shot_number,
                "duration_seconds": s.duration_seconds,
                "camera_code": s.camera_code,
                "lens_code": s.lens_code,
                "comp_code": s.comp_code,
                "light_code": s.light_code,
                "act_code": s.act_code,
                "speed_code": s.speed_code,
                "fg_bg_layers": s.fg_bg_layers,
                **_segments_payload(layers),
                "prompt_override": layers.get("prompt_override"),
                "preview_url": layers.get("preview_url"),
                "custom_background": custom_bg if is_custom else None,
                "effective_background_url": effective_bg,
                "background_source": bg_source,
                "dialogue": s.dialogue,
                "transition_type": s.transition_type,
                "status": s.status,
                "created_at": s.created_at.isoformat(),
            }
        )
    return {"data": data}


@router.post("/scenes/{scene_id}/shots", status_code=status.HTTP_201_CREATED)
async def create_shot(
    scene_id: str,
    payload: ShotCreateRequest,
    current_user: UserModel = Depends(get_current_user),
    session: AsyncSession = Depends(get_session),
) -> dict[str, Any]:
    """Append a new cinematographic shot to the scene."""
    s_uuid = _parse_uuid(scene_id, "scene")
    scene_stmt = select(SceneModel).where(SceneModel.id == s_uuid)
    scene = (await session.execute(scene_stmt)).scalar_one_or_none()
    if not scene:
        raise HTTPException(status_code=404, detail="Scene not found")

    shot_id = uuid.uuid4()
    now = datetime.now(timezone.utc)
    layers = dict(payload.fg_bg_layers or {})
    if payload.prompt_override and payload.prompt_override.strip():
        layers["prompt_override"] = payload.prompt_override.strip()
    shot_is_oner = _resolve_is_oner(layers, payload.is_oner, payload.coverage_style)
    if payload.is_oner is not None:
        layers["is_oner"] = bool(payload.is_oner)
    if payload.coverage_style:
        layers["coverage_style"] = payload.coverage_style
    _apply_time_segments(
        layers,
        payload.time_segments if payload.time_segments is not None else layers.get("time_segments"),
        payload.duration_seconds,
        is_oner=shot_is_oner,
    )

    shot = ShotModel(
        id=shot_id,
        scene_id=scene.id,
        shot_number=payload.shot_number,
        duration_seconds=payload.duration_seconds,
        camera_code=payload.camera_code,
        lens_code=payload.lens_code,
        comp_code=payload.composition_code or payload.comp_code,
        light_code=payload.lighting_code or payload.light_code,
        act_code=payload.action_code or payload.act_code,
        speed_code=payload.speed_code,
        fg_bg_layers=layers,
        dialogue=payload.dialogue,
        transition_type=payload.transition_type,
        status=payload.status,
        created_at=now,
    )
    session.add(shot)
    await session.commit()
    await session.refresh(shot)
    try:
        await stamp_shot_cast_bindings_async(session, scene=scene)
    except Exception:
        await session.rollback()
        logger.warning("cast_bindings_stamp_failed", scene_id=str(scene.id), exc_info=True)
    await session.refresh(shot)

    return {
        "data": {
            "id": str(shot.id),
            "scene_id": str(shot.scene_id),
            "shot_number": shot.shot_number,
            "duration_seconds": shot.duration_seconds,
            "camera_code": shot.camera_code,
            "lens_code": shot.lens_code,
            "comp_code": shot.comp_code,
            "light_code": shot.light_code,
            "act_code": shot.act_code,
            "speed_code": shot.speed_code,
            "fg_bg_layers": shot.fg_bg_layers,
            **_segments_payload(shot.fg_bg_layers or {}),
            "prompt_override": (shot.fg_bg_layers or {}).get("prompt_override"),
            "dialogue": shot.dialogue,
            "transition_type": shot.transition_type,
            "status": shot.status,
            "created_at": shot.created_at.isoformat(),
        }
    }


@router.get("/shots/{shot_id}", status_code=status.HTTP_200_OK)
async def get_shot(
    shot_id: str,
    current_user: UserModel = Depends(get_current_user),
    session: AsyncSession = Depends(get_session),
) -> dict[str, Any]:
    """Retrieve shot details."""
    s_uuid = _parse_uuid(shot_id, "shot")
    stmt = select(ShotModel).where(ShotModel.id == s_uuid)
    shot = (await session.execute(stmt)).scalar_one_or_none()
    if not shot:
        raise HTTPException(status_code=404, detail="Shot not found")

    return {
        "data": {
            "id": str(shot.id),
            "scene_id": str(shot.scene_id),
            "shot_number": shot.shot_number,
            "duration_seconds": shot.duration_seconds,
            "camera_code": shot.camera_code,
            "lens_code": shot.lens_code,
            "comp_code": shot.comp_code,
            "light_code": shot.light_code,
            "act_code": shot.act_code,
            "speed_code": shot.speed_code,
            "fg_bg_layers": shot.fg_bg_layers,
            **_segments_payload(shot.fg_bg_layers if isinstance(shot.fg_bg_layers, dict) else {}),
            "preview_url": shot.fg_bg_layers.get("preview_url") if isinstance(shot.fg_bg_layers, dict) else None,
            "dialogue": shot.dialogue,
            "transition_type": shot.transition_type,
            "status": shot.status,
            "created_at": shot.created_at.isoformat(),
        }
    }


@router.put("/shots/{shot_id}", status_code=status.HTTP_200_OK)
async def update_shot(
    shot_id: str,
    payload: ShotUpdateRequest,
    current_user: UserModel = Depends(get_current_user),
    session: AsyncSession = Depends(get_session),
) -> dict[str, Any]:
    """Update shot matrix codes or dialogue."""
    s_uuid = _parse_uuid(shot_id, "shot")
    stmt = select(ShotModel).where(ShotModel.id == s_uuid)
    shot = (await session.execute(stmt)).scalar_one_or_none()
    if not shot:
        raise HTTPException(status_code=404, detail="Shot not found")

    data_dict = payload.model_dump(exclude_unset=True)
    time_segments_present = "time_segments" in payload.model_fields_set
    seg_is_oner = data_dict.pop("is_oner", None)
    seg_coverage_style = data_dict.pop("coverage_style", None)
    seg_value = data_dict.pop("time_segments", None)
    custom_bg = data_dict.pop("custom_background", None)
    reset_bg = data_dict.pop("reset_background_override", None)
    prompt_ovr = data_dict.pop("prompt_override", None)
    alias_comp = data_dict.pop("composition_code", None)
    alias_light = data_dict.pop("lighting_code", None)
    alias_act = data_dict.pop("action_code", None)
    if alias_comp is not None and "comp_code" not in data_dict:
        data_dict["comp_code"] = alias_comp
    if alias_light is not None and "light_code" not in data_dict:
        data_dict["light_code"] = alias_light
    if alias_act is not None and "act_code" not in data_dict:
        data_dict["act_code"] = alias_act

    for field, val in data_dict.items():
        setattr(shot, field, val)

    layers = dict(shot.fg_bg_layers or {})
    layers_changed = False
    if prompt_ovr is not None:
        if prompt_ovr.strip():
            layers["prompt_override"] = prompt_ovr.strip()
        else:
            layers.pop("prompt_override", None)
        layers_changed = True

    if seg_is_oner is not None:
        layers["is_oner"] = bool(seg_is_oner)
        layers_changed = True
    if seg_coverage_style:
        layers["coverage_style"] = seg_coverage_style
        layers_changed = True
    effective_is_oner = _resolve_is_oner(
        layers,
        seg_is_oner,
        seg_coverage_style,
    )
    if time_segments_present:
        _apply_time_segments(
            layers, seg_value, float(shot.duration_seconds or 5.0), is_oner=effective_is_oner
        )
        layers_changed = True
    elif "fg_bg_layers" in payload.model_fields_set and isinstance(layers.get("time_segments"), list) and layers.get("time_segments"):
        _apply_time_segments(
            layers, layers.get("time_segments"), float(shot.duration_seconds or 5.0), is_oner=effective_is_oner
        )
        layers_changed = True

    if reset_bg:
        layers.pop("custom_background", None)
        layers_changed = True
    elif custom_bg is not None:
        if custom_bg.strip():
            layers["custom_background"] = custom_bg.strip()
        else:
            layers.pop("custom_background", None)
        layers_changed = True

    if layers_changed:
        shot.fg_bg_layers = layers
        flag_modified(shot, "fg_bg_layers")

    await session.commit()
    await session.refresh(shot)
    _scene = await session.get(SceneModel, shot.scene_id)
    if _scene is not None:
        try:
            await stamp_shot_cast_bindings_async(session, scene=_scene)
        except Exception:
            await session.rollback()
            logger.warning("cast_bindings_stamp_failed", scene_id=str(_scene.id), exc_info=True)
        await session.refresh(shot)
    return {
        "data": {
            "id": str(shot.id),
            "scene_id": str(shot.scene_id),
            "shot_number": shot.shot_number,
            "duration_seconds": shot.duration_seconds,
            "camera_code": shot.camera_code,
            "lens_code": shot.lens_code,
            "comp_code": shot.comp_code,
            "light_code": shot.light_code,
            "act_code": shot.act_code,
            "speed_code": shot.speed_code,
            "dialogue": shot.dialogue,
            "transition_type": shot.transition_type,
            "fg_bg_layers": shot.fg_bg_layers,
            **_segments_payload(shot.fg_bg_layers if isinstance(shot.fg_bg_layers, dict) else {}),
            "prompt_override": (shot.fg_bg_layers or {}).get("prompt_override") if isinstance(shot.fg_bg_layers, dict) else None,
            "custom_background": (shot.fg_bg_layers or {}).get("custom_background") if isinstance(shot.fg_bg_layers, dict) else None,
            "status": shot.status,
        }
    }


@router.post("/shots/{shot_id}/reset-background", status_code=status.HTTP_200_OK)
async def reset_shot_background_override(
    shot_id: str,
    current_user: UserModel = Depends(get_current_user),
    session: AsyncSession = Depends(get_session),
) -> dict[str, Any]:
    """Reset shot background override back to auto-inherit from Scene level."""
    s_uuid = _parse_uuid(shot_id, "shot")
    stmt = select(ShotModel).where(ShotModel.id == s_uuid)
    shot = (await session.execute(stmt)).scalar_one_or_none()
    if not shot:
        raise HTTPException(status_code=404, detail="Shot not found")

    layers = dict(shot.fg_bg_layers or {}) if isinstance(shot.fg_bg_layers, dict) else {}
    layers.pop("custom_background", None)
    shot.fg_bg_layers = layers
    flag_modified(shot, "fg_bg_layers")

    await session.commit()
    await session.refresh(shot)
    return {
        "status": "success",
        "shot_id": str(shot.id),
        "background_source": "inherited",
        "custom_background": None,
        "message": "Custom background override removed. Shot now inherits Scene background.",
    }


@router.post("/shots/{shot_id}/custom-background", status_code=status.HTTP_200_OK)
async def set_shot_custom_background(
    shot_id: str,
    payload: SetCustomBackgroundRequest,
    current_user: UserModel = Depends(get_current_user),
    session: AsyncSession = Depends(get_session),
) -> dict[str, Any]:
    """Set custom background override for this specific shot."""
    s_uuid = _parse_uuid(shot_id, "shot")
    stmt = select(ShotModel).where(ShotModel.id == s_uuid)
    shot = (await session.execute(stmt)).scalar_one_or_none()
    if not shot:
        raise HTTPException(status_code=404, detail="Shot not found")

    layers = dict(shot.fg_bg_layers or {}) if isinstance(shot.fg_bg_layers, dict) else {}
    layers["custom_background"] = payload.custom_background.strip()
    shot.fg_bg_layers = layers
    flag_modified(shot, "fg_bg_layers")

    await session.commit()
    await session.refresh(shot)
    return {
        "status": "success",
        "shot_id": str(shot.id),
        "background_source": "custom",
        "custom_background": payload.custom_background.strip(),
        "message": "Custom background override saved for shot.",
    }


@router.delete("/shots/{shot_id}", status_code=status.HTTP_200_OK)
async def delete_shot(
    shot_id: str,
    current_user: UserModel = Depends(get_current_user),
    session: AsyncSession = Depends(get_session),
) -> dict[str, Any]:
    """Delete a shot."""
    s_uuid = _parse_uuid(shot_id, "shot")
    stmt = select(ShotModel).where(ShotModel.id == s_uuid)
    shot = (await session.execute(stmt)).scalar_one_or_none()
    if not shot:
        raise HTTPException(status_code=404, detail="Shot not found")

    await session.delete(shot)
    await session.commit()
    return {"data": {"message": f"Shot {shot.shot_number} deleted successfully."}}
