"""Universal Visual Style & Genre Isolated Training API.

Every ``style_key`` is a strict namespace shared by the FastAPI layer, the
SQLite dataset store, the on-disk dataset folders, and both Polya AI RAG
bridges (Director :8765 / Screenwriter :8766). Video URLs are trained by the
existing dual-agent trainers; uploaded files and manual notes are chunked,
tagged per agent track, and indexed into the same namespace.
"""

from __future__ import annotations

import logging
import time
from typing import Any, Iterable, Optional
from urllib.parse import quote

import httpx
from fastapi import (
    APIRouter,
    BackgroundTasks,
    File,
    Form,
    HTTPException,
    UploadFile,
    status,
)
from pydantic import BaseModel, Field

from backend.app.core.config import get_settings
from backend.app.domain.isolated_training_catalog import (
    CATEGORIES,
    get_isolated_training_target,
)
from backend.app.services.isolated_training_store import (
    InvalidYouTubeURLError,
    IsolatedTrainingStore,
    build_style_chunks,
)

logger = logging.getLogger("polia.isolated_training")

router = APIRouter(prefix="/isolated-training", tags=["Isolated Training"])

settings = get_settings()
DIRECTOR_URL = (settings.polia_rag_url or "http://127.0.0.1:8765").rstrip("/")
SCREENWRITER_URL = (settings.screenwriter_rag_url or "http://127.0.0.1:8766").rstrip("/")


class AddURLRequest(BaseModel):
    url: str = Field(..., description="YouTube video, Shorts, playlist, or channel URL")
    max_items: int = Field(default=10, ge=1, le=50)
    target_agents: list[str] = Field(
        default_factory=lambda: ["screenwriter", "director"],
        description="Agents to train in this namespace",
    )


class AddNoteRequest(BaseModel):
    title: str = Field(default="", max_length=200)
    content: str = Field(..., min_length=1)
    target_agents: list[str] = Field(
        default_factory=lambda: ["screenwriter", "director"],
    )


class UpdateNoteRequest(BaseModel):
    title: Optional[str] = Field(default=None, max_length=200)
    content: Optional[str] = Field(default=None)
    target_agents: Optional[list[str]] = Field(default=None)


class TrainRequest(BaseModel):
    url_ids: Optional[list[int]] = Field(
        default=None,
        description="Backward-compatible filter; omit to train all queued/failed items",
    )
    item_ids: Optional[list[str]] = Field(
        default=None,
        description="Optional explicit items as 'url:12', 'file:3', 'note:7'",
    )


def _store() -> IsolatedTrainingStore:
    return IsolatedTrainingStore()


def _require_target(style_key: str) -> dict[str, Any]:
    target = get_isolated_training_target(style_key)
    if target is None:
        raise HTTPException(
            status_code=404,
            detail=f"Unknown style_key '{style_key}'. Use GET /api/v1/isolated-training/styles.",
        )
    return target


def _headers() -> dict[str, str]:
    return {"X-Polia-Token": settings.polia_rag_token} if settings.polia_rag_token else {}


def _agents(values: Iterable[str] | None) -> list[str]:
    cleaned = sorted(
        {
            str(agent).strip().lower()
            for agent in (values or ("screenwriter", "director"))
            if str(agent).strip().lower() in ("screenwriter", "director")
        }
    )
    return cleaned or ["screenwriter", "director"]


def _parse_agent_form(raw: str | None) -> list[str]:
    if not raw:
        return _agents(None)
    return _agents([part.strip() for part in raw.split(",")])


def _clear_bridge_source(
    target: dict[str, Any], item_type: str, item_id: int
) -> list[str]:
    """Delete previously indexed chunks for one source from both RAG bridges."""
    errors: list[str] = []
    source_id = f"{item_type}:{item_id}"
    bridges = (
        (target["director_namespace"], DIRECTOR_URL, "/api/v1/director/knowledge/", True),
        (target["screenwriter_namespace"], SCREENWRITER_URL, "/knowledge/", False),
    )
    for namespace, bridge_url, path, use_token in bridges:
        try:
            headers = _headers() if use_token else {}
            with httpx.Client(timeout=8.0) as client:
                response = client.delete(
                    f"{bridge_url}{path}{quote(str(namespace), safe='')}",
                    params={"source_type": item_type, "source_id": source_id},
                    headers=headers,
                )
            if response.status_code != 200:
                errors.append(f"{bridge_url} HTTP {response.status_code}: {response.text[:120]}")
        except Exception as exc:
            errors.append(f"{bridge_url}: {exc}")
    return errors


# ----------------------------------------------------------------------
# Read endpoints
# ----------------------------------------------------------------------
@router.get("/styles")
async def list_isolated_training_styles():
    """List all 18 Visual Styles + 3 Special Genres with live dataset metadata."""
    store = _store()
    styles = store.list_styles()
    return {
        "total": len(styles),
        "categories": list(CATEGORIES),
        "styles": styles,
    }


@router.get("/{style_key}/datasets")
async def get_isolated_training_datasets(style_key: str):
    """Return URLs, uploaded files, and manual notes for one isolated namespace."""
    target = _require_target(style_key)
    key = target["style_key"]
    store = _store()
    _refresh_processing_rows(store, key, max_rows=5)
    items = store.list_datasets(key)
    return {
        "style_key": key,
        "code": target["code"],
        "name": target["name"],
        "director_namespace": target["director_namespace"],
        "screenwriter_namespace": target["screenwriter_namespace"],
        "count": len(items),
        "items": items,
        "urls": [item for item in items if item["item_type"] == "url"],
        "files": [item for item in items if item["item_type"] == "file"],
        "notes": [item for item in items if item["item_type"] == "note"],
    }


@router.get("/{style_key}/queue")
async def get_isolated_training_queue(style_key: str):
    """Backward-compatible alias of ``/datasets`` for legacy settings clients."""
    data = await get_isolated_training_datasets(style_key)
    return {**data, "urls": data["items"]}


# ----------------------------------------------------------------------
# URL ingestion
# ----------------------------------------------------------------------
@router.post("/{style_key}/urls", status_code=status.HTTP_201_CREATED)
async def add_isolated_training_url(style_key: str, req: AddURLRequest):
    """Validate a YouTube URL, dedupe it inside the style, and store it as queued."""
    target = _require_target(style_key)
    store = _store()
    try:
        result = store.add_url(
            target["style_key"],
            req.url,
            max_items=req.max_items,
            target_agents=_agents(req.target_agents),
        )
    except InvalidYouTubeURLError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    except Exception as exc:
        logger.exception("Failed to add isolated training URL")
        raise HTTPException(status_code=500, detail=f"Gagal menyimpan URL: {exc}") from exc

    return {
        "style_key": target["style_key"],
        "source_kind": result["source_kind"],
        "urls_processed": result["urls_processed"],
        "inserted_count": len(result["inserted"]),
        "duplicate_count": len(result["duplicates"]),
        "inserted": result["inserted"],
        "duplicates": result["duplicates"],
    }


# ----------------------------------------------------------------------
# File ingestion (multipart/form-data)
# ----------------------------------------------------------------------
@router.post("/{style_key}/files", status_code=status.HTTP_201_CREATED)
async def add_isolated_training_file(
    style_key: str,
    file: UploadFile = File(...),
    target_agents: str = Form(default="screenwriter,director"),
):
    """Upload a .pdf/.txt/.md/.docx reference into the style-isolated dataset."""
    target = _require_target(style_key)
    payload = await file.read()
    store = _store()
    try:
        result = store.add_file(
            target["style_key"],
            file.filename or "reference.txt",
            payload,
            target_agents=_parse_agent_form(target_agents),
        )
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    except Exception as exc:
        logger.exception("Failed to store isolated training file")
        raise HTTPException(status_code=500, detail=f"Gagal menyimpan file: {exc}") from exc
    return {"status": "QUEUED", **result}


# ----------------------------------------------------------------------
# Manual notes
# ----------------------------------------------------------------------
@router.post("/{style_key}/notes", status_code=status.HTTP_201_CREATED)
async def add_isolated_training_note(style_key: str, req: AddNoteRequest):
    target = _require_target(style_key)
    store = _store()
    try:
        result = store.add_note(
            target["style_key"],
            req.title,
            req.content,
            target_agents=_agents(req.target_agents),
        )
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    return {"status": "QUEUED", **result}


@router.put("/{style_key}/notes/{note_id}")
async def update_isolated_training_note(
    style_key: str, note_id: int, req: UpdateNoteRequest
):
    target = _require_target(style_key)
    store = _store()
    try:
        result = store.update_note(
            target["style_key"],
            note_id,
            title=req.title,
            content=req.content,
            target_agents=_agents(req.target_agents) if req.target_agents is not None else None,
        )
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    if result is None:
        raise HTTPException(status_code=404, detail="Catatan tidak ditemukan pada style ini.")
    return {"status": "UPDATED", "item": result}


# ----------------------------------------------------------------------
# Deletion (per type + generic convenience route)
# ----------------------------------------------------------------------
def _delete_dataset_item(style_key: str, item_type: str, item_id: int) -> dict[str, Any]:
    target = _require_target(style_key)
    store = _store()
    deleted = store.delete_item(target["style_key"], item_type, item_id)
    if deleted is None:
        raise HTTPException(
            status_code=404, detail=f"Item {item_type}:{item_id} tidak ditemukan pada style ini."
        )
    cleanup_errors = _clear_bridge_source(target, item_type, item_id)
    return {
        "status": "DELETED",
        "style_key": target["style_key"],
        "item_type": item_type,
        "item_id": item_id,
        "chunks_removed": len(deleted.get("deleted_chunks") or []),
        "rag_cleanup_errors": cleanup_errors,
    }


@router.delete("/{style_key}/urls/{url_id}")
async def delete_isolated_training_url(style_key: str, url_id: int):
    return _delete_dataset_item(style_key, "url", url_id)


@router.delete("/{style_key}/files/{file_id}")
async def delete_isolated_training_file(style_key: str, file_id: int):
    return _delete_dataset_item(style_key, "file", file_id)


@router.delete("/{style_key}/notes/{note_id}")
async def delete_isolated_training_note(style_key: str, note_id: int):
    return _delete_dataset_item(style_key, "note", note_id)


@router.delete("/{style_key}/items/{item_type}/{item_id}")
async def delete_isolated_training_item(style_key: str, item_type: str, item_id: int):
    if item_type not in ("url", "file", "note"):
        raise HTTPException(status_code=400, detail="item_type harus url, file, atau note.")
    return _delete_dataset_item(style_key, item_type, item_id)


# ----------------------------------------------------------------------
# Training orchestration
# ----------------------------------------------------------------------
@router.post("/{style_key}/train", status_code=status.HTTP_202_ACCEPTED)
async def train_isolated_style(
    style_key: str,
    req: TrainRequest,
    background_tasks: BackgroundTasks,
):
    """Trigger dual-agent asynchronous training for every dataset item in a style."""
    target = _require_target(style_key)
    key = target["style_key"]
    store = _store()
    items = store.get_training_items(key)

    if req.url_ids:
        wanted = {f"url:{int(value)}" for value in req.url_ids}
        items = [item for item in items if f"{item['item_type']}:{item['id']}" in wanted]
    if req.item_ids:
        wanted = {str(value) for value in req.item_ids}
        items = [item for item in items if f"{item['item_type']}:{item['id']}" in wanted]

    if not items:
        raise HTTPException(
            status_code=400,
            detail="Tidak ada item berstatus queued/failed untuk dilatih pada style ini.",
        )

    refs = [[item["item_type"], int(item["id"])] for item in items]
    background_tasks.add_task(_run_dual_agent_training, key, refs)
    return {
        "status": "STARTED",
        "style_key": key,
        "name": target["name"],
        "url_count": sum(1 for item in items if item["item_type"] == "url"),
        "file_count": sum(1 for item in items if item["item_type"] == "file"),
        "notes_count": sum(1 for item in items if item["item_type"] == "note"),
        "agents": ["screenwriter", "director"],
    }


def _index_text_item(store: IsolatedTrainingStore, target: dict[str, Any], item: dict[str, Any]) -> None:
    """Chunk a file/note into both agent tracks and index into strict namespaces."""
    item_type = str(item["item_type"])
    item_id = int(item["id"])
    text = str(item.get("content") or item.get("extracted_text") or "")
    title = str(item.get("title") or f"{item_type}:{item_id}")
    agents = _agents(item.get("target_agents"))
    priority = 10 if item_type == "note" else 5
    store.update_item(item_type, item_id, status="processing", error_message=None)

    chunks = build_style_chunks(
        style_key=target["style_key"],
        namespace=str(target["director_namespace"]),
        item_type=item_type,
        item_id=item_id,
        title=title,
        text=text,
        target_agents=agents,
        priority=priority,
    )
    store.replace_chunks(target["style_key"], item_type, item_id, chunks)
    errors = _clear_bridge_source(target, item_type, item_id)
    statuses: dict[str, str] = {}
    for agent in agents:
        bridge = SCREENWRITER_URL if agent == "screenwriter" else DIRECTOR_URL
        endpoint = (
            "/knowledge/ingest" if agent == "screenwriter"
            else "/api/v1/director/knowledge/ingest"
        )
        track_chunks = [chunk for chunk in chunks if chunk["track"] == agent]
        ok = False
        try:
            with httpx.Client(timeout=30.0) as client:
                resp = client.post(
                    f"{bridge}{endpoint}",
                    json={
                        "namespace": target["screenwriter_namespace"] if agent == "screenwriter"
                        else target["director_namespace"],
                        "chunks": track_chunks,
                    },
                    headers={} if agent == "screenwriter" else _headers(),
                )
            if resp.status_code in (200, 201):
                ok = True
            else:
                errors.append(f"{agent} HTTP {resp.status_code}: {resp.text[:160]}")
        except Exception as exc:
            errors.append(f"{agent} bridge error: {exc}")
        statuses[f"{agent}_status"] = "completed" if ok else "failed"

    if errors:
        store.update_item(
            item_type,
            item_id,
            status="failed",
            error_message="; ".join(errors),
            **statuses,
        )
    else:
        store.update_item(
            item_type,
            item_id,
            status="trained",
            trained_at=time.time(),
            error_message=None,
            **statuses,
        )


def _enqueue_director(row: dict[str, Any], target: dict[str, Any]) -> tuple[bool, str | None, str | None]:
    payload = {
        "url": row["normalized_url"],
        "genre": target["director_namespace"],
        "priority": 10,
        "force": True,
    }
    try:
        with httpx.Client(timeout=30.0) as client:
            resp = client.post(
                f"{DIRECTOR_URL}/api/v1/director/ingest",
                json=payload,
                headers=_headers(),
            )
        if resp.status_code in (200, 201):
            data = resp.json()
            return True, str(data.get("job_id") or ""), None
        return False, None, f"Director HTTP {resp.status_code}: {resp.text[:200]}"
    except Exception as exc:
        return False, None, f"Director bridge error: {exc}"


def _ingest_screenwriter(row: dict[str, Any], target: dict[str, Any]) -> tuple[bool, str | None, str | None]:
    payload = {
        "url": row["normalized_url"],
        "style_code": target["screenwriter_namespace"],
        "style_family": target["style_family"],
        "title": row.get("title") or target["name"],
    }
    try:
        with httpx.Client(timeout=180.0) as client:
            resp = client.post(
                f"{SCREENWRITER_URL}/ingest/youtube",
                json=payload,
            )
        if resp.status_code not in (200, 201):
            return False, None, f"Screenwriter HTTP {resp.status_code}: {resp.text[:200]}"
        data = resp.json()
        job_id = str(data.get("job_id") or data.get("source_key") or "")
        state = str(data.get("status") or "").lower()
        if state in ("completed", "ok", "success", "skipped"):
            return True, job_id, None
        return False, job_id, str(data.get("error_message") or data.get("detail") or "Screenwriter ingest failed")
    except Exception as exc:
        return False, None, f"Screenwriter bridge error: {exc}"


def _run_dual_agent_training(
    style_key: str, item_refs: list[list[Any]]
) -> None:
    target = get_isolated_training_target(style_key)
    if target is None:
        return
    store = IsolatedTrainingStore()
    summary = {"url": {"trained": 0, "failed": 0}, "file": {"trained": 0, "failed": 0}, "note": {"trained": 0, "failed": 0}}
    run_id = store.record_run(target["style_key"], summary)

    for ref in item_refs:
        item_type, item_id = str(ref[0]), int(ref[1])
        row = store.get_item(target["style_key"], item_type, item_id)
        if not row:
            continue
        if item_type in ("file", "note"):
            _index_text_item(store, target, row)
            updated = store.get_item(target["style_key"], item_type, item_id) or {}
            bucket = "trained" if updated.get("status") == "trained" else "failed"
            summary[item_type][bucket] += 1
            continue

        agents = _agents(row.get("target_agents"))
        store.update_item("url", item_id, status="processing", error_message=None)

        errors: list[str] = []
        director_failed = False
        director_pending = False
        screenwriter_done = "screenwriter" not in agents
        screenwriter_failed = False

        if "director" in agents:
            ok, job_id, err = _enqueue_director(row, target)
            store.update_item(
                "url",
                item_id,
                director_job_id=job_id,
                director_status="QUEUED" if ok else "ERROR",
                error_message=err,
            )
            if ok:
                director_pending = True
            else:
                director_failed = True
                errors.append(err or "Director enqueue failed")

        if "screenwriter" in agents:
            ok, job_id, err = _ingest_screenwriter(row, target)
            store.update_item(
                "url",
                item_id,
                screenwriter_job_id=job_id,
                screenwriter_status="completed" if ok else "failed",
                error_message=err,
            )
            screenwriter_done = ok
            if not ok:
                screenwriter_failed = True
                errors.append(err or "Screenwriter ingest failed")

        if director_failed or screenwriter_failed:
            store.update_item(
                "url",
                item_id,
                status="failed",
                error_message="; ".join(errors) or "Training failed",
            )
            summary["url"]["failed"] += 1
        elif director_pending or not screenwriter_done:
            store.update_item(
                "url",
                item_id,
                status="processing",
                error_message="; ".join(errors) if errors else None,
            )
        else:
            store.update_item(
                "url",
                item_id,
                status="trained",
                trained_at=time.time(),
                error_message=None,
            )
            summary["url"]["trained"] += 1

    failed = sum(bucket["failed"] for bucket in summary.values())
    store.finish_run(
        run_id,
        status="completed" if failed == 0 else "partial",
        summary=summary,
        error_message=None if failed == 0 else f"{failed} item(s) failed",
    )


def _refresh_processing_rows(store: IsolatedTrainingStore, style_key: str, max_rows: int = 5) -> None:
    """Poll the Director trainer for queued URL jobs and finalize completed rows."""
    rows = [
        row
        for row in store.list_datasets(style_key)
        if row.get("status") == "processing"
        and row.get("item_type") == "url"
        and row.get("director_job_id")
    ][:max_rows]
    target = get_isolated_training_target(style_key)
    if target is None:
        return
    for row in rows:
        job_id = row["director_job_id"]
        try:
            with httpx.Client(timeout=2.5) as client:
                resp = client.get(
                    f"{DIRECTOR_URL}/api/v1/director/jobs/{job_id}",
                    headers=_headers(),
                )
            if resp.status_code != 200:
                continue
            job = resp.json()
            director_status = str(job.get("status") or "").upper()
        except Exception:
            continue

        agents = _agents(row.get("target_agents"))
        screenwriter_done = (
            "screenwriter" not in agents
            or str(row.get("screenwriter_status") or "").lower()
            in ("completed", "ok", "success", "skipped")
        )
        screenwriter_failed = str(row.get("screenwriter_status") or "").lower() in ("failed", "error")

        if director_status == "FAILED" or screenwriter_failed:
            store.update_item(
                "url",
                row["id"],
                director_status=director_status or row.get("director_status"),
                status="failed",
                error_message=job.get("error_message") or row.get("error_message") or "Training failed",
            )
        elif director_status == "COMPLETED" and screenwriter_done:
            store.update_item(
                "url",
                row["id"],
                director_status=director_status,
                status="trained",
                trained_at=time.time(),
                error_message=None,
            )
        else:
            store.update_item(
                "url",
                row["id"],
                director_status=director_status or row.get("director_status"),
            )
