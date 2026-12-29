"""Global Character Bank synchronization, isolated asset snapshot copy, and cloning service."""

from __future__ import annotations

import copy
from datetime import datetime, timezone
import hashlib
import json
import os
import re
from pathlib import Path
import shutil
import sqlite3
from typing import Any
import uuid

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm.attributes import flag_modified
import structlog

from backend.app.core.config import get_settings
from backend.app.domain.canon_sanitizer import (
    collect_foreign_character_references,
    collect_project_lore_terms,
    ensure_sentence_casing,
    scrub_foreign_lore_text,
)
from backend.app.infrastructure.database.models.character import (
    CharacterModel,
    CharacterStateModel,
)
from backend.app.infrastructure.database.models.character_bank import CharacterBankModel
from backend.app.infrastructure.database.models.project import (
    MasterProductionBibleModel,
    ProjectModel,
)
from backend.app.infrastructure.database.models.story import SceneModel
from backend.app.infrastructure.reference_paths import resolve_url_to_local_path

logger = structlog.get_logger(__name__)

CARD_SLOT_COLS: tuple[tuple[str, str], ...] = (
    ("closeup", "closeup_image_url"),
    ("expression", "expression_image_url"),
    ("front", "front_image_url"),
    ("side", "side_image_url"),
    ("three_quarter", "three_quarter_image_url"),
    ("back", "back_image_url"),
    ("tpose", "tpose_image_url"),
    ("action", "action_image_url"),
)

LEGACY_PROJECT_DEFAULT_GENRES: dict[str, str] = {
    "wandering: the last awakening": "Epic Fantasy",
    "rain protocol: zero hour": "Sci-Fi / Cyberpunk",
}


def _parse_json_dict(raw: Any) -> dict[str, Any]:
    if isinstance(raw, dict):
        return copy.deepcopy(raw)
    if isinstance(raw, str) and raw.strip():
        try:
            parsed = json.loads(raw)
            if isinstance(parsed, dict):
                return parsed
        except Exception:
            pass
    return {}


def _resolve_genre_from_project(
    project_title: str | None,
    style_code: str | None,
    settings_dict: dict[str, Any] | None,
) -> str:
    """Resolve project genre with explicit settings priority and legacy project defaults."""
    s = settings_dict if isinstance(settings_dict, dict) else {}
    for key in ("genre", "tone", "category"):
        val = s.get(key)
        if isinstance(val, str) and val.strip() and val.strip().lower() not in ("cinematic film", "general", "none"):
            return val.strip()[:64]

    title_norm = (project_title or "").strip().lower()
    if title_norm in LEGACY_PROJECT_DEFAULT_GENRES:
        return LEGACY_PROJECT_DEFAULT_GENRES[title_norm]

    return "Uncategorized"


def _compute_file_sha256(path: Path) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for chunk in iter(lambda: f.read(65536), b""):
            h.update(chunk)
    return h.hexdigest()


def _get_preview_dir() -> Path:
    settings = get_settings()
    p = settings.effective_preview_storage_path
    p.mkdir(parents=True, exist_ok=True)
    return p


def _copy_url_to_isolated_preview(
    source_url: str | None,
    *,
    dest_prefix: str,
    existing_dest_url: str | None = None,
    existing_sha256: str | None = None,
) -> tuple[str | None, str | None]:
    """Copy a character/state image URL into an isolated preview file in effective_preview_storage_path.

    Returns (new_url, sha256_hex). Reuses existing_dest_url if existing_sha256 matches and file exists.
    Returns (None, None) if source_url cannot be resolved to a non-empty file on disk.
    """
    if not source_url or not isinstance(source_url, str):
        return None, None

    local_src_str = resolve_url_to_local_path(source_url)
    if not local_src_str:
        return None, None
    local_src = Path(local_src_str)
    if not local_src.is_file() or local_src.stat().st_size <= 0:
        return None, None

    src_sha = _compute_file_sha256(local_src)

    # Reuse existing isolated bank/clone file when content hash is identical and file exists
    if existing_dest_url and existing_sha256 and existing_sha256 == src_sha:
        existing_local = resolve_url_to_local_path(existing_dest_url)
        if existing_local and Path(existing_local).is_file() and Path(existing_local).stat().st_size > 0:
            return existing_dest_url.split("?")[0].strip(), src_sha

    preview_dir = _get_preview_dir()
    ext = local_src.suffix.lower() or ".png"
    if ext not in (".png", ".jpg", ".jpeg", ".webp"):
        ext = ".png"
    dest_name = f"{dest_prefix}_{src_sha[:8]}_{uuid.uuid4().hex[:6]}{ext}"
    dest_path = preview_dir / dest_name
    shutil.copyfile(local_src, dest_path)

    return f"/api/v1/assets/previews/{dest_name}", src_sha


def _pick_primary_preview_url(slot_urls: dict[str, str | None], states_snap: list[dict[str, Any]]) -> str | None:
    for slot_key in ("closeup", "front", "expression", "three_quarter", "side", "action", "tpose", "back"):
        if slot_urls.get(slot_key):
            return slot_urls[slot_key]
    for st in states_snap:
        if st.get("image_url"):
            return st["image_url"]
    return None


def _character_has_any_valid_visual(
    slot_urls_raw: dict[str, str | None],
    states_raw: list[dict[str, Any]],
) -> bool:
    for url in slot_urls_raw.values():
        if url and resolve_url_to_local_path(url):
            return True
    for st in states_raw:
        url = st.get("image_url")
        if url and resolve_url_to_local_path(url):
            return True
    return False


def _build_bank_snapshot_payload(
    *,
    bank_id: uuid.UUID,
    char_dict: dict[str, Any],
    states_list: list[dict[str, Any]],
    style_code: str,
    genre: str,
    existing_bank_genre: str | None = None,
    existing_bank_slot_urls: dict[str, str | None] | None = None,
    existing_bank_meta: dict[str, Any] | None = None,
    existing_states_snap: list[dict[str, Any]] | None = None,
) -> dict[str, Any] | None:
    """Build normalized CharacterBankModel fields with isolated bank_* image snapshots.

    Returns None if the character has no valid visual files on disk.
    """
    raw_slots = {slot: char_dict.get(col) for slot, col in CARD_SLOT_COLS}
    if not _character_has_any_valid_visual(raw_slots, states_list):
        return None

    bank_prefix = f"bank_{str(bank_id)[:8]}"
    prev_slot_urls = existing_bank_slot_urls or {}
    prev_meta = existing_bank_meta or {}
    char_meta = _parse_json_dict(char_dict.get("sheet_metadata"))

    new_slot_urls: dict[str, str | None] = {}
    new_meta: dict[str, Any] = copy.deepcopy(char_meta)

    for slot, _ in CARD_SLOT_COLS:
        raw_url = raw_slots.get(slot)
        prev_slot_meta = prev_meta.get(slot) if isinstance(prev_meta.get(slot), dict) else {}
        copied_url, sha = _copy_url_to_isolated_preview(
            raw_url,
            dest_prefix=f"{bank_prefix}_{slot}",
            existing_dest_url=prev_slot_urls.get(slot),
            existing_sha256=prev_slot_meta.get("bank_sha256"),
        )
        new_slot_urls[slot] = copied_url
        if copied_url:
            entry = dict(new_meta.get(slot) or {}) if isinstance(new_meta.get(slot), dict) else {}
            entry["image_url"] = copied_url
            entry["bank_sha256"] = sha
            entry["source_origin_url"] = raw_url
            prev_1k_raw = entry.get("previous_1k_url")
            if prev_1k_raw:
                copied_1k, sha_1k = _copy_url_to_isolated_preview(
                    prev_1k_raw,
                    dest_prefix=f"{bank_prefix}_{slot}_1k",
                    existing_dest_url=prev_slot_meta.get("previous_1k_url"),
                    existing_sha256=prev_slot_meta.get("bank_1k_sha256"),
                )
                if copied_1k:
                    entry["previous_1k_url"] = copied_1k
                    entry["bank_1k_sha256"] = sha_1k
            new_meta[slot] = entry
        elif slot in new_meta and isinstance(new_meta[slot], dict):
            new_meta.pop(slot, None)

    prev_states_by_code = {
        str(s.get("state_code") or "").upper(): s
        for s in (existing_states_snap or [])
        if isinstance(s, dict)
    }

    new_states_snap: list[dict[str, Any]] = []
    state_visual_count = 0
    for st in states_list:
        st_code = str(st.get("state_code") or "#State 01")
        st_slug = st_code.lower().replace("#", "").replace(" ", "_")
        st_id_str = str(st.get("id") or "")
        st_meta_key = f"state_{st_id_str}" if st_id_str else ""
        st_char_meta = dict(char_meta.get(st_meta_key) or {}) if (st_meta_key and isinstance(char_meta.get(st_meta_key), dict)) else {}

        prev_st = prev_states_by_code.get(st_code.upper(), {})
        raw_st_url = st.get("image_url")
        copied_st_url, st_sha = _copy_url_to_isolated_preview(
            raw_st_url,
            dest_prefix=f"{bank_prefix}_state_{st_slug}",
            existing_dest_url=prev_st.get("image_url"),
            existing_sha256=prev_st.get("bank_sha256"),
        )
        if copied_st_url:
            state_visual_count += 1

        copied_st_1k = None
        sha_st_1k = None
        if st_char_meta.get("previous_1k_url"):
            copied_st_1k, sha_st_1k = _copy_url_to_isolated_preview(
                st_char_meta.get("previous_1k_url"),
                dest_prefix=f"{bank_prefix}_state_{st_slug}_1k",
                existing_dest_url=prev_st.get("previous_1k_url"),
                existing_sha256=prev_st.get("bank_1k_sha256"),
            )

        snap_item: dict[str, Any] = {
            "state_code": st_code,
            "state_label": st.get("state_label") or st_code,
            "wardrobe": st.get("wardrobe") or "",
            "injuries_and_wear": st.get("injuries_and_wear") or "",
            "expression_anchor": st.get("expression_anchor") or "",
            "image_url": copied_st_url,
            "bank_sha256": st_sha,
            "resolution_width": st_char_meta.get("resolution_width") or st_char_meta.get("width"),
            "resolution_height": st_char_meta.get("resolution_height") or st_char_meta.get("height"),
            "is_2k": bool(st_char_meta.get("is_2k", False)),
            "previous_1k_url": copied_st_1k,
            "bank_1k_sha256": sha_st_1k,
        }
        new_states_snap.append(snap_item)
        if st_meta_key:
            new_meta.pop(st_meta_key, None)

    visual_card_count = sum(1 for v in new_slot_urls.values() if v)
    primary_preview_url = _pick_primary_preview_url(new_slot_urls, new_states_snap)

    # Preserve manually curated non-empty genre on existing bank entries if project genre is Uncategorized
    final_genre = genre
    if existing_bank_genre and existing_bank_genre.strip() and existing_bank_genre.strip().lower() != "uncategorized":
        if not genre or genre.strip().lower() == "uncategorized":
            final_genre = existing_bank_genre

    return {
        "style_code": (style_code or "#Style 01").strip(),
        "genre": (final_genre or "Uncategorized").strip()[:64],
        "role": (char_dict.get("role") or "PROTAGONIST").strip().upper()[:64],
        "name": (char_dict.get("name") or "Unnamed Character").strip()[:128],
        "base_prompt": char_dict.get("base_prompt") or "",
        "narrative_summary": char_dict.get("narrative_summary"),
        "voice_dna_profile": char_dict.get("voice_dna_profile"),
        "dna_seed": char_dict.get("dna_seed"),
        "primary_preview_url": primary_preview_url,
        "slot_urls": new_slot_urls,
        "sheet_metadata": new_meta,
        "sheet_overrides": _parse_json_dict(char_dict.get("sheet_overrides")),
        "states_snapshot": new_states_snap,
        "visual_card_count": visual_card_count,
        "state_count": len(new_states_snap),
        "state_visual_count": state_visual_count,
    }


def _extract_existing_bank_slot_urls(bank: CharacterBankModel | None) -> dict[str, str | None]:
    if not bank:
        return {}
    return {slot: getattr(bank, col, None) for slot, col in CARD_SLOT_COLS}


async def sync_character_to_bank_async(
    session: AsyncSession,
    character_id: uuid.UUID | str,
    *,
    force_publish_variant: bool = False,
    variant_name: str | None = None,
    genre_override: str | None = None,
    user_id: uuid.UUID | None = None,
    commit: bool = False,
) -> CharacterBankModel | None:
    """Upsert a character with visual assets into the global character_bank table.

    Characters imported from the bank (`imported_from_bank_id != None`) are skipped during
    automatic sync unless `force_publish_variant=True`.
    """
    c_uuid = character_id if isinstance(character_id, uuid.UUID) else uuid.UUID(str(character_id))
    char = (await session.execute(select(CharacterModel).where(CharacterModel.id == c_uuid))).scalar_one_or_none()
    if not char:
        return None

    if char.imported_from_bank_id is not None and not force_publish_variant:
        return None

    proj = (await session.execute(select(ProjectModel).where(ProjectModel.id == char.project_id))).scalar_one_or_none()
    mpb = (
        await session.execute(
            select(MasterProductionBibleModel)
            .where(MasterProductionBibleModel.project_id == char.project_id)
            .order_by(MasterProductionBibleModel.version.desc())
            .limit(1)
        )
    ).scalar_one_or_none()

    states = list(
        (
            await session.execute(
                select(CharacterStateModel)
                .where(CharacterStateModel.character_id == char.id)
                .order_by(CharacterStateModel.state_code.asc())
            )
        ).scalars().all()
    )

    mpb_styles = mpb.style_parameters if (mpb and isinstance(mpb.style_parameters, dict)) else {}
    style_code = mpb_styles.get("master_style_code") or (proj.target_style_code if proj else None) or "#Style 01"
    proj_settings = proj.settings if (proj and isinstance(proj.settings, dict)) else {}
    genre = (
        genre_override.strip()
        if isinstance(genre_override, str) and genre_override.strip()
        else _resolve_genre_from_project(proj.title if proj else None, style_code, proj_settings)
    )

    existing = (
        await session.execute(
            select(CharacterBankModel).where(CharacterBankModel.source_character_id == char.id)
        )
    ).scalar_one_or_none()

    bank_id = existing.id if existing else uuid.uuid4()
    char_dict = {
        "name": variant_name.strip() if (variant_name and variant_name.strip()) else char.name,
        "role": char.role,
        "base_prompt": char.base_prompt,
        "narrative_summary": char.narrative_summary,
        "voice_dna_profile": char.voice_dna_profile,
        "dna_seed": char.dna_seed,
        "sheet_metadata": char.sheet_metadata,
        "sheet_overrides": char.sheet_overrides,
        **{col: getattr(char, col, None) for _, col in CARD_SLOT_COLS},
    }
    states_list = [
        {
            "id": str(st.id),
            "state_code": st.state_code,
            "state_label": st.state_label,
            "wardrobe": st.wardrobe,
            "injuries_and_wear": st.injuries_and_wear,
            "expression_anchor": st.expression_anchor,
            "image_url": st.image_url,
        }
        for st in states
    ]

    snapshot = _build_bank_snapshot_payload(
        bank_id=bank_id,
        char_dict=char_dict,
        states_list=states_list,
        style_code=style_code,
        genre=genre,
        existing_bank_genre=existing.genre if existing else None,
        existing_bank_slot_urls=_extract_existing_bank_slot_urls(existing),
        existing_bank_meta=existing.sheet_metadata if existing else None,
        existing_states_snap=existing.states_snapshot if existing else None,
    )
    if snapshot is None:
        return None

    now = datetime.now(timezone.utc)
    if existing is None:
        existing = CharacterBankModel(
            id=bank_id,
            source_project_id=char.project_id,
            source_character_id=char.id,
            source_project_title=proj.title if proj else None,
            created_by_user_id=user_id or (proj.owner_id if proj else None),
            tags=[],
            created_at=now,
            updated_at=now,
        )
        session.add(existing)
    else:
        existing.source_project_id = char.project_id
        if proj and proj.title:
            existing.source_project_title = proj.title
        existing.updated_at = now

    existing.style_code = snapshot["style_code"]
    existing.genre = snapshot["genre"]
    existing.role = snapshot["role"]
    existing.name = snapshot["name"]
    existing.base_prompt = snapshot["base_prompt"]
    existing.narrative_summary = snapshot["narrative_summary"]
    existing.voice_dna_profile = snapshot["voice_dna_profile"]
    existing.dna_seed = snapshot["dna_seed"]
    existing.primary_preview_url = snapshot["primary_preview_url"]
    for slot, col in CARD_SLOT_COLS:
        setattr(existing, col, snapshot["slot_urls"].get(slot))
    existing.sheet_metadata = snapshot["sheet_metadata"]
    existing.sheet_overrides = snapshot["sheet_overrides"]
    existing.states_snapshot = snapshot["states_snapshot"]
    existing.visual_card_count = snapshot["visual_card_count"]
    existing.state_count = snapshot["state_count"]
    existing.state_visual_count = snapshot["state_visual_count"]

    flag_modified(existing, "sheet_metadata")
    flag_modified(existing, "sheet_overrides")
    flag_modified(existing, "states_snapshot")

    if commit:
        await session.commit()
        await session.refresh(existing)
    else:
        await session.flush()

    return existing


def sync_character_to_bank_sqlite(
    conn: sqlite3.Connection,
    character_id: str,
    *,
    force_publish_variant: bool = False,
) -> str | None:
    """Synchronous sqlite3 Character Bank upsert used by flow_image_worker and CLI backfill."""
    tbl_check = conn.execute(
        "SELECT 1 FROM sqlite_master WHERE type='table' AND name='character_bank'"
    ).fetchone()
    if not tbl_check:
        return None

    char_cols = {c[1] for c in conn.execute("PRAGMA table_info(characters)").fetchall()}
    has_imported_col = "imported_from_bank_id" in char_cols
    select_imported = ", imported_from_bank_id" if has_imported_col else ""

    row = conn.execute(
        f"""
        SELECT id, project_id, name, role, base_prompt,
               closeup_image_url, front_image_url, side_image_url, three_quarter_image_url,
               back_image_url, tpose_image_url, action_image_url, expression_image_url,
               dna_seed, narrative_summary, voice_dna_profile, sheet_metadata, sheet_overrides
               {select_imported}
        FROM characters
        WHERE id = ?
        """,
        (str(character_id),),
    ).fetchone()
    if not row:
        return None

    imported_from_bank_id = row[18] if has_imported_col else None
    if imported_from_bank_id and not force_publish_variant:
        return None

    project_id = str(row[1])
    proj_row = conn.execute(
        "SELECT title, target_style_code, owner_id, settings FROM projects WHERE id = ?",
        (project_id,),
    ).fetchone()
    proj_title = proj_row[0] if proj_row else None
    proj_style = proj_row[1] if proj_row else "#Style 01"
    proj_owner = proj_row[2] if proj_row else None
    proj_settings = _parse_json_dict(proj_row[3] if proj_row else None)

    mpb_row = conn.execute(
        """
        SELECT style_parameters FROM master_production_bibles
        WHERE project_id = ? ORDER BY version DESC LIMIT 1
        """,
        (project_id,),
    ).fetchone()
    mpb_styles = _parse_json_dict(mpb_row[0] if mpb_row else None)
    style_code = mpb_styles.get("master_style_code") or proj_style or "#Style 01"
    genre = _resolve_genre_from_project(proj_title, style_code, proj_settings)

    st_rows = conn.execute(
        """
        SELECT id, state_code, state_label, wardrobe, injuries_and_wear, expression_anchor, image_url
        FROM character_states
        WHERE character_id = ?
        ORDER BY state_code ASC
        """,
        (str(character_id),),
    ).fetchall()
    states_list = [
        {
            "id": str(st[0]),
            "state_code": st[1],
            "state_label": st[2],
            "wardrobe": st[3],
            "injuries_and_wear": st[4],
            "expression_anchor": st[5],
            "image_url": st[6],
        }
        for st in st_rows
    ]

    existing_row = conn.execute(
        """
        SELECT id, genre, closeup_image_url, expression_image_url, front_image_url, side_image_url,
               three_quarter_image_url, back_image_url, tpose_image_url, action_image_url,
               sheet_metadata, states_snapshot
        FROM character_bank
        WHERE source_character_id = ?
        """,
        (str(character_id),),
    ).fetchone()

    bank_id = uuid.UUID(str(existing_row[0])) if existing_row else uuid.uuid4()
    existing_slot_urls = (
        {
            "closeup": existing_row[2],
            "expression": existing_row[3],
            "front": existing_row[4],
            "side": existing_row[5],
            "three_quarter": existing_row[6],
            "back": existing_row[7],
            "tpose": existing_row[8],
            "action": existing_row[9],
        }
        if existing_row
        else {}
    )
    existing_meta = _parse_json_dict(existing_row[10]) if existing_row else {}
    existing_states_raw = existing_row[11] if existing_row else []
    if isinstance(existing_states_raw, str):
        try:
            existing_states_snap = json.loads(existing_states_raw)
        except Exception:
            existing_states_snap = []
    else:
        existing_states_snap = existing_states_raw or []

    char_dict = {
        "name": row[2],
        "role": row[3],
        "base_prompt": row[4],
        "closeup_image_url": row[5],
        "front_image_url": row[6],
        "side_image_url": row[7],
        "three_quarter_image_url": row[8],
        "back_image_url": row[9],
        "tpose_image_url": row[10],
        "action_image_url": row[11],
        "expression_image_url": row[12],
        "dna_seed": row[13],
        "narrative_summary": row[14],
        "voice_dna_profile": row[15],
        "sheet_metadata": row[16],
        "sheet_overrides": row[17],
    }

    snapshot = _build_bank_snapshot_payload(
        bank_id=bank_id,
        char_dict=char_dict,
        states_list=states_list,
        style_code=style_code,
        genre=genre,
        existing_bank_genre=existing_row[1] if existing_row else None,
        existing_bank_slot_urls=existing_slot_urls,
        existing_bank_meta=existing_meta,
        existing_states_snap=existing_states_snap,
    )
    if snapshot is None:
        return None

    now_iso = datetime.now(timezone.utc).isoformat()
    slot_urls = snapshot["slot_urls"]
    if existing_row is None:
        conn.execute(
            """
            INSERT INTO character_bank (
                id, source_project_id, source_character_id, source_project_title, created_by_user_id,
                style_code, genre, role, tags,
                name, base_prompt, narrative_summary, voice_dna_profile, dna_seed,
                primary_preview_url, closeup_image_url, front_image_url, side_image_url,
                three_quarter_image_url, back_image_url, tpose_image_url, action_image_url, expression_image_url,
                sheet_metadata, sheet_overrides, states_snapshot,
                visual_card_count, state_count, state_visual_count,
                created_at, updated_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, '[]', ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                str(bank_id),
                project_id,
                str(character_id),
                proj_title,
                proj_owner,
                snapshot["style_code"],
                snapshot["genre"],
                snapshot["role"],
                snapshot["name"],
                snapshot["base_prompt"],
                snapshot["narrative_summary"],
                snapshot["voice_dna_profile"],
                snapshot["dna_seed"],
                snapshot["primary_preview_url"],
                slot_urls.get("closeup"),
                slot_urls.get("front"),
                slot_urls.get("side"),
                slot_urls.get("three_quarter"),
                slot_urls.get("back"),
                slot_urls.get("tpose"),
                slot_urls.get("action"),
                slot_urls.get("expression"),
                json.dumps(snapshot["sheet_metadata"]),
                json.dumps(snapshot["sheet_overrides"]),
                json.dumps(snapshot["states_snapshot"]),
                snapshot["visual_card_count"],
                snapshot["state_count"],
                snapshot["state_visual_count"],
                now_iso,
                now_iso,
            ),
        )
    else:
        conn.execute(
            """
            UPDATE character_bank SET
                source_project_id = ?, source_project_title = COALESCE(?, source_project_title),
                style_code = ?, genre = ?, role = ?,
                name = ?, base_prompt = ?, narrative_summary = ?, voice_dna_profile = ?, dna_seed = ?,
                primary_preview_url = ?, closeup_image_url = ?, front_image_url = ?, side_image_url = ?,
                three_quarter_image_url = ?, back_image_url = ?, tpose_image_url = ?, action_image_url = ?, expression_image_url = ?,
                sheet_metadata = ?, sheet_overrides = ?, states_snapshot = ?,
                visual_card_count = ?, state_count = ?, state_visual_count = ?,
                updated_at = ?
            WHERE id = ?
            """,
            (
                project_id,
                proj_title,
                snapshot["style_code"],
                snapshot["genre"],
                snapshot["role"],
                snapshot["name"],
                snapshot["base_prompt"],
                snapshot["narrative_summary"],
                snapshot["voice_dna_profile"],
                snapshot["dna_seed"],
                snapshot["primary_preview_url"],
                slot_urls.get("closeup"),
                slot_urls.get("front"),
                slot_urls.get("side"),
                slot_urls.get("three_quarter"),
                slot_urls.get("back"),
                slot_urls.get("tpose"),
                slot_urls.get("action"),
                slot_urls.get("expression"),
                json.dumps(snapshot["sheet_metadata"]),
                json.dumps(snapshot["sheet_overrides"]),
                json.dumps(snapshot["states_snapshot"]),
                snapshot["visual_card_count"],
                snapshot["state_count"],
                snapshot["state_visual_count"],
                now_iso,
                str(bank_id),
            ),
        )

    return str(bank_id)


async def backfill_character_bank_async(
    session: AsyncSession,
    *,
    project_id: uuid.UUID | None = None,
) -> dict[str, int]:
    """Idempotently sync all eligible characters (with >= 1 valid visual) into character_bank."""
    # Backfill default genre into legacy project settings if missing
    proj_stmt = select(ProjectModel)
    if project_id is not None:
        proj_stmt = proj_stmt.where(ProjectModel.id == project_id)
    projects = list((await session.execute(proj_stmt)).scalars().all())
    for proj in projects:
        title_norm = (proj.title or "").strip().lower()
        default_genre = LEGACY_PROJECT_DEFAULT_GENRES.get(title_norm)
        if default_genre:
            s_dict = dict(proj.settings or {}) if isinstance(proj.settings, dict) else {}
            if not isinstance(s_dict.get("genre"), str) or not s_dict["genre"].strip():
                s_dict["genre"] = default_genre
                proj.settings = s_dict
                flag_modified(proj, "settings")

    stmt = select(CharacterModel).order_by(CharacterModel.created_at.asc())
    if project_id is not None:
        stmt = stmt.where(CharacterModel.project_id == project_id)
    chars = list((await session.execute(stmt)).scalars().all())

    synced = 0
    skipped = 0
    for c in chars:
        res = await sync_character_to_bank_async(session, c.id, commit=False)
        if res is not None:
            synced += 1
        else:
            skipped += 1

    await session.commit()
    return {"total_scanned": len(chars), "synced": synced, "skipped": skipped}



def bank_import_conflicts(
    existing_names: list[str],
    final_name: str,
    *,
    same_bank_already_imported: bool = False,
) -> dict[str, Any]:
    """Duplicate governance for bank imports (Stage 3, guardrail 1).

    Exact (case-folded) duplicates and near-duplicates require explicit
    user confirmation — never a silent merge. Near-duplicate = shared
    ``character_name_key`` or token Jaccard >= 0.5. Distinct siblings
    sharing one surname token (e.g. "Kaelo Thorne-Sun" vs "Dr. Aris
    Thorne", Jaccard 0.25) do NOT conflict; stem variants
    ("Sojourn"/"Sojourner", Jaccard 0.5) DO flag for confirmation but are
    never auto-merged or auto-renamed.
    """
    from backend.app.domain.screenwriter import character_name_key

    fname = str(final_name or "").strip()
    flow = fname.casefold()
    ftoks = set(re.findall(r"[a-z0-9]+", flow))
    fkey = character_name_key(fname)
    exact: str | None = None
    near: str | None = None
    for raw in existing_names or []:
        nm = str(raw or "").strip()
        if not nm:
            continue
        if nm.casefold() == flow:
            exact = nm
            break
        ntoks = set(re.findall(r"[a-z0-9]+", nm.casefold()))
        union = ftoks | ntoks
        jac = (len(ftoks & ntoks) / len(union)) if union else 0.0
        if near is None and (jac >= 0.5 or (fkey and fkey == character_name_key(nm))):
            near = nm
    return {
        "exact_duplicate": exact,
        "near_duplicate": near,
        "same_bank_entry_repeat": bool(same_bank_already_imported),
    }


async def rehydrate_character_states_async(
    session: AsyncSession,
    character: CharacterModel,
) -> tuple[list[CharacterStateModel], str]:
    """Copy bank state definitions into an existing 0-state clone.

    Backward-compatible repair (Stage 3): only fires when the character
    has NO states and carries ``imported_from_bank_id``. Already-hydrated
    characters are a no-op. Returns (created_states, status) where status
    is "created" | "already_hydrated" | "not_from_bank" | "no_snapshot".
    Text definitions only (image_url=None); images remain opt-in via the
    normal upload/generate flows.
    """
    existing = (
        await session.execute(
            select(CharacterStateModel).where(CharacterStateModel.character_id == character.id)
        )
    ).scalars().all()
    if existing:
        return [], "already_hydrated"
    if not character.imported_from_bank_id:
        return [], "not_from_bank"
    bank_char = (
        await session.execute(
            select(CharacterBankModel).where(CharacterBankModel.id == character.imported_from_bank_id)
        )
    ).scalar_one_or_none()
    if not bank_char or not isinstance(bank_char.states_snapshot, list) or not bank_char.states_snapshot:
        return [], "no_snapshot"
    now = datetime.now(timezone.utc)
    created: list[CharacterStateModel] = []
    for st_snap in bank_char.states_snapshot:
        if not isinstance(st_snap, dict):
            continue
        st_code = str(st_snap.get("state_code") or "#State 01")
        st_model = CharacterStateModel(
            id=uuid.uuid4(),
            character_id=character.id,
            scene_id=None,
            state_code=st_code,
            state_label=st_snap.get("state_label") or st_code,
            wardrobe=st_snap.get("wardrobe") or "",
            injuries_and_wear=st_snap.get("injuries_and_wear") or "",
            expression_anchor=st_snap.get("expression_anchor") or "",
            image_url=None,
            created_at=now,
        )
        session.add(st_model)
        created.append(st_model)
    if created:
        await session.commit()
        for st in created:
            await session.refresh(st)
    return created, "created" if created else "no_snapshot"

async def clone_bank_character_to_project_async(
    session: AsyncSession,
    *,
    bank_char: CharacterBankModel,
    target_project_id: uuid.UUID,
    include_states: bool = False,
    copy_state_images: bool = False,
    override_name: str | None = None,
    override_role: str | None = None,
) -> tuple[CharacterModel, list[CharacterStateModel]]:
    """Clone a CharacterBank entry into a target project with isolated copied image assets."""
    now = datetime.now(timezone.utc)
    new_char_id = uuid.uuid4()
    char_prefix = f"char_{str(new_char_id)[:8]}"

    # Ensure unique dna_seed within target project
    existing_seeds = {
        s
        for (s,) in (
            await session.execute(
                select(CharacterModel.dna_seed).where(
                    CharacterModel.project_id == target_project_id,
                    CharacterModel.dna_seed.is_not(None),
                )
            )
        ).all()
    }
    seed_val = bank_char.dna_seed or (
        int(hashlib.sha256(str(new_char_id).encode()).hexdigest()[:8], 16) % 900000 + 100000
    )
    while seed_val in existing_seeds:
        seed_val = (seed_val + 137) % 900000 + 100000

    bank_meta = _parse_json_dict(bank_char.sheet_metadata)
    cloned_meta: dict[str, Any] = copy.deepcopy(bank_meta)
    cloned_slot_urls: dict[str, str | None] = {}

    for slot, col in CARD_SLOT_COLS:
        bank_url = getattr(bank_char, col, None)
        if bank_url:
            copied_url, _ = _copy_url_to_isolated_preview(
                bank_url,
                dest_prefix=f"{char_prefix}_{slot}",
            )
            cloned_slot_urls[slot] = copied_url
            if copied_url:
                entry = dict(cloned_meta.get(slot) or {}) if isinstance(cloned_meta.get(slot), dict) else {}
                entry["image_url"] = copied_url
                entry["imported_from_bank_id"] = str(bank_char.id)
                entry.pop("bank_sha256", None)
                entry.pop("bank_1k_sha256", None)
                if entry.get("previous_1k_url"):
                    copied_1k, _ = _copy_url_to_isolated_preview(
                        entry.get("previous_1k_url"),
                        dest_prefix=f"{char_prefix}_{slot}_1k",
                    )
                    entry["previous_1k_url"] = copied_1k
                cloned_meta[slot] = entry
        else:
            cloned_slot_urls[slot] = None

    cloned_meta["imported_from_bank"] = {
        "bank_id": str(bank_char.id),
        "source_project_title": bank_char.source_project_title,
        "source_style_code": bank_char.style_code,
        "imported_at": now.isoformat(),
    }

    final_name = (override_name or bank_char.name or "Imported Character").strip()[:128]
    final_role = (override_role or bank_char.role or "PROTAGONIST").strip().upper()[:64]

    # Scrub cross-universe foreign character references from the bank's
    # narrative_summary against the target project's cast + active premise.
    target_project = (
        await session.execute(select(ProjectModel).where(ProjectModel.id == target_project_id))
    ).scalar_one_or_none()
    _existing_char_rows = (
        await session.execute(
            select(CharacterModel).where(CharacterModel.project_id == target_project_id)
        )
    ).scalars().all()
    existing_names = [
        str(getattr(c, "name", "") or "").strip()
        for c in _existing_char_rows
        if str(getattr(c, "name", "") or "").strip()
    ]
    if final_name and final_name not in existing_names:
        existing_names.append(final_name)
    _target_settings = (target_project.settings if target_project and isinstance(target_project.settings, dict) else {})
    _target_treatment = _target_settings.get("treatment") if isinstance(_target_settings.get("treatment"), dict) else {}
    _target_premise = " ".join(
        p
        for p in (
            str(_target_settings.get("synopsis") or "").strip(),
            str(_target_settings.get("premise") or "").strip(),
            str(_target_treatment.get("premise") or "").strip(),
            str(_target_treatment.get("logline") or "").strip(),
        )
        if p
    )
    _target_bible = (
        await session.execute(
            select(MasterProductionBibleModel).where(MasterProductionBibleModel.project_id == target_project_id)
        )
    ).scalar_one_or_none()
    _target_scenes = [
        {"location": slug, "title": slug}
        for (slug,) in (
            await session.execute(
                select(SceneModel.slugline).where(SceneModel.project_id == target_project_id)
            )
        ).all()
    ]
    _extra_terms = collect_project_lore_terms(
        project={"title": getattr(target_project, "title", ""), "settings": _target_settings}
        if target_project
        else None,
        treatment=_target_treatment,
        bible={"world_rules": _target_bible.world_rules} if _target_bible and isinstance(_target_bible.world_rules, dict) else None,
        scenes=_target_scenes,
        characters=[
            {
                "name": getattr(c, "name", ""),
                "narrative_summary": getattr(c, "narrative_summary", ""),
            }
            for c in _existing_char_rows
        ],
        plant_and_payoff_map=_target_treatment.get("plant_and_payoff_map"),
    )
    raw_summary = bank_char.narrative_summary
    state_fields = (
        "state_label", "wardrobe", "injuries_and_wear", "physical_damage",
        "expression_anchor", "emotional_anchor",
    )
    state_snapshots = (
        [st for st in bank_char.states_snapshot if isinstance(st, dict)]
        if include_states and isinstance(bank_char.states_snapshot, list)
        else []
    )
    known_foreign = collect_foreign_character_references(
        [
            st.get(field)
            for st in state_snapshots
            for field in state_fields
            if isinstance(st.get(field), str) and st.get(field).strip()
        ],
        existing_names,
        active_premise=_target_premise,
        extra_allowed_terms=_extra_terms,
        include_standalone=False,
        include_paired=False,
        prose_texts=[
            st.get(field)
            for st in state_snapshots
            for field in state_fields
            if field != "state_label" and isinstance(st.get(field), str) and st.get(field).strip()
        ]
        + [raw_summary],
    )
    scrubbed_summary, removed_foreign = scrub_foreign_lore_text(
        raw_summary,
        existing_names,
        active_premise=_target_premise,
        extra_allowed_terms=_extra_terms,
        known_foreign_names=known_foreign,
    )
    summary_changed = bool(removed_foreign) and scrubbed_summary != raw_summary
    recased_summary = ensure_sentence_casing(scrubbed_summary) if isinstance(scrubbed_summary, str) else scrubbed_summary
    if recased_summary != scrubbed_summary:
        summary_changed = True
        scrubbed_summary = recased_summary
    for _name in removed_foreign:
        if _name not in known_foreign:
            known_foreign.append(_name)
    if removed_foreign:
        cloned_meta["imported_from_bank"]["lore_scrubbed"] = list(removed_foreign)
        if summary_changed and isinstance(raw_summary, str) and raw_summary.strip():
            cloned_meta["imported_from_bank"]["original_narrative_summary"] = raw_summary

    new_char = CharacterModel(
        id=new_char_id,
        project_id=target_project_id,
        name=final_name,
        role=final_role,
        base_prompt=bank_char.base_prompt,
        narrative_summary=scrubbed_summary if (removed_foreign or summary_changed) else bank_char.narrative_summary,
        voice_dna_profile=bank_char.voice_dna_profile,
        dna_seed=seed_val,
        closeup_image_url=cloned_slot_urls.get("closeup"),
        front_image_url=cloned_slot_urls.get("front"),
        side_image_url=cloned_slot_urls.get("side"),
        three_quarter_image_url=cloned_slot_urls.get("three_quarter"),
        back_image_url=cloned_slot_urls.get("back"),
        tpose_image_url=cloned_slot_urls.get("tpose"),
        action_image_url=cloned_slot_urls.get("action"),
        expression_image_url=cloned_slot_urls.get("expression"),
        sheet_metadata=cloned_meta,
        sheet_overrides=_parse_json_dict(bank_char.sheet_overrides),
        imported_from_bank_id=bank_char.id,
        created_at=now,
    )
    session.add(new_char)
    await session.flush()

    created_states: list[CharacterStateModel] = []
    if include_states and isinstance(bank_char.states_snapshot, list):
        for st_snap in state_snapshots:
            new_st_id = uuid.uuid4()
            st_code = str(st_snap.get("state_code") or "#State 01")
            st_slug = st_code.lower().replace("#", "").replace(" ", "_")
            copied_st_url = None
            if copy_state_images and st_snap.get("image_url"):
                copied_st_url, _ = _copy_url_to_isolated_preview(
                    st_snap.get("image_url"),
                    dest_prefix=f"{char_prefix}_state_{st_slug}",
                )
                if copied_st_url:
                    copied_st_1k = None
                    if st_snap.get("previous_1k_url"):
                        copied_st_1k, _ = _copy_url_to_isolated_preview(
                            st_snap.get("previous_1k_url"),
                            dest_prefix=f"{char_prefix}_state_{st_slug}_1k",
                        )
                    cloned_meta[f"state_{new_st_id}"] = {
                        "image_url": copied_st_url,
                        "previous_1k_url": copied_st_1k,
                        "resolution_width": st_snap.get("resolution_width"),
                        "resolution_height": st_snap.get("resolution_height"),
                        "is_2k": bool(st_snap.get("is_2k", False)),
                        "imported_from_bank_id": str(bank_char.id),
                        "status": "completed",
                    }

            _st_label, _rem_lbl = scrub_foreign_lore_text(
                st_snap.get("state_label") or st_code,
                existing_names,
                active_premise=_target_premise,
                extra_allowed_terms=_extra_terms,
                include_standalone=False,
                include_paired=False,
                known_foreign_names=known_foreign,
            )
            _st_wardrobe, _rem_wd = scrub_foreign_lore_text(
                st_snap.get("wardrobe") or "",
                existing_names,
                active_premise=_target_premise,
                extra_allowed_terms=_extra_terms,
                include_standalone=False,
                include_paired=False,
                known_foreign_names=known_foreign,
            )
            _st_wear, _rem_wr = scrub_foreign_lore_text(
                st_snap.get("injuries_and_wear") or st_snap.get("physical_damage") or "",
                existing_names,
                active_premise=_target_premise,
                extra_allowed_terms=_extra_terms,
                include_standalone=False,
                include_paired=False,
                known_foreign_names=known_foreign,
            )
            _st_expr, _rem_ex = scrub_foreign_lore_text(
                st_snap.get("expression_anchor") or st_snap.get("emotional_anchor") or "",
                existing_names,
                active_premise=_target_premise,
                extra_allowed_terms=_extra_terms,
                include_standalone=False,
                include_paired=False,
                known_foreign_names=known_foreign,
            )
            for _r in (*_rem_lbl, *_rem_wd, *_rem_wr, *_rem_ex):
                if _r not in removed_foreign:
                    removed_foreign.append(_r)
            if removed_foreign:
                cloned_meta["imported_from_bank"]["lore_scrubbed"] = list(removed_foreign)

            st_model = CharacterStateModel(
                id=new_st_id,
                character_id=new_char.id,
                scene_id=None,
                state_code=st_code,
                state_label=_st_label or st_code,
                wardrobe=_st_wardrobe,
                injuries_and_wear=_st_wear,
                expression_anchor=_st_expr,
                image_url=copied_st_url,
                created_at=now,
            )
            session.add(st_model)
            created_states.append(st_model)

        new_char.sheet_metadata = cloned_meta
        flag_modified(new_char, "sheet_metadata")

    await session.commit()
    await session.refresh(new_char)
    for st in created_states:
        await session.refresh(st)

    return new_char, created_states


async def resanitize_imported_characters_async(
    session: AsyncSession,
    project_id: uuid.UUID,
    *,
    active_premise: str | None = None,
    commit: bool = True,
) -> dict[str, Any]:
    """Re-sanitize existing bank-imported characters on a project against its active roster & premise.

    Preserves ``id`` (character_id), ``imported_from_bank_id``, and ``voice_dna_profile``.
    """
    project = (
        await session.execute(select(ProjectModel).where(ProjectModel.id == project_id))
    ).scalar_one_or_none()
    if not project:
        return {"project_id": str(project_id), "checked_count": 0, "updated_count": 0, "updated": []}

    settings_dict = project.settings if isinstance(project.settings, dict) else {}
    treatment = settings_dict.get("treatment") if isinstance(settings_dict.get("treatment"), dict) else {}
    combined_premise = " ".join(
        p
        for p in (
            str(active_premise or "").strip(),
            str(settings_dict.get("synopsis") or "").strip(),
            str(settings_dict.get("premise") or "").strip(),
            str(treatment.get("premise") or "").strip(),
            str(treatment.get("logline") or "").strip(),
        )
        if p
    )
    project_bible = (
        await session.execute(
            select(MasterProductionBibleModel).where(MasterProductionBibleModel.project_id == project_id)
        )
    ).scalar_one_or_none()
    project_scenes = [
        {"location": slug, "title": slug}
        for (slug,) in (
            await session.execute(
                select(SceneModel.slugline).where(SceneModel.project_id == project_id)
            )
        ).all()
    ]
    all_chars = list(
        (
            await session.execute(
                select(CharacterModel).where(CharacterModel.project_id == project_id)
            )
        ).scalars().all()
    )
    official_roster = [str(c.name).strip() for c in all_chars if str(getattr(c, "name", "") or "").strip()]
    extra_terms = collect_project_lore_terms(
        project={"title": getattr(project, "title", ""), "settings": settings_dict},
        treatment=treatment,
        bible={"world_rules": project_bible.world_rules} if project_bible and isinstance(project_bible.world_rules, dict) else None,
        scenes=project_scenes,
        characters=[
            {
                "name": getattr(c, "name", ""),
                "narrative_summary": getattr(c, "narrative_summary", ""),
            }
            for c in all_chars
        ],
        plant_and_payoff_map=treatment.get("plant_and_payoff_map") if isinstance(treatment, dict) else None,
    )

    checked_count = 0
    updated: list[dict[str, Any]] = []
    for ch in all_chars:
        if not getattr(ch, "imported_from_bank_id", None):
            continue
        checked_count += 1
        char_removed: list[str] = []
        ch_states = list(
            (
                await session.execute(
                    select(CharacterStateModel).where(CharacterStateModel.character_id == ch.id)
                )
            ).scalars().all()
        )
        known_foreign = collect_foreign_character_references(
            [
                getattr(st, st_attr, None)
                for st in ch_states
                for st_attr in ("state_label", "wardrobe", "injuries_and_wear", "expression_anchor")
                if isinstance(getattr(st, st_attr, None), str)
                and getattr(st, st_attr).strip()
            ],
            official_roster,
            active_premise=combined_premise,
            extra_allowed_terms=extra_terms,
            include_standalone=False,
            include_paired=False,
            prose_texts=[
                getattr(st, st_attr, None)
                for st in ch_states
                for st_attr in ("wardrobe", "injuries_and_wear", "expression_anchor")
                if isinstance(getattr(st, st_attr, None), str)
                and getattr(st, st_attr).strip()
            ]
            + [getattr(ch, "narrative_summary", None)],
        )
        # DB columns map blueprint aliases onto injuries/expression; aliases
        # only appear on dict payloads, but keep collection symmetric if a
        # future column/property exposes them under alias names.
        for _alias_attr, _canonical_attr in (
            ("physical_damage", "injuries_and_wear"),
            ("emotional_anchor", "expression_anchor"),
        ):
            _alias_vals = [
                getattr(st, _alias_attr, None)
                for st in ch_states
                if isinstance(getattr(st, _alias_attr, None), str)
                and getattr(st, _alias_attr).strip()
            ]
            if _alias_vals:
                for _name in collect_foreign_character_references(
                    _alias_vals,
                    official_roster,
                    active_premise=combined_premise,
                    extra_allowed_terms=extra_terms,
                    include_standalone=False,
                    include_paired=False,
                ):
                    if _name not in known_foreign:
                        known_foreign.append(_name)
        raw_sum = getattr(ch, "narrative_summary", None)
        summary_changed = False
        recase_only = False
        if isinstance(raw_sum, str) and raw_sum.strip():
            cleaned_sum, removed = scrub_foreign_lore_text(
                raw_sum,
                official_roster,
                active_premise=combined_premise,
                extra_allowed_terms=extra_terms,
                known_foreign_names=known_foreign,
            )
            recased_sum = ensure_sentence_casing(cleaned_sum)
            if removed and recased_sum != raw_sum:
                ch.narrative_summary = recased_sum
                summary_changed = True
                char_removed.extend(removed)
                for name in removed:
                    if name not in known_foreign:
                        known_foreign.append(name)
            elif recased_sum != raw_sum:
                ch.narrative_summary = recased_sum
                summary_changed = True
                recase_only = True

        for st in ch_states:
            for st_attr in ("state_label", "wardrobe", "injuries_and_wear", "expression_anchor"):
                raw_st = getattr(st, st_attr, None)
                if isinstance(raw_st, str) and raw_st.strip():
                    cleaned_st, removed_st = scrub_foreign_lore_text(
                        raw_st,
                        official_roster,
                        active_premise=combined_premise,
                        extra_allowed_terms=extra_terms,
                        include_standalone=False,
                        include_paired=False,
                        known_foreign_names=known_foreign,
                    )
                    if removed_st and cleaned_st != raw_st:
                        setattr(st, st_attr, cleaned_st)
                        for name in removed_st:
                            if name not in char_removed:
                                char_removed.append(name)
            # Alias-named attributes (if ever exposed on the row) scrub onto
            # their canonical DB columns so no foreign text survives under
            # either spelling.
            for _alias_attr, _canonical_attr in (
                ("physical_damage", "injuries_and_wear"),
                ("emotional_anchor", "expression_anchor"),
            ):
                raw_alias = getattr(st, _alias_attr, None)
                if isinstance(raw_alias, str) and raw_alias.strip():
                    cleaned_alias, removed_alias = scrub_foreign_lore_text(
                        raw_alias,
                        official_roster,
                        active_premise=combined_premise,
                        extra_allowed_terms=extra_terms,
                        include_standalone=False,
                        include_paired=False,
                        known_foreign_names=known_foreign,
                    )
                    canonical_raw = getattr(st, _canonical_attr, None)
                    if removed_alias and cleaned_alias != raw_alias and cleaned_alias != canonical_raw:
                        setattr(st, _canonical_attr, cleaned_alias)
                        for name in removed_alias:
                            if name not in char_removed:
                                char_removed.append(name)

        if summary_changed and not char_removed:
            # Recase-only repair: persist it, but do not fabricate a
            # foreign-name removal in lore_scrubbed metadata.
            meta = _parse_json_dict(ch.sheet_metadata)
            imp_meta = dict(meta.get("imported_from_bank") or {}) if isinstance(meta.get("imported_from_bank"), dict) else {}
            imp_meta.setdefault("original_narrative_summary", raw_sum)
            imp_meta["recased"] = True
            meta["imported_from_bank"] = imp_meta
            ch.sheet_metadata = meta
            flag_modified(ch, "sheet_metadata")
            updated.append(
                {
                    "character_id": str(ch.id),
                    "name": ch.name,
                    "removed_foreign_names": [],
                    "recased": True,
                }
            )
            continue

        if char_removed:
            meta = _parse_json_dict(ch.sheet_metadata)
            imp_meta = dict(meta.get("imported_from_bank") or {}) if isinstance(meta.get("imported_from_bank"), dict) else {}
            prev_scrubbed = list(imp_meta.get("lore_scrubbed") or [])
            for name in char_removed:
                if name not in prev_scrubbed:
                    prev_scrubbed.append(name)
            imp_meta["lore_scrubbed"] = prev_scrubbed
            if summary_changed and isinstance(raw_sum, str) and raw_sum.strip():
                imp_meta.setdefault("original_narrative_summary", raw_sum)
            meta["imported_from_bank"] = imp_meta
            ch.sheet_metadata = meta
            flag_modified(ch, "sheet_metadata")
            updated.append(
                {
                    "character_id": str(ch.id),
                    "name": ch.name,
                    "removed_foreign_names": char_removed,
                }
            )

    if updated and commit:
        await session.commit()

    return {
        "project_id": str(project_id),
        "checked_count": checked_count,
        "updated_count": len(updated),
        "updated": updated,
    }


async def cleanup_bank_snapshot_files_async(
    session: AsyncSession,
    bank_char: CharacterBankModel,
) -> int:
    """Safely remove isolated bank_* preview files belonging to a deleted CharacterBank entry."""
    candidate_urls: list[str] = []
    for _, col in CARD_SLOT_COLS:
        u = getattr(bank_char, col, None)
        if u:
            candidate_urls.append(u)
    meta = _parse_json_dict(bank_char.sheet_metadata)
    for entry in meta.values():
        if isinstance(entry, dict) and entry.get("previous_1k_url"):
            candidate_urls.append(entry["previous_1k_url"])
    for st in bank_char.states_snapshot or []:
        if isinstance(st, dict):
            if st.get("image_url"):
                candidate_urls.append(st["image_url"])
            if st.get("previous_1k_url"):
                candidate_urls.append(st["previous_1k_url"])

    preview_dir = _get_preview_dir().resolve()
    removed = 0
    for url in set(candidate_urls):
        clean = url.split("?")[0].strip()
        if not clean.startswith("/api/v1/assets/previews/"):
            continue
        fname = Path(clean[len("/api/v1/assets/previews/"):]).name
        if not fname.startswith("bank_"):
            continue
        # Ensure no remaining CharacterBank row references this filename
        rem_rows = (
            await session.execute(
                select(CharacterBankModel).where(CharacterBankModel.id != bank_char.id)
            )
        ).scalars().all()
        still_used = False
        for r in rem_rows:
            if fname in json.dumps(r.sheet_metadata or {}) or fname in json.dumps(r.states_snapshot or []):
                still_used = True
                break
            if any(fname in (getattr(r, col, None) or "") for _, col in CARD_SLOT_COLS):
                still_used = True
                break
        if still_used:
            continue

        target = (preview_dir / fname).resolve()
        if target.parent == preview_dir and target.is_file():
            try:
                os.remove(target)
                removed += 1
            except OSError:
                pass
    return removed
