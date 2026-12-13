"""Async service for the dynamic screenwriter_blueprints registry.

Single place that knows how blueprint rows are listed, created, updated,
activated, and converted into the ``db_blueprint`` payload consumed by
``resolve_blueprint_contract``. Activation is atomic: the previous active
row is deactivated in the same transaction before the target is flagged
active, and the partial unique index
``uq_screenwriter_blueprints_one_active`` is the database-level backstop.
"""

from __future__ import annotations

from datetime import datetime, timezone
import re
import uuid
from typing import Any

from sqlalchemy import func, select, update
from sqlalchemy.ext.asyncio import AsyncSession

from backend.app.infrastructure.database.models.screenwriter_blueprint import (
    BLUEPRINT_READINESS_LABELS,
    BLUEPRINT_READINESS_VALUES,
    ScreenwriterBlueprintModel,
)


class BlueprintNotFoundError(ValueError):
    """Raised when a blueprint id/slug cannot be resolved."""


class BlueprintConflictError(ValueError):
    """Raised on (slug, version) uniqueness violations."""


def _now() -> datetime:
    return datetime.now(timezone.utc)


def normalize_readiness(value: str | None) -> str:
    """Normalize readiness input; accepts labels ("Siap Pakai"/"Sempurna") too."""
    raw = str(value or "draft").strip().lower().replace(" ", "_").replace("-", "_")
    aliases = {
        "siap_pakai": "siap_pakai",
        "siap": "siap_pakai",
        "sempurna": "sempurna",
        "perfect": "sempurna",
        "draft": "draft",
    }
    normalized = aliases.get(raw, raw)
    if normalized not in BLUEPRINT_READINESS_VALUES:
        allowed = ", ".join(BLUEPRINT_READINESS_VALUES)
        raise ValueError(f"Invalid readiness_status '{value}'. Allowed values: {allowed}")
    return normalized


def normalize_slug(value: str | None, *, fallback_name: str = "") -> str:
    raw = str(value or "").strip().lower()
    if not raw and fallback_name:
        raw = str(fallback_name).strip().lower()
    raw = re.sub(r"[^a-z0-9]+", "_", raw).strip("_")
    raw = re.sub(r"_+", "_", raw)
    return raw or "screenwriter_blueprint"


def normalize_srt_refs(raw_refs: Any) -> list[dict[str, Any]]:
    """Validate/normalize .srt reference entries (references only, no bytes)."""
    if raw_refs is None:
        return []
    if not isinstance(raw_refs, list):
        raise ValueError("evaluation_srt_refs must be a list of objects")
    normalized: list[dict[str, Any]] = []
    for idx, ref in enumerate(raw_refs):
        if not isinstance(ref, dict):
            raise ValueError(f"evaluation_srt_refs[{idx}] must be an object")
        path = str(ref.get("path") or "").strip()
        if not path:
            raise ValueError(f"evaluation_srt_refs[{idx}].path is required")
        if not path.lower().endswith(".srt"):
            raise ValueError(f"evaluation_srt_refs[{idx}].path must reference a .srt file")
        normalized.append(
            {
                "path": path,
                "label": str(ref.get("label") or path),
                "project_id": str(ref["project_id"]) if ref.get("project_id") else None,
                "scene_range": str(ref["scene_range"]) if ref.get("scene_range") else None,
            }
        )
    return normalized


def _merge_srt_refs(previous_refs: Any, incoming_refs: Any) -> list[dict[str, Any]]:
    """Validate incoming refs while preserving evaluation metadata already stored.

    A plain PUT (e.g. from the UI textarea, which only carries path/label) must
    not erase ``evaluated_at``/``evaluated_by``/``note`` recorded by an
    evaluation run for the same ``(path, project_id)``.
    """
    incoming = normalize_srt_refs(incoming_refs)
    previous: dict[tuple[str, str], dict[str, Any]] = {}
    for ref in previous_refs or []:
        if isinstance(ref, dict):
            previous[(str(ref.get("path") or ""), str(ref.get("project_id") or ""))] = dict(ref)

    merged: list[dict[str, Any]] = []
    for ref in incoming:
        key = (ref["path"], str(ref.get("project_id") or ""))
        entry = dict(previous.get(key) or {})
        entry.update(ref)
        prior_label = previous.get(key, {}).get("label")
        if prior_label and ref.get("label") == ref["path"] and prior_label != ref["path"]:
            entry["label"] = prior_label
        merged.append(entry)
    return merged


def normalize_content(raw_content: Any) -> dict[str, Any]:
    if raw_content is None:
        return {}
    if not isinstance(raw_content, dict):
        raise ValueError("content must be an object")
    return dict(raw_content)


def blueprint_to_dict(row: ScreenwriterBlueprintModel, *, include_content: bool = True) -> dict[str, Any]:
    """Serialize a blueprint row for API responses / resolver payloads."""
    payload: dict[str, Any] = {
        "id": str(row.id),
        "slug": row.slug,
        "name": row.name,
        "version": row.version,
        "tagline": row.tagline or "",
        "description": row.description or "",
        "evaluation_srt_refs": [dict(r) for r in (row.evaluation_srt_refs or []) if isinstance(r, dict)],
        "readiness_status": row.readiness_status,
        "readiness_label": BLUEPRINT_READINESS_LABELS.get(row.readiness_status, row.readiness_status),
        "quality_evaluation": dict(row.quality_evaluation or {}) if isinstance(row.quality_evaluation, dict) else row.quality_evaluation,
        "is_active": bool(row.is_active),
        "is_system": bool(row.is_system),
        "supersedes_id": str(row.supersedes_id) if row.supersedes_id else None,
        "sequence": int(row.sequence or 1),
        "created_by_user_id": str(row.created_by_user_id) if row.created_by_user_id else None,
        "created_at": row.created_at.isoformat() if row.created_at else None,
        "updated_at": row.updated_at.isoformat() if row.updated_at else None,
    }
    if include_content:
        payload["content"] = dict(row.content or {}) if isinstance(row.content, dict) else row.content
    return payload


def blueprint_to_db_payload(row: ScreenwriterBlueprintModel) -> dict[str, Any]:
    """Payload shape expected by resolve_blueprint_contract(db_blueprint=...)."""
    return {
        "id": str(row.id),
        "slug": row.slug,
        "name": row.name,
        "version": row.version,
        "tagline": row.tagline or "",
        "description": row.description or "",
        "content": dict(row.content or {}) if isinstance(row.content, dict) else {},
        "evaluation_srt_refs": [dict(r) for r in (row.evaluation_srt_refs or []) if isinstance(r, dict)],
        "readiness_status": row.readiness_status,
        "quality_evaluation": dict(row.quality_evaluation or {}) if isinstance(row.quality_evaluation, dict) else {},
        "is_active": bool(row.is_active),
        "is_system": bool(row.is_system),
    }


async def resolve_blueprint_row(
    session: AsyncSession,
    blueprint_id: str,
    *,
    version: str | None = None,
) -> ScreenwriterBlueprintModel:
    """Resolve by UUID, else by slug (optionally pinned to a version)."""
    stmt = None
    try:
        bp_uuid = uuid.UUID(str(blueprint_id))
        stmt = select(ScreenwriterBlueprintModel).where(ScreenwriterBlueprintModel.id == bp_uuid)
    except (TypeError, ValueError):
        stmt = select(ScreenwriterBlueprintModel).where(ScreenwriterBlueprintModel.slug == str(blueprint_id))
        if version:
            stmt = stmt.where(ScreenwriterBlueprintModel.version == version)
        stmt = stmt.order_by(ScreenwriterBlueprintModel.sequence.desc(), ScreenwriterBlueprintModel.created_at.desc())
    row = (await session.execute(stmt)).scalars().first()
    if not row:
        raise BlueprintNotFoundError(f"Screenwriter blueprint '{blueprint_id}' not found")
    return row


async def find_blueprint_by_slug_version(
    session: AsyncSession,
    slug: str,
    version: str,
) -> ScreenwriterBlueprintModel | None:
    stmt = select(ScreenwriterBlueprintModel).where(
        ScreenwriterBlueprintModel.slug == slug,
        ScreenwriterBlueprintModel.version == version,
    )
    return (await session.execute(stmt)).scalar_one_or_none()


async def get_active_blueprint_row(session: AsyncSession) -> ScreenwriterBlueprintModel | None:
    stmt = (
        select(ScreenwriterBlueprintModel)
        .where(ScreenwriterBlueprintModel.is_active.is_(True))
        .order_by(ScreenwriterBlueprintModel.updated_at.desc())
        .limit(1)
    )
    return (await session.execute(stmt)).scalar_one_or_none()


async def get_active_db_blueprint(session: AsyncSession) -> dict[str, Any] | None:
    """Active blueprint payload for the resolver, or None for static fallback."""
    try:
        row = await get_active_blueprint_row(session)
    except Exception:
        return None
    return blueprint_to_db_payload(row) if row else None


async def list_blueprints(
    session: AsyncSession,
    *,
    slug: str | None = None,
    readiness_status: str | None = None,
    is_active: bool | None = None,
    search: str | None = None,
    limit: int = 50,
    offset: int = 0,
    include_content: bool = False,
) -> tuple[list[dict[str, Any]], int]:
    stmt = select(ScreenwriterBlueprintModel)
    count_stmt = select(func.count()).select_from(ScreenwriterBlueprintModel)
    if slug:
        stmt = stmt.where(ScreenwriterBlueprintModel.slug == slug)
        count_stmt = count_stmt.where(ScreenwriterBlueprintModel.slug == slug)
    if readiness_status:
        normalized = normalize_readiness(readiness_status)
        stmt = stmt.where(ScreenwriterBlueprintModel.readiness_status == normalized)
        count_stmt = count_stmt.where(ScreenwriterBlueprintModel.readiness_status == normalized)
    if is_active is not None:
        stmt = stmt.where(ScreenwriterBlueprintModel.is_active.is_(is_active))
        count_stmt = count_stmt.where(ScreenwriterBlueprintModel.is_active.is_(is_active))
    if search:
        like = f"%{search.strip()}%"
        stmt = stmt.where(
            ScreenwriterBlueprintModel.name.ilike(like) | ScreenwriterBlueprintModel.description.ilike(like)
        )
        count_stmt = count_stmt.where(
            ScreenwriterBlueprintModel.name.ilike(like) | ScreenwriterBlueprintModel.description.ilike(like)
        )

    total = int((await session.execute(count_stmt)).scalar_one() or 0)
    stmt = (
        stmt.order_by(
            ScreenwriterBlueprintModel.is_active.desc(),
            ScreenwriterBlueprintModel.slug.asc(),
            ScreenwriterBlueprintModel.sequence.desc(),
            ScreenwriterBlueprintModel.created_at.desc(),
        )
        .limit(limit)
        .offset(offset)
    )
    rows = list((await session.execute(stmt)).scalars().all())
    return [blueprint_to_dict(r, include_content=include_content) for r in rows], total


async def _next_sequence(session: AsyncSession, slug: str) -> int:
    stmt = select(func.max(ScreenwriterBlueprintModel.sequence)).where(ScreenwriterBlueprintModel.slug == slug)
    current = (await session.execute(stmt)).scalar_one()
    return int(current or 0) + 1


async def create_blueprint(
    session: AsyncSession,
    *,
    name: str,
    slug: str | None = None,
    version: str = "1.0.0",
    tagline: str = "",
    description: str = "",
    content: dict[str, Any] | None = None,
    evaluation_srt_refs: list[dict[str, Any]] | None = None,
    readiness_status: str | None = None,
    quality_evaluation: dict[str, Any] | None = None,
    supersedes_id: str | None = None,
    created_by_user_id: uuid.UUID | None = None,
    is_system: bool = False,
) -> ScreenwriterBlueprintModel:
    """Create a blueprint version. Never auto-activates; uniqueness is enforced."""
    resolved_slug = normalize_slug(slug, fallback_name=name)
    resolved_version = str(version or "1.0.0").strip() or "1.0.0"
    if await find_blueprint_by_slug_version(session, resolved_slug, resolved_version):
        raise BlueprintConflictError(
            f"Blueprint '{resolved_slug}' version '{resolved_version}' already exists"
        )

    supersedes_uuid: uuid.UUID | None = None
    if supersedes_id:
        try:
            supersedes_uuid = uuid.UUID(str(supersedes_id))
        except ValueError:
            predecessor = await resolve_blueprint_row(session, str(supersedes_id))
            supersedes_uuid = predecessor.id

    now = _now()
    row = ScreenwriterBlueprintModel(
        id=uuid.uuid4(),
        slug=resolved_slug,
        name=str(name).strip(),
        version=resolved_version,
        tagline=tagline or "",
        description=description or "",
        content=normalize_content(content),
        evaluation_srt_refs=normalize_srt_refs(evaluation_srt_refs),
        readiness_status=normalize_readiness(readiness_status or "draft"),
        quality_evaluation=dict(quality_evaluation or {}),
        is_active=False,
        is_system=bool(is_system),
        supersedes_id=supersedes_uuid,
        sequence=await _next_sequence(session, resolved_slug),
        created_by_user_id=created_by_user_id,
        created_at=now,
        updated_at=now,
    )
    session.add(row)
    await session.flush()
    return row


async def update_blueprint(
    session: AsyncSession,
    blueprint_id: str,
    *,
    name: str | None = None,
    tagline: str | None = None,
    description: str | None = None,
    content: dict[str, Any] | None = None,
    evaluation_srt_refs: list[dict[str, Any]] | None = None,
    readiness_status: str | None = None,
    quality_evaluation: dict[str, Any] | None = None,
) -> ScreenwriterBlueprintModel:
    """Update editable fields. ``content`` merges shallowly over stored content."""
    row = await resolve_blueprint_row(session, blueprint_id)
    if name is not None:
        row.name = str(name).strip()
    if tagline is not None:
        row.tagline = tagline
    if description is not None:
        row.description = description
    if content is not None:
        merged = dict(row.content or {}) if isinstance(row.content, dict) else {}
        merged.update(normalize_content(content))
        row.content = merged
    if evaluation_srt_refs is not None:
        row.evaluation_srt_refs = _merge_srt_refs(row.evaluation_srt_refs, evaluation_srt_refs)
    if readiness_status is not None:
        row.readiness_status = normalize_readiness(readiness_status)
    if quality_evaluation is not None:
        if not isinstance(quality_evaluation, dict):
            raise ValueError("quality_evaluation must be an object")
        row.quality_evaluation = dict(quality_evaluation)
    row.updated_at = _now()
    await session.flush()
    return row


async def activate_blueprint(
    session: AsyncSession,
    blueprint_id: str,
) -> ScreenwriterBlueprintModel:
    """Atomically make one blueprint active and all others inactive.

    Deactivation runs first so the partial unique index never sees two
    active rows mid-transaction. Caller owns commit/rollback.
    """
    row = await resolve_blueprint_row(session, blueprint_id)
    now = _now()
    await session.execute(
        update(ScreenwriterBlueprintModel)
        .where(ScreenwriterBlueprintModel.is_active.is_(True), ScreenwriterBlueprintModel.id != row.id)
        .values(is_active=False, updated_at=now)
    )
    row.is_active = True
    row.updated_at = now
    await session.flush()
    return row


async def delete_blueprint(session: AsyncSession, blueprint_id: str) -> ScreenwriterBlueprintModel:
    """Delete a blueprint row. Caller guards system/active rows if desired."""
    row = await resolve_blueprint_row(session, blueprint_id)
    await session.delete(row)
    await session.flush()
    return row


async def record_srt_evaluation(
    session: AsyncSession,
    blueprint_id: str,
    *,
    srt_refs: Any,
    readiness_status: str | None = None,
    quality_evaluation: dict[str, Any] | None = None,
    evaluated_by: str | None = None,
    note: str | None = None,
) -> tuple[ScreenwriterBlueprintModel, dict[str, Any]]:
    """Record a completed .srt evaluation against one blueprint version.

    Merges references by ``(path, project_id)`` so re-evaluating the same
    subtitle file updates its entry instead of duplicating it, stamps the
    evaluation time, and optionally advances readiness. Returns the row plus a
    compact summary (including a readiness suggestion) for the API/UI.
    """
    row = await resolve_blueprint_row(session, blueprint_id)
    incoming = normalize_srt_refs(srt_refs)
    if not incoming:
        raise ValueError("At least one .srt reference is required to record an evaluation")

    stamp = _now().isoformat()
    existing = [dict(r) for r in (row.evaluation_srt_refs or []) if isinstance(r, dict)]
    merged: list[dict[str, Any]] = []
    positions: dict[tuple[str, str], int] = {}
    for ref in existing:
        key = (str(ref.get("path") or ""), str(ref.get("project_id") or ""))
        positions[key] = len(merged)
        merged.append(ref)

    appended = 0
    replaced = 0
    for ref in incoming:
        key = (ref["path"], str(ref.get("project_id") or ""))
        entry = dict(ref)
        entry["evaluated_at"] = stamp
        if evaluated_by:
            entry["evaluated_by"] = str(evaluated_by)
        if note:
            entry["note"] = str(note)
        if key in positions:
            merged[positions[key]] = entry
            replaced += 1
        else:
            positions[key] = len(merged)
            merged.append(entry)
            appended += 1

    row.evaluation_srt_refs = merged
    previous_readiness = row.readiness_status

    evaluation_log = (
        dict(row.quality_evaluation) if isinstance(row.quality_evaluation, dict) else {}
    )
    if quality_evaluation is not None:
        if not isinstance(quality_evaluation, dict):
            raise ValueError("quality_evaluation must be an object")
        evaluation_log.update(quality_evaluation)
    evaluation_log["last_srt_evaluated_at"] = stamp
    evaluation_log["srt_evaluation_count"] = len(merged)
    row.quality_evaluation = evaluation_log

    if readiness_status is not None:
        row.readiness_status = normalize_readiness(readiness_status)

    row.updated_at = _now()
    await session.flush()

    suggestion = None
    if row.readiness_status == "draft" and merged:
        suggestion = "siap_pakai"

    return row, {
        "previous_readiness_status": previous_readiness,
        "readiness_status": row.readiness_status,
        "refs_total": len(merged),
        "refs_appended": appended,
        "refs_replaced": replaced,
        "evaluated_at": stamp,
        "readiness_suggestion": suggestion,
    }
