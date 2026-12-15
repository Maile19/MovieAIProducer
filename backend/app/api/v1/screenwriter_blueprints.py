"""API for managing dynamic screenwriter_blueprints.

Mounted under /api/v1 by backend.app.api.v1. All routes require the same
authenticated user dependency as the other management APIs. Activation is
delegated to the service layer, which deactivates every other blueprint in
the same transaction before flagging the target active.
"""

from __future__ import annotations

from typing import Any, NoReturn

from fastapi import APIRouter, Depends, HTTPException, Query, status
from pydantic import BaseModel, Field, field_validator
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from backend.app.api.deps import get_current_user, get_session
from backend.app.infrastructure.database.models.auth import UserModel
from backend.app.services.screenwriter_blueprint_service import (
    BlueprintConflictError,
    BlueprintNotFoundError,
    activate_blueprint,
    blueprint_to_dict,
    create_blueprint,
    delete_blueprint,
    list_blueprints,
    normalize_readiness,
    record_srt_evaluation,
    resolve_blueprint_row,
    update_blueprint,
)


def _validate_readiness_value(value: Any) -> Any:
    if value is None:
        return value
    return normalize_readiness(value)


def _validate_version_value(value: Any) -> Any:
    import re

    text = str(value or "1.0.0").strip() or "1.0.0"
    if not re.fullmatch(r"v?\d+(\.\d+){0,2}([-.+][0-9A-Za-z.-]+)?", text):
        raise ValueError(f"Invalid version '{text}': expected semver-like e.g. 1.0.0")
    return text

router = APIRouter(tags=["Screenwriter Blueprints"])

BLUEPRINT_BASE_PATH = "/screenwriter-blueprints"


class SrtRefRequest(BaseModel):
    path: str = Field(min_length=1, max_length=1024, description="Reference to a .srt evaluation file")
    label: str | None = Field(default=None, max_length=255)
    project_id: str | None = Field(default=None, max_length=64)
    scene_range: str | None = Field(default=None, max_length=64)

    @field_validator("path", mode="before")
    @classmethod
    def _val_path(cls, value: Any) -> Any:
        text = str(value or "").strip()
        if not text.lower().endswith(".srt"):
            raise ValueError("SRT reference path must reference a .srt file")
        return text


class BlueprintCreateRequest(BaseModel):
    name: str = Field(min_length=1, max_length=255)
    slug: str | None = Field(default=None, max_length=128)
    version: str = Field(default="1.0.0", max_length=32)
    tagline: str = ""
    description: str = ""
    content: dict[str, Any] = Field(default_factory=dict)
    evaluation_srt_refs: list[SrtRefRequest] = Field(default_factory=list)
    readiness_status: str = "draft"
    quality_evaluation: dict[str, Any] = Field(default_factory=dict)
    supersedes_id: str | None = None

    @field_validator("readiness_status", mode="before")
    @classmethod
    def _val_readiness(cls, value: Any) -> Any:
        return _validate_readiness_value(value)

    @field_validator("version", mode="before")
    @classmethod
    def _val_version(cls, value: Any) -> Any:
        return _validate_version_value(value)


class BlueprintUpdateRequest(BaseModel):
    name: str | None = Field(default=None, min_length=1, max_length=255)
    tagline: str | None = None
    description: str | None = None
    content: dict[str, Any] | None = None
    evaluation_srt_refs: list[SrtRefRequest] | None = None
    readiness_status: str | None = None
    quality_evaluation: dict[str, Any] | None = None
    expected_updated_at: str | None = None

    @field_validator("readiness_status", mode="before")
    @classmethod
    def _val_readiness(cls, value: Any) -> Any:
        return _validate_readiness_value(value)


class SrtEvaluationRequest(BaseModel):
    """Record a finished .srt review against one blueprint version."""

    srt_refs: list[SrtRefRequest] = Field(
        default_factory=list,
        description="One or more reviewed .srt files (path/label/project_id/scene_range)",
    )
    readiness_status: str | None = Field(
        default=None,
        description="New readiness after review: draft | siap_pakai | sempurna",
    )
    quality_evaluation: dict[str, Any] | None = Field(
        default=None,
        description="Merged into the stored quality_evaluation payload",
    )
    note: str | None = Field(default=None, max_length=2000)

    @field_validator("readiness_status", mode="before")
    @classmethod
    def _val_readiness(cls, value: Any) -> Any:
        return _validate_readiness_value(value)


_BLUEPRINT_MANAGER_ROLES = {"SUPERADMIN", "SHOWRUNNER", "ADMIN", "OWNER"}


def _require_blueprint_manager(current_user: UserModel) -> None:
    """Mutations are manager-gated; reads stay available to any authenticated user."""
    role = str(getattr(current_user, "role", "") or "").upper()
    if role not in _BLUEPRINT_MANAGER_ROLES:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Blueprint mutations require a manager role (SUPERADMIN/SHOWRUNNER/ADMIN/OWNER).",
        )


def _raise_for_value_error(exc: ValueError) -> NoReturn:
    if isinstance(exc, BlueprintNotFoundError):
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=str(exc)) from exc
    if isinstance(exc, BlueprintConflictError):
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail=str(exc)) from exc
    raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(exc)) from exc


@router.get("/screenwriter-blueprints", status_code=status.HTTP_200_OK)
async def list_screenwriter_blueprints(
    slug: str | None = Query(default=None),
    readiness_status: str | None = Query(default=None),
    is_active: bool | None = Query(default=None),
    search: str | None = Query(default=None),
    limit: int = Query(default=50, ge=1, le=100),
    offset: int = Query(default=0, ge=0),
    include_content: bool = Query(default=False),
    current_user: UserModel = Depends(get_current_user),
    session: AsyncSession = Depends(get_session),
) -> dict[str, Any]:
    """List dynamic screenwriter blueprints (optionally without content bodies)."""
    try:
        rows, total = await list_blueprints(
            session,
            slug=slug,
            readiness_status=readiness_status,
            is_active=is_active,
            search=search,
            limit=limit,
            offset=offset,
            include_content=include_content,
        )
    except ValueError as exc:
        _raise_for_value_error(exc)
    return {
        "data": rows,
        "pagination": {"limit": limit, "offset": offset, "count": len(rows), "total": total},
    }


@router.get("/screenwriter-blueprints/active", status_code=status.HTTP_200_OK)
async def get_active_screenwriter_blueprint(
    current_user: UserModel = Depends(get_current_user),
    session: AsyncSession = Depends(get_session),
) -> dict[str, Any]:
    """Return the single active blueprint, or data=null when none is active."""
    rows, _total = await list_blueprints(session, is_active=True, limit=1, offset=0, include_content=True)
    return {"data": rows[0] if rows else None}


@router.post("/screenwriter-blueprints", status_code=status.HTTP_201_CREATED)
async def create_screenwriter_blueprint(
    payload: BlueprintCreateRequest,
    current_user: UserModel = Depends(get_current_user),
    session: AsyncSession = Depends(get_session),
) -> dict[str, Any]:
    """Create a new blueprint version (created inactive; activate explicitly)."""
    _require_blueprint_manager(current_user)
    try:
        row = await create_blueprint(
            session,
            name=payload.name,
            slug=payload.slug,
            version=payload.version,
            tagline=payload.tagline,
            description=payload.description,
            content=payload.content,
            evaluation_srt_refs=[ref.model_dump() for ref in payload.evaluation_srt_refs],
            readiness_status=payload.readiness_status,
            quality_evaluation=payload.quality_evaluation,
            supersedes_id=payload.supersedes_id,
            created_by_user_id=current_user.id,
            is_system=False,
        )
        await session.commit()
        await session.refresh(row)
    except (BlueprintConflictError, BlueprintNotFoundError, ValueError) as exc:
        await session.rollback()
        _raise_for_value_error(exc)
    except IntegrityError as exc:
        await session.rollback()
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail=f"Blueprint '{payload.slug or payload.name}' version '{payload.version}' already exists",
        ) from exc
    return {"data": blueprint_to_dict(row, include_content=True)}


@router.get("/screenwriter-blueprints/{blueprint_id}", status_code=status.HTTP_200_OK)
async def get_screenwriter_blueprint(
    blueprint_id: str,
    version: str | None = Query(default=None),
    current_user: UserModel = Depends(get_current_user),
    session: AsyncSession = Depends(get_session),
) -> dict[str, Any]:
    """Fetch one blueprint by UUID or slug (slug resolves to latest sequence)."""
    try:
        row = await resolve_blueprint_row(session, blueprint_id, version=version)
    except BlueprintNotFoundError as exc:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=str(exc)) from exc
    return {"data": blueprint_to_dict(row, include_content=True)}


@router.put("/screenwriter-blueprints/{blueprint_id}", status_code=status.HTTP_200_OK)
async def update_screenwriter_blueprint(
    blueprint_id: str,
    payload: BlueprintUpdateRequest,
    current_user: UserModel = Depends(get_current_user),
    session: AsyncSession = Depends(get_session),
) -> dict[str, Any]:
    """Update name/tagline/description/content/readiness/.srt refs/evaluation."""
    _require_blueprint_manager(current_user)
    try:
        row = await update_blueprint(
            session,
            blueprint_id,
            name=payload.name,
            tagline=payload.tagline,
            description=payload.description,
            content=payload.content,
            evaluation_srt_refs=(
                [ref.model_dump() for ref in payload.evaluation_srt_refs]
                if payload.evaluation_srt_refs is not None
                else None
            ),
            readiness_status=payload.readiness_status,
            quality_evaluation=payload.quality_evaluation,
            expected_updated_at=payload.expected_updated_at,
        )
        await session.commit()
        await session.refresh(row)
    except (BlueprintNotFoundError, ValueError) as exc:
        await session.rollback()
        _raise_for_value_error(exc)
    return {"data": blueprint_to_dict(row, include_content=True)}


@router.post("/screenwriter-blueprints/{blueprint_id}/activate", status_code=status.HTTP_200_OK)
async def activate_screenwriter_blueprint(
    blueprint_id: str,
    current_user: UserModel = Depends(get_current_user),
    session: AsyncSession = Depends(get_session),
) -> dict[str, Any]:
    """Atomically activate one blueprint; all others are deactivated first."""
    _require_blueprint_manager(current_user)
    try:
        row = await activate_blueprint(session, blueprint_id)
        await session.commit()
        await session.refresh(row)
    except BlueprintNotFoundError as exc:
        await session.rollback()
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=str(exc)) from exc
    except ValueError as exc:
        await session.rollback()
        _raise_for_value_error(exc)
    except IntegrityError as exc:
        await session.rollback()
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail="Another blueprint activation is already in progress",
        ) from exc
    return {"data": blueprint_to_dict(row, include_content=True)}


@router.post("/screenwriter-blueprints/{blueprint_id}/evaluation-srt", status_code=status.HTTP_200_OK)
async def record_screenwriter_blueprint_srt_evaluation(
    blueprint_id: str,
    payload: SrtEvaluationRequest,
    current_user: UserModel = Depends(get_current_user),
    session: AsyncSession = Depends(get_session),
) -> dict[str, Any]:
    """Record reviewed .srt files and optionally advance readiness in one call."""
    _require_blueprint_manager(current_user)
    try:
        row, summary = await record_srt_evaluation(
            session,
            blueprint_id,
            srt_refs=[ref.model_dump() for ref in payload.srt_refs],
            readiness_status=payload.readiness_status,
            quality_evaluation=payload.quality_evaluation,
            evaluated_by=getattr(current_user, "email", None) or str(getattr(current_user, "id", "")),
            note=payload.note,
        )
        await session.commit()
        await session.refresh(row)
    except (BlueprintNotFoundError, ValueError) as exc:
        await session.rollback()
        _raise_for_value_error(exc)
    return {
        "data": blueprint_to_dict(row, include_content=True),
        "evaluation": summary,
    }


@router.delete("/screenwriter-blueprints/{blueprint_id}", status_code=status.HTTP_200_OK)
async def delete_screenwriter_blueprint(
    blueprint_id: str,
    current_user: UserModel = Depends(get_current_user),
    session: AsyncSession = Depends(get_session),
) -> dict[str, Any]:
    """Delete a non-system, inactive blueprint version."""
    _require_blueprint_manager(current_user)
    try:
        row = await resolve_blueprint_row(session, blueprint_id)
        if row.is_system:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail="System blueprints cannot be deleted.",
            )
        if row.is_active:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail="The active blueprint cannot be deleted; activate another blueprint first.",
            )
        deleted_id = str(row.id)
        deleted_slug = row.slug
        deleted_version = row.version
        await delete_blueprint(session, blueprint_id)
        await session.commit()
    except ValueError as exc:
        await session.rollback()
        _raise_for_value_error(exc)
    except BlueprintNotFoundError as exc:
        await session.rollback()
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=str(exc)) from exc
    return {
        "data": {
            "id": deleted_id,
            "slug": deleted_slug,
            "version": deleted_version,
            "message": "Screenwriter blueprint deleted successfully.",
        }
    }
