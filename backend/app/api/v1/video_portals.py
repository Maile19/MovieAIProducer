"""Global (per-project) Free Generate Video Portals storage.

Video portals live in their own SQLite table so they never mix with the
image ``free_portals_json`` column of ``project_render_settings``.  The
image portal PUT endpoint replaces the whole render-settings row; keeping
video portals in a separate table guarantees those writes cannot wipe or
corrupt the saved image portals.
"""

import sqlite3
import uuid
from typing import List, Optional

from fastapi import APIRouter, Depends, HTTPException, status
from pydantic import BaseModel, Field
from sqlalchemy.ext.asyncio import AsyncSession

from backend.app.api.deps import get_current_user, get_session
from backend.app.api.v1.projects import verify_project_access
from backend.app.api.v1.render_settings import get_db
from backend.app.infrastructure.database.models.auth import UserModel

router = APIRouter(prefix="/projects", tags=["Video Portals"])

DEFAULT_VIDEO_PORTALS: List[dict] = [
    {
        "name": "Google Vids",
        "url": "https://vids.google.com",
        "note": "Gratis via akun Google",
    },
    {
        "name": "Sand.ai (MAGI-2)",
        "url": "https://sand.ai",
        "note": "Video generator MAGI-2",
    },
]


class VideoPortalCreate(BaseModel):
    name: str = Field(min_length=1, max_length=200)
    url: str = Field(min_length=1, max_length=2000)
    note: Optional[str] = Field(default=None, max_length=500)


def _ensure_schema(conn: sqlite3.Connection) -> None:
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS video_portals (
            id TEXT PRIMARY KEY,
            project_id TEXT NOT NULL,
            name TEXT NOT NULL,
            url TEXT NOT NULL,
            note TEXT,
            created_at DATETIME DEFAULT CURRENT_TIMESTAMP
        )
        """
    )
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS video_portal_seed_state (
            project_id TEXT PRIMARY KEY,
            seeded_at DATETIME DEFAULT CURRENT_TIMESTAMP
        )
        """
    )
    conn.execute(
        "CREATE INDEX IF NOT EXISTS idx_video_portals_project ON video_portals(project_id)"
    )
    conn.commit()


def _normalize_url(raw: str) -> str:
    clean = (raw or "").strip()
    if not clean:
        return clean
    if clean.startswith("http://") or clean.startswith("https://"):
        return clean
    return f"https://{clean}"


def _row_to_portal(row: sqlite3.Row) -> dict:
    return {
        "id": row["id"],
        "name": row["name"],
        "url": row["url"],
        "note": row["note"],
    }


def _seed_if_needed(conn: sqlite3.Connection, project_id: str) -> None:
    """Insert the two starter portals exactly once per project.

    A marker row in ``video_portal_seed_state`` prevents re-seeding after the
    user deletes every portal, so deletions remain permanent.
    """
    seeded = conn.execute(
        "SELECT 1 FROM video_portal_seed_state WHERE project_id = ?",
        (project_id,),
    ).fetchone()
    if seeded:
        return

    count = conn.execute(
        "SELECT COUNT(*) FROM video_portals WHERE project_id = ?",
        (project_id,),
    ).fetchone()[0]
    if count == 0:
        for portal in DEFAULT_VIDEO_PORTALS:
            conn.execute(
                """
                INSERT INTO video_portals (id, project_id, name, url, note)
                VALUES (?, ?, ?, ?, ?)
                """,
                (
                    uuid.uuid4().hex,
                    project_id,
                    portal["name"],
                    portal["url"],
                    portal["note"],
                ),
            )
    conn.execute(
        "INSERT OR IGNORE INTO video_portal_seed_state (project_id) VALUES (?)",
        (project_id,),
    )
    conn.commit()


@router.get("/{project_id}/video-portals", status_code=status.HTTP_200_OK)
async def list_video_portals(
    project_id: str,
    current_user: UserModel = Depends(get_current_user),
    session: AsyncSession = Depends(get_session),
):
    await verify_project_access(project_id, current_user, session)
    conn = get_db()
    try:
        _ensure_schema(conn)
        _seed_if_needed(conn, project_id)
        rows = conn.execute(
            "SELECT * FROM video_portals WHERE project_id = ? ORDER BY created_at ASC, name ASC",
            (project_id,),
        ).fetchall()
        return {
            "projectId": project_id,
            "portals": [_row_to_portal(row) for row in rows],
        }
    finally:
        conn.close()


@router.post("/{project_id}/video-portals", status_code=status.HTTP_201_CREATED)
async def create_video_portal(
    project_id: str,
    payload: VideoPortalCreate,
    current_user: UserModel = Depends(get_current_user),
    session: AsyncSession = Depends(get_session),
):
    await verify_project_access(project_id, current_user, session, require_manage=True)
    name = payload.name.strip()
    url = _normalize_url(payload.url)
    if not name:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
            detail="Nama portal wajib diisi.",
        )
    if not url or url in ("https://", "http://"):
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
            detail="URL portal tidak valid.",
        )

    note = payload.note.strip() if isinstance(payload.note, str) else None
    portal_id = uuid.uuid4().hex

    conn = get_db()
    try:
        _ensure_schema(conn)
        conn.execute(
            """
            INSERT INTO video_portals (id, project_id, name, url, note)
            VALUES (?, ?, ?, ?, ?)
            """,
            (portal_id, project_id, name, url, note or None),
        )
        conn.commit()
        row = conn.execute(
            "SELECT * FROM video_portals WHERE id = ?",
            (portal_id,),
        ).fetchone()
        return {"status": "created", "portal": _row_to_portal(row)}
    finally:
        conn.close()


@router.delete("/{project_id}/video-portals/{portal_id}", status_code=status.HTTP_200_OK)
async def delete_video_portal(
    project_id: str,
    portal_id: str,
    current_user: UserModel = Depends(get_current_user),
    session: AsyncSession = Depends(get_session),
):
    await verify_project_access(project_id, current_user, session, require_manage=True)
    conn = get_db()
    try:
        _ensure_schema(conn)
        cur = conn.execute(
            "DELETE FROM video_portals WHERE id = ? AND project_id = ?",
            (portal_id, project_id),
        )
        conn.commit()
        if cur.rowcount == 0:
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND,
                detail="Portal video tidak ditemukan.",
            )
        return {"status": "deleted", "id": portal_id}
    finally:
        conn.close()
