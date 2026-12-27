"""Global Character Bank API routes (Shared Studio Library)."""

from __future__ import annotations

from datetime import datetime, timezone
from typing import Any
import uuid

from fastapi import APIRouter, Depends, HTTPException, Query, status
from pydantic import BaseModel, Field
from sqlalchemy import case, func, or_, select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm.attributes import flag_modified

from backend.app.api.deps import get_current_user, get_session
from backend.app.api.v1.projects import verify_project_access
from backend.app.domain.catalog import STYLE_CATALOG
from backend.app.infrastructure.database.models.auth import UserModel
from backend.app.infrastructure.database.models.character import CharacterModel
from backend.app.infrastructure.database.models.character_bank import CharacterBankModel
from backend.app.infrastructure.database.models.project import (
    MasterProductionBibleModel,
    ProjectModel,
)
from backend.app.services.character_bank_sync import (
    backfill_character_bank_async,
    bank_import_conflicts,
    cleanup_bank_snapshot_files_async,
    clone_bank_character_to_project_async,
    rehydrate_character_states_async,
    resanitize_imported_characters_async,
    sync_character_to_bank_async,
)

router = APIRouter(tags=["Character Bank"])


class CharacterBankPatchRequest(BaseModel):
    name: str | None = Field(default=None, min_length=1, max_length=128)
    genre: str | None = Field(default=None, min_length=1, max_length=64)
    style_code: str | None = Field(default=None, min_length=1, max_length=16)
    role: str | None = Field(default=None, min_length=1, max_length=64)
    tags: list[str] | None = None


class CharacterBankSyncRequest(BaseModel):
    character_id: str | None = Field(
        default=None,
        description="Optional specific character UUID to sync; if omitted, backfills all eligible characters",
    )
    project_id: str | None = Field(
        default=None,
        description="Optional project UUID filter when backfilling",
    )
    force_publish_variant: bool = Field(
        default=False,
        description="Explicitly publish an imported/modified character as a variant entry in the bank",
    )
    variant_name: str | None = Field(default=None, max_length=128)
    genre: str | None = Field(default=None, max_length=64)


class CharacterBankImportRequest(BaseModel):
    bank_character_id: str = Field(description="UUID of the CharacterBank entry to clone into the project")
    include_states: bool = Field(
        default=True,
        description="Whether to copy Dynamic State Matrix (#State 01-05) definitions (Stage 3: default on so clones hydrate with states)",
    )
    allow_duplicate_name: bool = Field(
        default=False,
        description="Explicit confirmation to import despite an exact duplicate name in the target project",
    )
    confirm_near_duplicate: bool = Field(
        default=False,
        description="Explicit confirmation to import despite a near-duplicate name or repeat import of the same bank entry",
    )
    copy_state_images: bool = Field(
        default=False,
        description="Whether to also copy Dynamic State image files (requires include_states=True)",
    )
    override_name: str | None = Field(default=None, max_length=128)
    override_role: str | None = Field(default=None, max_length=64)


def _style_name_lookup(style_code: str | None) -> str:
    clean = (style_code or "").strip()
    found = next((s for s in STYLE_CATALOG if s.get("code") == clean), None)
    return found.get("name", clean) if found else clean


def _serialize_bank_item(b: CharacterBankModel, *, include_full_details: bool = False) -> dict[str, Any]:
    meta = b.sheet_metadata if isinstance(b.sheet_metadata, dict) else {}
    has_2k = any(
        isinstance(v, dict) and bool(v.get("is_2k"))
        for v in meta.values()
    ) or any(
        isinstance(s, dict) and bool(s.get("is_2k"))
        for s in (b.states_snapshot or [])
    )

    payload: dict[str, Any] = {
        "id": str(b.id),
        "source_project_id": str(b.source_project_id) if b.source_project_id else None,
        "source_character_id": str(b.source_character_id) if b.source_character_id else None,
        "source_project_title": b.source_project_title,
        "created_by_user_id": str(b.created_by_user_id) if b.created_by_user_id else None,
        "style_code": b.style_code,
        "style_name": _style_name_lookup(b.style_code),
        "genre": b.genre,
        "role": b.role,
        "tags": b.tags if isinstance(b.tags, list) else [],
        "name": b.name,
        "base_prompt": b.base_prompt,
        "narrative_summary": b.narrative_summary,
        "voice_dna_profile": b.voice_dna_profile,
        "dna_seed": b.dna_seed,
        "primary_preview_url": b.primary_preview_url,
        "closeup_image_url": b.closeup_image_url,
        "front_image_url": b.front_image_url,
        "side_image_url": b.side_image_url,
        "three_quarter_image_url": b.three_quarter_image_url,
        "back_image_url": b.back_image_url,
        "tpose_image_url": b.tpose_image_url,
        "action_image_url": b.action_image_url,
        "expression_image_url": b.expression_image_url,
        "visual_card_count": b.visual_card_count,
        "state_count": b.state_count,
        "state_visual_count": b.state_visual_count,
        "has_2k": has_2k,
        "created_at": b.created_at.isoformat(),
        "updated_at": b.updated_at.isoformat(),
    }
    if include_full_details:
        payload["sheet_metadata"] = meta
        payload["sheet_overrides"] = b.sheet_overrides if isinstance(b.sheet_overrides, dict) else {}
        payload["states_snapshot"] = b.states_snapshot if isinstance(b.states_snapshot, list) else []
    return payload


@router.get("/character-bank", status_code=status.HTTP_200_OK)
async def list_character_bank(
    style_code: str | None = Query(default=None, description="Filter by Visual Style code, e.g. '#Style 07'"),
    genre: str | None = Query(default=None, description="Filter by Genre"),
    role: str | None = Query(default=None, description="Filter by Character Role"),
    search: str | None = Query(default=None, description="Search by name, prompt, or narrative summary"),
    preferred_style_code: str | None = Query(
        default=None,
        description="Optional active project style code to prioritize matching characters first",
    ),
    limit: int = Query(default=24, ge=1, le=100),
    offset: int = Query(default=0, ge=0),
    current_user: UserModel = Depends(get_current_user),
    session: AsyncSession = Depends(get_session),
) -> dict[str, Any]:
    """List characters in the Shared Studio Global Character Bank with filtering & facets."""
    stmt = select(CharacterBankModel)
    count_stmt = select(func.count(CharacterBankModel.id))

    if style_code and style_code.strip() and style_code.strip().lower() != "all":
        sc = style_code.strip()
        stmt = stmt.where(CharacterBankModel.style_code == sc)
        count_stmt = count_stmt.where(CharacterBankModel.style_code == sc)

    if genre and genre.strip() and genre.strip().lower() != "all":
        gr = genre.strip()
        stmt = stmt.where(func.lower(CharacterBankModel.genre) == gr.lower())
        count_stmt = count_stmt.where(func.lower(CharacterBankModel.genre) == gr.lower())

    if role and role.strip() and role.strip().lower() != "all":
        rl = role.strip().upper()
        stmt = stmt.where(func.upper(CharacterBankModel.role) == rl)
        count_stmt = count_stmt.where(func.upper(CharacterBankModel.role) == rl)

    if search and search.strip():
        pat = f"%{search.strip()}%"
        search_cond = or_(
            CharacterBankModel.name.ilike(pat),
            CharacterBankModel.base_prompt.ilike(pat),
            CharacterBankModel.narrative_summary.ilike(pat),
            CharacterBankModel.source_project_title.ilike(pat),
        )
        stmt = stmt.where(search_cond)
        count_stmt = count_stmt.where(search_cond)

    total = (await session.execute(count_stmt)).scalar() or 0

    order_clauses = []
    if preferred_style_code and preferred_style_code.strip():
        pref = preferred_style_code.strip()
        order_clauses.append(
            case((CharacterBankModel.style_code == pref, 0), else_=1).asc()
        )
    order_clauses.extend([
        CharacterBankModel.visual_card_count.desc(),
        CharacterBankModel.updated_at.desc(),
    ])

    items = (
        await session.execute(stmt.order_by(*order_clauses).limit(limit).offset(offset))
    ).scalars().all()

    # Compute available filter facets across the whole Shared Studio Bank
    all_styles_rows = (
        await session.execute(
            select(CharacterBankModel.style_code, func.count(CharacterBankModel.id))
            .group_by(CharacterBankModel.style_code)
            .order_by(CharacterBankModel.style_code.asc())
        )
    ).all()
    all_genres_rows = (
        await session.execute(
            select(CharacterBankModel.genre, func.count(CharacterBankModel.id))
            .group_by(CharacterBankModel.genre)
            .order_by(CharacterBankModel.genre.asc())
        )
    ).all()
    all_roles_rows = (
        await session.execute(
            select(CharacterBankModel.role, func.count(CharacterBankModel.id))
            .group_by(CharacterBankModel.role)
            .order_by(CharacterBankModel.role.asc())
        )
    ).all()

    return {
        "data": [_serialize_bank_item(b, include_full_details=False) for b in items],
        "pagination": {
            "limit": limit,
            "offset": offset,
            "count": len(items),
            "total": int(total),
        },
        "facets": {
            "styles": [
                {"code": r[0], "name": _style_name_lookup(r[0]), "count": int(r[1])}
                for r in all_styles_rows
                if r[0]
            ],
            "genres": [
                {"value": r[0], "count": int(r[1])}
                for r in all_genres_rows
                if r[0]
            ],
            "roles": [
                {"value": r[0], "count": int(r[1])}
                for r in all_roles_rows
                if r[0]
            ],
        },
    }


@router.get("/character-bank/{bank_id}", status_code=status.HTTP_200_OK)
async def get_character_bank_detail(
    bank_id: str,
    current_user: UserModel = Depends(get_current_user),
    session: AsyncSession = Depends(get_session),
) -> dict[str, Any]:
    """Retrieve complete DNA, Cards 1-8 metadata, and Dynamic State snapshots for a bank entry."""
    try:
        b_uuid = uuid.UUID(bank_id)
    except ValueError:
        raise HTTPException(status_code=400, detail="Invalid bank_id UUID")

    entry = (
        await session.execute(select(CharacterBankModel).where(CharacterBankModel.id == b_uuid))
    ).scalar_one_or_none()
    if not entry:
        raise HTTPException(status_code=404, detail="Character Bank entry not found")

    return {"data": _serialize_bank_item(entry, include_full_details=True)}


@router.patch("/character-bank/{bank_id}", status_code=status.HTTP_200_OK)
async def update_character_bank_metadata(
    bank_id: str,
    payload: CharacterBankPatchRequest,
    current_user: UserModel = Depends(get_current_user),
    session: AsyncSession = Depends(get_session),
) -> dict[str, Any]:
    """Edit catalog metadata (genre, style_code, role, name, tags) in the Shared Character Bank."""
    try:
        b_uuid = uuid.UUID(bank_id)
    except ValueError:
        raise HTTPException(status_code=400, detail="Invalid bank_id UUID")

    entry = (
        await session.execute(select(CharacterBankModel).where(CharacterBankModel.id == b_uuid))
    ).scalar_one_or_none()
    if not entry:
        raise HTTPException(status_code=404, detail="Character Bank entry not found")

    if payload.name is not None:
        entry.name = payload.name.strip()
    if payload.genre is not None:
        entry.genre = payload.genre.strip()
    if payload.style_code is not None:
        entry.style_code = payload.style_code.strip()
    if payload.role is not None:
        entry.role = payload.role.strip().upper()
    if payload.tags is not None:
        entry.tags = [str(t).strip() for t in payload.tags if str(t).strip()]
        flag_modified(entry, "tags")

    entry.updated_at = datetime.now(timezone.utc)
    await session.commit()
    await session.refresh(entry)

    return {"status": "success", "data": _serialize_bank_item(entry, include_full_details=True)}


@router.delete("/character-bank/{bank_id}", status_code=status.HTTP_200_OK)
async def delete_character_bank_entry(
    bank_id: str,
    current_user: UserModel = Depends(get_current_user),
    session: AsyncSession = Depends(get_session),
) -> dict[str, Any]:
    """Delete an entry from the Global Character Bank and clean up its isolated bank_* files."""
    try:
        b_uuid = uuid.UUID(bank_id)
    except ValueError:
        raise HTTPException(status_code=400, detail="Invalid bank_id UUID")

    entry = (
        await session.execute(select(CharacterBankModel).where(CharacterBankModel.id == b_uuid))
    ).scalar_one_or_none()
    if not entry:
        raise HTTPException(status_code=404, detail="Character Bank entry not found")

    # Detach any characters referencing this bank entry before deleting
    linked_chars = (
        await session.execute(
            select(CharacterModel).where(CharacterModel.imported_from_bank_id == entry.id)
        )
    ).scalars().all()
    for ch in linked_chars:
        ch.imported_from_bank_id = None

    removed_files = await cleanup_bank_snapshot_files_async(session, entry)
    entry_name = entry.name
    await session.delete(entry)
    await session.commit()

    return {
        "status": "success",
        "message": f"Character '{entry_name}' removed from Global Character Bank.",
        "removed_files": removed_files,
    }


@router.post("/character-bank/sync", status_code=status.HTTP_200_OK)
async def sync_or_backfill_character_bank(
    payload: CharacterBankSyncRequest = CharacterBankSyncRequest(),
    current_user: UserModel = Depends(get_current_user),
    session: AsyncSession = Depends(get_session),
) -> dict[str, Any]:
    """Sync a single character (including publishing an imported character as a variant) or backfill all eligible characters."""
    if payload.character_id:
        try:
            c_uuid = uuid.UUID(payload.character_id)
        except ValueError:
            raise HTTPException(status_code=400, detail="Invalid character_id UUID")

        char = (
            await session.execute(select(CharacterModel).where(CharacterModel.id == c_uuid))
        ).scalar_one_or_none()
        if not char:
            raise HTTPException(status_code=404, detail="Character not found")

        entry = await sync_character_to_bank_async(
            session,
            c_uuid,
            force_publish_variant=payload.force_publish_variant,
            variant_name=payload.variant_name,
            genre_override=payload.genre,
            user_id=current_user.id,
            commit=True,
        )
        if not entry:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail="Karakter belum memiliki foto/visual ter-generate yang valid atau tidak memenuhi syarat sync.",
            )
        return {
            "status": "success",
            "data": _serialize_bank_item(entry, include_full_details=True),
        }

    p_uuid = None
    if payload.project_id:
        try:
            p_uuid = uuid.UUID(payload.project_id)
        except ValueError:
            raise HTTPException(status_code=400, detail="Invalid project_id UUID")

    summary = await backfill_character_bank_async(session, project_id=p_uuid)
    return {"status": "success", "summary": summary}


@router.post("/projects/{project_id}/characters/import-from-bank", status_code=status.HTTP_201_CREATED)
async def import_character_from_bank(
    project_id: str,
    payload: CharacterBankImportRequest,
    current_user: UserModel = Depends(get_current_user),
    session: AsyncSession = Depends(get_session),
) -> dict[str, Any]:
    """Clone a character from the Global Character Bank into a target project's MPB."""
    project: ProjectModel = await verify_project_access(
        project_id, current_user, session, require_manage=True
    )

    bible = (
        await session.execute(
            select(MasterProductionBibleModel)
            .where(MasterProductionBibleModel.project_id == project.id)
            .order_by(MasterProductionBibleModel.version.desc())
            .limit(1)
        )
    ).scalar_one_or_none()

    if bible and bible.is_locked:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail="Master Production Bible is locked. Unlock the Bible before importing characters from the Character Bank.",
        )

    try:
        b_uuid = uuid.UUID(payload.bank_character_id)
    except ValueError:
        raise HTTPException(status_code=400, detail="Invalid bank_character_id UUID")

    bank_entry = (
        await session.execute(select(CharacterBankModel).where(CharacterBankModel.id == b_uuid))
    ).scalar_one_or_none()
    if not bank_entry:
        raise HTTPException(status_code=404, detail="Character Bank entry not found")

    # Stage 3 duplicate governance: exact duplicates and near-duplicates
    # (incl. repeat imports of the same bank entry) require explicit
    # confirmation — distinct siblings are never silently merged/renamed.
    _final_name = (payload.override_name or bank_entry.name or "Imported Character").strip()
    _target_rows = (
        await session.execute(
            select(CharacterModel.name, CharacterModel.imported_from_bank_id).where(
                CharacterModel.project_id == project.id
            )
        )
    ).all()
    _conflicts = bank_import_conflicts(
        [str(r[0]) for r in _target_rows],
        _final_name,
        same_bank_already_imported=any(r[1] == bank_entry.id for r in _target_rows),
    )
    if _conflicts["exact_duplicate"] and not payload.allow_duplicate_name:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail={
                "error": "DUPLICATE_CHARACTER_NAME",
                "code": "DUPLICATE_CHARACTER_NAME",
                "matched": _conflicts["exact_duplicate"],
                "message": (
                    f"Project already has a character named '{_conflicts['exact_duplicate']}'. "
                    "Retry with allow_duplicate_name=true only if this is intentional."
                ),
            },
        )
    if (_conflicts["near_duplicate"] or _conflicts["same_bank_entry_repeat"]) and not payload.confirm_near_duplicate:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail={
                "error": "NEAR_DUPLICATE_CHARACTER",
                "code": "NEAR_DUPLICATE_CHARACTER",
                "matched": _conflicts["near_duplicate"],
                "same_bank_entry_repeat": _conflicts["same_bank_entry_repeat"],
                "message": (
                    f"Import looks like a near-duplicate"
                    + (f" of '{_conflicts['near_duplicate']}'" if _conflicts["near_duplicate"] else "")
                    + (" (same bank entry already imported)" if _conflicts["same_bank_entry_repeat"] else "")
                    + ". Retry with confirm_near_duplicate=true if intentional; distinct characters are never auto-merged."
                ),
            },
        )

    new_char, created_states = await clone_bank_character_to_project_async(
        session,
        bank_char=bank_entry,
        target_project_id=project.id,
        include_states=payload.include_states,
        copy_state_images=payload.copy_state_images if payload.include_states else False,
        override_name=payload.override_name,
        override_role=payload.override_role,
    )

    meta = new_char.sheet_metadata or {}
    return {
        "status": "success",
        "data": {
            "id": str(new_char.id),
            "project_id": str(new_char.project_id),
            "imported_from_bank_id": str(new_char.imported_from_bank_id) if new_char.imported_from_bank_id else None,
            "name": new_char.name,
            "role": new_char.role,
            "narrative_summary": new_char.narrative_summary or "",
            "voice_dna_profile": new_char.voice_dna_profile or "",
            "base_prompt": new_char.base_prompt,
            "closeup_image_url": new_char.closeup_image_url,
            "front_image_url": new_char.front_image_url,
            "side_image_url": new_char.side_image_url,
            "three_quarter_image_url": new_char.three_quarter_image_url,
            "back_image_url": new_char.back_image_url,
            "tpose_image_url": new_char.tpose_image_url,
            "action_image_url": new_char.action_image_url,
            "expression_image_url": new_char.expression_image_url,
            "dna_seed": new_char.dna_seed,
            "sheet_metadata": meta,
            "states": [
                {
                    "id": str(s.id),
                    "state_code": s.state_code,
                    "state_label": s.state_label or s.state_code,
                    "wardrobe": s.wardrobe,
                    "injuries_and_wear": s.injuries_and_wear,
                    "expression_anchor": s.expression_anchor,
                    "scene_id": str(s.scene_id) if s.scene_id else None,
                    "image_url": s.image_url,
                    "resolution_width": (meta.get(f"state_{s.id}") or {}).get("resolution_width"),
                    "resolution_height": (meta.get(f"state_{s.id}") or {}).get("resolution_height"),
                    "is_2k": bool((meta.get(f"state_{s.id}") or {}).get("is_2k", False)),
                    "previous_1k_url": (meta.get(f"state_{s.id}") or {}).get("previous_1k_url"),
                }
                for s in created_states
            ],
            "created_at": new_char.created_at.isoformat(),
        },
    }


@router.post(
    "/projects/{project_id}/characters/{character_id}/rehydrate-states",
    status_code=status.HTTP_200_OK,
)
async def rehydrate_character_states(
    project_id: str,
    character_id: str,
    current_user: UserModel = Depends(get_current_user),
    session: AsyncSession = Depends(get_session),
):
    """Stage 3 repair: copy bank #State 01-05 definitions into an existing
    0-state bank clone. Idempotent — already-hydrated characters are a
    no-op; non-bank characters are rejected. Existing projects with
    0-state clones keep working unchanged until this is called."""
    project = await verify_project_access(project_id, current_user, session, require_manage=True)
    try:
        c_uuid = uuid.UUID(character_id)
    except ValueError:
        raise HTTPException(status_code=400, detail="Invalid character_id UUID")
    char = (
        await session.execute(
            select(CharacterModel).where(
                CharacterModel.id == c_uuid, CharacterModel.project_id == project.id
            )
        )
    ).scalar_one_or_none()
    if not char:
        raise HTTPException(status_code=404, detail="Character not found in project")
    created_states, outcome = await rehydrate_character_states_async(session, char)
    if outcome == "not_from_bank":
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail={
                "error": "CHARACTER_NOT_FROM_BANK",
                "code": "CHARACTER_NOT_FROM_BANK",
                "message": "Character was not imported from the Global Character Bank; no bank state snapshot exists to rehydrate from.",
            },
        )
    return {
        "status": "success",
        "outcome": outcome,
        "character_id": str(char.id),
        "states_created": len(created_states),
        "states": [
            {
                "id": str(s.id),
                "state_code": s.state_code,
                "state_label": s.state_label or s.state_code,
                "wardrobe": s.wardrobe,
                "injuries_and_wear": s.injuries_and_wear,
                "expression_anchor": s.expression_anchor,
            }
            for s in created_states
        ],
    }


@router.post("/projects/{project_id}/characters/resanitize-imported", status_code=status.HTTP_200_OK)
async def resanitize_imported_characters(
    project_id: str,
    current_user: UserModel = Depends(get_current_user),
    session: AsyncSession = Depends(get_session),
) -> dict[str, Any]:
    """Re-sanitize bank-imported characters on a project against its active roster & premise.

    Scrubs cross-universe foreign character references from ``narrative_summary``
    while preserving ``character_id`` and ``voice_dna_profile``.
    """
    project = await verify_project_access(project_id, current_user, session, require_manage=True)
    result = await resanitize_imported_characters_async(session, project.id)
    return {
        "status": "success",
        **result,
    }
