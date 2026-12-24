import re
import sqlite3
import subprocess
from pathlib import Path
from typing import List, Optional

import httpx
from fastapi import APIRouter, Depends, HTTPException, Query, status
from pydantic import BaseModel, Field

from backend.app.api.deps import get_current_user, require_manager_role
from backend.app.core.config import get_settings
from backend.app.infrastructure.database.models.auth import UserModel

router = APIRouter(prefix="/training", tags=["Training"])

settings = get_settings()

KB_DB_PATH = Path("/home/ubuntu/polia-director-trainer/data/polia_kb.db")

@router.get("/status")
async def get_special_genre_kb_status(
    current_user: UserModel = Depends(get_current_user),
):
    """Fetch trained URL counts per special genre from the KB."""
    if not KB_DB_PATH.exists():
        return {slug: 0 for slug in SPECIAL_GENRES}

    counts = {slug: 0 for slug in SPECIAL_GENRES}
    try:
        conn = sqlite3.connect(KB_DB_PATH)
        cursor = conn.cursor()
        cursor.execute("SELECT genre, COUNT(*) FROM sequence_grammars GROUP BY genre")
        rows = cursor.fetchall()
        for genre, count in rows:
            if genre in counts:
                counts[genre] = count
        conn.close()
    except Exception:
        pass
    return counts

TRAINER_API_URL = (settings.polia_rag_url or "http://127.0.0.1:8765").rstrip("/")
TRAINER_TOKEN = settings.polia_rag_token

SPECIAL_GENRES = {
    "roblox_movie": {
        "label": "Roblox Movie",
        "description": "Roblox 3D blocky character aesthetic, stylized plastic/game engine lighting, R6/R15 proportions",
        "fallback_rules": "Roblox 3D blocky character aesthetic, stylized plastic/game engine lighting, R6/R15 proportions. Maintain rigid toy-like joint movements and high-key saturation."
    },
    "minecraft_movie": {
        "label": "Minecraft Movie",
        "description": "Minecraft voxel 3D world, blocky cubic geometry, cinematic shader lighting",
        "fallback_rules": "Minecraft voxel 3D world, blocky cubic geometry, cinematic shader lighting. Raytraced sunlight scattering through cubic terrain and voxel foliage."
    },
    "gacha_life_movie": {
        "label": "Gacha Life Movie",
        "description": "2D Gacha Life / anime chibi character art style, crisp outlines, vibrant 2D visual-novel/animated framing",
        "fallback_rules": "2D Gacha Life / anime chibi character art style, crisp outlines, vibrant 2D visual-novel/animated framing. Exaggerated anime eyes and cell-shaded pastel palette."
    }
}

CHANNEL_PATTERNS = [
    r"(?:https?:\/\/)?(?:www\.)?youtube\.com\/(?:@[\w\.-]+|channel\/[\w\.-]+|c\/[\w\.-]+|user\/[\w\.-]+)",
]

class AddTrainingURLRequest(BaseModel):
    url: str = Field(..., description="YouTube video or channel URL")
    genre: str = Field(..., description="Special genre slug: roblox_movie, minecraft_movie, gacha_life_movie")
    max_videos: int = Field(default=10, ge=1, le=50, description="Max videos to extract if URL is a channel")
    priority: int = Field(default=10, description="Queue priority flag (default: 10 for special genre)")

class RetryJobRequest(BaseModel):
    force: bool = Field(default=True, description="Force reprocess even if previously attempted")


def _is_channel_url(url: str) -> bool:
    return any(re.search(p, url.strip()) for p in CHANNEL_PATTERNS)


def _resolve_channel_video_urls(channel_url: str, max_videos: int) -> List[str]:
    """Extract recent video URLs from a channel using yt-dlp safely."""
    trainer_venv_ytdlp = "/home/ubuntu/polia-director-trainer/.venv/bin/yt-dlp"
    cmd = [
        trainer_venv_ytdlp,
        "--flat-playlist",
        "--print", "url",
        "--playlist-end", str(max_videos),
        channel_url
    ]
    try:
        res = subprocess.run(cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, timeout=30)
        if res.returncode != 0:
            return []
        urls = [line.strip() for line in res.stdout.splitlines() if line.strip()]
        return urls
    except Exception:
        return []


@router.get("/genres")
async def list_special_genres(
    current_user: UserModel = Depends(get_current_user),
):
    """List supported special genres with their baseline directives."""
    return {
        "genres": [
            {"slug": slug, **meta} for slug, meta in SPECIAL_GENRES.items()
        ]
    }


@router.get("/jobs")
async def get_training_jobs(
    genre: Optional[str] = Query(None),
    current_user: UserModel = Depends(get_current_user),
):
    """Fetch training queue and jobs for special genres."""
    if genre and genre not in SPECIAL_GENRES:
        raise HTTPException(status_code=400, detail=f"Invalid genre '{genre}'. Must be one of: {list(SPECIAL_GENRES.keys())}")

    async with httpx.AsyncClient(timeout=10.0) as client:
        try:
            headers = {"X-Polia-Token": TRAINER_TOKEN} if TRAINER_TOKEN else {}
            resp = await client.get(f"{TRAINER_API_URL}/api/v1/director/jobs", headers=headers)
            if resp.status_code == 200:
                jobs = resp.json().get("jobs", [])
                if genre:
                    jobs = [j for j in jobs if j.get("genre") == genre]
                else:
                    jobs = [j for j in jobs if j.get("genre") in SPECIAL_GENRES]
                return {"jobs": jobs}
            elif resp.status_code == 404:
                return {"jobs": []}
            else:
                raise HTTPException(status_code=resp.status_code, detail="Failed to fetch jobs from trainer")
        except httpx.RequestError as exc:
            raise HTTPException(status_code=502, detail=f"Trainer bridge connection error: {exc}")


@router.post("/jobs", status_code=status.HTTP_201_CREATED)
async def add_training_url(
    req: AddTrainingURLRequest,
    current_user: UserModel = Depends(get_current_user),
):
    require_manager_role(current_user)
    """Add a video or expand a channel URL and enqueue training for special genre."""
    if req.genre not in SPECIAL_GENRES:
        raise HTTPException(
            status_code=400,
            detail=f"Genre '{req.genre}' is not a valid special genre. Allowed: {list(SPECIAL_GENRES.keys())}"
        )

    is_channel = _is_channel_url(req.url)
    target_urls = []
    if is_channel:
        target_urls = _resolve_channel_video_urls(req.url, req.max_videos)
        if not target_urls:
            # Fallback to direct URL if resolver yields nothing
            target_urls = [req.url]
    else:
        target_urls = [req.url]

    results = []
    async with httpx.AsyncClient(timeout=15.0) as client:
        headers = {"X-Polia-Token": TRAINER_TOKEN} if TRAINER_TOKEN else {}
        for u in target_urls:
            payload = {
                "url": u,
                "genre": req.genre,
                "priority": req.priority,
                "is_channel": is_channel,
                "channel_source_url": req.url if is_channel else None
            }
            try:
                resp = await client.post(
                    f"{TRAINER_API_URL}/api/v1/director/ingest",
                    json=payload,
                    headers=headers
                )
                if resp.status_code in (200, 201):
                    results.append(resp.json())
                else:
                    results.append({"url": u, "status": "ERROR", "detail": resp.text})
            except Exception as e:
                results.append({"url": u, "status": "ERROR", "detail": str(e)})

    return {
        "genre": req.genre,
        "is_channel": is_channel,
        "urls_processed": len(target_urls),
        "results": results
    }


@router.delete("/jobs/{job_id}")
async def cancel_or_delete_job(
    job_id: str,
    current_user: UserModel = Depends(get_current_user),
):
    require_manager_role(current_user)
    """Cancel pending job or delete record."""
    async with httpx.AsyncClient(timeout=10.0) as client:
        try:
            headers = {"X-Polia-Token": TRAINER_TOKEN} if TRAINER_TOKEN else {}
            resp = await client.delete(f"{TRAINER_API_URL}/api/v1/director/jobs/{job_id}", headers=headers)
            if resp.status_code in (200, 204):
                return {"status": "DELETED", "job_id": job_id}
            raise HTTPException(status_code=resp.status_code, detail=resp.text)
        except httpx.RequestError as exc:
            raise HTTPException(status_code=502, detail=f"Trainer bridge connection error: {exc}")


@router.post("/jobs/{job_id}/retry")
async def retry_training_job(
    job_id: str,
    req: RetryJobRequest,
    current_user: UserModel = Depends(get_current_user),
):
    require_manager_role(current_user)
    """Retry a failed or stalled training job."""
    async with httpx.AsyncClient(timeout=10.0) as client:
        try:
            headers = {"X-Polia-Token": TRAINER_TOKEN} if TRAINER_TOKEN else {}
            resp = await client.post(
                f"{TRAINER_API_URL}/api/v1/director/jobs/{job_id}/retry",
                json={"force": req.force},
                headers=headers
            )
            if resp.status_code == 200:
                return resp.json()
            raise HTTPException(status_code=resp.status_code, detail=resp.text)
        except httpx.RequestError as exc:
            raise HTTPException(status_code=502, detail=f"Trainer bridge connection error: {exc}")
