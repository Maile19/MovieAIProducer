"""Safe media file cleanup utilities for /var/www/producer-media/images/."""

from __future__ import annotations

import json
import logging
import os
import shutil
import sqlite3
import tempfile
import time
from pathlib import Path
from typing import Any

from sqlalchemy import or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from backend.app.core.config import get_settings
from backend.app.infrastructure.database.engine import is_sqlite_locked_error, run_sqlite_immediate_tx
from backend.app.infrastructure.database.models.character import (
    CharacterModel,
    CharacterStateModel,
)
from backend.app.infrastructure.database.models.project import ProjectModel
from backend.app.infrastructure.database.models.story import ShotModel

logger = logging.getLogger(__name__)

DEFAULT_IMAGES_ROOT = Path("/var/www/producer-media/images")


def get_images_root() -> Path:
    """Return resolved root directory for Flow generated images."""
    raw = os.environ.get("FLOW_MEDIA_DIR", str(DEFAULT_IMAGES_ROOT)).strip() or str(DEFAULT_IMAGES_ROOT)
    return Path(raw).resolve()


def cleanup_orphaned_temp_dirs(prefix: str = "polia_video_frames_", max_age_seconds: int = 3600):
    """Menghapus dir sementara yang lebih tua dari 1 jam."""
    temp_dir = Path(tempfile.gettempdir())
    now = time.time()
    for item in temp_dir.iterdir():
        if item.is_dir() and item.name.startswith(prefix):
            try:
                # Cek file termuda di dalam folder
                youngest_file_mtime = max((f.stat().st_mtime for f in item.iterdir() if f.is_file()), default=item.stat().st_mtime)
                if now - youngest_file_mtime > max_age_seconds:
                    logger.info("Cleaning up orphaned temp dir: %s", item)
                    shutil.rmtree(item)
            except OSError as exc:
                logger.warning("Failed to clean up temp dir %s: %s", item, exc)


def resolve_strict_media_image_path(url_or_path: str | None) -> Path | None:
    """Strictly resolve a /media/images/<file> URL or path inside IMAGES_ROOT.

    Returns None for external URLs, non-image paths, or any path traversal attempt.
    """
    if not url_or_path or not isinstance(url_or_path, str):
        return None
    clean = url_or_path.split("?")[0].strip()
    if not clean:
        return None

    images_root = get_images_root()
    candidate: Path | None = None

    if clean.startswith("/media/images/"):
        rel = clean[len("/media/images/"):]
        if not rel or "/" in rel or "\\" in rel or ".." in rel:
            return None
        candidate = (images_root / rel).resolve()
    else:
        try:
            p = Path(clean)
            if p.is_absolute():
                candidate = p.resolve()
        except Exception:
            return None

    if candidate is None:
        return None

    try:
        if candidate == images_root or not candidate.is_relative_to(images_root):
            return None
    except Exception:
        return None

    return candidate


def _json_contains_filename(raw_value: Any, filename: str, media_url: str) -> bool:
    """Check whether a JSON structure or string references the given image filename or URL."""
    if not raw_value:
        return False
    if isinstance(raw_value, str):
        if media_url in raw_value or filename in raw_value:
            return True
        try:
            parsed = json.loads(raw_value)
        except Exception:
            return False
        return _json_contains_filename(parsed, filename, media_url)
    if isinstance(raw_value, dict):
        for v in raw_value.values():
            if _json_contains_filename(v, filename, media_url):
                return True
        return False
    if isinstance(raw_value, list):
        for item in raw_value:
            if _json_contains_filename(item, filename, media_url):
                return True
        return False
    return False


def _table_exists_sqlite(conn: sqlite3.Connection, table_name: str) -> bool:
    row = conn.execute(
        "SELECT 1 FROM sqlite_master WHERE type='table' AND name=?",
        (table_name,),
    ).fetchone()
    return row is not None


def is_media_file_referenced_sqlite(conn: sqlite3.Connection, file_path: Path) -> bool:
    """Return True if any shot, character, state, or project still references file_path."""
    filename = file_path.name
    media_url = f"/media/images/{filename}"
    like_pat = f"%{filename}%"

    if _table_exists_sqlite(conn, "shots"):
        rows = conn.execute(
            "SELECT fg_bg_layers FROM shots WHERE fg_bg_layers LIKE ?",
            (like_pat,),
        ).fetchall()
        for row in rows:
            raw_layers = row[0] if not isinstance(row, sqlite3.Row) else row["fg_bg_layers"]
            if _json_contains_filename(raw_layers, filename, media_url):
                return True

    if _table_exists_sqlite(conn, "characters"):
        char_cols = {c[1] for c in conn.execute("PRAGMA table_info(characters)").fetchall()}
        check_cols = [
            col
            for col in (
                "closeup_image_url",
                "front_image_url",
                "side_image_url",
                "three_quarter_image_url",
                "back_image_url",
                "tpose_image_url",
                "action_image_url",
                "expression_image_url",
                "sheet_metadata",
                "sheet_overrides",
            )
            if col in char_cols
        ]
        if check_cols:
            where_clause = " OR ".join(f"{col} LIKE ?" for col in check_cols)
            row = conn.execute(
                f"SELECT 1 FROM characters WHERE {where_clause} LIMIT 1",
                tuple(like_pat for _ in check_cols),
            ).fetchone()
            if row is not None:
                return True

    if _table_exists_sqlite(conn, "character_states"):
        row = conn.execute(
            "SELECT 1 FROM character_states WHERE image_url LIKE ? LIMIT 1",
            (like_pat,),
        ).fetchone()
        if row is not None:
            return True

    if _table_exists_sqlite(conn, "character_bank"):
        bank_cols = {c[1] for c in conn.execute("PRAGMA table_info(character_bank)").fetchall()}
        check_bank_cols = [
            col
            for col in (
                "primary_preview_url",
                "closeup_image_url",
                "front_image_url",
                "side_image_url",
                "three_quarter_image_url",
                "back_image_url",
                "tpose_image_url",
                "action_image_url",
                "expression_image_url",
                "sheet_metadata",
                "states_snapshot",
            )
            if col in bank_cols
        ]
        if check_bank_cols:
            where_clause = " OR ".join(f"{col} LIKE ?" for col in check_bank_cols)
            row = conn.execute(
                f"SELECT 1 FROM character_bank WHERE {where_clause} LIMIT 1",
                tuple(like_pat for _ in check_bank_cols),
            ).fetchone()
            if row is not None:
                return True

    if _table_exists_sqlite(conn, "projects"):
        row = conn.execute(
            "SELECT 1 FROM projects WHERE settings LIKE ? LIMIT 1",
            (like_pat,),
        ).fetchone()
        if row is not None:
            return True

    return False


def safe_delete_old_media_file_sqlite(
    conn: sqlite3.Connection,
    old_url: str | None,
    new_url: str | None,
    *,
    delete_old_file: bool,
) -> bool:
    """Safely remove an overwritten Flow image file on disk if unreferenced and inside IMAGES_ROOT."""
    if not delete_old_file or not old_url:
        return False
    old_clean = old_url.split("?")[0].strip()
    new_clean = (new_url or "").split("?")[0].strip()
    if not old_clean or old_clean == new_clean:
        return False

    target_path = resolve_strict_media_image_path(old_clean)
    if not target_path:
        return False

    try:
        is_referenced = run_sqlite_immediate_tx(
            conn,
            lambda c: is_media_file_referenced_sqlite(c, target_path),
        )
        if is_referenced:
            logger.info(f"[MediaCleanup] Skipping delete for still-referenced file: {target_path.name}")
            return False
    except Exception as ref_exc:
        if is_sqlite_locked_error(ref_exc):
            raise
        logger.warning(f"[MediaCleanup] Reference check warning for {target_path.name}: {ref_exc}")
        return False

    try:
        if target_path.exists() and target_path.is_file():
            os.remove(target_path)
            logger.info(f"[MediaCleanup] Deleted overwritten image: {target_path}")
            return True
        logger.warning(f"[MediaCleanup] Old image already absent on disk: {target_path}")
        return False
    except FileNotFoundError:
        logger.warning(f"[MediaCleanup] Old image already removed concurrently: {target_path}")
        return False
    except Exception as exc:
        logger.warning(f"[MediaCleanup] Failed to delete old image {target_path}: {exc}")
        return False


async def is_media_file_referenced_async(session: AsyncSession, file_path: Path) -> bool:
    """Async SQLAlchemy reference check before deleting an overwritten media image."""
    filename = file_path.name
    media_url = f"/media/images/{filename}"
    like_pat = f"%{filename}%"

    shots = (await session.execute(select(ShotModel))).scalars().all()
    for shot in shots:
        if _json_contains_filename(shot.fg_bg_layers, filename, media_url):
            return True

    char_match = (
        await session.execute(
            select(CharacterModel.id).where(
                or_(
                    CharacterModel.closeup_image_url.like(like_pat),
                    CharacterModel.front_image_url.like(like_pat),
                    CharacterModel.side_image_url.like(like_pat),
                    CharacterModel.three_quarter_image_url.like(like_pat),
                    CharacterModel.back_image_url.like(like_pat),
                    CharacterModel.tpose_image_url.like(like_pat),
                    CharacterModel.action_image_url.like(like_pat),
                    CharacterModel.expression_image_url.like(like_pat),
                )
            ).limit(1)
        )
    ).scalar_one_or_none()
    if char_match is not None:
        return True

    chars = (await session.execute(select(CharacterModel))).scalars().all()
    for ch in chars:
        if _json_contains_filename(ch.sheet_metadata, filename, media_url) or _json_contains_filename(
            ch.sheet_overrides, filename, media_url
        ):
            return True

    state_match = (
        await session.execute(
            select(CharacterStateModel.id)
            .where(CharacterStateModel.image_url.like(like_pat))
            .limit(1)
        )
    ).scalar_one_or_none()
    if state_match is not None:
        return True

    from backend.app.infrastructure.database.models.character_bank import CharacterBankModel

    bank_match = (
        await session.execute(
            select(CharacterBankModel.id).where(
                or_(
                    CharacterBankModel.primary_preview_url.like(like_pat),
                    CharacterBankModel.closeup_image_url.like(like_pat),
                    CharacterBankModel.front_image_url.like(like_pat),
                    CharacterBankModel.side_image_url.like(like_pat),
                    CharacterBankModel.three_quarter_image_url.like(like_pat),
                    CharacterBankModel.back_image_url.like(like_pat),
                    CharacterBankModel.tpose_image_url.like(like_pat),
                    CharacterBankModel.action_image_url.like(like_pat),
                    CharacterBankModel.expression_image_url.like(like_pat),
                )
            ).limit(1)
        )
    ).scalar_one_or_none()
    if bank_match is not None:
        return True

    bank_rows = (await session.execute(select(CharacterBankModel))).scalars().all()
    for b in bank_rows:
        if _json_contains_filename(b.sheet_metadata, filename, media_url) or _json_contains_filename(
            b.states_snapshot, filename, media_url
        ):
            return True

    projects = (await session.execute(select(ProjectModel))).scalars().all()
    for proj in projects:
        if _json_contains_filename(proj.settings, filename, media_url):
            return True

    return False


async def safe_delete_old_media_file_async(
    session: AsyncSession,
    old_url: str | None,
    new_url: str | None,
    *,
    delete_old_file: bool,
) -> bool:
    """Async counterpart to safely delete an overwritten media file after DB commit."""
    if not delete_old_file or not old_url:
        return False
    old_clean = old_url.split("?")[0].strip()
    new_clean = (new_url or "").split("?")[0].strip()
    if not old_clean or old_clean == new_clean:
        return False

    target_path = resolve_strict_media_image_path(old_clean)
    if not target_path:
        return False

    try:
        if await is_media_file_referenced_async(session, target_path):
            logger.info("media_cleanup_skip_referenced", file=target_path.name)
            return False
    except Exception as exc:
        logger.warning("media_cleanup_ref_check_warning", file=target_path.name, error=str(exc))
        return False

    try:
        if target_path.exists() and target_path.is_file():
            os.remove(target_path)
            logger.info("media_cleanup_deleted_old_file", path=str(target_path))
            return True
        logger.warning("media_cleanup_file_missing", path=str(target_path))
        return False
    except Exception as exc:
        logger.warning("media_cleanup_delete_failed", path=str(target_path), error=str(exc))
        return False


def resolve_strict_preview_image_path(url_or_path: str | None) -> Path | None:
    """Resolve an /api/v1/assets/previews/<file> URL to a file inside the preview storage root."""
    if not url_or_path or not isinstance(url_or_path, str):
        return None
    clean = url_or_path.split("?")[0].strip()
    for prefix in ("/api/v1/assets/previews/", "/assets/previews/"):
        if clean.startswith(prefix):
            fn = Path(clean[len(prefix):]).name
            if not fn or fn != clean[len(prefix):]:
                return None
            root = get_settings().effective_preview_storage_path.resolve()
            candidate = (root / fn).resolve()
            try:
                if candidate.is_relative_to(root) and candidate.is_file() and candidate.stat().st_size > 0:
                    return candidate
            except Exception:
                return None
            return None
    return None


def _dict_contains_active_filename(value: Any, filename: str) -> bool:
    """Recursively check metadata for a filename, ignoring archival previous_1k_url keys."""
    if isinstance(value, dict):
        for key, val in value.items():
            if key == "previous_1k_url":
                continue
            if _dict_contains_active_filename(val, filename):
                return True
        return False
    if isinstance(value, list):
        return any(_dict_contains_active_filename(v, filename) for v in value)
    if isinstance(value, str):
        return filename in value
    return False


async def is_preview_file_referenced_active_async(session: AsyncSession, file_path: Path) -> bool:
    """True when any active character/state/shot/project reference still points at this preview file."""
    filename = file_path.name
    like_pat = f"%{filename}%"

    char_cols = {
        "closeup_image_url", "front_image_url", "side_image_url", "three_quarter_image_url",
        "back_image_url", "tpose_image_url", "action_image_url", "expression_image_url",
    }
    stmt = select(CharacterModel.id).where(
        or_(*[getattr(CharacterModel, col).like(like_pat) for col in char_cols])
    ).limit(1)
    if (await session.execute(stmt)).scalar_one_or_none() is not None:
        return True

    state_match = (
        await session.execute(
            select(CharacterStateModel.id).where(CharacterStateModel.image_url.like(like_pat)).limit(1)
        )
    ).scalar_one_or_none()
    if state_match is not None:
        return True

    from backend.app.infrastructure.database.models.character_bank import CharacterBankModel

    bank_cols = {
        "primary_preview_url", "closeup_image_url", "front_image_url", "side_image_url",
        "three_quarter_image_url", "back_image_url", "tpose_image_url", "action_image_url",
        "expression_image_url",
    }
    bank_stmt = select(CharacterBankModel.id).where(
        or_(*[getattr(CharacterBankModel, col).like(like_pat) for col in bank_cols])
    ).limit(1)
    if (await session.execute(bank_stmt)).scalar_one_or_none() is not None:
        return True

    for shot in (await session.execute(select(ShotModel))).scalars().all():
        if _dict_contains_active_filename(shot.fg_bg_layers, filename):
            return True
    for ch in (await session.execute(select(CharacterModel))).scalars().all():
        if _dict_contains_active_filename(ch.sheet_metadata, filename) or _dict_contains_active_filename(
            ch.sheet_overrides, filename
        ):
            return True
    for bank in (await session.execute(select(CharacterBankModel))).scalars().all():
        if _dict_contains_active_filename(bank.sheet_metadata, filename) or _dict_contains_active_filename(
            bank.states_snapshot, filename
        ):
            return True
    for proj in (await session.execute(select(ProjectModel))).scalars().all():
        if _dict_contains_active_filename(proj.settings, filename):
            return True
    return False


async def safe_delete_old_preview_file_async(
    session: AsyncSession,
    old_url: str | None,
    new_url: str | None,
) -> bool:
    """Delete a replaced preview file only when unreferenced and different from the new URL."""
    if not old_url or not new_url:
        return False
    if old_url.split("?")[0].strip() == new_url.split("?")[0].strip():
        return False
    target = resolve_strict_preview_image_path(old_url)
    if target is None:
        logger.warning("preview_cleanup_unresolvable", url=old_url)
        return False
    try:
        if await is_preview_file_referenced_active_async(session, target):
            logger.info("preview_cleanup_skip_referenced", file=target.name)
            return False
    except Exception as exc:
        logger.warning("preview_cleanup_ref_check_warning", file=target.name, error=str(exc))
        return False
    try:
        target.unlink()
        logger.info("preview_cleanup_deleted_old_file", path=str(target))
        return True
    except FileNotFoundError:
        return False
    except Exception as exc:
        logger.warning("preview_cleanup_delete_failed", path=str(target), error=str(exc))
        return False
