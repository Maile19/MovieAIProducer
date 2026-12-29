import asyncio
from contextlib import asynccontextmanager, contextmanager
from datetime import datetime, timezone
import hashlib
import json
import math
import re
import threading
import time
from typing import Any, Literal
from urllib.parse import urlparse
import uuid

import httpx

from fastapi import APIRouter, Depends, HTTPException, Query, status
from fastapi.responses import StreamingResponse
from pydantic import BaseModel, Field, ValidationInfo, field_validator, model_validator
from sqlalchemy import delete, func, select, update
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm.attributes import flag_modified

import logging

logger = logging.getLogger(__name__)
from backend.app.api.deps import get_current_user, get_session
from backend.app.infrastructure.database.models.screenwriter_blueprint import (
    BLUEPRINT_READINESS_LABELS,
)
from backend.app.services.screenwriter_blueprint_service import (
    blueprint_to_db_payload,
    get_active_blueprint_row,
    get_active_db_blueprint,
)
from backend.app.core.config import get_settings
from backend.app.services.scene_batch_orchestrator import (
    stamp_scenes_cast_bindings_async,
    stamp_shot_cast_bindings_async,
)
from backend.app.core.media_cleanup import safe_delete_old_media_file_async
from backend.app.domain.canon_sanitizer import (
    apply_canon_sanitization,
    generation_audit,
    sanitize_imported_character_payload,
)
from backend.app.domain.storyline_template import dialogue_mode_for_name
from backend.app.domain.blueprint_presets import (
    BlueprintRuntimeContract,
    list_master_blueprint_presets,
    resolve_blueprint_contract,
)
from backend.app.domain.catalog import normalize_extras_entries, validate_matrix_code
from backend.app.domain.director_blueprint import PolyaDirectorBlueprintEngine
from backend.app.domain import generation_log as genlog
from backend.app.domain.isolated_training_catalog import effective_project_rag_techniques
from backend.app.domain.screenwriter import (
    _STYLE_FAMILY_OPTICS_DEFAULTS,
    PolyaScreenwriterEngine,
    ProjectNarrativeContext,
    extract_project_narrative_context,
    get_act_bounds,
    get_style_family,
    parse_structured_slugline,
    _determine_scene_duration,
    derive_scene_duration_seconds,
    normalize_duration_mode,
    is_treatment_stale_for_total,
    normalize_storyboard_scale,
    resolve_dynamic_duration,
)
from backend.app.domain.storyline_template import (
    PRESERVED_SCENE_EXTRA_KEYS,
    build_beat_sheet,
    build_slugline,
    build_storyline_template,
    characters_to_blue_screen,
    clamp_total_scenes,
    dialogue_mode_for_name,
    normalize_storyline_payload,
    strict_non_verbal_lock_for_roster,
    validate_storyline,
)
from backend.app.domain.scale_feasibility import (
    ScaleFeasibilityReport,
    clamp_cold_open_range,
    evaluate_scale_feasibility,
)
from backend.app.domain.story_writer import StagedStoryWriter
from backend.app.infrastructure.database.models.auth import ProjectMemberModel, UserModel
from backend.app.infrastructure.database.models.character import (
    CharacterModel,
    CharacterStateModel,
)
from backend.app.infrastructure.database.models.project import MasterProductionBibleModel, ProjectModel
from backend.app.infrastructure.database.models.story import (
    DialogueCalibrationCacheModel,
    SceneModel,
    ShotModel,
)

router = APIRouter(tags=["Scenes & Storyboard"])


# --- Per-project generation lock (single uvicorn worker) ---------------------
# Generation handlers (treatment / generate-act / generate-range / batch-write)
# mutate the same project's scenes and treatment. A threading.Lock per project
# acquired non-blocking rejects a concurrent second request with HTTP 409
# instead of letting two generations interleave deletes and writes. The lock
# is held across await points on the event-loop thread, so a threading.Lock
# (loop-agnostic) is safe here and also works across the separate event loops
# created by asyncio.run in direct-call tests. Re-entrancy is recognized by
# owning-task identity: batch-write awaits the treatment/act handlers in the
# same task, so those nested calls proceed instead of deadlocking.
_generation_locks: dict[str, threading.Lock] = {}
_generation_lock_owners: dict[str, Any] = {}
_generation_lock_guard = threading.Lock()


@contextmanager
def _project_generation_lock(project_id: str):
    """Hold the per-project generation lock; raise HTTP 409 if already held.

    Nested acquisition from the owning task (batch-write -> treatment/act)
    is a no-op and does not release the outer lock. The outermost holder
    always releases, including on exceptions.
    """
    key = str(project_id)
    try:
        current_task = asyncio.current_task()
    except RuntimeError:
        current_task = None

    def _conflict() -> HTTPException:
        diag_parts: list[str] = []
        with _generation_registry_guard:
            reg = _generation_registry.get(key)
            run_entry = _generation_runs.get(key)
            if isinstance(reg, dict):
                if reg.get("kind"):
                    diag_parts.append(f"active_kind={reg['kind']}")
                if isinstance(reg.get("started_at"), (int, float)):
                    elapsed = max(0.0, time.monotonic() - float(reg["started_at"]))
                    diag_parts.append(f"elapsed={elapsed:.1f}s")
            if isinstance(run_entry, dict) and run_entry.get("run_id"):
                diag_parts.append(f"run_id={run_entry['run_id']}")
        suffix = f" ({', '.join(diag_parts)})" if diag_parts else ""
        logger.warning("generation_lock_conflict project=%s%s", key, suffix)
        return HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail=(
                f"Generation already in progress for project {key}: "
                f"concurrent generation requests for the same project are not allowed.{suffix}"
            ),
        )

    acquired = False
    lock: threading.Lock | None = None
    with _generation_lock_guard:
        lock = _generation_locks.get(key)
        owner = _generation_lock_owners.get(key)
        if lock is not None and current_task is not None and owner is current_task:
            acquired = False
        elif lock is not None and not lock.acquire(blocking=False):
            raise _conflict()
        else:
            if lock is None:
                lock = threading.Lock()
                _generation_locks[key] = lock
            if not lock.acquire(blocking=False):
                raise _conflict()
            _generation_lock_owners[key] = current_task
            acquired = True
    try:
        yield
    finally:
        if acquired and lock is not None:
            with _generation_lock_guard:
                if _generation_lock_owners.get(key) is current_task:
                    _generation_lock_owners.pop(key, None)
                    _generation_locks.pop(key, None)
                try:
                    lock.release()
                except RuntimeError:
                    pass


# --- Auto-Run run claim (cross-batch protection) ------------------------------
# The per-project lock above only covers ONE request. Auto-Run is a sequence
# of generate-range POSTs from one browser run; between batches another
# client could interleave inserts. A client-supplied generation_run_id
# (one UUID per Auto-Run) is claimed on the first batch and held until
# release/expiry, so a second run's batch is rejected with 409 in the gap.
GENERATION_RUN_TTL_SECONDS = 3600.0
# A tab closed mid-Auto-Run never releases its claim, and the TTL alone
# would reject every batch from a new tab for an hour. The claim refreshes
# on every batch POST, so once a foreign claim has been idle past this
# grace window AND no generation task is active for the project, the
# claim is stale (owner gone) and may be taken over. A live Auto-Run
# re-claims within seconds between batches and registers its task while a
# batch executes, so both signals together keep the gap protected.
GENERATION_RUN_STALE_TAKEOVER_SECONDS = 90.0
_generation_runs: dict[str, dict[str, Any]] = {}


def _claim_generation_run(project_id: str, run_id: str | None) -> None:
    if not run_id:
        return
    key = str(project_id)
    now = time.monotonic()
    with _generation_registry_guard:
        existing = _generation_runs.get(key)
        if existing is not None and float(existing.get("expires_at") or 0) <= now:
            _generation_runs.pop(key, None)
            existing = None
        if existing is not None and existing.get("run_id") != run_id:
            last_claim_at = float(
                existing.get("updated_at") or existing.get("started_at") or now
            )
            previous = _generation_registry.get(key)
            previous_task = previous.get("task") if previous else None
            previous_task_active = previous_task is not None and not previous_task.done()
            if (
                now - last_claim_at >= GENERATION_RUN_STALE_TAKEOVER_SECONDS
                and not previous_task_active
            ):
                _generation_runs.pop(key, None)
                existing = None
            else:
                raise HTTPException(
                    status_code=status.HTTP_409_CONFLICT,
                    detail=(
                        f"Generation run {existing.get('run_id')} is active for project {key}; "
                        "a second Auto-Run may not interleave batches. Release the active run first."
                    ),
                )
        if existing is None:
            _generation_runs[key] = {
                "run_id": run_id,
                "started_at": now,
                "updated_at": now,
                "expires_at": now + GENERATION_RUN_TTL_SECONDS,
            }
        else:
            existing["updated_at"] = now
            existing["expires_at"] = now + GENERATION_RUN_TTL_SECONDS


def _release_generation_run(project_id: str, run_id: str | None) -> bool:
    if not run_id:
        return False
    with _generation_registry_guard:
        entry = _generation_runs.get(str(project_id))
        if entry is not None and entry.get("run_id") == run_id:
            _generation_runs.pop(str(project_id), None)
            return True
    return False


# --- Generation registry: explicit cancel + status (Agent 2) -----------------
# One in-flight generation per project (the lock above already rejects
# concurrent runs with 409). The registry records the owning task + a
# per-run cancel event so POST .../generation/cancel can stop exactly
# that run: the event wakes the screenwriter engine's LLM waits, and
# task.cancel() interrupts any await (e.g. a mocked/slow LLM call) the
# event cannot reach. Cancel is scoped by project_id + event identity,
# so cancelling one project/run never touches another. Nested calls
# from the owning task (batch-write -> act/treatment) reuse the outer
# registration instead of clobbering it.
_generation_registry: dict[str, dict[str, Any]] = {}
_generation_registry_guard = threading.Lock()


def _register_generation(project_id: str, kind: str) -> tuple[asyncio.Event, bool]:
    key = str(project_id)
    try:
        task = asyncio.current_task()
    except RuntimeError:
        task = None
    with _generation_registry_guard:
        existing = _generation_registry.get(key)
        if (
            existing is not None
            and task is not None
            and existing.get("task") is task
            and not task.done()
        ):
            return existing["event"], False
        event = asyncio.Event()
        _generation_registry[key] = {
            "event": event,
            "task": task,
            "kind": kind,
            "status": "running",
            "started_at": time.monotonic(),
        }
        return event, True


def _finish_generation(
    project_id: str, event: asyncio.Event, status_value: str, detail: str = "", *, keep_open: bool = False
) -> None:
    matched = False
    with _generation_registry_guard:
        entry = _generation_registry.get(str(project_id))
        if entry is not None and entry.get("event") is event:
            if keep_open:
                # End one batch of a multi-batch Auto-Run without closing
                # the run: registry stays owned by the same run_id.
                entry["status"] = "running"
                entry["task"] = None
            else:
                entry["status"] = status_value
                entry["task"] = None
            matched = True
    if matched:
        # Bounded detail so a verbose exception cannot flood the live log;
        # the full traceback belongs in the server log (logger.error).
        genlog.finish_session(str(project_id), status_value, detail=(detail or "")[:600], keep_open=keep_open)


def _attach_cancel_event(engine: Any, project_id: str) -> Any:
    """Wire the active generation's cancel event onto an engine instance.

    Also attaches ``generation_project_id`` so engine ``_genlog`` progress
    events (treatment/beat-sheet stages) reach the Live Generation Log
    panel instead of only the heartbeat timer.
    """
    event = _current_cancel_event(project_id)
    if event is not None:
        try:
            engine.cancel_event = event
        except Exception:
            pass
    try:
        engine.generation_project_id = str(project_id)
    except Exception:
        pass
    return engine


def _current_cancel_event(project_id: str) -> asyncio.Event | None:
    """Cancel event of the generation owning the current task, if any."""
    try:
        task = asyncio.current_task()
    except RuntimeError:
        return None
    if task is None:
        return None
    with _generation_registry_guard:
        entry = _generation_registry.get(str(project_id))
    if entry is not None and entry.get("task") is task:
        return entry["event"]
    return None


def _generation_status(project_id: str) -> dict[str, Any]:
    with _generation_registry_guard:
        entry = _generation_registry.get(str(project_id))
        if entry is None:
            base = {"status": "idle", "kind": None, "running": False}
        else:
            task = entry.get("task")
            base = {
                "status": entry.get("status", "idle"),
                "kind": entry.get("kind"),
                "running": bool(task is not None and not task.done()),
            }
    base["log"] = genlog.snapshot(str(project_id))
    return base


def _cancel_generation(project_id: str) -> dict[str, Any]:
    key = str(project_id)
    with _generation_registry_guard:
        entry = _generation_registry.get(key)
        if entry is None:
            genlog.record_activity(key, "Cancel diminta — tidak ada generasi aktif (status=idle)")
            return {"status": "idle", "kind": None, "running": False, "cancelled": False}
        task = entry.get("task")
        if task is None or task.done():
            genlog.record_activity(
                key,
                f"Cancel diminta — tidak ada generasi aktif (status={entry.get('status', 'idle')})",
            )
            return {
                "status": entry.get("status", "idle"),
                "kind": entry.get("kind"),
                "running": False,
                "cancelled": False,
            }
        entry["status"] = "cancelled"
        entry["event"].set()
    genlog.emit(key, "cancel", "Cancel diminta — menghentikan generasi yang berjalan…", level="warn")
    task.cancel()
    return {"status": "cancelled", "kind": entry.get("kind"), "running": True, "cancelled": True}


async def _generation_heartbeat(project_id: str, kind: str) -> None:
    """Emit a liveness entry every 7s so a long LLM wait never looks frozen."""
    try:
        while True:
            await asyncio.sleep(7)
            elapsed = genlog.elapsed_seconds(str(project_id))
            suffix = f" — elapsed {elapsed:g}s" if elapsed is not None else ""
            genlog.emit(
                str(project_id),
                "heartbeat",
                f"Still processing {kind}…{suffix}",
            )
    except asyncio.CancelledError:
        return


_LLM_SECRET_PATTERNS = (
    (re.compile(r"(?i)(bearer\s+)[A-Za-z0-9._\-+/=]+"), r"\1[REDACTED]"),
    (re.compile(r"\bsk-[A-Za-z0-9_\-]{8,}\b"), "[REDACTED]"),
    (re.compile(r"\bAIza[A-Za-z0-9_\-]{12,}\b"), "[REDACTED]"),
    (re.compile(r"(?i)((?:api[_-]?key|token|password|secret)\s*[=:]\s*)[^\s&\"',;]+"), r"\1[REDACTED]"),
    (re.compile(r"(https?://)[^/@\s]+:[^/@\s]+@"), r"\1[REDACTED]@"),
)
_UPSTREAM_STATUS_RE = re.compile(r"\bHTTP\s+(\d{3})\b", re.IGNORECASE)
_RETRY_AFTER_TEXT_RE = re.compile(
    r"(?:retry[- ]after|reset\s+after|try\s+again\s+in)\s*[:=]?\s*(\d+(?:\.\d+)?)\s*s?\b",
    re.IGNORECASE,
)


def _sanitize_llm_error_text(raw: Any, max_len: int = 500) -> str:
    text = str(raw or "").strip()
    for pat, repl in _LLM_SECRET_PATTERNS:
        text = pat.sub(repl, text)
    if len(text) > max_len:
        text = text[:max_len].rstrip() + "…"
    return text


def _iter_exc_chain(exc: BaseException):
    seen: set[int] = set()
    curr: BaseException | None = exc
    while curr is not None and id(curr) not in seen:
        seen.add(id(curr))
        yield curr
        curr = curr.__cause__ or curr.__context__


def _is_llm_timeout_error(exc: BaseException) -> bool:
    for item in _iter_exc_chain(exc):
        if isinstance(item, (TimeoutError, asyncio.TimeoutError, httpx.TimeoutException)):
            return True
        low = str(item or "").lower()
        if any(
            token in low
            for token in (
                "batch deadline exceeded",
                "readtimeout",
                "connecttimeout",
                "writetimeout",
                "pooltimeout",
                "timed out",
                "http 504",
                "gateway timeout",
            )
        ):
            return True
    return False


def _extract_upstream_http_status(exc: BaseException, prov: dict[str, Any]) -> int | None:
    for item in _iter_exc_chain(exc):
        m = _UPSTREAM_STATUS_RE.search(str(item or ""))
        if m:
            try:
                return int(m.group(1))
            except ValueError:
                pass
    raw = prov.get("http_status")
    if isinstance(raw, int) and raw != 200:
        return raw
    return None


def _raise_canonical_llm_http_error(
    exc: BaseException,
    *,
    writer: Any = None,
    label: str,
    preserve_invalid_act_422: bool = False,
    invalid_act_detail: str | None = None,
    preserve_value_error_422: bool = False,
) -> None:
    """Normalize upstream LLM exceptions to canonical HTTP 502/504 responses."""
    if isinstance(exc, (asyncio.CancelledError, HTTPException)):
        raise exc
    if preserve_invalid_act_422 and isinstance(exc, ValueError) and "Invalid act number" in str(exc):
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
            detail=invalid_act_detail or str(exc),
        ) from exc
    if preserve_value_error_422 and isinstance(exc, ValueError):
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
            detail=str(exc),
        ) from exc

    prov_raw = getattr(writer, "last_call_provenance", None)
    prov = prov_raw if isinstance(prov_raw, dict) else {}
    upstream_status = _extract_upstream_http_status(exc, prov)
    is_timeout = _is_llm_timeout_error(exc) or upstream_status == 504

    headers: dict[str, str] = {}
    retry_after_s: int | None = None
    if is_timeout:
        http_status = status.HTTP_504_GATEWAY_TIMEOUT
        error_code = "llm_upstream_timeout" if upstream_status == 504 else "llm_timeout"
    elif upstream_status in (401, 403):
        http_status = status.HTTP_502_BAD_GATEWAY
        error_code = "llm_upstream_auth_error"
    elif upstream_status == 429:
        http_status = status.HTTP_502_BAD_GATEWAY
        error_code = "llm_upstream_rate_limited"
        raw_cd = prov.get("provider_cooldown_s")
        if isinstance(raw_cd, (int, float)) and raw_cd > 0:
            retry_after_s = max(1, int(math.ceil(float(raw_cd))))
        else:
            m = _RETRY_AFTER_TEXT_RE.search(str(exc or ""))
            if m:
                try:
                    val = float(m.group(1))
                    if val > 0:
                        retry_after_s = max(1, int(math.ceil(val)))
                except ValueError:
                    retry_after_s = None
        if retry_after_s is not None:
            headers["Retry-After"] = str(retry_after_s)
    else:
        http_status = status.HTTP_502_BAD_GATEWAY
        error_code = "llm_upstream_error"

    request_id = str(prov.get("request_id") or "").strip() or None
    model_actual = str(prov.get("model_actual") or prov.get("model") or "").strip() or None
    attempts = prov.get("attempts")
    headers["X-LLM-Error-Code"] = error_code
    if request_id:
        headers["X-Request-Id"] = request_id

    diag_parts = [f"code={error_code}"]
    if upstream_status is not None:
        diag_parts.append(f"upstream_status={upstream_status}")
    if retry_after_s is not None:
        diag_parts.append(f"retry_after={retry_after_s}s")
    if request_id:
        diag_parts.append(f"request_id={request_id}")
    if model_actual:
        diag_parts.append(f"model_actual={model_actual}")
    if isinstance(attempts, int) and attempts >= 0:
        diag_parts.append(f"attempts={attempts}")

    safe_msg = _sanitize_llm_error_text(exc)
    verb = "timed out" if http_status == status.HTTP_504_GATEWAY_TIMEOUT else "failed"
    raise HTTPException(
        status_code=http_status,
        detail=f"{label} {verb}: {safe_msg} [{', '.join(diag_parts)}]",
        headers=headers,
    ) from exc


@asynccontextmanager
async def _tracked_generation(project_id: str, kind: str, *, run_id: str | None = None):
    event, owned = _register_generation(project_id, kind)
    heartbeat_task: asyncio.Task | None = None
    if owned:
        genlog.start_session(str(project_id), kind, run_id=run_id)
        heartbeat_task = asyncio.create_task(
            _generation_heartbeat(str(project_id), kind)
        )
    try:
        yield event
    except asyncio.CancelledError as exc:
        if owned:
            _finish_generation(project_id, event, "cancelled", detail=str(exc) or "cancelled")
        raise
    except TimeoutError as exc:
        if owned:
            _finish_generation(project_id, event, "timeout", detail=_sanitize_llm_error_text(exc))
        raise
    except HTTPException as exc:
        if owned:
            final_status = "timeout" if exc.status_code == status.HTTP_504_GATEWAY_TIMEOUT else "failed"
            logger.error(
                "generation %s project=%s kind=%s status=%s: %s",
                final_status, project_id, kind, exc.status_code, exc.detail,
            )
            _finish_generation(project_id, event, final_status, detail=_sanitize_llm_error_text(exc.detail))
        raise
    except Exception as exc:
        if owned:
            logger.error(
                "generation failed project=%s kind=%s: %s",
                project_id, kind, _sanitize_llm_error_text(exc), exc_info=True,
            )
            _finish_generation(project_id, event, "failed", detail=_sanitize_llm_error_text(exc))
        raise
    else:
        if owned:
            _finish_generation(project_id, event, "completed", keep_open=run_id is not None)
    finally:
        if heartbeat_task is not None:
            heartbeat_task.cancel()


def _distribute_dialogue_lines(shots: list[dict[str, Any]], lines: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Distribute multi-line dialogue across a scene's shots in order.

    Multi-speaker scenes keep "Speaker: line" prefixes so evaluation and
    exports preserve attribution; single-speaker scenes keep raw lines
    (backward compatible with the historical single-line schema).
    """
    usable = [
        item for item in (lines or [])
        if isinstance(item, dict) and str(item.get("line") or "").strip()
    ]
    if not shots or not usable:
        return shots
    multi_speaker = len({str(i.get("speaker") or "").strip() for i in usable if str(i.get("speaker") or "").strip()}) > 1

    def _fmt(item: dict[str, Any]) -> str:
        speaker = str(item.get("speaker") or "").strip()
        text = str(item.get("line") or "").strip()
        return f"{speaker}: {text}" if multi_speaker and speaker else text

    per_shot = -(-len(usable) // len(shots))  # ceil
    for idx, shot in enumerate(shots):
        chunk = usable[idx * per_shot:(idx + 1) * per_shot] or [usable[-1]]
        shot["dialogue"] = " / ".join(_fmt(c) for c in chunk)
    return shots


VALID_SCENE_STATUSES = {
    "PLANNED",
    "GENERATING",
    "QC_PASSED",
    "COMPLETED",
    "FALLBACK",
    "IN_PROGRESS",
    "APPROVED",
    "LOCKED",
}


def _normalize_and_validate_scene_status(value: str | None) -> str | None:
    if value is None:
        return None
    normalized = value.strip().upper()
    if not normalized or normalized not in VALID_SCENE_STATUSES:
        allowed = ", ".join(sorted(VALID_SCENE_STATUSES))
        raise ValueError(f"Invalid scene status '{value}'. Allowed values: {allowed}")
    return normalized


def _parse_scene_uuid(scene_id: str) -> uuid.UUID:
    try:
        return uuid.UUID(scene_id)
    except ValueError:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="Invalid scene UUID")




def _llm_scene_duration(scene_info: dict[str, Any]) -> Any:
    """First LLM-provided scene duration in Screenwriter v6.1 scene output."""
    for key in ("duration_seconds", "duration_target", "target_duration", "estimated_duration_seconds"):
        if key in scene_info and scene_info.get(key) is not None:
            return scene_info.get(key)
    return None


def _clamp_duration_before(value: Any) -> Any:
    """Clamp a manual duration_target >=10s to the 9.0s dynamic ceiling."""
    if isinstance(value, bool) or value is None:
        return value
    try:
        numeric = float(value)  # type: ignore[arg-type]
    except (TypeError, ValueError):
        return value
    if numeric == 10.0:
        # Exactly-10 boundary clamps to 9.0 (strict <10s); values >10 keep
        # the field's le=10.0 constraint and are rejected with 422.
        resolved, _ = resolve_dynamic_duration(numeric)
        return resolved
    return value


def _normalize_mode_before(value: Any) -> Any:
    """Normalize legacy flat duration modes to dynamic (never rejects)."""
    if value is None:
        return "dynamic"
    return normalize_duration_mode(value)


class SceneCreateRequest(BaseModel):
    act_number: int = Field(default=1, ge=1, le=5, description="Act 1 to 5")
    scene_number: int = Field(default=1, ge=1, le=1000, description="Scene number 1 to 1000")
    slugline: str = Field(default="INT. LOCATION - DAY", max_length=255)
    narrative_goal: str = Field(default="", description="Dramatic goal of the scene")
    duration_target: float = Field(default=9.0, ge=1.0, le=10.0, description="Target seconds (dynamic mode; strictly < 10s enforced, >=10s clamps to 9.0)")
    status: str = Field(default="PLANNED", description="PLANNED, GENERATING, QC_PASSED, COMPLETED, FALLBACK, IN_PROGRESS, APPROVED, LOCKED")
    generate_blueprint: bool = Field(default=False, description="If True, auto-generate standard 4-Act blueprint")
    total_scenes: int = Field(default=50, ge=1, le=500, description="Total scenes for blueprint (50, 100, 200, 300, 400, 450)")
    storyboard_scale: int | None = Field(default=None, description="Pre-Blueprint storyboard scale (50|100|200|300|400|450); overrides total_scenes when set")
    duration_mode: str = Field(default="dynamic", description="Pacing profile: dynamic (Screenwriter v6.1, strictly <10s); legacy flat modes normalize to dynamic")
    auto_split_shots: bool = Field(default=True, description="If True, auto-generate calibrated shots matching target duration")
    clear_existing: bool = Field(default=False, description="If True, clears existing scenes before generating new blueprint")

    @field_validator("status")
    @classmethod
    def _validate_create_status(cls, value: str) -> str:
        return _normalize_and_validate_scene_status(value) or "PLANNED"

    @field_validator("duration_mode", mode="before")
    @classmethod
    def _normalize_duration_mode(cls, value: Any) -> Any:
        return _normalize_mode_before(value)

    @field_validator("duration_target", mode="before")
    @classmethod
    def _clamp_duration_target(cls, value: Any) -> Any:
        return _clamp_duration_before(value)

    @model_validator(mode="after")
    def _apply_storyboard_scale(self) -> Any:
        if getattr(self, "storyboard_scale", None) is not None:
            self.total_scenes = normalize_storyboard_scale(
                self.storyboard_scale, default=getattr(self, "total_scenes", None) or 50
            )
        return self


class SceneUpdateRequest(BaseModel):
    slugline: str | None = None
    narrative_goal: str | None = None
    scene_metadata: dict[str, Any] | None = None
    duration_target: float | None = Field(default=None, ge=1.0, le=10.0)
    status: str | None = None
    dialogue: str | None = None
    camera_code: str | None = None
    lighting_code: str | None = None
    transition_type: str | None = None
    audio_lead_seconds: float | None = None
    auto_split_shots: bool = Field(default=False, description="If True, automatically generate or adjust shots to match target duration")

    @field_validator("status")
    @classmethod
    def _validate_update_status(cls, value: str | None) -> str | None:
        return _normalize_and_validate_scene_status(value)

    @field_validator("duration_target", mode="before")
    @classmethod
    def _clamp_duration_target(cls, value: Any) -> Any:
        return _clamp_duration_before(value)


class DirectorPolishRequest(BaseModel):
    slugline: str | None = None
    narrative_goal: str | None = None
    dialogue: str | None = None
    style_code: str = "#Style 01"
    camera_code: str | None = None
    lighting_code: str | None = None

    @field_validator("style_code", "camera_code", "lighting_code")
    @classmethod
    def _validate_polish_matrix_codes(cls, value: str | None, info: ValidationInfo) -> str | None:
        return validate_matrix_code(info.field_name or "", value)


class DirectorAdvisorRequest(BaseModel):
    shot_id: str | None = Field(default=None, description="Optional target shot UUID inside this scene")
    focus: Literal["staging", "optics", "lighting", "continuity", "all"] = Field(
        default="all",
        description="Advisory axis focus",
    )
    intent_notes: str | None = Field(default=None, description="Optional showrunner intent notes")
    include_rag: bool = Field(default=True, description="Include Polia Director RAG (8765) context")


class SceneAutoSplitRequest(BaseModel):
    target_duration: float | None = Field(default=None, ge=1.0, le=10.0, description="Target duration in seconds (dynamic; strictly <10s enforced, >=10s clamps to 9.0)")

    @field_validator("target_duration", mode="before")
    @classmethod
    def _clamp_target_duration(cls, value: Any) -> Any:
        return _clamp_duration_before(value)
    coverage_style: str = Field(
        default="classic_coverage",
        description="Coverage strategy: classic_coverage | visceral_oner | rapid_montage | intimate_subtext",
    )


class LlmConfigOverride(BaseModel):
    """Per-request LLM overrides; empty/missing fields mean backend .env defaults.

    The api_key is only forwarded to the upstream LLM call; it is never
    logged, persisted, or returned in any response.
    """

    provider_name: str | None = Field(default=None, description="Display name for the configured provider")
    base_url: str | None = Field(default=None, description="OpenAI-compatible base URL override")
    api_key: str | None = Field(default=None, description="API key override (never returned)")
    model: str | None = Field(default=None, description="Model override for this request")


def _engine_kwargs_from_llm_config(llm_config: LlmConfigOverride | None) -> dict[str, Any]:
    """Map an LlmConfigOverride to PolyaScreenwriterEngine kwargs (empty -> omitted)."""
    if llm_config is None:
        return {}
    kwargs: dict[str, Any] = {}
    provider_name = (llm_config.provider_name or "").strip()
    if provider_name:
        kwargs["provider_name"] = provider_name
    for field_name in ("base_url", "api_key", "model"):
        value = (getattr(llm_config, field_name, None) or "").strip()
        if value:
            kwargs[field_name] = value
    return kwargs


def _full_card_kwargs(llm_config: LlmConfigOverride | None) -> dict[str, Any]:
    """Forward an explicit generate-page card to the treatment writers.

    Complete cards (base_url + api_key + model) pass through unchanged. A
    card that names its model and endpoint is also honoured when the api_key
    is blank/masked (browser only stored a masked placeholder): the endpoint
    and model stay authoritative and the backend key is used. Cards without
    an explicit model preserve historical phase/Settings routing.
    """
    kwargs = _engine_kwargs_from_llm_config(llm_config)
    if kwargs.get("model") and (kwargs.get("base_url") or kwargs.get("api_key")):
        return kwargs
    if {"base_url", "api_key", "model"} <= kwargs.keys():
        return kwargs
    return {}


# 9Router combos verified on GET /v1/models (plus the configured phase
# models below, which always stay allowed when reconfigured via env).
_KNOWN_ROUTER_MODELS = frozenset(
    {"geminis", "agy", "gimage", "open1", "muse", "openrouter", "aiqou", "movieai"}
)


def _scene_engine_kwargs_from_llm_config(
    llm_config: LlmConfigOverride | None,
) -> dict[str, Any]:
    """Safe per-request overrides for scene/act/range/batch writers.

    Explicit card values are caller-authoritative. Complete off-router cards
    and custom local-router model identifiers pass through unchanged; empty
    fields continue to use the backend phase/Settings defaults. Credentials
    and model values are never included in resolver warning logs.
    """
    kwargs = _engine_kwargs_from_llm_config(llm_config)
    if not kwargs:
        return {}
    settings = get_settings()
    # Preserve every explicit card field, including custom model identifiers
    # (e.g. Mixtral) and off-router endpoints. Do not silently sanitize back
    # to phase routing; runtime attempts record any explicit fallback instead.
    return kwargs


class BlueprintTreatmentRequest(BaseModel):
    total_scenes: int | None = Field(default=None, ge=1, le=500, description="Total scenes; omit/None for drama-derived count (Q1), or explicit cap/total")
    storyboard_scale: int | None = Field(default=None, description="Pre-Blueprint storyboard scale (50|100|200|300|400|450); overrides total_scenes when set")
    duration_mode: str = Field(default="dynamic", description="dynamic (Screenwriter v6.1, strictly <10s); legacy flat modes normalize to dynamic")
    premise: str = Field(default="", description="Story premise / concept from director")
    clear_existing: bool = Field(default=False, description="Clear existing scenes if re-generating")
    structure_type: str = Field(default="4_act", description="3_act | 4_act | youtube_viral | 5_act")
    enable_cold_open: bool | None = Field(
        default=None,
        description="Explicit Cold Open override; defaults to True for youtube_viral or preset cold_open_30s",
    )
    selected_treatment: dict[str, Any] | None = Field(
        default=None,
        description="Optional user-selected pitch variant from /blueprint/treatment-variants to lock directly",
    )
    preset_id: str | None = Field(
        default=None,
        description="Master Blueprint Preset ID (STEP 1: neutral; STEP 2 injects the new blueprint)",
    )
    user_overrides: dict[str, Any] | None = Field(
        default=None,
        description="Creator modular overrides (retention_blocks, cold_open_mode, tone_shift, custom_reference_hooks)",
    )
    llm_config: LlmConfigOverride | None = Field(
        default=None,
        description="Optional per-request LLM overrides; empty fields use backend .env defaults",
    )
    allow_cast_generation: bool = Field(default=False, description="Explicit opt-in to generate with an EMPTY cast registry (Stage 2 cast lock; default locks generation until a cast exists)")
    acknowledge_scale_stretch: bool = Field(default=False, description="Explicit opt-in acknowledging HIGH/CRITICAL scale-feasibility (padding) risk, or 400+ saga scale without an arc manifest")
    scale_arc_manifest: list[dict[str, Any]] | None = Field(default=None, description="Explicit arc/episode manifest for 400+ scenes (entries with start_scene/end_scene)")
    premise_signals: dict[str, Any] | None = Field(default=None, description="Optional capacity signals: subplot_count, faction_count, location_count, complexity_markers, capacity_threads")
    duration_seconds: float | None = Field(default=None, ge=0.1, le=600.0, description="Optional per-scene duration contract seconds for runtime/feasibility estimation")


    @field_validator("duration_mode", mode="before")
    @classmethod
    def _normalize_duration_mode(cls, value: Any) -> Any:
        return _normalize_mode_before(value)

    @model_validator(mode="after")
    def _apply_storyboard_scale(self) -> Any:
        if getattr(self, "storyboard_scale", None) is not None:
            self.total_scenes = normalize_storyboard_scale(
                self.storyboard_scale, default=getattr(self, "total_scenes", None) or 50
            )
        return self


class BlueprintActGenerateRequest(BaseModel):
    enforce_signoffs: bool = Field(default=True, description="Require S03 APPROVE before Acts 3+; batch-write sets False (it generates its own treatment in-run)")
    act_number: int = Field(ge=1, le=5, description="Act to generate: 1 to 5")
    total_scenes: int = Field(default=50, ge=1, le=500, description="Total scenes planned")
    storyboard_scale: int | None = Field(default=None, description="Pre-Blueprint storyboard scale (50|100|200|300|400|450); overrides total_scenes when set")
    duration_mode: str = Field(default="dynamic", description="dynamic (Screenwriter v6.1, strictly <10s); legacy flat modes normalize to dynamic")
    auto_split_shots: bool = Field(default=True, description="Auto-split shots per scene")
    structure_type: str = Field(default="4_act", description="3_act | 4_act | youtube_viral | 5_act")
    enable_cold_open: bool | None = Field(
        default=None,
        description="Explicit Cold Open override; defaults to True for youtube_viral or preset cold_open_30s",
    )
    preset_id: str | None = Field(default=None, description="Optional Master Blueprint Preset ID override")
    user_overrides: dict[str, Any] | None = Field(default=None, description="Optional creator modular overrides")
    llm_config: LlmConfigOverride | None = Field(
        default=None,
        description="Optional per-request LLM overrides; empty fields use backend .env defaults",
    )
    allow_cast_generation: bool = Field(default=False, description="Explicit opt-in to generate with an EMPTY cast registry (Stage 2 cast lock; default locks generation until a cast exists)")
    acknowledge_scale_stretch: bool = Field(default=False, description="Explicit opt-in acknowledging HIGH/CRITICAL scale-feasibility (padding) risk, or 400+ saga scale without an arc manifest")
    scale_arc_manifest: list[dict[str, Any]] | None = Field(default=None, description="Explicit arc/episode manifest for 400+ scenes (entries with start_scene/end_scene)")
    premise_signals: dict[str, Any] | None = Field(default=None, description="Optional capacity signals: subplot_count, faction_count, location_count, complexity_markers, capacity_threads")
    duration_seconds: float | None = Field(default=None, ge=0.1, le=600.0, description="Optional per-scene duration contract seconds for runtime/feasibility estimation")
    generation_run_id: str | None = Field(default=None, description="Optional run id (one UUID per browser run); claimed so a second run cannot interleave")
    allow_style_genre_mismatch: bool = Field(default=False, description="Explicit operator override allowing target_style_code to differ from genre/slugline markers")


    @field_validator("duration_mode", mode="before")
    @classmethod
    def _normalize_duration_mode(cls, value: Any) -> Any:
        return _normalize_mode_before(value)

    @model_validator(mode="after")
    def _apply_storyboard_scale(self) -> Any:
        if getattr(self, "storyboard_scale", None) is not None:
            self.total_scenes = normalize_storyboard_scale(
                self.storyboard_scale, default=getattr(self, "total_scenes", None) or 50
            )
        return self


class BlueprintBatchWriteRequest(BaseModel):
    total_scenes: int | None = Field(default=None, ge=1, le=500, description="Omit/None for drama-derived count (Q1)")
    storyboard_scale: int | None = Field(default=None, description="Pre-Blueprint storyboard scale (50|100|200|300|400|450); overrides total_scenes when set")
    duration_mode: str = Field(default="dynamic", description="dynamic (strictly <10s); legacy flat modes normalize to dynamic")
    premise: str = Field(default="")
    auto_split_shots: bool = Field(default=True)
    clear_existing: bool = Field(default=True)
    structure_type: str = Field(default="4_act")
    enable_cold_open: bool | None = Field(
        default=None,
        description="Explicit Cold Open override; defaults to True for youtube_viral or preset cold_open_30s",
    )
    preset_id: str | None = Field(default=None, description="Master Blueprint Preset ID")
    user_overrides: dict[str, Any] | None = Field(default=None, description="Creator modular overrides")
    llm_config: LlmConfigOverride | None = Field(
        default=None,
        description="Optional per-request LLM overrides; empty fields use backend .env defaults",
    )
    allow_cast_generation: bool = Field(default=False, description="Explicit opt-in to generate with an EMPTY cast registry (Stage 2 cast lock; default locks generation until a cast exists)")
    acknowledge_scale_stretch: bool = Field(default=False, description="Explicit opt-in acknowledging HIGH/CRITICAL scale-feasibility (padding) risk, or 400+ saga scale without an arc manifest")
    scale_arc_manifest: list[dict[str, Any]] | None = Field(default=None, description="Explicit arc/episode manifest for 400+ scenes (entries with start_scene/end_scene)")
    premise_signals: dict[str, Any] | None = Field(default=None, description="Optional capacity signals: subplot_count, faction_count, location_count, complexity_markers, capacity_threads")
    duration_seconds: float | None = Field(default=None, ge=0.1, le=600.0, description="Optional per-scene duration contract seconds for runtime/feasibility estimation")


    @field_validator("duration_mode", mode="before")
    @classmethod
    def _normalize_duration_mode(cls, value: Any) -> Any:
        return _normalize_mode_before(value)

    @model_validator(mode="after")
    def _apply_storyboard_scale(self) -> Any:
        if getattr(self, "storyboard_scale", None) is not None:
            self.total_scenes = normalize_storyboard_scale(
                self.storyboard_scale, default=getattr(self, "total_scenes", None) or 50
            )
        return self


class BlueprintGenerateRangeRequest(BaseModel):
    start_scene: int = Field(description="First scene of the inclusive range (1-based)")
    end_scene: int = Field(description="Last scene of the inclusive range (1-based)")
    total_scenes: int = Field(default=50, ge=1, le=500, description="Total scenes planned for the film")
    storyboard_scale: int | None = Field(default=None, description="Pre-Blueprint storyboard scale (50|100|200|300|400|450); overrides total_scenes when set")
    structure_type: str | None = Field(default=None, description="3_act | 4_act | youtube_viral | 5_act")
    duration_mode: str = Field(default="dynamic", description="dynamic (Screenwriter v6.1, strictly <10s); legacy flat modes normalize to dynamic")
    auto_split_shots: bool = Field(default=True, description="Auto-split shots per scene")
    enable_cold_open: bool | None = Field(default=None, description="Explicit Cold Open override")
    preset_id: str | None = Field(default=None, description="Optional Master Blueprint Preset ID override")
    user_overrides: dict[str, Any] | None = Field(default=None, description="Optional creator modular overrides")
    llm_config: LlmConfigOverride | None = Field(
        default=None,
        description="Optional per-request LLM overrides; empty fields use backend .env defaults",
    )
    allow_cast_generation: bool = Field(default=False, description="Explicit opt-in to generate with an EMPTY cast registry (Stage 2 cast lock; default locks generation until a cast exists)")
    acknowledge_scale_stretch: bool = Field(default=False, description="Explicit opt-in acknowledging HIGH/CRITICAL scale-feasibility (padding) risk, or 400+ saga scale without an arc manifest")
    scale_arc_manifest: list[dict[str, Any]] | None = Field(default=None, description="Explicit arc/episode manifest for 400+ scenes (entries with start_scene/end_scene)")
    premise_signals: dict[str, Any] | None = Field(default=None, description="Optional capacity signals: subplot_count, faction_count, location_count, complexity_markers, capacity_threads")
    duration_seconds: float | None = Field(default=None, ge=0.1, le=600.0, description="Optional per-scene duration contract seconds for runtime/feasibility estimation")
    batch_size: int | None = Field(default=None, description="Optional client batch hint; validated 1..15")
    generation_run_id: str | None = Field(default=None, description="Optional Auto-Run id (one UUID per multi-batch run); held across batches until released/expired")
    allow_style_genre_mismatch: bool = Field(default=False, description="Explicit operator override allowing target_style_code to differ from genre/slugline markers")


    @field_validator("duration_mode", mode="before")
    @classmethod
    def _normalize_duration_mode(cls, value: Any) -> Any:
        return _normalize_mode_before(value)

    @model_validator(mode="after")
    def _apply_storyboard_scale(self) -> Any:
        if getattr(self, "storyboard_scale", None) is not None:
            self.total_scenes = normalize_storyboard_scale(
                self.storyboard_scale, default=getattr(self, "total_scenes", None) or 50
            )
        return self


class ScalePreflightRequest(BaseModel):
    """Informational scale/duration feasibility evaluation (never blocks)."""

    total_scenes: int = Field(default=50, ge=1, le=500, description="Requested total scenes (50, 100, 150, 200, 400+)")
    storyboard_scale: int | None = Field(default=None, description="Pre-Blueprint storyboard scale; overrides total_scenes when set")
    duration_mode: str = Field(default="dynamic", description="dynamic (strictly <10s/scene); legacy flat modes are estimated at their flat pacing")
    duration_seconds: float | None = Field(default=None, ge=0.1, le=600.0, description="Optional per-scene duration contract seconds")
    structure_type: str = Field(default="4_act", description="3_act | 4_act | youtube_viral | 5_act")
    premise: str = Field(default="", description="Story premise text (defaults to the project's synopsis/premise)")
    premise_signals: dict[str, Any] | None = Field(default=None, description="Optional capacity signals: subplot_count, faction_count, location_count, complexity_markers, capacity_threads, cast_count")
    cast_count: int | None = Field(default=None, ge=0, le=200, description="Registered cast depth; omit to derive from the project cast registry")
    preset_total_scenes: int | None = Field(default=None, ge=1, le=500, description="Stale preset scale to audit against the requested total; omit to derive from preset_data/saved contract")
    acknowledge_scale_stretch: bool = Field(default=False, description="Whether the caller acknowledges the scale stretch (affects is_blocked only)")
    scale_arc_manifest: list[dict[str, Any]] | None = Field(default=None, description="Explicit arc/episode manifest for 400+ scenes")

    @field_validator("duration_mode", mode="before")
    @classmethod
    def _normalize_duration_mode(cls, value: Any) -> Any:
        # Preserve flat_* spellings for estimation (the evaluator warns);
        # non-flat unknown modes normalize to dynamic.
        if isinstance(value, str) and value.strip().lower().startswith("flat"):
            return value.strip().lower()
        return _normalize_mode_before(value)

    @model_validator(mode="after")
    def _apply_storyboard_scale(self) -> Any:
        if getattr(self, "storyboard_scale", None) is not None:
            self.total_scenes = normalize_storyboard_scale(
                self.storyboard_scale, default=getattr(self, "total_scenes", None) or 50
            )
        return self


class BlueprintImportStorylineRequest(BaseModel):
    """Uploaded storyline import: {storyline: {...}} or template fields at top level.

    The storyline may also be a downloaded Export JSON package
    (``{data: {scenes: [...]}}``) or any legacy envelope — it is
    unwrapped by ``normalize_storyline_payload`` before validation.
    """

    model_config = {"extra": "allow"}

    storyline: Any = Field(
        default=None,
        description="Filled storyline template object; top-level template fields are also accepted",
    )
    auto_sync_roster: bool = Field(
        default=False,
        description="Add unknown characters_present names to the project cast on import",
    )


class StructureRecommendationRequest(BaseModel):
    total_scenes: int = Field(default=100, ge=1, le=500, description="Planned total scenes")


class DialogueCalibrationRequest(BaseModel):
    raw_text: str = Field(description="Dialogue or voiceover text line")
    character_name: str = Field(default="Protagonist", description="Speaking character")
    target_language: str = Field(default="id-ID", description="Target locale: id-ID, en-US")
    max_seconds: float = Field(default=10.0, ge=1.0, le=10.0, description="Maximum duration limit (max 10.0s)")


class SceneAttachPreviewRequest(BaseModel):
    preview_url: str = Field(..., description="Local or remote URL of the preview image")
    preview_provider: str = Field(default="google_flow", description="Provider used, e.g. google_flow, sd35_large_hf, 9router")
    job_id: str | None = Field(default=None, description="Flow or external job ID if applicable")
    delete_old_file: bool = Field(default=False, description="Delete old /media/images/ preview file from disk after overwrite")


SHOT_CAMERA_TEMPLATES = [
    {
        "camera_code": "#Cam 01",  # Eye-Level Neutral / Push-In Master
        "lens_code": "#Lens 02",  # 35mm Wide
        "comp_code": "#Comp 01",  # Rule of Thirds
        "light_code": "#Light 01",
        "act_code": "#Act 01",
        "speed_code": "#Speed 03",
    },
    {
        "camera_code": "#Cam 06",  # Over-The-Shoulder / Profile Coverage
        "lens_code": "#Lens 01",  # 2.0x Anamorphic
        "comp_code": "#Comp 02",  # Leading Lines
        "light_code": "#Light 01",
        "act_code": "#Act 04",
        "speed_code": "#Speed 03",
    },
    {
        "camera_code": "#Cam 13",  # Low-Angle Hero Shot / Close-Up
        "lens_code": "#Lens 03",  # 85mm Portrait
        "comp_code": "#Comp 03",  # Center Framing
        "light_code": "#Light 01",
        "act_code": "#Act 06",
        "speed_code": "#Speed 03",
    },
]


async def _perform_auto_split(
    scene: SceneModel,
    target_duration: float,
    session: AsyncSession,
    coverage_style: str = "classic_coverage",
) -> list[ShotModel]:
    """Dual-brain auto-split shots via Screenwriter (8766) + Director (8765), preserving shot IDs cleanly."""
    ctx_info = await _resolve_scene_speaker_and_style(scene=scene, session=session)

    stmt = (
        select(ShotModel)
        .where(ShotModel.scene_id == scene.id)
        .order_by(ShotModel.shot_number.asc())
    )
    existing_shots = list((await session.execute(stmt)).scalars().all())
    existing_dlg = _extract_scene_dialogue(existing_shots)

    writer = PolyaScreenwriterEngine()
    planned = await writer.plan_scene_shot_split(
        scene_number=scene.scene_number,
        slugline=scene.slugline,
        narrative_goal=scene.narrative_goal,
        dialogue=existing_dlg,
        target_duration=target_duration,
        coverage_style=coverage_style,
        style_code=ctx_info["style_code"],
        act_number=scene.act_number,
        voice_dna_profile=ctx_info["voice_dna_profile"],
        active_state=ctx_info["active_state"],
        speaking_character=ctx_info["speaker_name"],
        cinematic_techniques=ctx_info.get("cinematic_techniques"),
        scene_metadata=dict(getattr(scene, "scene_metadata", None) or {}),
    )

    now = datetime.now(timezone.utc)
    configured_shots: list[ShotModel] = []

    for i, plan in enumerate(planned):
        # Phase 2: persist generated time_segments into fg_bg_layers,
        # replacing any stale segments from a previous split of this shot.
        plan_layers: dict[str, Any] = {}
        if isinstance(plan.get("time_segments"), list) and plan["time_segments"]:
            plan_layers["time_segments"] = plan["time_segments"]
        if "is_oner" in plan:
            plan_layers["is_oner"] = bool(plan.get("is_oner"))
        if plan.get("coverage_style"):
            plan_layers["coverage_style"] = plan["coverage_style"]
        if i < len(existing_shots):
            shot = existing_shots[i]
            shot.shot_number = plan["shot_number"]
            shot.duration_seconds = plan["duration_seconds"]
            shot.camera_code = plan["camera_code"]
            shot.lens_code = plan["lens_code"]
            shot.comp_code = plan["comp_code"]
            shot.light_code = plan["light_code"]
            shot.act_code = plan["act_code"]
            shot.speed_code = plan["speed_code"]
            if not shot.dialogue and plan.get("dialogue"):
                shot.dialogue = plan["dialogue"]
            shot.transition_type = plan.get("transition_type") or shot.transition_type
            if plan_layers:
                merged_layers = dict(shot.fg_bg_layers or {})
                merged_layers.update(plan_layers)
                shot.fg_bg_layers = merged_layers
                flag_modified(shot, "fg_bg_layers")
            configured_shots.append(shot)
        else:
            new_shot = ShotModel(
                id=uuid.uuid4(),
                scene_id=scene.id,
                shot_number=plan["shot_number"],
                duration_seconds=plan["duration_seconds"],
                camera_code=plan["camera_code"],
                lens_code=plan["lens_code"],
                comp_code=plan["comp_code"],
                light_code=plan["light_code"],
                act_code=plan["act_code"],
                speed_code=plan["speed_code"],
                fg_bg_layers=dict(plan_layers),
                dialogue=plan.get("dialogue"),
                transition_type=plan.get("transition_type") or "NONE",
                status="PLANNED",
                created_at=now,
            )
            session.add(new_shot)
            configured_shots.append(new_shot)

    # Remove excess shots if switching to a tighter coverage style (e.g. visceral_oner)
    if len(existing_shots) > len(planned):
        for extra in existing_shots[len(planned) :]:
            await session.delete(extra)

    await session.commit()
    for s in configured_shots:
        await session.refresh(s)
    return configured_shots


def _estimate_syllables_and_pacing(text: str) -> tuple[int, int, float]:
    """Calculate word count, syllable approximation, and estimated duration in seconds."""
    words = text.strip().split()
    word_count = len(words)
    if word_count == 0:
        return 0, 0, 0.0

    # Approximate syllable count: 1.5 syllables per word average in English/Indonesian
    # At standard cinematic delivery speed of ~168 words per minute (2.8 words / sec)
    estimated_duration = round(word_count / 2.8, 2)
    estimated_syllables = int(word_count * 1.6)
    return word_count, estimated_syllables, estimated_duration


async def _resolve_project(project_id: str, session: AsyncSession) -> ProjectModel:
    try:
        p_uuid = uuid.UUID(project_id)
        stmt = select(ProjectModel).where(ProjectModel.id == p_uuid)
    except ValueError:
        stmt = select(ProjectModel).where(ProjectModel.slug == project_id)

    res = await session.execute(stmt)
    project = res.scalar_one_or_none()
    if not project:
        raise HTTPException(status_code=404, detail="Project not found")
    return project


def _extract_scene_dialogue(shots: list[ShotModel]) -> str | None:
    """Extract Screenwriter-generated dialogue text from a scene's ordered shots."""
    lines: list[str] = []
    for sh in shots:
        raw = (sh.dialogue or "").strip()
        if not raw:
            continue
        if raw.startswith("Environmental cue:") and lines:
            continue
        if raw not in lines:
            lines.append(raw)
    if not lines:
        return None
    return "\n".join(lines)


@router.get("/projects/{project_id}/scenes", status_code=status.HTTP_200_OK)
async def list_project_scenes(
    project_id: str,
    act: int | None = Query(default=None, ge=1, le=5, description="Filter by Act 1-5"),
    current_user: UserModel = Depends(get_current_user),
    session: AsyncSession = Depends(get_session),
) -> dict[str, Any]:
    """Retrieve scenes for project across 3-Act, 4-Act, 5-Act, or YouTube structures."""
    project = await _resolve_project(project_id, session)

    stmt = select(SceneModel).where(SceneModel.project_id == project.id)
    if act is not None:
        stmt = stmt.where(SceneModel.act_number == act)

    stmt = stmt.order_by(SceneModel.act_number.asc(), SceneModel.scene_number.asc())
    scenes = (await session.execute(stmt)).scalars().all()

    scene_ids = [s.id for s in scenes]
    shots_by_scene: dict[uuid.UUID, list[ShotModel]] = {}
    if scene_ids:
        shots_stmt = select(ShotModel).where(ShotModel.scene_id.in_(scene_ids)).order_by(ShotModel.shot_number.asc())
        all_shots = (await session.execute(shots_stmt)).scalars().all()
        for sh in all_shots:
            shots_by_scene.setdefault(sh.scene_id, []).append(sh)

    data = []
    for s in scenes:
        scene_shots = shots_by_scene.get(s.id, [])
        shot_count = len(scene_shots)
        primary_shot = scene_shots[0] if scene_shots else None

        preview_url = None
        preview_provider = None
        audio_lead_seconds = None
        if primary_shot and isinstance(primary_shot.fg_bg_layers, dict):
            preview_url = primary_shot.fg_bg_layers.get("preview_url")
            preview_provider = primary_shot.fg_bg_layers.get("preview_provider")
            audio_lead_seconds = primary_shot.fg_bg_layers.get("audio_lead_seconds")

        data.append(
            {
                "id": str(s.id),
                "project_id": str(s.project_id),
                "act_number": s.act_number,
                "scene_number": s.scene_number,
                "slugline": s.slugline,
                "narrative_goal": s.narrative_goal,
                "scene_metadata": dict(getattr(s, "scene_metadata", None) or {}),
                "duration_target": s.duration_target,
                "status": s.status,
                "shots_count": shot_count,
                "dialogue": _extract_scene_dialogue(scene_shots),
                "camera_code": primary_shot.camera_code if primary_shot else None,
                "lighting_code": primary_shot.light_code if primary_shot else None,
                "transition_type": primary_shot.transition_type if primary_shot else None,
                "audio_lead_seconds": audio_lead_seconds,
                "preview_url": preview_url,
                "preview_provider": preview_provider,
                "asset_role": "scene_keyframe" if preview_url else None,
                "created_at": s.created_at.isoformat(),
            }
        )

    return {"data": data, "total_scenes": len(data)}


def _calculate_act_and_beat(scene_num: int, total_scenes: int, structure_type: str = "4_act") -> tuple[int, str]:
    """Calculate Act number and dramatic beat dynamically based on structure."""
    bounds = get_act_bounds(total_scenes, structure_type=structure_type)
    for act_idx, (b_start, b_end) in enumerate(bounds):
        if b_start <= scene_num <= b_end:
            act = act_idx + 1
            act_len = max(1, b_end - b_start + 1)
            rel_pos = (scene_num - b_start) / act_len
            if rel_pos < 0.33:
                beat = f"Act {act} Setup & Initial Momentum"
            elif rel_pos < 0.67:
                beat = f"Act {act} Mid-Point Escalation"
            else:
                beat = f"Act {act} Climax Transition"
            return act, beat
    return len(bounds), "Final Catharsis & Resolution"


@router.post("/projects/{project_id}/scenes", status_code=status.HTTP_201_CREATED)
async def create_or_blueprint_scenes(
    project_id: str,
    payload: SceneCreateRequest,
    current_user: UserModel = Depends(get_current_user),
    session: AsyncSession = Depends(get_session),
) -> dict[str, Any]:
    """Create a single scene. Legacy instant blueprint is deprecated in favor of Polya AI Screenwriter."""
    project = await _resolve_project(project_id, session)
    now = datetime.now(timezone.utc)

    if payload.generate_blueprint:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=(
                "Legacy instant structural blueprint is deprecated. "
                "Please use the Polya AI Screenplay Writer pipeline via /blueprint/treatment "
                "and /blueprint/generate-act to generate calibrated scenes without mock fallbacks."
            ),
        )

    scene = SceneModel(
        id=uuid.uuid4(),
        project_id=project.id,
        act_number=payload.act_number,
        scene_number=payload.scene_number,
        slugline=payload.slugline,
        narrative_goal=payload.narrative_goal,
        duration_target=payload.duration_target,
        status=payload.status,
        created_at=now,
    )
    session.add(scene)
    await session.commit()
    await session.refresh(scene)
    try:
        await stamp_shot_cast_bindings_async(session, scene=scene)
    except Exception:
        await session.rollback()
        logger.warning("cast_bindings_stamp_failed", scene_id=str(scene.id), exc_info=True)

    return {
        "data": {
            "id": str(scene.id),
            "project_id": str(scene.project_id),
            "act_number": scene.act_number,
            "scene_number": scene.scene_number,
            "slugline": scene.slugline,
            "narrative_goal": scene.narrative_goal,
            "duration_target": scene.duration_target,
            "status": scene.status,
            "created_at": scene.created_at.isoformat(),
        }
    }


@router.post("/projects/{project_id}/blueprint/recommend-structure", status_code=status.HTTP_200_OK)
async def recommend_narrative_structure(
    project_id: str,
    payload: StructureRecommendationRequest | None = None,
    current_user: UserModel = Depends(get_current_user),
    session: AsyncSession = Depends(get_session),
) -> dict[str, Any]:
    """Polya AI Strategic Advisory: Analyze project narrative and recommend optimal dramatic structure."""
    project = await _resolve_project(project_id, session)
    total_scenes = payload.total_scenes if payload else 100

    bible_stmt = (
        select(MasterProductionBibleModel)
        .where(MasterProductionBibleModel.project_id == project.id)
        .order_by(MasterProductionBibleModel.version.desc())
        .limit(1)
    )
    bible = (await session.execute(bible_stmt)).scalar_one_or_none()

    try:
        project_ctx = extract_project_narrative_context(project, bible=bible)
    except Exception:
        project_ctx = None

    writer = PolyaScreenwriterEngine()
    advisory = await writer.analyze_narrative_structure_hybrid(
        project_context=project_ctx,
        title=project.title,
        total_scenes=total_scenes,
    )
    return {"data": advisory}


async def _load_cast_with_states(
    project_id: uuid.UUID,
    session: AsyncSession,
) -> tuple[list[dict[str, Any]], list[CharacterModel], dict[uuid.UUID, list[CharacterStateModel]]]:
    """Fetch project characters alongside their #State 01-#State 05 progression records."""
    char_stmt = select(CharacterModel).where(CharacterModel.project_id == project_id)
    characters_list = list((await session.execute(char_stmt)).scalars().all())
    char_ids = [c.id for c in characters_list]
    states_by_char: dict[uuid.UUID, list[CharacterStateModel]] = {}
    if char_ids:
        states_stmt = (
            select(CharacterStateModel)
            .where(CharacterStateModel.character_id.in_(char_ids))
            .order_by(CharacterStateModel.state_code.asc())
        )
        for st in (await session.execute(states_stmt)).scalars().all():
            states_by_char.setdefault(st.character_id, []).append(st)

    chars_data = [
        {
            "character_id": str(c.id),
            "imported_from_bank_id": (
                str(c.imported_from_bank_id)
                if getattr(c, "imported_from_bank_id", None)
                else None
            ),
            "name": c.name,
            "role": c.role,
            "dialogue_mode": dialogue_mode_for_name(
                c.name,
                (getattr(c, "sheet_metadata", None) or {}).get("dialogue_mode")
                if isinstance(getattr(c, "sheet_metadata", None), dict)
                else None,
                voice_dna_profile=getattr(c, "voice_dna_profile", "") or "",
                narrative_summary=getattr(c, "narrative_summary", "") or "",
            ),
            "base_prompt": c.base_prompt,
            "psychology": (getattr(c, "sheet_metadata", None) or {}).get("psychology") if isinstance(getattr(c, "sheet_metadata", None), dict) else None,
            "narrative_summary": getattr(c, "narrative_summary", "") or "",
            "voice_dna_profile": getattr(c, "voice_dna_profile", "") or "",
            "states": [
                {
                    "state_code": s.state_code,
                    "state_label": s.state_label or "",
                    "wardrobe": s.wardrobe,
                    "injuries_and_wear": s.injuries_and_wear,
                    "expression_anchor": s.expression_anchor,
                }
                for s in states_by_char.get(c.id, [])
            ],
        }
        for c in characters_list
    ]
    return chars_data, characters_list, states_by_char


def _sanitize_cast_for_generation(
    chars_data: list[dict[str, Any]],
    project: ProjectModel,
    *,
    premise: str = "",
) -> list[dict[str, Any]]:
    """Scrub cross-universe foreign lore from bank-imported characters before prompt assembly."""
    if not chars_data:
        return chars_data
    settings_dict = project.settings if isinstance(project.settings, dict) else {}
    treatment = settings_dict.get("treatment") if isinstance(settings_dict.get("treatment"), dict) else {}
    active_premise = " ".join(
        part
        for part in (
            str(premise or "").strip(),
            str(settings_dict.get("synopsis") or "").strip(),
            str(settings_dict.get("premise") or "").strip(),
            str(treatment.get("premise") or "").strip(),
            str(treatment.get("logline") or "").strip(),
        )
        if part
    )
    roster_names = [
        str(c.get("name") or "").strip()
        for c in chars_data
        if isinstance(c, dict) and str(c.get("name") or "").strip()
    ]
    from backend.app.domain.canon_sanitizer import collect_project_lore_terms

    extra_terms = collect_project_lore_terms(
        project={"title": getattr(project, "title", ""), "settings": settings_dict},
        treatment=treatment if isinstance(treatment, dict) else None,
        characters=chars_data,
        plant_and_payoff_map=treatment.get("plant_and_payoff_map") if isinstance(treatment, dict) else None,
    )
    for entry in chars_data:
        if isinstance(entry, dict):
            sanitize_imported_character_payload(
                entry,
                roster_names,
                active_premise=active_premise,
                extra_allowed_terms=extra_terms,
            )
    return chars_data


def _require_cast_registry(chars: Any, allow_cast_generation: bool) -> None:
    """Stage 2 check-first rule: scene/treatment generation requires a
    non-empty cast registry unless the caller explicitly opts in with
    ``allow_cast_generation=true``. Raises 409 CAST_REGISTRY_EMPTY."""
    if chars or allow_cast_generation:
        return
    raise HTTPException(
        status_code=status.HTTP_409_CONFLICT,
        detail={
            "error": "CAST_REGISTRY_EMPTY",
            "code": "CAST_REGISTRY_EMPTY",
            "message": (
                "Project has no registered characters. Create/generate the "
                "cast first (Bible > Characters), or explicitly retry with "
                "allow_cast_generation=true to generate story-first."
            ),
        },
    )


def _preset_scale_total(settings: Any) -> int | None:
    """Scene total carried by stale preset/saved-contract state, if any.

    Reads (in order) ``preset_data.storyboard_defaults.total_scenes``,
    the preset inner treatment total, then the saved blueprint contract
    total. Used only to AUDIT preset-vs-requested mismatch — the
    requested total always wins for generation.
    """
    if not isinstance(settings, dict):
        return None

    def _pos_int(value: Any) -> int | None:
        try:
            parsed = int(value)  # type: ignore[arg-type]
        except (TypeError, ValueError):
            return None
        return parsed if parsed >= 1 else None

    preset_data = settings.get("preset_data") if isinstance(settings.get("preset_data"), dict) else {}
    storyboard = preset_data.get("storyboard_defaults") if isinstance(preset_data.get("storyboard_defaults"), dict) else {}
    found = _pos_int(storyboard.get("total_scenes"))
    if found:
        return found
    proj_defaults = preset_data.get("project_defaults") if isinstance(preset_data.get("project_defaults"), dict) else {}
    inner = proj_defaults.get("settings") if isinstance(proj_defaults.get("settings"), dict) else {}
    inner_treatment = inner.get("treatment") if isinstance(inner.get("treatment"), dict) else {}
    found = _pos_int(inner_treatment.get("total_scenes"))
    if found:
        return found
    saved_contract = settings.get("blueprint_contract") if isinstance(settings.get("blueprint_contract"), dict) else {}
    sw_cfg = saved_contract.get("screenwriter_config") if isinstance(saved_contract.get("screenwriter_config"), dict) else {}
    return _pos_int(sw_cfg.get("total_scenes"))


def _resolve_scale_premise(project: Any, payload_premise: str = "", ctx: Any = None) -> str:
    """Best available premise text for capacity signals (payload wins)."""
    if str(payload_premise or "").strip():
        return str(payload_premise).strip()
    settings = project.settings if isinstance(getattr(project, "settings", None), dict) else {}
    treatment = settings.get("treatment") if isinstance(settings.get("treatment"), dict) else {}
    for candidate in (
        settings.get("synopsis"),
        settings.get("logline"),
        settings.get("premise"),
        treatment.get("premise"),
        treatment.get("dramatic_premise"),
        treatment.get("logline"),
    ):
        if str(candidate or "").strip():
            return str(candidate).strip()
    if ctx is not None:
        ctx_synopsis = ctx.get("synopsis") if isinstance(ctx, dict) else getattr(ctx, "synopsis", None)
        if str(ctx_synopsis or "").strip():
            return str(ctx_synopsis).strip()
    return ""


def _merged_premise_signals(premise_text: str, premise_signals: Any) -> Any:
    """Merge resolved premise text into dict signals (text stays authoritative)."""
    if isinstance(premise_signals, dict):
        merged = dict(premise_signals)
        if not str(merged.get("premise") or "").strip() and premise_text:
            merged["premise"] = premise_text
        return merged
    if premise_signals is not None:
        return premise_signals
    return premise_text or None


def _scale_contract_artifact(report: ScaleFeasibilityReport) -> dict[str, Any]:
    contract = report.to_scale_contract()
    contract["evaluated_at"] = datetime.now(timezone.utc).isoformat()
    return contract


def _stamp_treatment_scale_contract(treatment: dict[str, Any], report: ScaleFeasibilityReport) -> dict[str, Any]:
    """Persist the scale_contract/feasibility_audit artifact on a treatment.

    Flag-only like the cast audit: cast rows and treatment prose are
    never mutated by the scale gate.
    """
    contract = _scale_contract_artifact(report)
    treatment["scale_contract"] = contract
    treatment["feasibility_audit"] = dict(contract)
    return contract


def _enforce_scale_feasibility(
    *,
    total_scenes: int,
    duration_mode: str,
    duration_seconds: float | None,
    cast_count: int,
    premise: str,
    premise_signals: Any,
    structure_type: str,
    preset_total_scenes: int | None,
    acknowledge_scale_stretch: bool,
    arc_manifest: Any,
    requested_total_scenes: int | None = None,
) -> ScaleFeasibilityReport:
    """Pre-generation scale gate: evaluate, then 409 SCALE_FEASIBILITY_RISK.

    Blocks only when the report ``is_blocked`` (HIGH/CRITICAL padding risk
    without ``acknowledge_scale_stretch``, or 400+ saga scale without
    acknowledgement or an explicit arc/episode manifest). Otherwise the
    report is returned for stamping on the treatment.
    """
    report = evaluate_scale_feasibility(
        total_scenes,
        duration_mode=duration_mode,
        duration_seconds=duration_seconds,
        cast_count=cast_count,
        premise_signals=_merged_premise_signals(premise, premise_signals),
        structure_type=structure_type,
        preset_total_scenes=preset_total_scenes,
        arc_manifest=arc_manifest,
        acknowledge_scale_stretch=acknowledge_scale_stretch,
        requested_total_scenes=requested_total_scenes,
    )
    if report.is_blocked:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail={
                "error": "SCALE_FEASIBILITY_RISK",
                "code": "SCALE_FEASIBILITY_RISK",
                "message": (
                    "Scale/duration feasibility gate blocked this request: "
                    f"{report.total_scenes} scenes carries {report.padding_risk} "
                    f"padding risk (feasibility score {report.feasibility_score}/100, "
                    f"format tier {report.format_tier}, estimated runtime "
                    f"~{report.estimated_runtime_sec:.0f}s). Compress the scale, "
                    "strengthen narrative capacity (cast/subplots/factions), supply "
                    "an explicit arc/episode manifest for 400+ scenes, or retry "
                    "with acknowledge_scale_stretch=true."
                ),
                "scale_contract": report.to_scale_contract(),
                "recommended_adjustments": report.recommended_adjustments,
                "recommended_total_scenes": report.recommended_total_scenes,
                "requires_acknowledgement": True,
            },
        )
    if report.warnings:
        logger.info(
            "scale_feasibility_warning total=%s score=%s risk=%s tier=%s warnings=%s",
            report.total_scenes,
            report.feasibility_score,
            report.padding_risk,
            report.format_tier,
            [w.get("code") for w in report.warnings],
        )
    return report


def _treatment_cast_audit(treatment: dict[str, Any] | None, registry_names: list[str]) -> dict[str, Any]:
    """Flag-only diff of treatment-declared cast vs the registry.

    Guardrail: stale treatment prose is NEVER auto-patched here — unknown
    names are recorded for clean regeneration after the cast lock.
    """
    t = treatment or {}
    registry = [str(n).strip() for n in (registry_names or []) if str(n or "").strip()]
    reg_low = {n.lower() for n in registry}
    declared: set[str] = set()
    unknown: set[str] = set()

    def _declared_from_pair(pair: Any) -> None:
        # Pairs use "A-B" but names themselves contain hyphens
        # ("Elowen Vane-Sojourn-Kaelo Thorne-Sun"): naive splitting would
        # shred real names. Match registry names first (longest spans),
        # then treat only the unmatched remainder as declared unknowns.
        text = str(pair or "")
        low = text.lower()
        spans: list[tuple[int, int]] = []
        for name in sorted(registry, key=len, reverse=True):
            start = 0
            while True:
                idx = low.find(name.lower(), start)
                if idx < 0:
                    break
                end = idx + len(name)
                if any(not (end <= s or idx >= e) for s, e in spans):
                    start = idx + 1
                    continue
                spans.append((idx, end))
                declared.add(name)
                start = end
        masked = list(text)
        for s, e in spans:
            for i in range(s, e):
                masked[i] = " "
        for part in "".join(masked).replace("–", "-").replace("—", "-").split("-"):
            part = part.strip()
            if part:
                unknown.add(part)

    for row in t.get("relationship_matrix") or []:
        if isinstance(row, dict):
            _declared_from_pair(row.get("pair"))
    for key in ("protagonist", "main_character", "lead_character"):
        v = t.get(key)
        if isinstance(v, str) and v.strip():
            declared.add(v.strip())
    unknown.update(n for n in declared if n.lower() not in reg_low)
    unknown = {n for n in unknown if n.lower() not in reg_low}
    in_matrix_low = {n.lower() for n in declared}
    unused = sorted(n for n in registry if n.lower() not in in_matrix_low)
    return {
        "unknown_names": sorted(unknown),
        "registry_names_not_in_matrix": unused,
        "registry_size": len(registry),
    }


def _stamp_treatment_cast_audit(settings: dict[str, Any], registry_names: list[str]) -> None:
    treatment = settings.get("treatment") if isinstance(settings, dict) else None
    if not isinstance(treatment, dict):
        return
    audit = _treatment_cast_audit(treatment, registry_names)
    treatment["cast_audit"] = audit
    if audit["unknown_names"]:
        logger.warning(
            "treatment_cast_audit_unknown unknown=%s registry_size=%s (flagged for clean regeneration; prose not patched)",
            audit["unknown_names"],
            audit["registry_size"],
        )


def _resolve_cold_open_config(
    project_settings: dict[str, Any] | None,
    structure_type: str,
    enable_cold_open: bool | None,
    total_scenes: int | None = None,
) -> dict[str, Any] | None:
    """Resolve explicit or default 30s Cold Open configuration cleanly.

    When ``total_scenes`` is known, any inherited scene_range (treatment
    or stale preset copy) is clamped into Act 1 at that total so a
    50-scene span can never overlap later acts at a larger scale.
    """
    settings_dict = project_settings if isinstance(project_settings, dict) else {}
    treatment_co = (settings_dict.get("treatment") or {}).get("cold_open_30s")
    preset_co = settings_dict.get("preset_data", {}).get("storyboard_defaults", {}).get("cold_open_30s")
    base_cfg = dict(treatment_co or preset_co or {})
    if total_scenes and isinstance(base_cfg.get("scene_range"), (list, tuple)):
        base_cfg = dict(base_cfg)
        base_cfg["scene_range"] = list(
            clamp_cold_open_range(base_cfg["scene_range"], int(total_scenes), structure_type)
        )

    if enable_cold_open is True:
        base_cfg["enabled"] = True
        return base_cfg
    if enable_cold_open is False:
        base_cfg["enabled"] = False
        return base_cfg
    if base_cfg:
        return base_cfg
    if structure_type == "youtube_viral":
        return {"enabled": True}
    return None


def _build_cold_open_shot_cue(
    scene_num: int,
    shot_idx: int,
    primary_dialogue: str,
    narrative_goal: str,
    slugline: str,
    style_family: str,
) -> tuple[str, str]:
    """Build style-appropriate atmospheric/dramatic cues for 30s Cold Open shots (zero slapstick clichés)."""
    parsed = parse_structured_slugline(slugline)
    loc_cue = (parsed["location"] or "SCENE").lower()
    time_cue = (parsed["time_of_day"] or "ambient").lower()
    beat_snippet = " ".join((narrative_goal or "").split()[:12]).rstrip(".,;:")

    if shot_idx == 0 and primary_dialogue:
        cue = primary_dialogue if "[SFX:" in primary_dialogue else f"[SFX: {style_family} cold-open impulse ({loc_cue}) — {primary_dialogue}]"
        return cue, "NONE"

    if scene_num == 3 and shot_idx > 0:
        if style_family == "anime_2d":
            cue = f"[SFX: Resonant harmonic linger in {loc_cue} cutting sharply to Act I ({beat_snippet})]"
        elif style_family == "stop_motion":
            cue = f"[SFX: Tactile miniature room tone hold bridging into Scene 04 ({beat_snippet})]"
        elif style_family == "stylized_3d":
            cue = f"[SFX: Kinetic prop transient and rhythmic swell bridging into Scene 04 ({beat_snippet})]"
        else:
            cue = f"[SFX: Acoustic decay in {loc_cue} ({time_cue}) carrying directly into Act I]"
        return cue, "L_CUT"

    if style_family == "anime_2d":
        cue = f"[SFX: Atmospheric 'ma' tension in {loc_cue} ({time_cue}) — {beat_snippet or 'sharp focal beat'}]"
    elif style_family == "stop_motion":
        cue = f"[SFX: Tactile prop foley and measured breath in {loc_cue} — {beat_snippet or 'precise visual beat'}]"
    elif style_family == "stylized_3d":
        cue = f"[SFX: Dynamic motion transient in {loc_cue} ({time_cue}) — {beat_snippet or 'kinetic beat'}]"
    else:
        cue = f"[SFX: Grounded {time_cue} room tone in {loc_cue} — {beat_snippet or 'high-stakes visual beat'}]"

    return cue, ("NONE" if shot_idx == 0 else "J_CUT")


def _resolve_project_context_resilient(
    project: ProjectModel,
    bible: MasterProductionBibleModel | None,
    chars_data: list[dict[str, Any]],
    premise: str = "",
) -> tuple[ProjectNarrativeContext, str | None]:
    """Build ProjectNarrativeContext without silently dropping Bible/Style anchors."""
    try:
        return extract_project_narrative_context(project, bible=bible, characters=chars_data), None
    except ValueError as exc:
        settings_dict = project.settings if isinstance(project.settings, dict) else {}
        bible_styles = bible.style_parameters if (bible and isinstance(bible.style_parameters, dict)) else {}
        bible_rules = bible.world_rules if (bible and isinstance(bible.world_rules, dict)) else {}
        style_code = (
            bible_styles.get("master_style_code")
            or project.target_style_code
            or "#Style 01"
        )
        ctx = ProjectNarrativeContext(
            project_id=str(project.id),
            title=project.title or "Untitled Production",
            synopsis=(premise or settings_dict.get("synopsis") or f"Feature film production: {project.title}").strip(),
            genre_tone=str(settings_dict.get("genre") or settings_dict.get("tone") or "Cinematic Drama"),
            master_style_code=style_code,
            style_name=str(bible_styles.get("style_name") or style_code),
            aesthetic_directives=str(bible_styles.get("render_pipeline") or ""),
            color_grade_emulation=str(bible_styles.get("color_grade_emulation") or ""),
            world_setting=str(bible_rules.get("world_setting") or settings_dict.get("setting") or "Cinematic Universe"),
            continuity_rules=[str(r) for r in (bible_rules.get("continuity_rules") or []) if r],
            environments=[e for e in (bible_rules.get("environments") or []) if isinstance(e, dict)],
            props=[p for p in (bible_rules.get("props") or []) if isinstance(p, dict)],
            aspect_ratio=project.aspect_ratio or "16:9",
            operational_stage=project.operational_stage or 1,
            cast_characters=chars_data,
        )
        return ctx, f"Resilient narrative context synthesized ({exc})"


async def _resolve_active_blueprint_contract(
    project: ProjectModel,
    *,
    preset_id: str | None = None,
    total_scenes: int | None = 50,
    user_overrides: dict[str, Any] | None = None,
    premise: str = "",
    enable_cold_open: bool | None = None,
    structure_type: str | None = None,
    session: AsyncSession | None = None,
    db_blueprint: dict[str, Any] | None = None,
) -> BlueprintRuntimeContract:
    """Resolve the contract from the user-selected active blueprint only.

    Production generation has exactly one blueprint source: the single
    active ``screenwriter_blueprints`` row selected by the user (currently
    Screenwriter V.6.1). There is no static or legacy-preset fallback — a
    missing, draft, or content-empty selection fails with HTTP 503 so
    output can never silently come from any other blueprint.
    """
    if db_blueprint is None:
        if session is None:
            raise HTTPException(
                status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
                detail="Screenwriter blueprint resolution requires an active selected blueprint; static fallback is disabled.",
            )
        try:
            active_row = await get_active_blueprint_row(session)
        except Exception as exc:
            logger.warning("blueprint_active_resolve_failed error=%s", exc)
            raise HTTPException(
                status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
                detail="Active screenwriter blueprint could not be loaded from the database; static fallback is disabled.",
            ) from exc
        if active_row is None:
            raise HTTPException(
                status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
                detail="No active screenwriter blueprint is selected. Activate the selected Master Screenwriter Blueprint before generation; static fallback is disabled.",
            )
        if str(active_row.readiness_status or "draft").lower() == "draft":
            raise HTTPException(
                status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
                detail=f"Active screenwriter blueprint '{active_row.name}' is still draft and cannot be used for generation.",
            )
        db_blueprint = blueprint_to_db_payload(active_row)
    else:
        _content = db_blueprint.get("content") if isinstance(db_blueprint, dict) else None
        _block = _content.get("prompt_block") if isinstance(_content, dict) else None
        if not (isinstance(_block, str) and _block.strip()):
            raise HTTPException(
                status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
                detail="Selected screenwriter blueprint has no prompt_block content; refusing to generate from any other blueprint source.",
            )
    settings_dict = project.settings if isinstance(project.settings, dict) else {}
    saved_contract = settings_dict.get("blueprint_contract")
    eff_preset = preset_id or (saved_contract.get("preset_id") if isinstance(saved_contract, dict) else None)
    if not eff_preset:
        preset_slug = settings_dict.get("preset_slug") or ""
        if preset_slug.startswith("blueprint-") or preset_slug == "master_screenwriter_blueprint":
            eff_preset = (settings_dict.get("preset_data") or {}).get("storyboard_defaults", {}).get("preset_id")
    if not eff_preset:
        # STEP 3: Master Screenwriter Blueprint is canonical — always resolve a
        # contract so treatment/act/shot prompts carry the pillars even when the
        # caller omitted preset_id. Legacy behavior (None contract) is retired.
        from backend.app.domain.master_screenwriter_blueprint import MASTER_BLUEPRINT_ID
        eff_preset = MASTER_BLUEPRINT_ID

    merged_overrides: dict[str, Any] = {}
    if isinstance(saved_contract, dict) and isinstance(saved_contract.get("user_overrides"), dict):
        merged_overrides.update(saved_contract["user_overrides"])
    if isinstance(user_overrides, dict):
        merged_overrides.update(user_overrides)
    if premise.strip():
        merged_overrides["premise"] = premise.strip()
    if enable_cold_open is not None and "cold_open_enabled" not in (user_overrides or {}):
        merged_overrides["cold_open_enabled"] = enable_cold_open

    # Scale recalibration handoff: retention anchors inherited from the
    # saved contract were authored at the saved total; when the caller
    # requests a different total (and did not supply fresh blocks), the
    # resolver proportionally remaps them instead of silently inheriting
    # stale 50-scene anchors at e.g. 200 scenes.
    _saved_total: int | None = None
    if isinstance(saved_contract, dict):
        _sw_cfg = saved_contract.get("screenwriter_config")
        if isinstance(_sw_cfg, dict):
            try:
                _parsed_total = int(_sw_cfg.get("total_scenes"))  # type: ignore[arg-type]
                _saved_total = _parsed_total if _parsed_total >= 1 else None
            except (TypeError, ValueError):
                _saved_total = None
    _remap_from_total = (
        _saved_total
        if _saved_total is not None
        and not (isinstance(user_overrides, dict) and "retention_blocks" in user_overrides)
        else None
    )

    return resolve_blueprint_contract(
        preset_id=eff_preset,
        total_scenes=total_scenes,
        user_overrides=merged_overrides,
        project_style_code=project.target_style_code,
        db_blueprint=db_blueprint,
        premise=premise,
        genre_tone=str((project.settings or {}).get("genre_tone") or "") if isinstance(project.settings, dict) else "",
        structure_type=structure_type or "4_act",
        remap_from_total=_remap_from_total,
    )


def _blueprint_identity(db_blueprint: dict[str, Any] | None) -> dict[str, Any] | None:
    """Compact identity block for the currently active DB blueprint (UI/audit)."""
    if not isinstance(db_blueprint, dict):
        return None
    status_value = str(db_blueprint.get("readiness_status") or "draft")
    return {
        "id": db_blueprint.get("id"),
        "slug": db_blueprint.get("slug"),
        "name": db_blueprint.get("name"),
        "version": db_blueprint.get("version"),
        "readiness_status": status_value,
        "readiness_label": BLUEPRINT_READINESS_LABELS.get(status_value, status_value),
        "is_active": bool(db_blueprint.get("is_active", True)),
        "evaluation_srt_refs": [
            dict(ref) for ref in (db_blueprint.get("evaluation_srt_refs") or []) if isinstance(ref, dict)
        ],
        "source": "db_active",
    }


def _contract_source(active_db: dict[str, Any] | None, snapshot_contract: Any) -> str:
    if isinstance(active_db, dict):
        return "db_active"
    if isinstance(snapshot_contract, dict) and snapshot_contract:
        return "snapshot"
    return "static"


def _blueprint_drift(
    active_db: dict[str, Any] | None,
    snapshot_contract: Any,
) -> dict[str, Any]:
    """Report whether the persisted project snapshot still matches the active registry row.

    Generation always re-resolves the active blueprint, so drift is informational:
    it tells operators that scenes generated earlier came from another version.
    """
    snapshot_id = None
    snapshot_slug = None
    snapshot_version = None
    if isinstance(snapshot_contract, dict):
        snapshot_id = snapshot_contract.get("blueprint_db_id") or snapshot_contract.get("preset_id")
        snapshot_slug = snapshot_contract.get("blueprint_slug")
        snapshot_version = snapshot_contract.get("preset_version")
    active_id = active_db.get("id") if isinstance(active_db, dict) else None
    active_slug = active_db.get("slug") if isinstance(active_db, dict) else None
    active_version = active_db.get("version") if isinstance(active_db, dict) else None
    has_snapshot = bool(snapshot_id or snapshot_slug)
    has_active = bool(active_id or active_slug)
    drift = has_snapshot and has_active and (
        (snapshot_id or snapshot_slug) != (active_id or active_slug)
        or (snapshot_version is not None and active_version is not None and str(snapshot_version) != str(active_version))
    )
    return {
        "has_snapshot": has_snapshot,
        "is_stale": drift,
        "snapshot": {
            "blueprint_id": snapshot_id,
            "slug": snapshot_slug,
            "version": snapshot_version,
        },
        "active": {
            "blueprint_id": active_id,
            "slug": active_slug,
            "version": active_version,
        },
        "note": (
            "Generation always re-resolves the active blueprint; regenerate scenes to realign stored output."
            if drift
            else "Stored snapshot matches the active blueprint."
        ),
    }


async def _resolve_current_blueprint_contract(
    project: ProjectModel,
    session: AsyncSession,
    *,
    total_scenes: int | None = None,
) -> tuple[dict[str, Any] | None, BlueprintRuntimeContract | None]:
    """Read-only pairing of (active DB blueprint payload, freshly resolved contract).

    Never raises: any DB/resolver failure degrades to (None, None) so read
    endpoints keep serving the persisted snapshot instead of 500-ing.
    """
    try:
        active_db = await get_active_db_blueprint(session)
    except Exception as exc:
        logger.warning("blueprint_current_resolve_failed fallback=snapshot error=%s", exc)
        active_db = None
    if not isinstance(active_db, dict):
        return None, None
    settings_dict = project.settings if isinstance(project.settings, dict) else {}
    raw_treatment = settings_dict.get("treatment")
    treatment: dict[str, Any] = raw_treatment if isinstance(raw_treatment, dict) else {}
    try:
        scenes_total = int(total_scenes or treatment.get("total_scenes") or 50)
    except (TypeError, ValueError):
        scenes_total = 50
    try:
        contract = await _resolve_active_blueprint_contract(
            project,
            total_scenes=scenes_total,
            session=session,
            db_blueprint=active_db,
        )
    except Exception as exc:
        logger.warning("blueprint_current_contract_failed fallback=snapshot error=%s", exc)
        contract = None
    return active_db, contract


@router.get("/projects/{project_id}/blueprint/presets", status_code=status.HTTP_200_OK)
async def get_blueprint_master_presets(
    project_id: str,
    current_user: UserModel = Depends(get_current_user),
    session: AsyncSession = Depends(get_session),
) -> dict[str, Any]:
    """Return the 5 Polya AI Screenwriter x Director Master Blueprint Presets & active project contract."""
    project = await _resolve_project(project_id, session)
    settings_dict = project.settings if isinstance(project.settings, dict) else {}
    snapshot_contract = settings_dict.get("blueprint_contract")
    active_db, fresh_contract = await _resolve_current_blueprint_contract(project, session)
    effective_contract = (
        fresh_contract.model_dump(mode="json")
        if fresh_contract is not None
        else snapshot_contract
    )
    return {
        "data": {
            "presets": list_master_blueprint_presets(),
            "active_contract": effective_contract,
            "contract_source": _contract_source(active_db, snapshot_contract),
            "active_blueprint": _blueprint_identity(active_db),
            "blueprint_drift": _blueprint_drift(active_db, snapshot_contract),
            "project_style_code": project.target_style_code,
        }
    }


@router.post("/projects/{project_id}/blueprint/scale-preflight", status_code=status.HTTP_200_OK)
async def evaluate_blueprint_scale_preflight(
    project_id: str,
    payload: ScalePreflightRequest,
    current_user: UserModel = Depends(get_current_user),
    session: AsyncSession = Depends(get_session),
) -> dict[str, Any]:
    """Informational Scale & Duration Feasibility evaluation (never blocks).

    Mirrors the gate enforced on treatment/act/generate-range/batch entry:
    returns the full report plus the persistable ``scale_contract`` so the
    UI can show the feasibility card and acknowledgement checkbox before
    any generation runs. Cast depth and preset scale default to the
    project's registry / stored preset state when omitted.
    """
    project = await _resolve_project(project_id, session)
    if payload.cast_count is None:
        chars_data, _, _ = await _load_cast_with_states(project.id, session)
        cast_count = len(
            [c for c in chars_data if isinstance(c, dict) and str(c.get("name") or "").strip()]
        )
    else:
        cast_count = int(payload.cast_count)
    report = evaluate_scale_feasibility(
        payload.total_scenes,
        duration_mode=payload.duration_mode,
        duration_seconds=payload.duration_seconds,
        cast_count=cast_count,
        premise_signals=_merged_premise_signals(
            _resolve_scale_premise(project, payload.premise), payload.premise_signals
        ),
        structure_type=payload.structure_type,
        preset_total_scenes=payload.preset_total_scenes or _preset_scale_total(project.settings),
        arc_manifest=payload.scale_arc_manifest,
        acknowledge_scale_stretch=payload.acknowledge_scale_stretch,
        requested_total_scenes=payload.total_scenes,
    )
    data = report.model_dump(mode="json")
    data["scale_contract"] = _scale_contract_artifact(report)
    return {"data": data}


@router.post("/projects/{project_id}/blueprint/treatment", status_code=status.HTTP_200_OK)
async def generate_blueprint_treatment(
    project_id: str,
    payload: BlueprintTreatmentRequest,
    current_user: UserModel = Depends(get_current_user),
    session: AsyncSession = Depends(get_session),
) -> dict[str, Any]:
    """Phase A: Generate Master Story Treatment strictly via Polya AI Screenwriter + Blueprint Preset Contract."""
    with _project_generation_lock(project_id):
        async with _tracked_generation(project_id, "treatment"):
            return await _generate_blueprint_treatment_impl(
                project_id, payload, current_user, session
            )


def _saved_treatment_is_reusable(
    saved: Any,
    *,
    total_scenes: int,
    structure_type: str | None,
    act_bounds: list[tuple[int, int]] | None,
) -> bool:
    """True when a previously saved treatment can be locked as-is.

    Reuse requires the same effective total and structure and a complete,
    valid saved beat sheet — regenerating would only re-roll the same
    fragile LLM fill. Fallback treatments are never reusable. Callers
    must additionally require clear_existing=False (explicit replace
    always regenerates).
    """
    if not isinstance(saved, dict) or not saved:
        return False
    if saved.get("used_fallback"):
        return False
    try:
        saved_total = int(saved.get("total_scenes"))  # type: ignore[arg-type]
    except (TypeError, ValueError):
        return False
    if saved_total != int(total_scenes):
        return False
    if (
        structure_type
        and saved.get("structure_type")
        and str(saved["structure_type"]) != str(structure_type)
    ):
        return False
    beats_raw = saved.get("scene_beat_sheet")
    if not isinstance(beats_raw, list) or len(beats_raw) < int(total_scenes):
        return False
    if not act_bounds:
        return False
    from backend.app.domain.scene_beat_sheet import beats_from_payload, validate_beat_sheet

    beats = beats_from_payload({"scene_beat_sheet": beats_raw})
    if len(beats) != int(total_scenes):
        return False
    return not validate_beat_sheet(
        beats, total_scenes=int(total_scenes), act_bounds=act_bounds
    )


async def _generate_blueprint_treatment_impl(
    project_id: str,
    payload: BlueprintTreatmentRequest,
    current_user: UserModel = Depends(get_current_user),
    session: AsyncSession = Depends(get_session),
) -> dict[str, Any]:
    """Phase A implementation; see generate_blueprint_treatment for the route."""
    project = await _resolve_project(project_id, session)

    chars_data, characters_list, states_by_char = await _load_cast_with_states(project.id, session)
    _require_cast_registry(characters_list, payload.allow_cast_generation)
    for char_obj in characters_list:
        setattr(char_obj, "_prefetched_states", states_by_char.get(char_obj.id, []))

    bible_stmt = (
        select(MasterProductionBibleModel)
        .where(MasterProductionBibleModel.project_id == project.id)
        .order_by(MasterProductionBibleModel.version.desc())
        .limit(1)
    )
    bible = (await session.execute(bible_stmt)).scalar_one_or_none()

    chars_data = _sanitize_cast_for_generation(chars_data, project, premise=payload.premise or "")
    project_ctx, ctx_warning = _resolve_project_context_resilient(
        project, bible=bible, chars_data=chars_data, premise=payload.premise
    )

    contract = await _resolve_active_blueprint_contract(
        project,
        preset_id=payload.preset_id,
        total_scenes=payload.total_scenes,
        user_overrides=payload.user_overrides,
        premise=payload.premise,
        enable_cold_open=payload.enable_cold_open,
        structure_type=payload.structure_type,
        session=session,
    )

    cold_open_cfg = (
        contract.screenwriter_config.cold_open.model_dump(mode="json")
        if contract is not None
        else _resolve_cold_open_config(project.settings, payload.structure_type, payload.enable_cold_open, payload.total_scenes or 50)
    )
    eff_structure = contract.screenwriter_config.structure_type if contract is not None else payload.structure_type

    _effective_total = (
        getattr(contract.screenwriter_config, "total_scenes", None) if contract is not None else None
    ) or payload.total_scenes or 50
    # Scale & Duration Feasibility Gate ("Scale First, Story Second"):
    # evaluated (and enforced) BEFORE reuse/selection/generation so a
    # thin premise stretched to a large total blocks with an explicit
    # opt-in override instead of silently padding into looping beats.
    _scale_report = _enforce_scale_feasibility(
        total_scenes=int(_effective_total),
        duration_mode=payload.duration_mode,
        duration_seconds=payload.duration_seconds,
        cast_count=len([c for c in characters_list if getattr(c, "name", None)]),
        premise=_resolve_scale_premise(project, payload.premise, project_ctx),
        premise_signals=payload.premise_signals,
        structure_type=eff_structure,
        preset_total_scenes=_preset_scale_total(project.settings),
        acknowledge_scale_stretch=payload.acknowledge_scale_stretch,
        arc_manifest=payload.scale_arc_manifest,
        requested_total_scenes=payload.total_scenes or int(_effective_total),
    )
    _saved_treatment = (
        project.settings.get("treatment") if isinstance(project.settings, dict) else None
    )
    _reuse_bounds: list[tuple[int, int]] = []
    if contract is not None:
        _reuse_bounds = [
            (int(_i.start_scene), int(_i.end_scene))
            for _i in (getattr(contract.screenwriter_config, "freytag_act_distribution", None) or [])
            if getattr(_i, "start_scene", None) is not None
            and getattr(_i, "end_scene", None) is not None
        ]
    if not _reuse_bounds and isinstance(_saved_treatment, dict):
        for _a in _saved_treatment.get("acts") or []:
            try:
                _reuse_bounds.append((int(_a["start_scene"]), int(_a["end_scene"])))
            except (TypeError, ValueError, KeyError):
                continue
    _reuse_saved = (
        not payload.clear_existing
        and not (
            isinstance(payload.selected_treatment, dict)
            and payload.selected_treatment.get("acts")
        )
        and _saved_treatment_is_reusable(
            _saved_treatment,
            total_scenes=_effective_total,
            structure_type=eff_structure,
            act_bounds=_reuse_bounds or None,
        )
    )
    if _reuse_saved:
        treatment = dict(_saved_treatment)
        if cold_open_cfg is not None and (payload.enable_cold_open is not None or "cold_open_30s" not in treatment):
            treatment["cold_open_30s"] = cold_open_cfg
        treatment["used_fallback"] = False
        logger.info(
            "treatment_reused project=%s total=%s structure=%s",
            project_id, _effective_total, eff_structure,
        )
    elif isinstance(payload.selected_treatment, dict) and payload.selected_treatment.get("acts"):
        treatment = dict(payload.selected_treatment)
        if cold_open_cfg is not None and (payload.enable_cold_open is not None or "cold_open_30s" not in treatment):
            treatment["cold_open_30s"] = cold_open_cfg
        treatment["used_fallback"] = False
    else:
        # A complete generate-page card (base+key+model) is honoured;
        # otherwise backend phase routing applies.
        writer = PolyaScreenwriterEngine(**_full_card_kwargs(payload.llm_config))
        _attach_cancel_event(writer, project_id)
        writer.generation_project_id = str(project_id)
        try:
            treatment = await writer.generate_master_treatment(
                project_context=project_ctx,
                title=project.title,
                total_scenes=(getattr(contract.screenwriter_config, 'total_scenes', None) if contract is not None else None) or payload.total_scenes or 50,
                premise=payload.premise,
                characters=chars_data,
                cold_open_30s=cold_open_cfg,
                structure_type=eff_structure,
                blueprint_contract=contract,
            )
        except Exception as exc:
            logger.error(
                "treatment generation failed project=%s: %s",
                project_id, _sanitize_llm_error_text(exc), exc_info=True,
            )
            _raise_canonical_llm_http_error(
                exc,
                writer=writer,
                label="Polya AI Screenplay Treatment generation",
            )

    if not isinstance(project.settings, dict):
        project.settings = {}
    project.settings["treatment"] = treatment
    project.settings["treatment"]["duration_mode"] = payload.duration_mode
    project.settings["treatment"]["total_scenes"] = (
        getattr(contract.screenwriter_config, "total_scenes", None) if contract is not None else None
    ) or payload.total_scenes
    project.settings["treatment"]["structure_type"] = eff_structure
    if cold_open_cfg is not None:
        project.settings["treatment"]["cold_open_30s"] = cold_open_cfg
    if "act_summaries" not in project.settings["treatment"]:
        project.settings["treatment"]["act_summaries"] = {}
    # Persist the scale_contract/feasibility_audit artifact (flag-only;
    # cast rows and treatment prose are never mutated by the gate).
    _stamp_treatment_scale_contract(project.settings["treatment"], _scale_report)

    # Canon isolation: reconcile the embedded preset copy to the active
    # treatment so a foreign preset treatment/gates block never outlives
    # a treatment save next to the new canon.
    apply_canon_sanitization(
        project.settings,
        project.settings.get("treatment"),
        [c.name for c in characters_list if getattr(c, "name", None)],
    )
    _stamp_treatment_cast_audit(project.settings, [c.name for c in characters_list if getattr(c, "name", None)])
    flag_modified(project, "settings")

    if contract is not None:
        project.settings["blueprint_contract"] = contract.model_dump(mode="json")
        project.settings["qc_gate_thresholds"] = contract.qc_thresholds.model_dump(mode="json")
        if bible and not bible.is_locked:
            merged_rules = dict(bible.world_rules or {})
            merged_rules["qc_gate_thresholds"] = project.settings["qc_gate_thresholds"]
            merged_rules["visual_non_verbal_mode"] = {
                "enabled": not contract.screenwriter_config.dialogue_calibration.spoken_dialogue_allowed,
                "spoken_dialogue_allowed": contract.screenwriter_config.dialogue_calibration.spoken_dialogue_allowed,
            }
            bible.world_rules = merged_rules
            flag_modified(bible, "world_rules")
            if contract.user_overrides.target_style_code:
                project.target_style_code = contract.user_overrides.target_style_code
                merged_styles = dict(bible.style_parameters or {})
                merged_styles["master_style_code"] = contract.user_overrides.target_style_code
                bible.style_parameters = merged_styles
                flag_modified(bible, "style_parameters")
    elif ctx_warning:
        treatment["context_warning"] = ctx_warning

    flag_modified(project, "settings")
    # Transaction safety: scenes are cleared only now, after the treatment
    # has been generated or selected successfully, in the same commit as
    # the treatment settings save above. Any earlier failure (LLM error,
    # parse error, HTTP 502) leaves existing scenes and shots untouched.
    # This unified post-success point covers both the LLM-generated and
    # selected_treatment paths, and batch-write inherits it by delegating
    # to this handler.
    if payload.clear_existing:
        from backend.app.domain.storyline_template import CROSS_CHUNK_LEDGER_KEY
        from backend.app.infrastructure.database.models.flow import (
            FlowImageJobModel,
            SceneRenderBatchModel,
        )
        from backend.app.services.character_bank_sync import (
            resanitize_imported_characters_async,
        )

        project.settings.pop(CROSS_CHUNK_LEDGER_KEY, None)
        if isinstance(project.settings.get("treatment"), dict):
            project.settings["treatment"]["act_summaries"] = {}
        flag_modified(project, "settings")

        # Delete/normalize every row that references the project's scenes but
        # is not covered by a cascading FK (dialogue cache, flow jobs, render
        # batches) so a replace leaves no stale pointers or orphan work.
        project_scene_ids = select(SceneModel.id).where(SceneModel.project_id == project.id)
        now_utc = datetime.now(timezone.utc)
        await session.execute(
            update(FlowImageJobModel)
            .where(
                FlowImageJobModel.project_id == project.id,
                FlowImageJobModel.status.in_(("queued", "processing", "waiting_parent", "muse_queued")),
            )
            .values(
                status="cancelled",
                error_message="Scenes replaced (clear_existing)",
                completed_at=now_utc,
            )
        )
        await session.execute(
            update(FlowImageJobModel)
            .where(FlowImageJobModel.project_id == project.id)
            .values(scene_id=None, shot_id=None, prompt_scene_id=None, prompt_shot_id=None)
        )
        await session.execute(
            update(SceneRenderBatchModel)
            .where(SceneRenderBatchModel.project_id == project.id)
            .values(
                current_scene_id=None,
                current_scene_number=None,
                current_shot_id=None,
                current_shot_number=None,
                active_flow_job_id=None,
            )
        )
        await session.execute(
            update(SceneRenderBatchModel)
            .where(
                SceneRenderBatchModel.project_id == project.id,
                SceneRenderBatchModel.status == "running",
            )
            .values(status="cancelled", last_error="Scenes replaced (clear_existing)", completed_at=now_utc)
        )
        await session.execute(
            update(CharacterStateModel)
            .where(CharacterStateModel.scene_id.in_(project_scene_ids))
            .values(scene_id=None)
        )
        await session.execute(
            delete(DialogueCalibrationCacheModel).where(
                DialogueCalibrationCacheModel.scene_id.in_(project_scene_ids)
            )
        )
        # Scrub cross-universe lore from bank-imported characters (summary +
        # state rows) in the same transaction as the scene clear.
        await resanitize_imported_characters_async(
            session, project.id, active_premise=payload.premise, commit=False
        )
        await session.execute(delete(SceneModel).where(SceneModel.project_id == project.id))
    await session.commit()

    _guardrail = generation_audit(
        project.settings,
        treatment,
        (),
        [c.name for c in characters_list if getattr(c, "name", None)],
    )
    if _guardrail["plant_violations"] or _guardrail["repetitive_beats"]["pairs"]:
        logger.warning(
            "treatment_guardrail_audit project=%s plant_violations=%s repetitive_pairs=%s",
            project_id,
            len(_guardrail["plant_violations"]),
            _guardrail["repetitive_beats"]["count"],
        )
    return {
        "data": treatment,
        "blueprint_contract": project.settings.get("blueprint_contract"),
        "scale_contract": treatment.get("scale_contract") if isinstance(treatment, dict) else None,
        "rag_telemetry": treatment.get("rag_telemetry", []),
        "guardrail_audit": _guardrail,
    }


@router.post("/projects/{project_id}/blueprint/treatment-variants", status_code=status.HTTP_200_OK)
async def generate_blueprint_treatment_variants(
    project_id: str,
    payload: BlueprintTreatmentRequest,
    current_user: UserModel = Depends(get_current_user),
    session: AsyncSession = Depends(get_session),
) -> dict[str, Any]:
    """Phase A Multi-Option Engine: Generate 3 contrasting Master Treatment pitches in Strict LLM Mode."""
    project = await _resolve_project(project_id, session)
    chars_data, _, _ = await _load_cast_with_states(project.id, session)

    bible_stmt = (
        select(MasterProductionBibleModel)
        .where(MasterProductionBibleModel.project_id == project.id)
        .order_by(MasterProductionBibleModel.version.desc())
        .limit(1)
    )
    bible = (await session.execute(bible_stmt)).scalar_one_or_none()
    project_ctx, _ = _resolve_project_context_resilient(
        project, bible=bible, chars_data=chars_data, premise=payload.premise
    )

    contract = await _resolve_active_blueprint_contract(
        project,
        preset_id=payload.preset_id,
        total_scenes=payload.total_scenes,
        user_overrides=payload.user_overrides,
        premise=payload.premise,
        enable_cold_open=payload.enable_cold_open,
        structure_type=payload.structure_type,
        session=session,
    )
    cold_open_cfg = (
        contract.screenwriter_config.cold_open.model_dump(mode="json")
        if contract is not None
        else _resolve_cold_open_config(project.settings, payload.structure_type, payload.enable_cold_open, payload.total_scenes or 50)
    )
    eff_structure = contract.screenwriter_config.structure_type if contract is not None else payload.structure_type

    # Scale & Duration Feasibility Gate (same contract as /treatment).
    _variants_total = (
        getattr(contract.screenwriter_config, "total_scenes", None) if contract is not None else None
    ) or payload.total_scenes or 50
    _scale_report = _enforce_scale_feasibility(
        total_scenes=int(_variants_total),
        duration_mode=payload.duration_mode,
        duration_seconds=payload.duration_seconds,
        cast_count=len(
            [c for c in chars_data if isinstance(c, dict) and str(c.get("name") or "").strip()]
        ),
        premise=_resolve_scale_premise(project, payload.premise, project_ctx),
        premise_signals=payload.premise_signals,
        structure_type=eff_structure,
        preset_total_scenes=_preset_scale_total(project.settings),
        acknowledge_scale_stretch=payload.acknowledge_scale_stretch,
        arc_manifest=payload.scale_arc_manifest,
        requested_total_scenes=payload.total_scenes or int(_variants_total),
    )

    # A complete generate-page card (base+key+model) is honoured;
    # otherwise backend phase routing applies.
    writer = PolyaScreenwriterEngine(**_full_card_kwargs(payload.llm_config))
    try:
        variants = await writer.generate_treatment_variants(
            project_context=project_ctx,
            title=project.title,
            total_scenes=(getattr(contract.screenwriter_config, 'total_scenes', None) if contract is not None else None) or payload.total_scenes or 50,
            premise=payload.premise,
            characters=chars_data,
            cold_open_30s=cold_open_cfg,
            structure_type=eff_structure,
            blueprint_contract=contract,
        )
    except Exception as exc:
        _raise_canonical_llm_http_error(
            exc,
            writer=writer,
            label="Polya AI Treatment Variants generation",
        )

    rag_telemetry = variants[0].get("rag_telemetry", []) if variants else []
    return {
        "data": {
            "variants": variants,
            "structure_type": eff_structure,
            "total_scenes": (getattr(contract.screenwriter_config, "total_scenes", None) if contract is not None else None) or payload.total_scenes,
            "scale_contract": _scale_contract_artifact(_scale_report),
            "rag_telemetry": rag_telemetry,
        }
    }


@router.post("/projects/{project_id}/blueprint/generate-act", status_code=status.HTTP_200_OK)
async def generate_blueprint_act(
    project_id: str,
    payload: BlueprintActGenerateRequest,
    current_user: UserModel = Depends(get_current_user),
    session: AsyncSession = Depends(get_session),
) -> dict[str, Any]:
    _claim_generation_run(project_id, payload.generation_run_id)
    with _project_generation_lock(project_id):
        async with _tracked_generation(project_id, "generate-act", run_id=payload.generation_run_id):
            return await _generate_blueprint_act_impl(
                project_id, payload, current_user, session
            )


async def _generate_blueprint_act_impl(
    project_id: str,
    payload: BlueprintActGenerateRequest,
    current_user: UserModel = Depends(get_current_user),
    session: AsyncSession = Depends(get_session),
) -> dict[str, Any]:
    """Phase B: Generate scenes (Polya Screenwriter) & 7-Layer shot plans (Polya Director) for a single Act."""
    project = await _resolve_project(project_id, session)
    now = datetime.now(timezone.utc)

    chars_data, _, _ = await _load_cast_with_states(project.id, session)

    bible_stmt = (
        select(MasterProductionBibleModel)
        .where(MasterProductionBibleModel.project_id == project.id)
        .order_by(MasterProductionBibleModel.version.desc())
        .limit(1)
    )
    bible = (await session.execute(bible_stmt)).scalar_one_or_none()

    chars_data = _sanitize_cast_for_generation(chars_data, project)
    project_ctx, ctx_warning = _resolve_project_context_resilient(
        project, bible=bible, chars_data=chars_data
    )

    treatment = (project.settings or {}).get("treatment")
    contract = await _resolve_active_blueprint_contract(
        project,
        preset_id=payload.preset_id,
        total_scenes=payload.total_scenes,
        user_overrides=payload.user_overrides,
        enable_cold_open=payload.enable_cold_open,
        structure_type=payload.structure_type,
        session=session,
    )

    structure_type = (
        contract.screenwriter_config.structure_type
        if contract is not None
        else (payload.structure_type or (treatment or {}).get("structure_type", "4_act"))
    )
    # Data-driven act-range validation (422, not 502): the contract's act
    # distribution is the single source of truth for how many acts exist.
    _num_acts = (
        len(contract.screenwriter_config.freytag_act_distribution)
        if contract is not None
        else len(get_act_bounds(payload.total_scenes, structure_type))
    )
    if not (1 <= payload.act_number <= _num_acts):
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
            detail=(
                f"Invalid act_number {payload.act_number}: active blueprint contract "
                f"defines acts 1..{_num_acts} ({structure_type})."
            ),
        )
    # Cast lock after request-shape validation (422s win over 409).
    _require_cast_registry(chars_data, payload.allow_cast_generation)
    # Scale & Duration Feasibility Gate: act regeneration never inherits
    # a stale preset scale silently; HIGH/CRITICAL padding risk needs the
    # same explicit opt-in as the treatment entrypoint.
    _scale_report = _enforce_scale_feasibility(
        total_scenes=int(payload.total_scenes),
        duration_mode=payload.duration_mode,
        duration_seconds=payload.duration_seconds,
        cast_count=len(
            [c for c in chars_data if isinstance(c, dict) and str(c.get("name") or "").strip()]
        ),
        premise=_resolve_scale_premise(project, "", project_ctx),
        premise_signals=payload.premise_signals,
        structure_type=structure_type,
        preset_total_scenes=_preset_scale_total(project.settings),
        acknowledge_scale_stretch=payload.acknowledge_scale_stretch,
        arc_manifest=payload.scale_arc_manifest,
        requested_total_scenes=int(payload.total_scenes),
    )
    cold_open_cfg = (
        contract.screenwriter_config.cold_open.model_dump(mode="json")
        if contract is not None
        else _resolve_cold_open_config(project.settings, structure_type, payload.enable_cold_open, payload.total_scenes)
    )
    cold_open_active = bool(
        payload.act_number == 1 and cold_open_cfg and cold_open_cfg.get("enabled")
    )
    active_style_code = (
        (contract.director_matrix_defaults.default_style_code if contract is not None else None)
        or getattr(project_ctx, "master_style_code", None)
        or (bible.style_parameters.get("master_style_code") if bible and bible.style_parameters else None)
        or project.target_style_code
        or "#Style 01"
    )
    active_style_family = get_style_family(active_style_code)

    from backend.app.domain.style_coherence import validate_style_genre_coherence

    _style_act_bounds = (
        [(a.start_scene, a.end_scene) for a in contract.screenwriter_config.freytag_act_distribution]
        if contract is not None
        else get_act_bounds(payload.total_scenes, structure_type)
    )
    _act_start, _act_end = (
        _style_act_bounds[payload.act_number - 1]
        if 1 <= payload.act_number <= len(_style_act_bounds)
        else (1, payload.total_scenes)
    )
    _style_check = validate_style_genre_coherence(
        target_style_code=active_style_code,
        genre=(project.settings or {}).get("genre") if isinstance(project.settings, dict) else None,
        premise=_resolve_scale_premise(project, "", project_ctx),
        sluglines=[
            str(b.get("slugline") or "")
            for b in ((treatment or {}).get("scene_beat_sheet") or [])
            if isinstance(b, dict)
            and _act_start <= int(b.get("scene_number") or 0) <= _act_end
        ],
        allow_style_genre_mismatch=payload.allow_style_genre_mismatch,
        style_profile=(project.settings or {}).get("style_profile") if isinstance(project.settings, dict) else None,
        user_overrides=payload.user_overrides,
    )
    if _style_check.get("warnings"):
        genlog.emit(
            str(project_id),
            "style_coherence",
            " | ".join(_style_check["warnings"]),
            level="warn",
        )
    if not _style_check["coherent"]:
        _conflict_summary = "; ".join(_style_check["conflicts"])
        genlog.emit(
            str(project_id),
            "style_coherence",
            f"Blocked ({_style_check['style_code']}): {_conflict_summary}",
            level="error",
        )
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
            detail={
                "code": "STYLE_GENRE_MISMATCH",
                "message": f"Pre-generation style/genre coherence check failed: {_conflict_summary}",
                "conflicts": _style_check["conflicts"],
                "style_code": _style_check["style_code"],
                "diagnostics": _style_check.get("diagnostics", {}),
                "hint": "Pass allow_style_genre_mismatch=true or align target_style_code / style_profile.",
            },
        )

    writer = PolyaScreenwriterEngine(
        **_scene_engine_kwargs_from_llm_config(payload.llm_config)
    )
    _attach_cancel_event(writer, project_id)
    treatment_rag_telemetry: list[dict[str, Any]] = []
    if not treatment or is_treatment_stale_for_total(treatment, payload.total_scenes):
        # A complete generate-page card is honoured for the treatment
        # writer too, matching the act writer above.
        # A saved treatment built for a different total is stale: its act
        # ranges/beat sheet cover only the old total, so regenerate it
        # (existing scenes are kept; clear_existing is a treatment-endpoint
        # concern and is not applied here).
        treatment_writer = PolyaScreenwriterEngine(**_full_card_kwargs(payload.llm_config))
        _attach_cancel_event(treatment_writer, project_id)
        try:
            treatment = await treatment_writer.generate_master_treatment(
                project_context=project_ctx,
                title=project.title,
                total_scenes=payload.total_scenes,
                characters=chars_data,
                cold_open_30s=cold_open_cfg,
                structure_type=structure_type,
                blueprint_contract=contract,
            )
            treatment_rag_telemetry = list(treatment.get("rag_telemetry") or [])
        except Exception as exc:
            logger.error(
                "treatment generation failed project=%s: %s",
                project_id, _sanitize_llm_error_text(exc), exc_info=True,
            )
            _raise_canonical_llm_http_error(
                exc,
                writer=treatment_writer,
                label="Polya AI Screenplay Treatment generation",
            )
        if not isinstance(project.settings, dict):
            project.settings = {}
        project.settings["treatment"] = treatment
        project.settings["treatment"]["act_summaries"] = {}
        project.settings["treatment"]["structure_type"] = structure_type
        project.settings["treatment"]["total_scenes"] = (
            getattr(contract.screenwriter_config, "total_scenes", None) if contract is not None else None
        ) or payload.total_scenes
        # Canon isolation: reconcile embedded preset copy to active treatment.
        apply_canon_sanitization(
            project.settings,
            project.settings.get("treatment"),
            [str(c.get("name") or "") for c in chars_data if str(c.get("name") or "").strip()],
        )
        _stamp_treatment_cast_audit(project.settings, [str(c.get("name") or "") for c in chars_data if str(c.get("name") or "").strip()])
        if contract is not None:
            project.settings["blueprint_contract"] = contract.model_dump(mode="json")
            project.settings["qc_gate_thresholds"] = contract.qc_thresholds.model_dump(mode="json")
        flag_modified(project, "settings")
        # Deferred: treatment commits together with this batch scenes at
        # the final commit below, never standalone ahead of scenes.
    elif cold_open_cfg and "cold_open_30s" not in treatment:
        treatment["cold_open_30s"] = cold_open_cfg
        project.settings["treatment"]["cold_open_30s"] = cold_open_cfg
        flag_modified(project, "settings")
        # Deferred to the final batch commit (see above).

    # Stamp the scale contract once the (possibly regenerated) treatment
    # is settled; deferred to the same final commit as the scenes.
    if isinstance(treatment, dict) and "scale_contract" not in treatment:
        _stamp_treatment_scale_contract(treatment, _scale_report)
        flag_modified(project, "settings")

    act_summaries_raw = (project.settings.get("treatment", {})).get("act_summaries", {})
    prev_summaries = {int(k): v for k, v in act_summaries_raw.items() if k.isdigit()}

    # Anti-repetition handover: mechanics/locations of already-stored scenes
    # (previous acts) so the Act prompt can forbid near repeats deterministically.
    _prior_mech: dict[int, list[str]] = {}
    _prior_loc: dict[int, str] = {}
    try:
        _prior_stmt = (
            select(SceneModel)
            .where(SceneModel.project_id == project.id, SceneModel.scene_number < payload.act_number * 1000)
            .order_by(SceneModel.scene_number.asc())
        )
        _prior_rows = (await session.execute(_prior_stmt)).scalars().all()
        for _prow in _prior_rows:
            _pnum = int(getattr(_prow, "scene_number", 0) or 0)
            _pmeta = getattr(_prow, "scene_metadata", None) or {}
            _plabels: list[str] = []
            if isinstance(_pmeta, dict):
                _plabels = [str(x) for x in (_pmeta.get("retention_mechanisms") or [])]
            if _plabels:
                _prior_mech[_pnum] = _plabels
            _pslug = str(getattr(_prow, "slugline", "") or "").upper()
            _m = re.search(r"(INT\.|EXT\.)\s*(.*?)\s*-", _pslug)
            _ploc = _m.group(2).strip() if _m else _pslug.strip()
            if _ploc:
                _prior_loc[_pnum] = _ploc
    except Exception:
        _prior_mech, _prior_loc = {}, {}
        _prior_rows = []

    # Cross-act narrative tail: last scenes of earlier acts in full, so the
    # seam into this act inherits exact goals/speakers instead of summaries.
    _tail_lines: list[str] = []
    _earlier = [
        r for r in (_prior_rows or [])
        if int(getattr(r, "act_number", 0) or 0) < payload.act_number
    ]
    for _trow in _earlier[-3:]:
        _tmeta = getattr(_trow, "scene_metadata", None) or {}
        _tmeta = _tmeta if isinstance(_tmeta, dict) else {}
        _tspeaker = str(_tmeta.get("speaking_character") or "")
        _tlines = _tmeta.get("dialogue_lines") or []
        _tlast = ""
        if _tlines and isinstance(_tlines[-1], dict):
            _tlast = f"{_tlines[-1].get('speaker') or _tspeaker}: {_tlines[-1].get('line') or ''}"
        _tail_lines.append(
            f"- Scene {int(getattr(_trow, 'scene_number', 0) or 0)}: {getattr(_trow, 'slugline', '')} | "
            f"Goal: {getattr(_trow, 'narrative_goal', '')} | Speaker: {_tspeaker}"
            + (f" | Last line: {_tlast}" if _tlast else "")
        )
    _previous_scenes_tail = (
        "[PREVIOUS ACT FINAL SCENES — SEAM STATE]\n" + "\n".join(_tail_lines)
        if _tail_lines
        else ""
    )

    # Phase 2 signoff enforcement: standalone Act 3+ generation requires
    # the S03 (storyboard blueprint) gate APPROVED. Batch-write passes
    # enforce_signoffs=False because it generates its own treatment in-run.
    if payload.act_number >= 3 and getattr(payload, "enforce_signoffs", True):
        _signoffs = (project.settings or {}).get("gate_signoffs") or {}
        _s03 = _signoffs.get("S03") if isinstance(_signoffs, dict) else None
        if not (isinstance(_s03, dict) and _s03.get("action") == "APPROVE"):
            raise HTTPException(
                status_code=status.HTTP_409_CONFLICT,
                detail=(
                    f"Act {payload.act_number} generation blocked: S03 gate signoff "
                    "required before Acts 3+ (approve the storyboard blueprint gate first)."
                ),
            )

    _prior_scenes_payload: list[dict[str, Any]] = []
    for _prow2 in (_prior_rows or []):
        if int(getattr(_prow2, "act_number", 0) or 0) < payload.act_number:
            _pm = getattr(_prow2, "scene_metadata", None) or {}
            _pm = _pm if isinstance(_pm, dict) else {}
            _prior_scenes_payload.append(
                {
                    "scene_number": int(getattr(_prow2, "scene_number", 0) or 0),
                    "slugline": getattr(_prow2, "slugline", "") or "",
                    "narrative_goal": getattr(_prow2, "narrative_goal", "") or "",
                    "dialogue": str(_pm.get("dialogue") or ""),
                    "speaking_character": str(_pm.get("speaking_character") or ""),
                    "dialogue_lines": _pm.get("dialogue_lines") or [],
                    "scene_metadata": dict(_pm),
                }
            )

    try:
        act_result = await writer.generate_act_scenes(
            act_number=payload.act_number,
            total_scenes=payload.total_scenes,
            treatment=treatment,
            project_context=project_ctx,
            previous_act_summaries=prev_summaries,
            characters=chars_data,
            duration_mode=payload.duration_mode,
            cold_open_30s=cold_open_cfg,
            structure_type=structure_type,
            blueprint_contract=contract,
            prior_scene_mechanics=_prior_mech,
            prior_scene_locations=_prior_loc,
            previous_scenes_tail=_previous_scenes_tail,
            prior_scenes=_prior_scenes_payload,
        )
    except Exception as exc:
        _raise_canonical_llm_http_error(
            exc,
            writer=writer,
            label=f"Polya AI Act {payload.act_number} generation",
            preserve_invalid_act_422=True,
            invalid_act_detail=(
                f"Invalid act_number {payload.act_number}: active blueprint contract "
                f"defines acts 1..{_num_acts} ({structure_type})."
            ),
        )

    scenes_data = act_result["scenes"]
    act_summary = act_result["act_summary"]
    _act_scene_failures = list(act_result.get("scene_failures") or [])
    sw_rag_telemetry = list(act_result.get("rag_telemetry") or [])

    # Normalize scene targets & legacy cold-open tags before Polya Director batch shot planning
    # Legacy preset cinematography (raw_authentic_touch hook cameras) applies
    # whenever the project carries preset_data, on both contract and legacy
    # paths — gating on ``contract is None`` disabled it once the contract
    # became always-resolved.
    legacy_preset_data = (project.settings or {}).get("preset_data") if isinstance((project.settings or {}).get("preset_data"), dict) else None
    prepared_scenes: list[dict[str, Any]] = []
    for sc_info in scenes_data:
        s_num = sc_info["scene_number"]
        # Q1: content-sized duration, always < 10s (never flat 10.0).
        duration_target = derive_scene_duration_seconds(
            dialogue_lines=sc_info.get("dialogue_lines") or [],
            action_lines=sc_info.get("action_lines") or [],
            narrative_goal=str(sc_info.get("narrative_goal") or ""),
            dialogue=str(sc_info.get("dialogue") or ""),
            beat=sc_info.get("scene_beat") if isinstance(sc_info.get("scene_beat"), dict) else None,
            duration_mode=payload.duration_mode,
            llm_duration_seconds=_llm_scene_duration(sc_info),
        )

        pad = 3 if payload.total_scenes >= 100 else 2
        slugline = sc_info.get("slugline") or f"SCENE {str(s_num).zfill(pad)} - INT. LOCATION - NIGHT"
        narrative_goal = sc_info.get("narrative_goal") or f"Act {payload.act_number} dramatic progression."

        if cold_open_active:
            # Deterministic cold-open tagging applies on both the contract and
            # legacy paths (contract is now always resolved, so gating on
            # ``contract is None`` silently disabled it).
            _legacy_co = _resolve_cold_open_config(project.settings, structure_type, payload.enable_cold_open, payload.total_scenes)
            _preset_co = (
                (project.settings or {}).get("preset_data", {}).get("storyboard_defaults", {}).get("cold_open_30s")
                if isinstance((project.settings or {}).get("preset_data"), dict)
                else None
            )
            co_struct = (
                (_preset_co or {}).get("structure")
                or ((_legacy_co or {}).get("structure"))
                or (cold_open_cfg or {}).get("structure")
                or {}
            )
            _co_range = (cold_open_cfg or {}).get("scene_range") or [1, 3]
            try:
                _co_start, _co_end = int(_co_range[0]), int(_co_range[1])
            except (TypeError, ValueError, IndexError):
                _co_start, _co_end = 1, 3
            _co_titles = [
                str((co_struct.get("scene_01") or {}).get("title") or "In-Media-Res Shock Hook").strip(),
                str((co_struct.get("scene_02") or {}).get("title") or "Escalating Kinetic Obstacle").strip(),
                str((co_struct.get("scene_03") or {}).get("title") or "Peak Climax Preview").strip(),
            ]
            if _co_start <= s_num <= _co_end:
                if "COLD OPEN" not in slugline:
                    slugline = f"{slugline} (COLD OPEN)"
                _pos = s_num - _co_start
                _title = _co_titles[_pos] if 0 <= _pos < len(_co_titles) else "Cold Open Escalation"
                if _title.lower() not in narrative_goal.lower():
                    narrative_goal = f"{_title}: {narrative_goal}"
            elif s_num == _co_end + 1:
                if "ORDINARY WORLD BEGINS" not in slugline:
                    slugline = f"{slugline} (ACT I: ORDINARY WORLD BEGINS)"
                if "Ordinary World" not in narrative_goal:
                    narrative_goal = f"Linear Narrative Setup (Act I: Ordinary World): {narrative_goal}"

        dlg_str = str(sc_info.get("dialogue") or "")
        if cold_open_active and _co_start <= s_num <= _co_end and not dlg_str.strip():
            dlg_str, _ = _build_cold_open_shot_cue(
                scene_num=s_num,
                shot_idx=0,
                primary_dialogue=dlg_str,
                narrative_goal=narrative_goal,
                slugline=slugline,
                style_family=active_style_family,
            )

        prepared_scenes.append({
            **sc_info,
            "slugline": slugline,
            "narrative_goal": narrative_goal,
            "dialogue": dlg_str,
            "duration_target": duration_target,
            "scene_status": "FALLBACK" if sc_info.get("is_fallback") else "PLANNED",
        })

    # Polya AI Director Batch Shot Architect + Forensic Linter (zero SHOT_CAMERA_TEMPLATES bypass)
    # Director shares the act writer's routing (page card or phase routing,
    # including fallback rotation and failure recording).
    director_engine = PolyaDirectorBlueprintEngine(
        llm_caller=lambda messages, retry=True: writer._call_llm(
            messages, retry_on_parse_error=retry, phase="director"
        )
    )
    director_plan = await director_engine.plan_act_shots(
        scenes=prepared_scenes,
        act_number=payload.act_number,
        contract=contract,
        auto_split_shots=payload.auto_split_shots,
        style_code=active_style_code,
        legacy_preset_data=legacy_preset_data,
        technique_slugs=effective_project_rag_techniques(project, bible=bible),
    )
    shots_by_scene_num: dict[int, list[dict[str, Any]]] = director_plan["shots_by_scene"]
    dir_rag_telemetry = list(director_plan.get("rag_telemetry") or [])
    combined_rag_telemetry = treatment_rag_telemetry + sw_rag_telemetry + dir_rag_telemetry

    # Multi-line dialogue: distribute attributed exchanges across shots.
    for _prep in prepared_scenes:
        _lines = _prep.get("dialogue_lines") or []
        if len(_lines) > 1:
            _distribute_dialogue_lines(
                shots_by_scene_num.get(int(_prep["scene_number"]), []), _lines
            )

    # Clear existing scenes for this specific act in this project. On a
    # partial act result, only the successfully regenerated scene numbers
    # are replaced — stored scenes for failed numbers stay untouched so a
    # failed retry can never destroy previously valid data, and each failed
    # scene can be retried alone via generate-range.
    if _act_scene_failures:
        _kept_numbers = [int(s["scene_number"]) for s in prepared_scenes]
        if _kept_numbers:
            await session.execute(
                delete(SceneModel).where(
                    SceneModel.project_id == project.id,
                    SceneModel.scene_number.in_(_kept_numbers),
                )
            )
    else:
        await session.execute(
            delete(SceneModel).where(
                SceneModel.project_id == project.id,
                SceneModel.act_number == payload.act_number,
            )
        )

    created_scenes: list[SceneModel] = []
    created_shots: list[ShotModel] = []

    for sc_info in prepared_scenes:
        s_num = int(sc_info["scene_number"])
        scene_id = uuid.uuid4()
        scene = SceneModel(
            id=scene_id,
            project_id=project.id,
            act_number=payload.act_number,
            scene_number=s_num,
            slugline=sc_info["slugline"],
            narrative_goal=sc_info["narrative_goal"],
            scene_metadata={
                **dict(sc_info.get("scene_metadata") or {}),
                **({"scene_beat": sc_info["scene_beat"]} if isinstance(sc_info.get("scene_beat"), dict) else {}),
                **({"micro_beat": sc_info["micro_beat"]} if sc_info.get("micro_beat") else {}),
            },
            duration_target=sc_info["duration_target"],
            status=sc_info["scene_status"],
            created_at=now,
        )
        created_scenes.append(scene)

        for sh in shots_by_scene_num.get(s_num, []):
            created_shots.append(
                ShotModel(
                    id=uuid.uuid4(),
                    scene_id=scene_id,
                    shot_number=int(sh["shot_number"]),
                    duration_seconds=float(sh["duration_seconds"]),
                    camera_code=str(sh["camera_code"]),
                    lens_code=str(sh["lens_code"]),
                    comp_code=str(sh["comp_code"]),
                    light_code=str(sh["light_code"]),
                    act_code=str(sh["act_code"]),
                    speed_code=str(sh["speed_code"]),
                    fg_bg_layers=dict(sh.get("fg_bg_layers") or {}),
                    dialogue=sh.get("dialogue"),
                    transition_type=str(sh.get("transition_type") or "NONE"),
                    status="PLANNED",
                    created_at=now,
                )
            )

    # Bulk insert
    session.add_all(created_scenes)
    if created_shots:
        session.add_all(created_shots)

    # Update persistent context in project settings
    if "treatment" not in project.settings:
        project.settings["treatment"] = treatment
    if "act_summaries" not in project.settings["treatment"]:
        project.settings["treatment"]["act_summaries"] = {}
    if "act_fallbacks" not in project.settings["treatment"]:
        project.settings["treatment"]["act_fallbacks"] = {}
    if not _act_scene_failures:
        project.settings["treatment"]["act_summaries"][str(payload.act_number)] = act_summary
    project.settings["treatment"]["act_fallbacks"][str(payload.act_number)] = bool(
        act_result.get("used_fallback", False)
    )
    # Recovery Phase 2: persist the beat sheet into the stored treatment so
    # later acts, evaluation, and exports plan from the same record.
    _result_beats = act_result.get("scene_beat_sheet") or []
    if _result_beats:
        _by_number = {
            int(b.get("scene_number") or 0): b
            for b in (project.settings["treatment"].get("scene_beat_sheet") or [])
            if isinstance(b, dict) and int(b.get("scene_number") or 0) > 0
        }
        for _beat in _result_beats:
            if isinstance(_beat, dict) and int(_beat.get("scene_number") or 0) > 0:
                _by_number[int(_beat["scene_number"])] = _beat
        project.settings["treatment"]["scene_beat_sheet"] = [_by_number[k] for k in sorted(_by_number)]
        project.settings["treatment"]["beat_sheet_source"] = act_result.get(
            "beat_sheet_source", project.settings["treatment"].get("beat_sheet_source", "llm_treatment")
        )
    _integrity = act_result.get("dramatic_integrity") or {}
    if _integrity:
        project.settings["treatment"].setdefault("act_integrity", {})[str(payload.act_number)] = {
            "overall_score": _integrity.get("overall_score"),
            "critical_violations": _integrity.get("critical_violations") or [],
        }
    from backend.app.domain.storyline_template import (
        CROSS_CHUNK_LEDGER_KEY,
        extract_cross_chunk_ledger,
        update_cross_chunk_ledger,
    )

    project.settings[CROSS_CHUNK_LEDGER_KEY] = update_cross_chunk_ledger(
        extract_cross_chunk_ledger(project.settings),
        scenes=prepared_scenes,
        treatment=project.settings.get("treatment"),
        characters=chars_data,
        project_total_scenes=payload.total_scenes,
    )
    flag_modified(project, "settings")
    await session.commit()

    try:
        await stamp_scenes_cast_bindings_async(session, scenes=created_scenes)
    except Exception:
        await session.rollback()
        logger.warning("cast_bindings_bulk_stamp_failed", exc_info=True)

    count_stmt = select(func.count(SceneModel.id)).where(SceneModel.project_id == project.id)
    total_saved = (await session.execute(count_stmt)).scalar() or 0

    _guardrail = generation_audit(
        project.settings,
        project.settings.get("treatment") if isinstance(project.settings, dict) else None,
        created_scenes,
        [str(c.get("name") or "") for c in chars_data if str(c.get("name") or "").strip()],
    )
    if _guardrail["repetitive_beats"]["pairs"] or _guardrail["duration"]["warnings"]:
        logger.warning(
            "act_guardrail_audit project=%s act=%s repetitive_pairs=%s duration_warnings=%s",
            project_id,
            payload.act_number,
            _guardrail["repetitive_beats"]["count"],
            _guardrail["duration"]["warnings"],
        )

    return {
        "data": {
            "act_number": payload.act_number,
            "scenes_generated": len(created_scenes),
            "shots_generated": len(created_shots),
            "start_scene": act_result.get(
                "start_scene", prepared_scenes[0]["scene_number"] if prepared_scenes else 1
            ),
            "end_scene": act_result.get(
                "end_scene", prepared_scenes[-1]["scene_number"] if prepared_scenes else 1
            ),
            "act_summary": act_summary,
            "total_saved_for_project": total_saved,
            "used_fallback": False,
            "partial": bool(_act_scene_failures),
            "complete": not _act_scene_failures,
            "scene_failures": _act_scene_failures,
            "failed_scenes": [
                int(f.get("scene_number") or 0) for f in _act_scene_failures if isinstance(f, dict)
            ],
            "generator_type": "polya_dual_agent_screenwriter_director",
            "rag_telemetry": combined_rag_telemetry,
            "beat_sheet_source": act_result.get("beat_sheet_source"),
            "guardrail_audit": _guardrail,
            "dramatic_integrity_overall": (act_result.get("dramatic_integrity") or {}).get("overall_score"),
            "prompt_diagnostics": act_result.get("prompt_diagnostics") or [],
            "linter_summary": {
                "batches_executed": director_plan.get("batches_executed", 0),
                "repaired_scenes": director_plan.get("repaired_scenes", []),
                "soft_warnings": director_plan.get("soft_warnings", []),
                "context_warning": ctx_warning,
            },
        }
    }


@router.get("/projects/{project_id}/blueprint/status", status_code=status.HTTP_200_OK)
async def get_blueprint_status(
    project_id: str,
    current_user: UserModel = Depends(get_current_user),
    session: AsyncSession = Depends(get_session),
) -> dict[str, Any]:
    """Retrieve treatment, generated acts, active blueprint contract, and progress counts."""
    project = await _resolve_project(project_id, session)

    settings_dict = project.settings or {}
    treatment = settings_dict.get("treatment")
    snapshot_contract = settings_dict.get("blueprint_contract")
    active_db, fresh_contract = await _resolve_current_blueprint_contract(project, session)
    blueprint_contract = (
        fresh_contract.model_dump(mode="json") if fresh_contract is not None else snapshot_contract
    )
    act_summaries = (treatment or {}).get("act_summaries", {})
    act_fallbacks = (treatment or {}).get("act_fallbacks", {})
    structure_type = (treatment or {}).get("structure_type", "4_act")
    total_scenes_val = (treatment or {}).get("total_scenes", 50)
    if isinstance(blueprint_contract, dict) and blueprint_contract.get("screenwriter_config", {}).get("freytag_act_distribution"):
        num_acts = len(blueprint_contract["screenwriter_config"]["freytag_act_distribution"])
    else:
        bounds = get_act_bounds(total_scenes_val, structure_type=structure_type)
        num_acts = len(bounds)

    act_counts: dict[int, int] = {}
    for act in range(1, num_acts + 1):
        st = select(func.count(SceneModel.id)).where(
            SceneModel.project_id == project.id,
            SceneModel.act_number == act,
        )
        act_counts[act] = (await session.execute(st)).scalar() or 0

    total_scenes_stmt = select(func.count(SceneModel.id)).where(SceneModel.project_id == project.id)
    total_scenes = (await session.execute(total_scenes_stmt)).scalar() or 0

    total_shots_stmt = select(func.count(ShotModel.id)).join(
        SceneModel, ShotModel.scene_id == SceneModel.id
    ).where(SceneModel.project_id == project.id)
    total_shots = (await session.execute(total_shots_stmt)).scalar() or 0

    # Recovery Phase 7: structural completeness is always visible next to
    # counts, so a partial draft can never be mistaken for a complete film.
    _completeness: dict[str, Any] = {}
    if isinstance(treatment, dict) and treatment:
        from backend.app.domain.dramatic_integrity import evaluate_screenplay_completeness
        from backend.app.domain.scene_beat_sheet import beats_from_payload

        _scene_rows = (
            await session.execute(
                select(SceneModel.scene_number, SceneModel.act_number)
                .where(SceneModel.project_id == project.id)
                .order_by(SceneModel.scene_number.asc())
            )
        ).all()
        _completeness = evaluate_screenplay_completeness(
            treatment,
            [
                {"scene_number": int(n), "act_number": int(a or 0)}
                for n, a in _scene_rows
            ],
            beats=beats_from_payload(treatment) or None,
        )

    return {
        "data": {
            "project_id": str(project.id),
            "has_treatment": treatment is not None,
            "treatment": treatment,
            "blueprint_contract": blueprint_contract,
            "blueprint_contract_snapshot": snapshot_contract,
            "contract_source": _contract_source(active_db, snapshot_contract),
            "active_blueprint": _blueprint_identity(active_db),
            "blueprint_drift": _blueprint_drift(active_db, snapshot_contract),
            "total_scenes": total_scenes,
            "total_shots": total_shots,
            "act_counts": act_counts,
            "act_summaries": act_summaries,
            "act_fallbacks": act_fallbacks,
            "completed_acts": [act for act, cnt in act_counts.items() if cnt > 0],
            "screenplay_completeness": _completeness,
        }
    }


@router.post("/projects/{project_id}/blueprint/evaluate", status_code=status.HTTP_200_OK)
async def evaluate_blueprint_screenplay(
    project_id: str,
    current_user: UserModel = Depends(get_current_user),
    session: AsyncSession = Depends(get_session),
) -> dict[str, Any]:
    """Independent six-dimension evaluation of the stored screenplay.

    Builds the evidence packet from the persisted treatment, beat sheet,
    scenes, and shot dialogue; scores it with the independent judge model
    (phase="judge"); applies the completeness cap; persists a compact
    summary back into the treatment. The generator never grades itself.
    """
    from backend.app.domain.scene_beat_sheet import beats_from_payload
    from backend.app.domain.screenplay_evaluation import evaluate_screenplay_independent

    project = await _resolve_project(project_id, session)
    settings_dict = project.settings if isinstance(project.settings, dict) else {}
    treatment = settings_dict.get("treatment")
    if not isinstance(treatment, dict) or not treatment:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="No treatment exists for this project; generate the blueprint treatment before evaluation.",
        )

    scene_rows = (
        await session.execute(
            select(SceneModel)
            .where(SceneModel.project_id == project.id)
            .order_by(SceneModel.scene_number.asc())
        )
    ).scalars().all()
    shot_rows = (
        await session.execute(
            select(ShotModel)
            .join(SceneModel, ShotModel.scene_id == SceneModel.id)
            .where(SceneModel.project_id == project.id)
            .order_by(SceneModel.scene_number.asc(), ShotModel.shot_number.asc())
        )
    ).scalars().all()
    dialogue_by_scene: dict[str, list[str]] = {}
    for shot in shot_rows:
        text = str(getattr(shot, "dialogue", "") or "").strip()
        if text:
            dialogue_by_scene.setdefault(str(shot.scene_id), []).append(text)

    # Speaker attribution: persisted metadata first; for scenes generated
    # before speaker persistence existed, fall back to the cast name that
    # opens the narrative goal (unattributed dialogue reads as narration
    # to the judge and tanks the dialogue dimension unfairly).
    _cast_names: list[str] = []
    try:
        from backend.app.infrastructure.database.models.character import CharacterModel

        _cast_rows = (
            await session.execute(
                select(CharacterModel.name).where(CharacterModel.project_id == project.id)
            )
        ).scalars().all()
        _cast_names = [str(n).strip() for n in _cast_rows if str(n).strip()]
    except Exception:
        _cast_names = []

    scenes_payload: list[dict[str, Any]] = []
    for sc in scene_rows:
        meta = sc.scene_metadata if isinstance(sc.scene_metadata, dict) else {}
        speaker = str(meta.get("speaking_character") or "").strip()
        goal_text = sc.narrative_goal or ""
        if not speaker and _cast_names:
            for _name in _cast_names:
                if goal_text.strip().lower().startswith(_name.lower()):
                    speaker = _name
                    break
        scenes_payload.append(
            {
                "scene_number": int(sc.scene_number or 0),
                "act_number": int(sc.act_number or 0),
                "slugline": sc.slugline or "",
                "narrative_goal": goal_text,
                "dialogue": " ".join(dialogue_by_scene.get(str(sc.id), [])),
                "speaking_character": speaker,
                "scene_metadata": meta,
            }
        )

    _active_db, contract = await _resolve_current_blueprint_contract(project, session)
    writer = PolyaScreenwriterEngine()
    report = await evaluate_screenplay_independent(
        writer._call_llm,
        treatment,
        scenes_payload,
        beats=beats_from_payload(treatment) or None,
        contract=contract,
        cast_names=_cast_names or None,
        per_act_micro=True,
    )

    # Persist a compact summary (full evidence stays in the response).
    from backend.app.domain.screenplay_evaluation import judge_calibrated as _judge_calibrated

    settings_dict["treatment"]["independent_evaluation"] = {
        "status": report.get("status"),
        "effective_score": report.get("effective_score"),
        "final_score": report.get("final_score"),
        "score_cap": report.get("score_cap"),
        "calibrated": _judge_calibrated(),
        "packet_coverage": report.get("packet_coverage"),
        "per_act_micro": report.get("per_act_micro"),
        "production_readiness": report.get("production_readiness"),
        "completeness_status": (report.get("completeness") or {}).get("status"),
        "dimensions": {
            name: dim.get("score")
            for name, dim in (report.get("dimensions") or {}).items()
            if isinstance(dim, dict)
        },
    }
    flag_modified(project, "settings")
    await session.commit()
    return {"data": report}


@router.post("/projects/{project_id}/blueprint/batch-write", status_code=status.HTTP_200_OK, deprecated=True)
async def batch_write_blueprint(
    project_id: str,
    payload: BlueprintBatchWriteRequest,
    current_user: UserModel = Depends(get_current_user),
    session: AsyncSession = Depends(get_session),
) -> dict[str, Any]:
    # DEPRECATED (legacy staged path): the UI Auto-Run (generate-range
    # batches <=15 under one generation_run_id) is canonical because it
    # is resumable per batch and protected across batches. Kept working
    # for existing API clients; do not build new callers on this.
    # Holds the project lock for the whole staged run; the treatment/act
    # handlers awaited below run in this same task and re-enter the lock
    # as no-ops instead of deadlocking or returning HTTP 409.
    with _project_generation_lock(project_id):
        async with _tracked_generation(project_id, "batch-write"):
            return await _batch_write_blueprint_impl(
                project_id, payload, current_user, session
            )


async def _batch_write_blueprint_impl(
    project_id: str,
    payload: BlueprintBatchWriteRequest,
    current_user: UserModel = Depends(get_current_user),
    session: AsyncSession = Depends(get_session),
) -> dict[str, Any]:
    """Full end-to-end staged generation: Phase A treatment followed by sequential Phase B Acts."""
    structure_type = payload.structure_type or "4_act"
    if payload.total_scenes is None:
        from backend.app.domain.blueprint_presets import derive_drama_scene_count

        payload.total_scenes = derive_drama_scene_count(
            premise=payload.premise or "",
            genre_tone="",
            structure_type=structure_type,
        )
    bounds = get_act_bounds(payload.total_scenes, structure_type=structure_type)
    num_acts = len(bounds)

    treatment_req = BlueprintTreatmentRequest(
        total_scenes=payload.total_scenes,
        duration_mode=payload.duration_mode,
        premise=payload.premise,
        clear_existing=payload.clear_existing,
        structure_type=structure_type,
        enable_cold_open=payload.enable_cold_open,
        preset_id=payload.preset_id,
        user_overrides=payload.user_overrides,
        llm_config=payload.llm_config,
        allow_cast_generation=payload.allow_cast_generation,
        acknowledge_scale_stretch=payload.acknowledge_scale_stretch,
        scale_arc_manifest=payload.scale_arc_manifest,
        premise_signals=payload.premise_signals,
        duration_seconds=payload.duration_seconds,
    )
    treatment_resp = await generate_blueprint_treatment(project_id, treatment_req, current_user, session)
    treatment_data = treatment_resp["data"]

    # The treatment (driven by the active contract) is the plan of record:
    # derive the act count from its acts, not from the payload structure.
    _treatment_num_acts = len(treatment_data.get("acts") or []) if isinstance(treatment_data, dict) else 0
    if _treatment_num_acts:
        num_acts = _treatment_num_acts
        structure_type = treatment_data.get("structure_type") or structure_type

    results = []
    for act in range(1, num_acts + 1):
        act_req = BlueprintActGenerateRequest(
            act_number=act,
            total_scenes=payload.total_scenes,
            duration_mode=payload.duration_mode,
            auto_split_shots=payload.auto_split_shots,
            structure_type=structure_type,
            enable_cold_open=payload.enable_cold_open,
            preset_id=payload.preset_id,
            user_overrides=payload.user_overrides,
            llm_config=payload.llm_config,
            allow_cast_generation=payload.allow_cast_generation,
            acknowledge_scale_stretch=payload.acknowledge_scale_stretch,
            scale_arc_manifest=payload.scale_arc_manifest,
            premise_signals=payload.premise_signals,
            duration_seconds=payload.duration_seconds,
            enforce_signoffs=False,
        )
        act_resp = await generate_blueprint_act(project_id, act_req, current_user, session)
        results.append(act_resp["data"])

    project = await _resolve_project(project_id, session)
    total_scenes_cnt = (
        await session.execute(select(func.count(SceneModel.id)).where(SceneModel.project_id == project.id))
    ).scalar() or 0
    total_shots_cnt = (
        await session.execute(
            select(func.count(ShotModel.id)).join(SceneModel, ShotModel.scene_id == SceneModel.id).where(
                SceneModel.project_id == project.id
            )
        )
    ).scalar() or 0

    _batch_failures = [
        {"act_number": r.get("act_number"), **f}
        for r in results
        for f in (r.get("scene_failures") or [])
        if isinstance(f, dict)
    ]
    return {
        "data": {
            "message": (
                f"Completed {num_acts}-Act staged generation for {total_scenes_cnt} scenes "
                f"with {len(_batch_failures)} scene failure(s); retry those scenes via generate-range."
                if _batch_failures
                else f"Successfully completed {num_acts}-Act staged generation for {total_scenes_cnt} scenes."
            ),
            "partial": bool(_batch_failures),
            "scene_failures": _batch_failures,
            "failed_scenes": [
                int(f["scene_number"]) for f in _batch_failures if f.get("scene_number")
            ],
            "total_scenes": total_scenes_cnt,
            "total_shots": total_shots_cnt,
            "treatment": treatment_data,
            "acts": results,
        }
    }


@router.post("/projects/{project_id}/blueprint/generation/cancel", status_code=status.HTTP_200_OK)
async def cancel_blueprint_generation(
    project_id: str,
    current_user: UserModel = Depends(get_current_user),
    session: AsyncSession = Depends(get_session),
) -> dict[str, Any]:
    """Cancel the in-flight blueprint generation for this project only.

    Sets the run's cancel event (wakes engine LLM waits) and cancels
    its owning task; other projects/runs are untouched. Idempotent:
    with nothing running it reports the last known status.
    """
    await _resolve_project(project_id, session)
    result = _cancel_generation(project_id)
    return {"data": {"project_id": str(project_id), **result}}


@router.get("/projects/{project_id}/blueprint/generation/status", status_code=status.HTTP_200_OK)
async def blueprint_generation_status(
    project_id: str,
    current_user: UserModel = Depends(get_current_user),
    session: AsyncSession = Depends(get_session),
) -> dict[str, Any]:
    """Last known generation status for this project (running/cancelled/...)."""
    await _resolve_project(project_id, session)
    return {"data": {"project_id": str(project_id), **_generation_status(project_id)}}


@router.post("/projects/{project_id}/blueprint/generation/release", status_code=status.HTTP_200_OK)
async def release_blueprint_generation_run(
    project_id: str,
    payload: dict[str, Any] | None = None,
    current_user: UserModel = Depends(get_current_user),
    session: AsyncSession = Depends(get_session),
) -> dict[str, Any]:
    """Release an Auto-Run claim (browser calls this when a run ends).

    Idempotent: releasing a run that is not held (or already expired)
    still returns success so a closing tab never errors.
    """
    await _resolve_project(project_id, session)
    run_id = (payload or {}).get("generation_run_id")
    released = _release_generation_run(project_id, str(run_id) if run_id else None)
    # Close the run log session only if it belongs to this run.
    if run_id and genlog.snapshot(str(project_id)).get("run_id") == run_id:
        genlog.finish_session(str(project_id), "completed")
    return {"data": {"project_id": str(project_id), "released": released}}


@router.get("/projects/{project_id}/blueprint/generation/events")
async def blueprint_generation_events(
    project_id: str,
    current_user: UserModel = Depends(get_current_user),
    session: AsyncSession = Depends(get_session),
):
    """SSE stream of the per-project live generation log.

    Sends a `snapshot` event with the current ring-buffer backlog, then a
    `log` event per new entry; a `: heartbeat` comment every 7s keeps
    proxies from idling the connection out. Polling the status endpoint
    (which embeds the same snapshot under `log`) is equally supported.
    """
    await _resolve_project(project_id, session)
    pid = str(project_id)
    queue = genlog.subscribe(pid)

    async def stream():
        try:
            snap = {"project_id": pid, **_generation_status(pid)}
            yield "event: snapshot\ndata: " + json.dumps(snap) + "\n\n"
            while True:
                try:
                    entry = await asyncio.wait_for(queue.get(), timeout=7)
                    yield "event: log\ndata: " + json.dumps(entry) + "\n\n"
                except asyncio.TimeoutError:
                    yield ": heartbeat\n\n"
        except asyncio.CancelledError:
            raise
        finally:
            genlog.unsubscribe(pid, queue)

    return StreamingResponse(
        stream(),
        media_type="text/event-stream",
        headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"},
    )


@router.post("/projects/{project_id}/blueprint/check-llm-connection", status_code=status.HTTP_200_OK)
async def check_llm_connection(
    project_id: str,
    payload: LlmConfigOverride,
    current_user: UserModel = Depends(get_current_user),
    session: AsyncSession = Depends(get_session),
) -> dict[str, Any]:
    """Probe the effective LLM endpoint with a real chat ping (model + key).

    GET /models is used only as reachability context: it can answer 200
    without any Authorization header, so it never proves the key or model.
    Diagnostics are always returned in the body with HTTP 200, even on
    upstream failure; the api_key is never logged or returned.
    """
    await _resolve_project(project_id, session)
    settings = get_settings()
    base_url = ((payload.base_url or "").strip() or settings.effective_llm_base_url or "").rstrip("/")
    api_key = (payload.api_key or "").strip() or settings.effective_llm_api_key
    model = (payload.model or "").strip() or settings.screenwriter_model_scene
    provider_name = (payload.provider_name or "").strip() or "default"
    started = time.monotonic()

    def _result(ok: bool, message: str, probe: str | None = None, upstream_status: int | None = None) -> dict[str, Any]:
        return {
            "probe_mode": "GET /models" if probe == "models" else ("POST /chat/completions ping" if probe == "chat_completions" else "not_run"),
            "model_compatibility_verified": probe == "chat_completions" and ok,
            "model_compatibility_note": (
                "GET /models verifies endpoint reachability/auth only; it does not verify this model."
                if probe == "models" and ok else None
            ),
            "ok": ok,
            "status": "ok" if ok else "error",
            "latency_ms": int(round((time.monotonic() - started) * 1000)),
            "base_url": base_url,
            "model": model,
            "provider_name": provider_name,
            "message": message,
            "probe": probe,
            "upstream_status": upstream_status,
        }

    parsed = urlparse(base_url)
    if parsed.scheme not in ("http", "https") or not parsed.netloc:
        return _result(False, "Invalid base_url: must be an http or https URL with a host.")

    headers: dict[str, str] = {"Content-Type": "application/json"}
    if api_key:
        headers["Authorization"] = f"Bearer {api_key}"
    upstream_status: int | None = None
    try:
        async with httpx.AsyncClient(timeout=20.0) as client:
            # Always verify with a real chat ping first. GET /models is often
            # unauthenticated (9Router answers HTTP 200 without any key), so a
            # green /models proves neither the key nor the model. The old
            # /models-first order reported bogus keys as "connected".
            ping = await client.post(
                f"{base_url}/chat/completions",
                headers=headers,
                json={
                    "model": model,
                    "messages": [{"role": "user", "content": "ping"}],
                    "max_tokens": 8,
                },
            )
            upstream_status = ping.status_code
            if ping.status_code == 200:
                return _result(
                    True,
                    f"Connected to {provider_name} via POST /chat/completions ping (model={model}).",
                    probe="chat_completions",
                    upstream_status=200,
                )
            detail = (ping.text or "").strip()[:300]
            try:
                models_resp = await client.get(f"{base_url}/models", headers=headers)
                models_note = (
                    f" (GET /models returned HTTP {models_resp.status_code}, reachability only)"
                )
            except Exception:
                models_note = ""
            return _result(
                False,
                f"LLM chat ping returned HTTP {ping.status_code} for model {model}"
                f"{models_note}: {detail}",
                probe="chat_completions",
                upstream_status=ping.status_code,
            )
    except Exception as exc:  # transport/config errors are diagnostics, not HTTP errors
        return _result(False, f"LLM connection failed: {type(exc).__name__}: {exc}", upstream_status=upstream_status)


@router.post("/projects/{project_id}/blueprint/generate-range", status_code=status.HTTP_200_OK)
async def generate_blueprint_range(
    project_id: str,
    payload: BlueprintGenerateRangeRequest,
    current_user: UserModel = Depends(get_current_user),
    session: AsyncSession = Depends(get_session),
) -> dict[str, Any]:
    _claim_generation_run(project_id, payload.generation_run_id)
    with _project_generation_lock(project_id):
        async with _tracked_generation(project_id, "generate-range", run_id=payload.generation_run_id):
            return await _generate_blueprint_range_impl(
                project_id, payload, current_user, session
            )


async def _generate_blueprint_range_impl(
    project_id: str,
    payload: BlueprintGenerateRangeRequest,
    current_user: UserModel = Depends(get_current_user),
    session: AsyncSession = Depends(get_session),
) -> dict[str, Any]:
    """Generate an inclusive scene range (max 15 scenes) across act boundaries."""
    if payload.batch_size is not None and not (1 <= payload.batch_size <= 15):
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
            detail=f"batch_size must be between 1 and 15 (got {payload.batch_size}).",
        )
    if not (1 <= payload.start_scene <= payload.end_scene <= payload.total_scenes):
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
            detail=(
                f"Invalid scene range {payload.start_scene}-{payload.end_scene} for "
                f"total_scenes={payload.total_scenes}. Expected 1 <= start_scene <= end_scene <= total_scenes."
            ),
        )
    _range_count = payload.end_scene - payload.start_scene + 1
    if _range_count > 15:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
            detail=(
                f"Scene range {payload.start_scene}-{payload.end_scene} spans {_range_count} scenes; "
                "maximum 15 scenes per generate-range request."
            ),
        )

    project = await _resolve_project(project_id, session)
    now = datetime.now(timezone.utc)
    chars_data, _, _ = await _load_cast_with_states(project.id, session)
    _require_cast_registry(chars_data, payload.allow_cast_generation)

    bible_stmt = (
        select(MasterProductionBibleModel)
        .where(MasterProductionBibleModel.project_id == project.id)
        .order_by(MasterProductionBibleModel.version.desc())
        .limit(1)
    )
    bible = (await session.execute(bible_stmt)).scalar_one_or_none()

    chars_data = _sanitize_cast_for_generation(chars_data, project)
    project_ctx, ctx_warning = _resolve_project_context_resilient(
        project, bible=bible, chars_data=chars_data
    )

    treatment = (project.settings or {}).get("treatment") if isinstance(project.settings, dict) else None
    contract = await _resolve_active_blueprint_contract(
        project,
        preset_id=payload.preset_id,
        total_scenes=payload.total_scenes,
        user_overrides=payload.user_overrides,
        enable_cold_open=payload.enable_cold_open,
        structure_type=payload.structure_type,
        session=session,
    )
    structure_type = (
        contract.screenwriter_config.structure_type
        if contract is not None
        else (payload.structure_type or (treatment or {}).get("structure_type", "4_act"))
    )
    # Scale & Duration Feasibility Gate: every Auto-Run/generate-range
    # batch re-evaluates the full requested scale before generating, so a
    # HIGH/CRITICAL stretch blocks in the UI confirmation flow instead of
    # padding scene-by-scene. Callers pass acknowledge_scale_stretch (or an
    # arc manifest) identically on every batch.
    _scale_report = _enforce_scale_feasibility(
        total_scenes=int(payload.total_scenes),
        duration_mode=payload.duration_mode,
        duration_seconds=payload.duration_seconds,
        cast_count=len(
            [c for c in chars_data if isinstance(c, dict) and str(c.get("name") or "").strip()]
        ),
        premise=_resolve_scale_premise(project, "", project_ctx),
        premise_signals=payload.premise_signals,
        structure_type=structure_type,
        preset_total_scenes=_preset_scale_total(project.settings),
        acknowledge_scale_stretch=payload.acknowledge_scale_stretch,
        arc_manifest=payload.scale_arc_manifest,
        requested_total_scenes=int(payload.total_scenes),
    )
    cold_open_cfg = (
        contract.screenwriter_config.cold_open.model_dump(mode="json")
        if contract is not None
        else _resolve_cold_open_config(project.settings, structure_type, payload.enable_cold_open, payload.total_scenes)
    )
    active_style_code = (
        (contract.director_matrix_defaults.default_style_code if contract is not None else None)
        or getattr(project_ctx, "master_style_code", None)
        or (bible.style_parameters.get("master_style_code") if bible and bible.style_parameters else None)
        or project.target_style_code
        or "#Style 01"
    )
    active_style_family = get_style_family(active_style_code)

    from backend.app.domain.style_coherence import validate_style_genre_coherence

    _style_check = validate_style_genre_coherence(
        target_style_code=active_style_code,
        genre=(project.settings or {}).get("genre") if isinstance(project.settings, dict) else None,
        premise=_resolve_scale_premise(project, "", project_ctx),
        sluglines=[
            str(b.get("slugline") or "")
            for b in ((treatment or {}).get("scene_beat_sheet") or [])
            if isinstance(b, dict)
            and payload.start_scene <= int(b.get("scene_number") or 0) <= payload.end_scene
        ],
        allow_style_genre_mismatch=payload.allow_style_genre_mismatch,
        style_profile=(project.settings or {}).get("style_profile") if isinstance(project.settings, dict) else None,
        user_overrides=payload.user_overrides,
    )
    if _style_check.get("warnings"):
        genlog.emit(
            str(project_id),
            "style_coherence",
            " | ".join(_style_check["warnings"]),
            level="warn",
        )
    if not _style_check["coherent"]:
        _conflict_summary = "; ".join(_style_check["conflicts"])
        genlog.emit(
            str(project_id),
            "style_coherence",
            f"Blocked ({_style_check['style_code']}): {_conflict_summary}",
            level="error",
        )
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
            detail={
                "code": "STYLE_GENRE_MISMATCH",
                "message": f"Pre-generation style/genre coherence check failed: {_conflict_summary}",
                "conflicts": _style_check["conflicts"],
                "style_code": _style_check["style_code"],
                "diagnostics": _style_check.get("diagnostics", {}),
                "hint": "Pass allow_style_genre_mismatch=true or align target_style_code / style_profile.",
            },
        )

    writer = PolyaScreenwriterEngine(
        **_scene_engine_kwargs_from_llm_config(payload.llm_config)
    )
    _attach_cancel_event(writer, project_id)
    writer.generation_project_id = str(project_id)
    _co_range_raw = (cold_open_cfg or {}).get("scene_range") or [1, 3]
    try:
        _co_start, _co_end = int(_co_range_raw[0]), int(_co_range_raw[1])
    except (TypeError, ValueError, IndexError):
        _co_start, _co_end = 1, 3
    _range_cold_open_active = bool(
        cold_open_cfg and cold_open_cfg.get("enabled")
        and not (_co_end < payload.start_scene or _co_start > payload.end_scene)
    )

    def _prepare_scenes(scene_dicts: list[dict[str, Any]]) -> list[dict[str, Any]]:
        prepared: list[dict[str, Any]] = []
        for sc_info in scene_dicts:
            s_num = int(sc_info["scene_number"])
            scene_act = int(sc_info.get("act_number") or _act_for_range(s_num))
            duration_target = derive_scene_duration_seconds(
                dialogue_lines=sc_info.get("dialogue_lines") or [],
                action_lines=sc_info.get("action_lines") or [],
                narrative_goal=str(sc_info.get("narrative_goal") or ""),
                dialogue=str(sc_info.get("dialogue") or ""),
                beat=sc_info.get("scene_beat") if isinstance(sc_info.get("scene_beat"), dict) else None,
                duration_mode=payload.duration_mode,
                llm_duration_seconds=_llm_scene_duration(sc_info),
            )
            pad = 3 if payload.total_scenes >= 100 else 2
            slugline = sc_info.get("slugline") or f"SCENE {str(s_num).zfill(pad)} - INT. LOCATION - NIGHT"
            narrative_goal = sc_info.get("narrative_goal") or f"Act {scene_act} dramatic progression."
            if _range_cold_open_active:
                if _co_start <= s_num <= _co_end and "COLD OPEN" not in slugline:
                    slugline = f"{slugline} (COLD OPEN)"
                elif s_num == _co_end + 1 and "ORDINARY WORLD BEGINS" not in slugline:
                    slugline = f"{slugline} (ACT I: ORDINARY WORLD BEGINS)"
            prepared.append({
                **sc_info,
                "act_number": scene_act,
                "slugline": slugline,
                "narrative_goal": narrative_goal,
                "duration_target": duration_target,
                "scene_status": "FALLBACK" if sc_info.get("is_fallback") else "PLANNED",
            })
        return prepared

    _chunk_committed: set[int] = set()

    async def _persist_chunk_scenes(chunk_scenes: list[dict[str, Any]]) -> None:
        """Snapshot-commit one validated chunk so scenes appear (and
        survive) incrementally; final assembly upserts the same numbers
        again with director shots afterwards."""
        prepared = _prepare_scenes([dict(s) for s in chunk_scenes])
        if not prepared:
            return
        _numbers = [int(s["scene_number"]) for s in prepared]
        _stmt = select(SceneModel).where(
            SceneModel.project_id == project.id,
            SceneModel.scene_number.in_(_numbers),
        )
        _existing = {
            int(s.scene_number): s
            for s in (await session.execute(_stmt)).scalars().all()
        }
        for sc_info in prepared:
            s_num = int(sc_info["scene_number"])
            _meta = {
                **dict(sc_info.get("scene_metadata") or {}),
                **({"scene_beat": sc_info["scene_beat"]} if isinstance(sc_info.get("scene_beat"), dict) else {}),
                **({"micro_beat": sc_info["micro_beat"]} if sc_info.get("micro_beat") else {}),
            }
            scene = _existing.get(s_num)
            if scene is None:
                scene = SceneModel(
                    id=uuid.uuid4(),
                    project_id=project.id,
                    act_number=int(sc_info["act_number"]),
                    scene_number=s_num,
                    slugline=sc_info["slugline"],
                    narrative_goal=sc_info["narrative_goal"],
                    scene_metadata=_meta,
                    duration_target=sc_info["duration_target"],
                    status=sc_info["scene_status"],
                    created_at=now,
                )
                session.add(scene)
            else:
                scene.act_number = int(sc_info["act_number"])
                scene.slugline = sc_info["slugline"]
                scene.narrative_goal = sc_info["narrative_goal"]
                scene.scene_metadata = _meta
                scene.duration_target = sc_info["duration_target"]
                scene.status = sc_info["scene_status"]
            _chunk_committed.add(s_num)
        if not isinstance(project.settings, dict):
            project.settings = {}
        from backend.app.domain.storyline_template import (
            CROSS_CHUNK_LEDGER_KEY,
            extract_cross_chunk_ledger,
            update_cross_chunk_ledger,
        )

        project.settings[CROSS_CHUNK_LEDGER_KEY] = update_cross_chunk_ledger(
            extract_cross_chunk_ledger(project.settings),
            scenes=prepared,
            treatment=treatment if isinstance(treatment, dict) else project.settings.get("treatment"),
            characters=chars_data,
            project_total_scenes=payload.total_scenes,
        )
        flag_modified(project, "settings")
        await session.commit()
        genlog.emit(
            str(project_id), "commit",
            f"Chunk tersimpan parsial: {len(prepared)} scene (commit per chunk)",
            level="success",
        )

    writer._on_chunk_scenes = _persist_chunk_scenes
    genlog.emit(
        str(project_id),
        "range",
        f"Mulai generate chunk Scene {payload.start_scene}–{payload.end_scene} "
        f"dari {payload.total_scenes} scene",
    )
    treatment_rag_telemetry: list[dict[str, Any]] = []
    if not treatment or is_treatment_stale_for_total(treatment, payload.total_scenes):
        # A complete generate-page card is honoured for the treatment
        # writer too, matching the range writer above.
        # A saved treatment built for a different total is stale: its beat
        # sheet covers only the old range, so regenerate it (existing
        # scenes are kept; clear_existing is handled by the treatment
        # endpoint, not here).
        treatment_writer = PolyaScreenwriterEngine(**_full_card_kwargs(payload.llm_config))
        _attach_cancel_event(treatment_writer, project_id)
        try:
            treatment = await treatment_writer.generate_master_treatment(
                project_context=project_ctx,
                title=project.title,
                total_scenes=payload.total_scenes,
                characters=chars_data,
                cold_open_30s=cold_open_cfg,
                structure_type=structure_type,
                blueprint_contract=contract,
            )
            treatment_rag_telemetry = list(treatment.get("rag_telemetry") or [])
        except Exception as exc:
            logger.error(
                "treatment generation failed project=%s: %s",
                project_id, _sanitize_llm_error_text(exc), exc_info=True,
            )
            _raise_canonical_llm_http_error(
                exc,
                writer=treatment_writer,
                label="Polya AI Screenplay Treatment generation",
            )
        if not isinstance(project.settings, dict):
            project.settings = {}
        project.settings["treatment"] = treatment
        project.settings["treatment"]["act_summaries"] = {}
        project.settings["treatment"]["structure_type"] = structure_type
        project.settings["treatment"]["total_scenes"] = (
            getattr(contract.screenwriter_config, "total_scenes", None) if contract is not None else None
        ) or payload.total_scenes
        # Canon isolation: reconcile embedded preset copy to active treatment.
        apply_canon_sanitization(
            project.settings,
            project.settings.get("treatment"),
            [str(c.get("name") or "") for c in chars_data if str(c.get("name") or "").strip()],
        )
        _stamp_treatment_cast_audit(project.settings, [str(c.get("name") or "") for c in chars_data if str(c.get("name") or "").strip()])
        if contract is not None:
            project.settings["blueprint_contract"] = contract.model_dump(mode="json")
            project.settings["qc_gate_thresholds"] = contract.qc_thresholds.model_dump(mode="json")
        flag_modified(project, "settings")
        # Deferred: treatment commits together with this batch scenes at
        # the final commit below, never standalone ahead of scenes.
    elif cold_open_cfg and "cold_open_30s" not in treatment:
        treatment["cold_open_30s"] = cold_open_cfg
        project.settings["treatment"]["cold_open_30s"] = cold_open_cfg
        flag_modified(project, "settings")
        # Deferred to the final batch commit (see above).

    # Stamp the scale contract once the (possibly regenerated) treatment
    # is settled; deferred to the same final commit as this batch.
    if isinstance(treatment, dict) and "scale_contract" not in treatment:
        _stamp_treatment_scale_contract(treatment, _scale_report)
        flag_modified(project, "settings")

    _bounds = (
        [(a.start_scene, a.end_scene) for a in contract.screenwriter_config.freytag_act_distribution]
        if contract is not None
        else get_act_bounds(payload.total_scenes, structure_type)
    )
    act_numbers = sorted(
        idx for idx, (bs, be) in enumerate(_bounds, start=1)
        if bs <= payload.end_scene and payload.start_scene <= be
    )

    def _act_for_range(scene_number: int) -> int:
        for idx, (bs, be) in enumerate(_bounds, start=1):
            if bs <= scene_number <= be:
                return idx
        return len(_bounds) or 1

    act_summaries_raw = (project.settings.get("treatment", {}) or {}).get("act_summaries", {}) if isinstance(project.settings, dict) else {}
    _prev_summaries = {int(k): v for k, v in act_summaries_raw.items() if str(k).isdigit()} if isinstance(act_summaries_raw, dict) else {}

    _prior_mech: dict[int, list[str]] = {}
    _prior_loc: dict[int, str] = {}
    _prior_rows: list[Any] = []
    try:
        _prior_stmt = (
            select(SceneModel)
            .where(SceneModel.project_id == project.id, SceneModel.scene_number < payload.start_scene)
            .order_by(SceneModel.scene_number.asc())
        )
        _prior_rows = list((await session.execute(_prior_stmt)).scalars().all())
        for _prow in _prior_rows:
            _pnum = int(getattr(_prow, "scene_number", 0) or 0)
            _pmeta = getattr(_prow, "scene_metadata", None) or {}
            _plabels = [str(x) for x in (_pmeta.get("retention_mechanisms") or [])] if isinstance(_pmeta, dict) else []
            if _plabels:
                _prior_mech[_pnum] = _plabels
            _pslug = str(getattr(_prow, "slugline", "") or "").upper()
            _m = re.search(r"(INT\.|EXT\.)\s*(.*?)\s*-", _pslug)
            _ploc = _m.group(2).strip() if _m else _pslug.strip()
            if _ploc:
                _prior_loc[_pnum] = _ploc
    except Exception:
        _prior_mech, _prior_loc, _prior_rows = {}, {}, []

    _tail_lines: list[str] = []
    for _trow in _prior_rows[-5:]:
        _tmeta = getattr(_trow, "scene_metadata", None) or {}
        _tmeta = _tmeta if isinstance(_tmeta, dict) else {}
        _tspeaker = str(_tmeta.get("speaking_character") or "")
        _tail_lines.append(
            f"- Scene {int(getattr(_trow, 'scene_number', 0) or 0)}: {getattr(_trow, 'slugline', '')} | "
            f"Goal: {getattr(_trow, 'narrative_goal', '')} | Speaker: {_tspeaker}"
        )
    _summary_lines = [
        f"Summary of Act {n}: {v}" for n, v in sorted(_prev_summaries.items()) if v and n < (act_numbers[0] if act_numbers else 999)
    ]
    _tail_parts = [ln for ln in (_summary_lines + _tail_lines) if ln]
    from backend.app.domain.storyline_template import (
        extract_cross_chunk_ledger,
        format_ledger_seam_context,
    )

    _ledger_seam = (
        format_ledger_seam_context(
            extract_cross_chunk_ledger(project.settings if isinstance(project.settings, dict) else None),
            payload.start_scene,
        )
        if payload.start_scene > 1
        else ""
    )
    _previous_scenes_tail = (
        "[PREVIOUS SCENES TAIL — SEAM STATE]\n" + "\n".join(_tail_parts)[:2000] if _tail_parts else ""
    )
    if _ledger_seam:
        _previous_scenes_tail = (
            f"{_previous_scenes_tail}\n\n{_ledger_seam}".strip()
            if _previous_scenes_tail
            else _ledger_seam
        )

    try:
        range_result = await writer.generate_scene_range(
            payload.start_scene,
            payload.end_scene,
            payload.total_scenes,
            treatment=treatment,
            project_context=project_ctx,
            characters=chars_data,
            duration_mode=payload.duration_mode,
            structure_type=structure_type,
            blueprint_contract=contract,
            previous_scenes_tail=_previous_scenes_tail,
            prior_scene_mechanics=_prior_mech,
            prior_scene_locations=_prior_loc,
        )
    except Exception as exc:
        _raise_canonical_llm_http_error(
            exc,
            writer=writer,
            label=f"Polya AI scene range {payload.start_scene}-{payload.end_scene} generation",
            preserve_value_error_422=True,
        )

    scenes_data = range_result.get("scenes") or []
    act_summary = range_result.get("act_summary") or ""
    _range_scene_failures = list(range_result.get("scene_failures") or [])
    if _range_scene_failures:
        _fail_detail = "; ".join(
            f"Scene {f.get('scene_number')}: {f.get('error')}"
            for f in _range_scene_failures
            if isinstance(f, dict)
        )
        genlog.emit(
            str(project_id),
            "screenwriter",
            f"Screenwriter selesai sebagian: {len(scenes_data)} scene valid, "
            f"gagal: {_fail_detail}",
            level="warn",
        )
    else:
        genlog.emit(
            str(project_id),
            "screenwriter",
            f"Screenwriter selesai: {len(scenes_data)} scene lolos validasi kontrak",
            level="success",
        )
    sw_rag_telemetry = list(range_result.get("rag_telemetry") or [])
    _co_range_raw = (cold_open_cfg or {}).get("scene_range") or [1, 3]
    try:
        _co_start, _co_end = int(_co_range_raw[0]), int(_co_range_raw[1])
    except (TypeError, ValueError, IndexError):
        _co_start, _co_end = 1, 3
    _range_cold_open_active = bool(
        cold_open_cfg and cold_open_cfg.get("enabled")
        and not (_co_end < payload.start_scene or _co_start > payload.end_scene)
    )

    prepared_scenes = _prepare_scenes(scenes_data)

    legacy_preset_data = (
        (project.settings or {}).get("preset_data")
        if isinstance((project.settings or {}).get("preset_data"), dict)
        else None
    )
    # Director shares the range writer's routing (page card or phase
    # routing, including fallback rotation and failure recording).
    director_engine = PolyaDirectorBlueprintEngine(
        llm_caller=lambda messages, retry=True: writer._call_llm(
            messages, retry_on_parse_error=retry, phase="director"
        )
    )
    director_plan = await director_engine.plan_act_shots(
        scenes=prepared_scenes,
        act_number=act_numbers[0] if act_numbers else 1,
        contract=contract,
        auto_split_shots=payload.auto_split_shots,
        style_code=active_style_code,
        legacy_preset_data=legacy_preset_data,
        technique_slugs=effective_project_rag_techniques(project, bible=bible),
    )
    shots_by_scene_num: dict[int, list[dict[str, Any]]] = director_plan["shots_by_scene"]
    dir_rag_telemetry = list(director_plan.get("rag_telemetry") or [])
    _rag_statuses = [
        str(t.get("status"))
        for t in dir_rag_telemetry
        if isinstance(t, dict) and t.get("status")
    ]
    _rag_hits = sum(
        int(t.get("hits") or 0) for t in dir_rag_telemetry if isinstance(t, dict)
    )
    _rag_degraded = [s for s in _rag_statuses if not s.startswith("ok") and s != "empty"]
    genlog.emit(
        str(project_id),
        "rag",
        (
            f"RAG retrieval: {_rag_degraded} (hits={_rag_hits}) — degraded, lanjut tanpa konteks KB"
            if _rag_degraded
            else f"RAG retrieval: ok (hits={_rag_hits})"
        ),
        level="warn" if _rag_degraded else "info",
    )
    genlog.emit(
        str(project_id),
        "director",
        f"Director shot planning selesai: {sum(len(v) for v in shots_by_scene_num.values())} shot",
        level="success",
    )
    combined_rag_telemetry = treatment_rag_telemetry + sw_rag_telemetry + dir_rag_telemetry

    for _prep in prepared_scenes:
        _lines = _prep.get("dialogue_lines") or []
        if len(_lines) > 1:
            _distribute_dialogue_lines(shots_by_scene_num.get(int(_prep["scene_number"]), []), _lines)

    # Upsert by (project_id, scene_number): preserve existing scene ids,
    # clear/replace their shots on regenerate (generate-act deletes whole
    # acts; range regeneration must only touch the requested scenes).
    _numbers = [int(s["scene_number"]) for s in prepared_scenes]
    existing_by_number: dict[int, SceneModel] = {}
    if _numbers:
        _existing_stmt = select(SceneModel).where(
            SceneModel.project_id == project.id,
            SceneModel.scene_number.in_(_numbers),
        )
        existing_by_number = {
            int(s.scene_number): s for s in (await session.execute(_existing_stmt)).scalars().all()
        }

    touched_scenes: list[SceneModel] = []
    created_shots: list[ShotModel] = []
    for sc_info in prepared_scenes:
        s_num = int(sc_info["scene_number"])
        scene_act = int(sc_info["act_number"])
        scene = existing_by_number.get(s_num)
        if scene is None:
            scene = SceneModel(
                id=uuid.uuid4(),
                project_id=project.id,
                act_number=scene_act,
                scene_number=s_num,
                slugline=sc_info["slugline"],
                narrative_goal=sc_info["narrative_goal"],
                scene_metadata={
                    **dict(sc_info.get("scene_metadata") or {}),
                    **({"scene_beat": sc_info["scene_beat"]} if isinstance(sc_info.get("scene_beat"), dict) else {}),
                    **({"micro_beat": sc_info["micro_beat"]} if sc_info.get("micro_beat") else {}),
                },
                duration_target=sc_info["duration_target"],
                status=sc_info["scene_status"],
                created_at=now,
            )
            session.add(scene)
        else:
            scene.act_number = scene_act
            scene.slugline = sc_info["slugline"]
            scene.narrative_goal = sc_info["narrative_goal"]
            scene.scene_metadata = {
                **dict(sc_info.get("scene_metadata") or {}),
                **({"scene_beat": sc_info["scene_beat"]} if isinstance(sc_info.get("scene_beat"), dict) else {}),
                **({"micro_beat": sc_info["micro_beat"]} if sc_info.get("micro_beat") else {}),
            }
            scene.duration_target = sc_info["duration_target"]
            scene.status = sc_info["scene_status"]
            await session.execute(delete(ShotModel).where(ShotModel.scene_id == scene.id))
        touched_scenes.append(scene)
        for sh in shots_by_scene_num.get(s_num, []):
            created_shots.append(
                ShotModel(
                    id=uuid.uuid4(),
                    scene_id=scene.id,
                    shot_number=int(sh["shot_number"]),
                    duration_seconds=float(sh["duration_seconds"]),
                    camera_code=str(sh["camera_code"]),
                    lens_code=str(sh["lens_code"]),
                    comp_code=str(sh["comp_code"]),
                    light_code=str(sh["light_code"]),
                    act_code=str(sh["act_code"]),
                    speed_code=str(sh["speed_code"]),
                    fg_bg_layers=dict(sh.get("fg_bg_layers") or {}),
                    dialogue=sh.get("dialogue"),
                    transition_type=str(sh.get("transition_type") or "NONE"),
                    status="PLANNED",
                    created_at=now,
                )
            )
    if created_shots:
        session.add_all(created_shots)

    if not isinstance(project.settings, dict):
        project.settings = {}
    if not isinstance(project.settings.get("treatment"), dict):
        project.settings["treatment"] = treatment
    if "act_summaries" not in project.settings["treatment"]:
        project.settings["treatment"]["act_summaries"] = {}
    if act_summary and not _range_scene_failures:
        for _act_n in act_numbers:
            project.settings["treatment"]["act_summaries"][str(_act_n)] = act_summary
    _result_beats = range_result.get("scene_beat_sheet") or []
    if _result_beats:
        _by_number = {
            int(b.get("scene_number") or 0): b
            for b in (project.settings["treatment"].get("scene_beat_sheet") or [])
            if isinstance(b, dict) and int(b.get("scene_number") or 0) > 0
        }
        for _beat in _result_beats:
            if isinstance(_beat, dict) and int(_beat.get("scene_number") or 0) > 0:
                _by_number[int(_beat["scene_number"])] = _beat
        project.settings["treatment"]["scene_beat_sheet"] = [_by_number[k] for k in sorted(_by_number)]
        project.settings["treatment"]["beat_sheet_source"] = range_result.get(
            "beat_sheet_source", project.settings["treatment"].get("beat_sheet_source", "llm_treatment")
        )
    from backend.app.domain.storyline_template import (
        CROSS_CHUNK_LEDGER_KEY,
        extract_cross_chunk_ledger,
        update_cross_chunk_ledger,
    )

    project.settings[CROSS_CHUNK_LEDGER_KEY] = update_cross_chunk_ledger(
        extract_cross_chunk_ledger(project.settings),
        scenes=prepared_scenes,
        treatment=project.settings.get("treatment"),
        characters=chars_data,
        project_total_scenes=payload.total_scenes,
    )
    flag_modified(project, "settings")
    await session.commit()
    genlog.emit(
        str(project_id),
        "commit",
        f"Database commit selesai: {len(touched_scenes)} scene, {len(created_shots)} shot "
        f"tersimpan untuk Scene {payload.start_scene}–{payload.end_scene}",
        level="success",
    )

    try:
        await stamp_scenes_cast_bindings_async(session, scenes=touched_scenes)
    except Exception:
        await session.rollback()
        logger.warning("cast_bindings_bulk_stamp_failed", exc_info=True)

    model_provenance = range_result.get("model_provenance") or dict(
        getattr(writer, "last_call_provenance", {}) or {}
    )
    _guardrail = generation_audit(
        project.settings,
        project.settings.get("treatment") if isinstance(project.settings, dict) else None,
        touched_scenes,
        [str(c.get("name") or "") for c in chars_data if str(c.get("name") or "").strip()],
    )
    if _guardrail["repetitive_beats"]["pairs"] or _guardrail["duration"]["warnings"]:
        logger.warning(
            "range_guardrail_audit project=%s scenes=%s-%s repetitive_pairs=%s duration_warnings=%s",
            project_id,
            payload.start_scene,
            payload.end_scene,
            _guardrail["repetitive_beats"]["count"],
            _guardrail["duration"]["warnings"],
        )
    return {
        "data": {
            "start_scene": payload.start_scene,
            "end_scene": payload.end_scene,
            "total_scenes": payload.total_scenes,
            "scenes_generated": len(touched_scenes),
            "shots_generated": len(created_shots),
            "act_numbers": act_numbers,
            "scenes": [
                {
                    "id": str(s.id),
                    "scene_number": int(s.scene_number),
                    "act_number": int(s.act_number),
                    "slugline": s.slugline,
                    "narrative_goal": s.narrative_goal,
                    "status": s.status,
                    "shots_count": len(shots_by_scene_num.get(int(s.scene_number), [])),
                }
                for s in touched_scenes
            ],
            "act_summary": act_summary,
            "model_provenance": model_provenance,
            "used_fallback": False,
            "partial": bool(_range_scene_failures),
            "complete": not _range_scene_failures,
            "scene_failures": _range_scene_failures,
            "failed_scenes": [
                int(f.get("scene_number") or 0) for f in _range_scene_failures if isinstance(f, dict)
            ],
            "generator_type": "polya_dual_agent_screenwriter_director",
            "rag_telemetry": combined_rag_telemetry,
            "beat_sheet_source": range_result.get("beat_sheet_source"),
            "guardrail_audit": _guardrail,
            "prompt_diagnostics": range_result.get("prompt_diagnostics") or [],
            "diagnostics": range_result.get("diagnostics"),
            "linter_summary": {
                "batches_executed": director_plan.get("batches_executed", 0),
                "repaired_scenes": director_plan.get("repaired_scenes", []),
                "soft_warnings": director_plan.get("soft_warnings", []),
                "context_warning": ctx_warning,
            },
        }
    }


async def _ensure_scene_project_access(
    scene: SceneModel,
    current_user: UserModel,
    session: AsyncSession,
) -> ProjectModel:
    """Verify current_user is owner, SUPERADMIN, or project member for the scene's project."""
    project = (
        await session.execute(select(ProjectModel).where(ProjectModel.id == scene.project_id))
    ).scalar_one_or_none()
    if not project:
        raise HTTPException(status_code=404, detail="Project not found")
    if project.owner_id == current_user.id or current_user.role == "SUPERADMIN":
        return project
    member = (
        await session.execute(
            select(ProjectMemberModel).where(
                (ProjectMemberModel.project_id == project.id)
                & (ProjectMemberModel.user_id == current_user.id)
            )
        )
    ).scalar_one_or_none()
    if not member:
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="Not authorized for this project")
    return project


@router.get("/projects/{project_id}/blueprint/storyline-template", status_code=status.HTTP_200_OK)
async def get_blueprint_storyline_template(
    project_id: str,
    total_scenes: int | None = Query(default=None, ge=1, le=500, description="Template scene count; defaults to treatment/contract total"),
    current_user: UserModel = Depends(get_current_user),
    session: AsyncSession = Depends(get_session),
) -> dict[str, Any]:
    """Downloadable fill-in storyline template (Blue Screen cast + scene slots)."""
    project = await _resolve_project(project_id, session)
    settings_dict = project.settings if isinstance(project.settings, dict) else {}
    treatment = settings_dict.get("treatment") if isinstance(settings_dict.get("treatment"), dict) else {}
    snapshot_contract = settings_dict.get("blueprint_contract") if isinstance(settings_dict.get("blueprint_contract"), dict) else {}
    contract_cfg = snapshot_contract.get("screenwriter_config") if isinstance(snapshot_contract.get("screenwriter_config"), dict) else {}

    def _str_value(*values: Any) -> str:
        for value in values:
            if isinstance(value, str) and value.strip():
                return value.strip()
        return ""

    if total_scenes is None:
        total_scenes = (
            treatment.get("total_scenes")
            or contract_cfg.get("total_scenes")
            or snapshot_contract.get("total_scenes")
            or 50
        )
    total = clamp_total_scenes(total_scenes)
    structure_type = (
        _str_value(treatment.get("structure_type"), contract_cfg.get("structure_type"), snapshot_contract.get("structure_type"))
        or "4_act"
    )
    premise = _str_value(
        treatment.get("premise"),
        treatment.get("logline"),
        treatment.get("synopsis"),
        settings_dict.get("premise"),
        settings_dict.get("synopsis"),
        settings_dict.get("logline"),
    )

    chars_data, _, _ = await _load_cast_with_states(project.id, session)
    characters = characters_to_blue_screen(chars_data)
    bounds = get_act_bounds(total, structure_type=structure_type)
    return build_storyline_template(
        project_id=str(project.id),
        title=project.title or "",
        premise=premise,
        total_scenes=total,
        structure_type=structure_type,
        act_bounds=bounds,
        characters=characters,
        plant_and_payoff_map=treatment.get("plant_and_payoff_map"),
        master_blueprint=treatment.get("master_blueprint"),
        director_sync=treatment.get("director_sync"),
        anti_loop_markers=treatment.get("anti_loop_markers"),
        strict_non_verbal_lock=treatment.get("strict_non_verbal_lock"),
        render_pipeline_policy=treatment.get("render_pipeline_policy"),
    )


@router.post("/projects/{project_id}/blueprint/import-storyline", status_code=status.HTTP_200_OK)
async def import_blueprint_storyline(
    project_id: str,
    payload: BlueprintImportStorylineRequest,
    current_user: UserModel = Depends(get_current_user),
    session: AsyncSession = Depends(get_session),
) -> dict[str, Any]:
    """Import a filled storyline template: validate, persist treatment + scene placeholders."""
    project = await _resolve_project(project_id, session)

    extras = dict(getattr(payload, "model_extra", None) or {})
    raw_storyline = payload.storyline
    if isinstance(raw_storyline, dict) and raw_storyline:
        storyline: Any = raw_storyline
    elif isinstance(raw_storyline, dict):
        storyline = extras if extras else raw_storyline
    elif raw_storyline is None:
        storyline = extras
    else:
        _errors = ["storyline must be a JSON object (inspected_paths=['$'], scene_count=0)."]
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
            detail={
                "code": "STORYLINE_IMPORT_INVALID",
                "message": _errors[0],
                "errors": _errors,
                "warnings": [],
                "inspected_paths": ["$"],
                "unwrapped_from": None,
                "scene_count": 0,
            },
        )

    # Unwrap legacy envelopes (Export JSON {data:{scenes}}, {storyline:{...}},
    # project.scenes, acts[].scenes) and derive canonical scene fields
    # BEFORE peeking bounds/validation, so preview and server agree.
    _norm = normalize_storyline_payload(storyline)
    if isinstance(_norm.get("storyline"), dict):
        storyline = _norm["storyline"]

    chars_data, _, _ = await _load_cast_with_states(project.id, session)
    roster_names = [str(c.get("name") or "") for c in chars_data if str(c.get("name") or "").strip()]

    settings_dict = project.settings if isinstance(project.settings, dict) else {}
    existing_treatment = settings_dict.get("treatment") if isinstance(settings_dict.get("treatment"), dict) else {}

    storyline_dict = storyline if isinstance(storyline, dict) else {}
    project_block = storyline_dict.get("project") if isinstance(storyline_dict.get("project"), dict) else {}
    peek_scenes = storyline_dict.get("scenes")
    peek_total = len(peek_scenes) if isinstance(peek_scenes, list) and peek_scenes else 50
    peek_structure = (
        storyline_dict.get("structure_type")
        or project_block.get("structure_type")
        or existing_treatment.get("structure_type")
        or "4_act"
    )
    if not isinstance(peek_structure, str) or not peek_structure.strip():
        peek_structure = "4_act"
    peek_bounds = get_act_bounds(max(1, peek_total), structure_type=peek_structure.strip())

    errors, warnings, normalized = validate_storyline(storyline, roster_names, peek_bounds)
    if errors or normalized is None:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
            detail={
                "code": "STORYLINE_IMPORT_INVALID",
                "message": "; ".join(errors) if errors else "Invalid storyline.",
                "errors": errors,
                "warnings": warnings,
                "inspected_paths": _norm.get("inspected_paths") or [],
                "unwrapped_from": _norm.get("unwrapped_from"),
                "scene_count": _norm.get("scene_count") or 0,
                "detected_keys": _norm.get("detected_keys") or [],
                "envelope_path": _norm.get("envelope_path"),
                "raw_scene_type": _norm.get("raw_scene_type"),
            },
        )

    # The handler-level unwrap is the outermost provenance; validate()
    # re-normalizes the already-unwrapped payload and would report
    # plain "scenes" for a downloaded Export JSON package.
    if _norm.get("unwrapped_from"):
        normalized["unwrapped_from"] = _norm["unwrapped_from"]

    total = int(normalized["total_scenes"])
    now = datetime.now(timezone.utc)
    eff_structure = (
        normalized.get("structure_type")
        or peek_structure.strip()
        or existing_treatment.get("structure_type")
        or "4_act"
    )
    bounds = get_act_bounds(total, structure_type=eff_structure)

    settings = project.settings if isinstance(project.settings, dict) else {}
    treatment: dict[str, Any] = dict(existing_treatment)
    if normalized.get("logline"):
        treatment["logline"] = normalized["logline"]
    if normalized.get("theme"):
        treatment["theme"] = normalized["theme"]
    treatment["total_scenes"] = total
    treatment["structure_type"] = eff_structure

    existing_acts: dict[int, dict[str, Any]] = {}
    for act_entry in treatment.get("acts") or []:
        if isinstance(act_entry, dict):
            try:
                existing_acts[int(act_entry.get("act_number") or 0)] = act_entry
            except (TypeError, ValueError):
                continue
    supplied_acts: dict[int, dict[str, Any]] = {}
    for act_entry in normalized.get("acts") or []:
        if isinstance(act_entry, dict):
            try:
                act_no = int(act_entry.get("act_number") or act_entry.get("act") or 0)
            except (TypeError, ValueError):
                continue
            if act_no > 0:
                supplied_acts[act_no] = act_entry

    acts_out: list[dict[str, Any]] = []
    for idx, (start_scene, end_scene) in enumerate(bounds, start=1):
        base_act = existing_acts.get(idx) or {}
        supplied_act = supplied_acts.get(idx) or {}
        merged_act = {**base_act, **supplied_act}
        merged_act.update(
            {
                "act_number": idx,
                "start_scene": start_scene,
                "end_scene": end_scene,
                "act_title": str(
                    supplied_act.get("act_title") or supplied_act.get("title") or base_act.get("act_title") or f"Act {idx}"
                ).strip(),
                "dramatic_goal": str(
                    supplied_act.get("dramatic_goal") or supplied_act.get("goal") or base_act.get("dramatic_goal") or f"Dramatic escalation for Act {idx}."
                ).strip(),
                "key_beat": str(
                    supplied_act.get("key_beat") or base_act.get("key_beat") or f"Act {idx} turning point"
                ).strip(),
            }
        )
        acts_out.append(merged_act)
    treatment["acts"] = acts_out
    treatment["scene_beat_sheet"] = build_beat_sheet(normalized["scenes"])
    treatment["beat_sheet_source"] = "json_import"
    if normalized.get("plant_and_payoff_map"):
        treatment["plant_and_payoff_map"] = normalized["plant_and_payoff_map"]
    # Preserve canonical blocks verbatim when the file carries them, so
    # export -> import -> re-export keeps director_sync, anti-loop
    # markers, the strict non-verbal lock and the render policy intact.
    # Blocks absent from the file keep any existing treatment values.
    _preserved_present = normalized.get("preserved_present") or []
    for _block_key in (
        "master_blueprint",
        "director_sync",
        "anti_loop_markers",
        "strict_non_verbal_lock",
        "render_pipeline_policy",
    ):
        if _block_key in _preserved_present and normalized.get(_block_key) is not None:
            treatment[_block_key] = normalized[_block_key]
    if "characters" in _preserved_present and normalized.get("characters") is not None:
        treatment["characters"] = normalized["characters"]
        if normalized.get("character_roster"):
            treatment["character_roster"] = list(normalized["character_roster"])
    if not treatment.get("strict_non_verbal_lock"):
        treatment["strict_non_verbal_lock"] = normalized.get(
            "strict_non_verbal_lock"
        ) or strict_non_verbal_lock_for_roster(roster_names)
    treatment["imported_storyline_meta"] = {
        "imported_at": now.isoformat(),
        "source": "json_upload",
        "scene_count": total,
        "unknown_characters": list(normalized.get("unknown_characters") or []),
        "unwrapped_from": normalized.get("unwrapped_from"),
    }
    settings["treatment"] = treatment
    project.settings = settings
    flag_modified(project, "settings")

    existing_scenes = list(
        (await session.execute(select(SceneModel).where(SceneModel.project_id == project.id))).scalars().all()
    )
    by_scene_number: dict[int, SceneModel] = {}
    for existing_scene in existing_scenes:
        try:
            by_scene_number[int(existing_scene.scene_number)] = existing_scene
        except (TypeError, ValueError):
            continue

    for scene in normalized["scenes"]:
        scene_number = int(scene["scene_number"])
        slugline = build_slugline(scene["location"], scene["time_of_day"], scene["title"])
        import_metadata = {
            "source": "json_import",
            "title": scene["title"],
            "location": scene["location"],
            "time_of_day": scene["time_of_day"],
            "characters_present": list(scene["characters_present"]),
            "beat_goal": scene["beat_goal"],
            "conflict": scene["conflict"],
            "plot_summary": scene["plot_summary"],
            "transition_out": scene["transition_out"],
        }
        # Per-scene director extras (when the file carries them) persist
        # into scene metadata so re-export can restore them verbatim.
        for _extra_key in PRESERVED_SCENE_EXTRA_KEYS:
            if _extra_key in scene:
                import_metadata[_extra_key] = scene[_extra_key]
        existing_scene = by_scene_number.get(scene_number)
        if existing_scene is not None:
            # Update the placeholder in place; shots and status are preserved.
            existing_scene.act_number = int(scene["act"])
            existing_scene.slugline = slugline
            existing_scene.narrative_goal = scene["beat_goal"]
            existing_meta = existing_scene.scene_metadata if isinstance(existing_scene.scene_metadata, dict) else {}
            existing_scene.scene_metadata = {**dict(existing_meta), **import_metadata}
        else:
            session.add(
                SceneModel(
                    id=uuid.uuid4(),
                    project_id=project.id,
                    act_number=int(scene["act"]),
                    scene_number=scene_number,
                    slugline=slugline,
                    narrative_goal=scene["beat_goal"],
                    scene_metadata=import_metadata,
                    duration_target=9.0,
                    status="PLANNED",
                    created_at=now,
                )
            )

    roster_synced: list[str] = []
    synced_char_by_name: dict[str, CharacterModel] = {}
    if getattr(payload, "auto_sync_roster", False):
        for _name in normalized.get("unknown_characters") or []:
            _new_char = CharacterModel(
                id=uuid.uuid4(),
                project_id=project.id,
                name=_name,
                role="SUPPORTING",
                base_prompt=(
                    f"Character portrait of {_name}. isolated on a flat seamless "
                    "Neutral Matte Light-Medium Studio Gray (#D4D4D4) studio "
                    "background, even softbox lighting, zero environment props "
                    "or color cast."
                ),
                narrative_summary="",
                voice_dna_profile="",
                sheet_metadata={
                    "dialogue_mode": dialogue_mode_for_name(_name),
                    "source": "storyline_import_auto_sync",
                },
                created_at=now,
            )
            session.add(_new_char)
            synced_char_by_name[_name.strip().lower()] = _new_char
            roster_synced.append(_name)
        if roster_synced:
            warnings.append(
                "Auto-synced unknown character(s) to the project cast: "
                + ", ".join(roster_synced)
                + "."
            )

    # Preserve character visual states (#State 01-05) from exported JSON packages
    _orig_env = raw_storyline if isinstance(raw_storyline, dict) and raw_storyline else extras
    _raw_data = _orig_env.get("data") if isinstance(_orig_env.get("data"), dict) else {}
    _raw_proj = (
        storyline.get("project")
        if isinstance(storyline, dict) and isinstance(storyline.get("project"), dict)
        else _orig_env.get("project")
        if isinstance(_orig_env.get("project"), dict)
        else {}
    )
    _imported_chars = (
        _raw_data.get("characters")
        if isinstance(_raw_data.get("characters"), list)
        else _raw_proj.get("characters")
        if isinstance(_raw_proj.get("characters"), list)
        else []
    )
    states_imported = 0
    if _imported_chars:
        existing_chars_rows = (
            await session.execute(select(CharacterModel).where(CharacterModel.project_id == project.id))
        ).scalars().all()
        chars_by_name: dict[str, CharacterModel] = {
            c.name.strip().lower(): c for c in existing_chars_rows if getattr(c, "name", None)
        }
        chars_by_name.update(synced_char_by_name)
        for _imp_c in _imported_chars:
            if not isinstance(_imp_c, dict):
                continue
            _cname_raw = str(_imp_c.get("name") or "").strip()
            _cname = _cname_raw.lower()
            if not _cname:
                continue
            _target_char = chars_by_name.get(_cname)
            if not _target_char and getattr(payload, "auto_sync_roster", False):
                _target_char = CharacterModel(
                    id=uuid.uuid4(),
                    project_id=project.id,
                    name=_cname_raw,
                    role=str(_imp_c.get("role") or "SUPPORTING"),
                    base_prompt=str(
                        _imp_c.get("base_prompt")
                        or _imp_c.get("base_visual_prompt")
                        or f"Character portrait of {_cname_raw}."
                    ),
                    narrative_summary=str(_imp_c.get("narrative_summary") or ""),
                    voice_dna_profile=str(_imp_c.get("voice_dna_profile") or ""),
                    dna_seed=_imp_c.get("dna_seed"),
                    sheet_metadata={
                        "dialogue_mode": _imp_c.get("dialogue_mode") or dialogue_mode_for_name(_cname_raw),
                        "source": "storyline_import_auto_sync",
                    },
                    created_at=now,
                )
                session.add(_target_char)
                chars_by_name[_cname] = _target_char
                if _cname_raw not in roster_synced:
                    roster_synced.append(_cname_raw)
            if not _target_char:
                continue
            _imp_states = _imp_c.get("states") or _imp_c.get("evolution_states") or []
            if not isinstance(_imp_states, list) or not _imp_states:
                continue
            _existing_codes = set(
                (
                    await session.execute(
                        select(CharacterStateModel.state_code).where(
                            CharacterStateModel.character_id == _target_char.id
                        )
                    )
                )
                .scalars()
                .all()
            )
            for _st in _imp_states:
                if not isinstance(_st, dict):
                    continue
                _scode = str(_st.get("state_code") or "").strip()
                if not _scode or _scode in _existing_codes:
                    continue
                session.add(
                    CharacterStateModel(
                        id=uuid.uuid4(),
                        character_id=_target_char.id,
                        state_code=_scode,
                        state_label=str(_st.get("state_label") or _scode),
                        wardrobe=str(_st.get("wardrobe") or _st.get("wardrobe_override") or ""),
                        injuries_and_wear=str(_st.get("injuries_and_wear") or _st.get("physical_damage") or ""),
                        expression_anchor=str(_st.get("expression_anchor") or _st.get("emotional_anchor") or ""),
                        image_url=_st.get("image_url"),
                        created_at=now,
                    )
                )
                _existing_codes.add(_scode)
                states_imported += 1

    # Preserve Step 5 Extras 01-08 from exported JSON packages when present
    _imp_bible = (
        _orig_env.get("bible")
        if isinstance(_orig_env.get("bible"), dict)
        else _raw_data.get("bible")
        if isinstance(_raw_data.get("bible"), dict)
        else {}
    )
    _imp_world_rules = _imp_bible.get("world_rules") if isinstance(_imp_bible.get("world_rules"), dict) else {}
    _imp_extras = normalize_extras_entries(
        _imp_world_rules.get("extras")
        or _orig_env.get("extras")
        or (storyline.get("extras") if isinstance(storyline, dict) else None)
        or []
    )
    extras_imported = 0
    if _imp_extras:
        _mpb = (
            await session.execute(
                select(MasterProductionBibleModel)
                .where(MasterProductionBibleModel.project_id == project.id)
                .order_by(MasterProductionBibleModel.version.desc())
                .limit(1)
            )
        ).scalar_one_or_none()
        if _mpb is None:
            _mpb = MasterProductionBibleModel(
                project_id=project.id,
                version=1,
                is_locked=False,
                style_parameters={"master_style_code": project.target_style_code},
                world_rules={"extras": _imp_extras},
                created_at=now,
                updated_at=now,
            )
            session.add(_mpb)
            extras_imported = len(_imp_extras)
        elif not _mpb.is_locked:
            _wr = dict(_mpb.world_rules or {})
            _wr["extras"] = _imp_extras
            _mpb.world_rules = _wr
            flag_modified(_mpb, "world_rules")
            _mpb.updated_at = now
            extras_imported = len(_imp_extras)

    await session.commit()
    return {
        "data": {
            "imported": True,
            "total_scenes": total,
            "characters_matched": list(normalized["characters_matched"]),
            "unknown_characters": list(normalized.get("unknown_characters") or []),
            "roster_synced": roster_synced,
            "states_imported": states_imported,
            "extras_imported": extras_imported,
            "unwrapped_from": normalized.get("unwrapped_from"),
            "inspected_paths": list(normalized.get("inspected_paths") or []),
            "warnings": warnings,
            "treatment_updated": True,
        }
    }


@router.get("/scenes/{scene_id}", status_code=status.HTTP_200_OK)
async def get_scene(
    scene_id: str,
    current_user: UserModel = Depends(get_current_user),
    session: AsyncSession = Depends(get_session),
) -> dict[str, Any]:
    """Retrieve details for a single scene."""
    s_uuid = _parse_scene_uuid(scene_id)
    stmt = select(SceneModel).where(SceneModel.id == s_uuid)
    scene = (await session.execute(stmt)).scalar_one_or_none()
    if not scene:
        raise HTTPException(status_code=404, detail="Scene not found")
    await _ensure_scene_project_access(scene, current_user, session)

    # Fetch preview_url and preview_provider from shots if generated
    shot_stmt = select(ShotModel).where(ShotModel.scene_id == s_uuid).order_by(ShotModel.shot_number.asc())
    shots = (await session.execute(shot_stmt)).scalars().all()
    preview_url = None
    preview_provider = None
    audio_lead_seconds = None
    primary = shots[0] if shots else None
    if primary and isinstance(primary.fg_bg_layers, dict):
        preview_url = primary.fg_bg_layers.get("preview_url")
        preview_provider = primary.fg_bg_layers.get("preview_provider")
        audio_lead_seconds = primary.fg_bg_layers.get("audio_lead_seconds")

    return {
        "data": {
            "id": str(scene.id),
            "project_id": str(scene.project_id),
            "act_number": scene.act_number,
            "scene_number": scene.scene_number,
            "slugline": scene.slugline,
            "narrative_goal": scene.narrative_goal,
            "scene_metadata": dict(getattr(scene, "scene_metadata", None) or {}),
            "duration_target": scene.duration_target,
            "status": scene.status,
            "dialogue": _extract_scene_dialogue(list(shots)),
            "camera_code": primary.camera_code if primary else None,
            "lighting_code": primary.light_code if primary else None,
            "transition_type": primary.transition_type if primary else None,
            "audio_lead_seconds": audio_lead_seconds,
            "preview_url": preview_url,
            "preview_provider": preview_provider,
            "asset_role": "scene_keyframe" if preview_url else None,
            "created_at": scene.created_at.isoformat(),
        }
    }


@router.post("/scenes/{scene_id}/attach-preview", status_code=status.HTTP_200_OK)
async def attach_scene_preview(
    scene_id: str,
    payload: SceneAttachPreviewRequest,
    current_user: UserModel = Depends(get_current_user),
    session: AsyncSession = Depends(get_session),
) -> dict[str, Any]:
    """Attach generated preview image to shot #1 of the scene via non-destructive JSON merge."""
    try:
        s_uuid = uuid.UUID(scene_id)
    except ValueError:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="Invalid scene UUID")

    scene_stmt = select(SceneModel).where(SceneModel.id == s_uuid)
    scene = (await session.execute(scene_stmt)).scalar_one_or_none()
    if not scene:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Scene not found")
    await _ensure_scene_project_access(scene, current_user, session)

    raw_preview_url = (payload.preview_url or "").strip()
    if (
        not raw_preview_url
        or ".." in raw_preview_url
        or "\\" in raw_preview_url
        or raw_preview_url.lower().startswith(("javascript:", "data:", "vbscript:"))
    ):
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Invalid preview_url",
        )
    if re.search(r"/(char|bank)_[a-f0-9]+_", raw_preview_url, re.IGNORECASE):
        logger.error("SHOT_ASSET_ROLE_MISMATCH scene_id=%s preview_url=%s", str(s_uuid), raw_preview_url)
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
            detail="SHOT_ASSET_ROLE_MISMATCH: character sheet cannot be attached as scene keyframe",
        )

    if payload.job_id:
        try:
            job_uuid = uuid.UUID(str(payload.job_id))
        except ValueError:
            job_uuid = None
        if job_uuid is not None:
            from backend.app.infrastructure.database.models.flow import FlowImageJobModel

            flow_job = (
                await session.execute(
                    select(FlowImageJobModel).where(FlowImageJobModel.id == job_uuid)
                )
            ).scalar_one_or_none()
            if flow_job is not None:
                if flow_job.character_id is not None or flow_job.target_type is not None or flow_job.asset_slot is not None:
                    logger.error(
                        "SHOT_ASSET_ROLE_MISMATCH scene_id=%s job_id=%s target_type=%s",
                        str(s_uuid),
                        str(flow_job.id),
                        flow_job.target_type,
                    )
                    raise HTTPException(
                        status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
                        detail="SHOT_ASSET_ROLE_MISMATCH: character_sheet job cannot populate scene_keyframe",
                    )
                if flow_job.project_id is not None and flow_job.project_id != scene.project_id:
                    raise HTTPException(
                        status_code=status.HTTP_404_NOT_FOUND,
                        detail="Flow job does not belong to this project",
                    )
                if flow_job.scene_id is not None and flow_job.scene_id != scene.id:
                    raise HTTPException(
                        status_code=status.HTTP_404_NOT_FOUND,
                        detail="Flow job does not belong to this scene",
                    )

    shot_stmt = select(ShotModel).where(ShotModel.scene_id == s_uuid).order_by(ShotModel.shot_number.asc())
    shots = (await session.execute(shot_stmt)).scalars().all()
    primary_shot = shots[0] if shots else None

    now_iso = datetime.now(timezone.utc).isoformat()
    old_preview_url: str | None = None

    if primary_shot:
        current_layers = dict(primary_shot.fg_bg_layers or {}) if isinstance(primary_shot.fg_bg_layers, dict) else {}
        old_preview_url = current_layers.get("preview_url")
        # Non-destructive JSON merge: retain old keys, only add/update preview_url, preview_provider, job_id, updated_at
        current_layers["preview_url"] = payload.preview_url
        current_layers["preview_provider"] = payload.preview_provider
        if payload.job_id:
            current_layers["job_id"] = payload.job_id
        current_layers["updated_at"] = now_iso
        primary_shot.fg_bg_layers = current_layers
        flag_modified(primary_shot, "fg_bg_layers")
    else:
        current_layers = {
            "preview_url": payload.preview_url,
            "preview_provider": payload.preview_provider,
            "job_id": payload.job_id,
            "updated_at": now_iso,
        }
        primary_shot = ShotModel(
            id=uuid.uuid4(),
            scene_id=scene.id,
            shot_number=1,
            duration_seconds=scene.duration_target,
            camera_code="#Cam 01",
            lens_code="#Lens 01",
            comp_code="#Comp 01",
            light_code="#Light 01",
            act_code="#Act 01",
            speed_code="#Speed 01",
            fg_bg_layers=current_layers,
            status="PLANNED",
            created_at=datetime.now(timezone.utc),
        )
        session.add(primary_shot)
        shots = [primary_shot]

    if shots and all(
        isinstance(sh.fg_bg_layers, dict) and str(sh.fg_bg_layers.get("preview_url") or "").strip()
        for sh in shots
    ):
        scene.status = "COMPLETED"

    await session.commit()
    await session.refresh(primary_shot)

    await safe_delete_old_media_file_async(
        session,
        old_preview_url,
        payload.preview_url,
        delete_old_file=payload.delete_old_file,
    )

    return {
        "status": "success",
        "scene_id": str(scene.id),
        "shot_id": str(primary_shot.id),
        "preview_url": payload.preview_url,
        "preview_provider": payload.preview_provider,
        "fg_bg_layers": primary_shot.fg_bg_layers,
    }


@router.put("/scenes/{scene_id}", status_code=status.HTTP_200_OK)
async def update_scene(
    scene_id: str,
    payload: SceneUpdateRequest,
    current_user: UserModel = Depends(get_current_user),
    session: AsyncSession = Depends(get_session),
) -> dict[str, Any]:
    """Update scene metadata and narrative goal."""
    s_uuid = _parse_scene_uuid(scene_id)
    stmt = select(SceneModel).where(SceneModel.id == s_uuid)
    scene = (await session.execute(stmt)).scalar_one_or_none()
    if not scene:
        raise HTTPException(status_code=404, detail="Scene not found")
    await _ensure_scene_project_access(scene, current_user, session)

    if payload.slugline is not None:
        scene.slugline = payload.slugline
    if payload.narrative_goal is not None:
        from backend.app.domain.master_screenwriter_blueprint import clean_narrative_goal as _clean_goal

        _cleaned, _labels = _clean_goal(payload.narrative_goal)
        scene.narrative_goal = _cleaned or payload.narrative_goal
        if _labels:
            _meta = dict(getattr(scene, "scene_metadata", None) or {})
            _existing = list(_meta.get("retention_mechanisms") or [])
            _meta["retention_mechanisms"] = sorted(set(_existing) | set(_labels))
            _meta["mechanic_labels"] = list(_meta["retention_mechanisms"])
            scene.scene_metadata = _meta
    if payload.scene_metadata is not None:
        scene.scene_metadata = payload.scene_metadata
    if payload.duration_target is not None:
        scene.duration_target = payload.duration_target
    if payload.status is not None:
        scene.status = payload.status

    shot_stmt = select(ShotModel).where(ShotModel.scene_id == s_uuid).order_by(ShotModel.shot_number.asc())
    existing_shots = list((await session.execute(shot_stmt)).scalars().all())
    has_shot_updates = any(
        val is not None
        for val in (
            payload.dialogue,
            payload.camera_code,
            payload.lighting_code,
            payload.transition_type,
            payload.audio_lead_seconds,
        )
    )
    if has_shot_updates:
        if existing_shots:
            prim = existing_shots[0]
            if payload.dialogue is not None:
                prim.dialogue = payload.dialogue
            if payload.camera_code is not None:
                prim.camera_code = payload.camera_code
            if payload.lighting_code is not None:
                prim.light_code = payload.lighting_code
            if payload.transition_type is not None:
                prim.transition_type = payload.transition_type
            if payload.audio_lead_seconds is not None:
                layers = dict(prim.fg_bg_layers or {})
                layers["audio_lead_seconds"] = float(payload.audio_lead_seconds)
                prim.fg_bg_layers = layers
                flag_modified(prim, "fg_bg_layers")
        else:
            tmpl = SHOT_CAMERA_TEMPLATES[0]
            proj_row = (
                await session.execute(select(ProjectModel).where(ProjectModel.id == scene.project_id))
            ).scalar_one_or_none()
            bible_row = (
                await session.execute(
                    select(MasterProductionBibleModel)
                    .where(MasterProductionBibleModel.project_id == scene.project_id)
                    .order_by(MasterProductionBibleModel.version.desc())
                    .limit(1)
                )
            ).scalar_one_or_none()
            bible_styles = bible_row.style_parameters if (bible_row and isinstance(bible_row.style_parameters, dict)) else {}
            eff_style = (
                bible_styles.get("master_style_code")
                or (proj_row.target_style_code if proj_row else None)
                or "#Style 01"
            )
            eff_family = get_style_family(eff_style)
            family_optics = _STYLE_FAMILY_OPTICS_DEFAULTS.get(
                eff_family, _STYLE_FAMILY_OPTICS_DEFAULTS["photorealistic"]
            )
            layers: dict[str, Any] = {}
            if payload.audio_lead_seconds is not None:
                layers["audio_lead_seconds"] = float(payload.audio_lead_seconds)
            dlg_val = payload.dialogue or ""
            session.add(
                ShotModel(
                    id=uuid.uuid4(),
                    scene_id=scene.id,
                    shot_number=1,
                    duration_seconds=min(9.5, float(scene.duration_target or 9.0)),
                    camera_code=payload.camera_code or tmpl["camera_code"],
                    lens_code=tmpl["lens_code"],
                    comp_code=tmpl["comp_code"],
                    light_code=payload.lighting_code or family_optics["light_code"],
                    act_code=family_optics["act_code"],
                    speed_code=family_optics["speed_code"],
                    fg_bg_layers=layers,
                    dialogue=payload.dialogue,
                    transition_type=payload.transition_type or ("J_CUT" if dlg_val.strip() else "NONE"),
                    status="PLANNED",
                    created_at=datetime.now(timezone.utc),
                )
            )

    if payload.auto_split_shots and payload.duration_target is not None:
        await _perform_auto_split(scene, payload.duration_target, session)

    await session.commit()
    await session.refresh(scene)
    try:
        await stamp_shot_cast_bindings_async(session, scene=scene)
    except Exception:
        await session.rollback()
        logger.warning("cast_bindings_stamp_failed", scene_id=str(scene.id), exc_info=True)

    shot_stmt_out = select(ShotModel).where(ShotModel.scene_id == s_uuid).order_by(ShotModel.shot_number.asc())
    shots_out = list((await session.execute(shot_stmt_out)).scalars().all())
    prim_out = shots_out[0] if shots_out else None
    prim_layers = prim_out.fg_bg_layers if (prim_out and isinstance(prim_out.fg_bg_layers, dict)) else {}

    return {
        "data": {
            "id": str(scene.id),
            "project_id": str(scene.project_id),
            "act_number": scene.act_number,
            "scene_number": scene.scene_number,
            "slugline": scene.slugline,
            "narrative_goal": scene.narrative_goal,
            "duration_target": scene.duration_target,
            "status": scene.status,
            "shots_count": len(shots_out),
            "dialogue": _extract_scene_dialogue(shots_out),
            "camera_code": prim_out.camera_code if prim_out else None,
            "lighting_code": prim_out.light_code if prim_out else None,
            "transition_type": prim_out.transition_type if prim_out else None,
            "audio_lead_seconds": prim_layers.get("audio_lead_seconds"),
            "preview_url": prim_layers.get("preview_url"),
            "preview_provider": prim_layers.get("preview_provider"),
            "created_at": scene.created_at.isoformat(),
        }
    }


@router.post("/scenes/{scene_id}/auto-split", status_code=status.HTTP_200_OK)
async def auto_split_scene(
    scene_id: str,
    payload: SceneAutoSplitRequest | None = None,
    current_user: UserModel = Depends(get_current_user),
    session: AsyncSession = Depends(get_session),
) -> dict[str, Any]:
    """Dual-brain auto-split/configure shots with selectable coverage_style."""
    s_uuid = _parse_scene_uuid(scene_id)
    stmt = select(SceneModel).where(SceneModel.id == s_uuid)
    scene = (await session.execute(stmt)).scalar_one_or_none()
    if not scene:
        raise HTTPException(status_code=404, detail="Scene not found")
    await _ensure_scene_project_access(scene, current_user, session)

    _raw_target = float(
        payload.target_duration
        if (payload and payload.target_duration is not None)
        else (scene.duration_target or 9.0)
    )
    target_duration, _target_clamped = resolve_dynamic_duration(_raw_target)
    coverage_style = payload.coverage_style if payload and payload.coverage_style else "classic_coverage"
    scene.duration_target = target_duration

    shots = await _perform_auto_split(scene, target_duration, session, coverage_style=coverage_style)
    try:
        await stamp_shot_cast_bindings_async(session, scene=scene)
    except Exception:
        await session.rollback()
        logger.warning("cast_bindings_stamp_failed", scene_id=str(scene.id), exc_info=True)
    for _split_shot in shots:
        await session.refresh(_split_shot)
    return {
        "data": {
            "scene_id": str(scene.id),
            "target_duration": target_duration,
            "coverage_style": coverage_style,
            "shots_count": len(shots),
            "message": f"Configured {len(shots)} shots ({coverage_style}) for {target_duration}s scene.",
            "shots": [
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
                    "dialogue": s.dialogue,
                    "transition_type": s.transition_type,
                    "status": s.status,
                    "fg_bg_layers": s.fg_bg_layers or {},
                    "time_segments": (s.fg_bg_layers or {}).get("time_segments") or [],
                    "is_oner": bool((s.fg_bg_layers or {}).get("is_oner")),
                }
                for s in shots
            ],
        }
    }


@router.delete("/scenes/{scene_id}", status_code=status.HTTP_200_OK)
async def delete_scene(
    scene_id: str,
    current_user: UserModel = Depends(get_current_user),
    session: AsyncSession = Depends(get_session),
) -> dict[str, Any]:
    """Delete a scene and associated shots."""
    s_uuid = _parse_scene_uuid(scene_id)
    stmt = select(SceneModel).where(SceneModel.id == s_uuid)
    scene = (await session.execute(stmt)).scalar_one_or_none()
    if not scene:
        raise HTTPException(status_code=404, detail="Scene not found")
    await _ensure_scene_project_access(scene, current_user, session)

    await session.delete(scene)
    await session.commit()
    return {"data": {"message": f"Scene {scene.scene_number} deleted successfully."}}


async def _resolve_scene_speaker_and_style(
    scene: SceneModel,
    session: AsyncSession,
    character_name: str | None = None,
    requested_style_code: str | None = None,
) -> dict[str, Any]:
    """Load project context, active #Style code, matching speaker Voice DNA, and Act-mapped #State."""
    project = (await session.execute(select(ProjectModel).where(ProjectModel.id == scene.project_id))).scalar_one_or_none()
    bible = None
    if project:
        bible = (
            await session.execute(
                select(MasterProductionBibleModel)
                .where(MasterProductionBibleModel.project_id == project.id)
                .order_by(MasterProductionBibleModel.version.desc())
                .limit(1)
            )
        ).scalar_one_or_none()

    proj_style = (
        (bible.style_parameters.get("master_style_code") if bible and isinstance(bible.style_parameters, dict) else None)
        or (project.target_style_code if project else None)
        or "#Style 01"
    )
    style_code = (
        requested_style_code
        if requested_style_code and (requested_style_code != "#Style 01" or proj_style == "#Style 01")
        else proj_style
    )

    chars_data, _, _ = await _load_cast_with_states(scene.project_id, session)
    total_acts = 4
    if project and isinstance(project.settings, dict):
        tr = project.settings.get("treatment") or {}
        if isinstance(tr.get("acts"), list) and tr["acts"]:
            total_acts = len(tr["acts"])
        elif tr.get("structure_type") == "3_act":
            total_acts = 3
        elif tr.get("structure_type") == "5_act":
            total_acts = 5

    cinematic_techniques = effective_project_rag_techniques(project, bible=bible) if project else []

    project_ctx = None
    if project:
        try:
            project_ctx = extract_project_narrative_context(project, bible=bible, characters=chars_data)
        except Exception:
            project_ctx = {
                "title": project.title,
                "genre_tone": (project.settings or {}).get("genre") if isinstance(project.settings, dict) else "Cinematic Film",
                "synopsis": (project.settings or {}).get("synopsis") if isinstance(project.settings, dict) else "",
                "master_style_code": style_code,
                "cast_characters": chars_data,
                "cinematic_techniques": cinematic_techniques,
            }

    target_speaker = (character_name or "").strip()
    speaker_entry = None
    if target_speaker:
        speaker_entry = next(
            (c for c in chars_data if c.get("name", "").strip().lower() == target_speaker.lower()),
            None,
        )
    if not speaker_entry and chars_data:
        goal_lower = (scene.narrative_goal or "").lower()
        speaker_entry = next(
            (c for c in chars_data if c.get("name", "").strip().lower() in goal_lower),
            chars_data[0],
        )
        if speaker_entry and not target_speaker:
            target_speaker = speaker_entry.get("name", "")

    voice_dna = speaker_entry.get("voice_dna_profile") if speaker_entry else None
    active_state = None
    if speaker_entry and speaker_entry.get("states"):
        target_state_num = PolyaScreenwriterEngine._resolve_act_to_state_number(scene.act_number, total_acts) or 1
        target_code = f"#State 0{target_state_num}"
        states = sorted(speaker_entry["states"], key=lambda s: str(s.get("state_code", "")))
        active_state = next((s for s in states if str(s.get("state_code", "")).upper() == target_code.upper()), None)
        if not active_state:
            active_state = states[min(len(states) - 1, max(0, target_state_num - 1))]

    return {
        "style_code": style_code,
        "project_ctx": project_ctx,
        "speaker_name": target_speaker or None,
        "voice_dna_profile": voice_dna,
        "active_state": active_state,
        "cinematic_techniques": cinematic_techniques,
    }


@router.post("/scenes/{scene_id}/calibrate-dialogue", status_code=status.HTTP_200_OK)
async def calibrate_scene_dialogue(
    scene_id: str,
    payload: DialogueCalibrationRequest,
    current_user: UserModel = Depends(get_current_user),
    session: AsyncSession = Depends(get_session),
) -> dict[str, Any]:
    """Calibrate dialogue pacing with PolyaScreenwriterEngine, style/voice continuity, and DB caching."""
    s_uuid = uuid.UUID(scene_id)
    stmt = select(SceneModel).where(SceneModel.id == s_uuid)
    scene = (await session.execute(stmt)).scalar_one_or_none()
    if not scene:
        raise HTTPException(status_code=404, detail="Scene not found")

    raw_text = payload.raw_text.strip()
    _raw_max = float(payload.max_seconds) if payload.max_seconds > 0 else float(scene.duration_target or 9.0)
    max_seconds, _max_clamped = resolve_dynamic_duration(_raw_max)

    ctx_info = await _resolve_scene_speaker_and_style(
        scene=scene,
        session=session,
        character_name=payload.character_name,
    )
    resolved_style = ctx_info["style_code"]

    # Phase 5: blueprint dialogue calibration from the project snapshot drives
    # WPS caps (and the non-verbal lock); absent snapshot keeps 2.8 defaults.
    _dlg_calibration: dict[str, Any] | None = None
    _scene_project = (
        await session.execute(select(ProjectModel).where(ProjectModel.id == scene.project_id))
    ).scalar_one_or_none()
    _proj_settings = _scene_project.settings if _scene_project is not None and isinstance(_scene_project.settings, dict) else {}
    _snapshot = _proj_settings.get("blueprint_contract") if isinstance(_proj_settings.get("blueprint_contract"), dict) else {}
    _snapshot_cfg = _snapshot.get("screenwriter_config") if isinstance(_snapshot.get("screenwriter_config"), dict) else {}
    if isinstance(_snapshot_cfg.get("dialogue_calibration"), dict):
        _dlg_calibration = _snapshot_cfg["dialogue_calibration"]
    _cache_wps = (_dlg_calibration or {}).get("wps_max", 2.8)
    _cache_spoken = (_dlg_calibration or {}).get("spoken_dialogue_allowed", True)

    # Compute cache key incorporating style, speaker identity & blueprint WPS
    raw_hash = hashlib.sha256(raw_text.encode("utf-8")).hexdigest()
    cache_key = hashlib.sha256(
        f"{scene_id}:{raw_hash}:{max_seconds:.1f}:{resolved_style}:{(ctx_info['speaker_name'] or '').lower()}:wps={_cache_wps}:spoken={_cache_spoken}".encode("utf-8")
    ).hexdigest()

    # 1. Check DB cache
    cache_stmt = select(DialogueCalibrationCacheModel).where(
        DialogueCalibrationCacheModel.cache_key == cache_key
    )
    cached_entry = (await session.execute(cache_stmt)).scalar_one_or_none()
    if cached_entry:
        try:
            cached_data = json.loads(cached_entry.result_json)
            if isinstance(cached_data, dict) and cached_data.get("alternatives"):
                cached_data["source"] = "db_cache"
                return {"data": cached_data}
        except Exception:
            pass

    # 2. Analyze via PolyaScreenwriterEngine with style_code, Voice DNA & active State
    engine = PolyaScreenwriterEngine()
    calib_res = await engine.calibrate_dialogue_pacing(
        dialogue_text=raw_text,
        max_seconds=max_seconds,
        character_name=payload.character_name,
        context=scene.narrative_goal,
        style_code=resolved_style,
        voice_dna_profile=ctx_info["voice_dna_profile"],
        active_state=ctx_info["active_state"],
        dialogue_calibration=_dlg_calibration,
    )

    result_data = {
        "scene_id": str(scene.id),
        "character_name": payload.character_name,
        "raw_text": raw_text,
        "word_count": calib_res["word_count"],
        "syllable_count": calib_res["syllable_count"],
        "estimated_duration_seconds": calib_res["estimated_duration_seconds"],
        "passes_duration_limit": calib_res["passes_duration_limit"],
        "passes_5s_limit": calib_res["passes_5s_limit"],
        "max_allowed_words": calib_res["max_allowed_words"],
        "max_seconds": calib_res["max_seconds"],
        "transition_type": calib_res["transition_type"],
        "audio_lead_seconds": calib_res["audio_lead_seconds"],
        "analysis": calib_res["analysis"],
        "trimmed_suggestion": calib_res.get("trimmed_suggestion"),
        "alternatives": calib_res.get("alternatives", []),
        "source": calib_res.get("source", "llm"),
    }

    # 3. Cache result in DB
    try:
      new_cache = DialogueCalibrationCacheModel(
          cache_key=cache_key,
          scene_id=scene.id,
          raw_text_hash=raw_hash,
          max_seconds=max_seconds,
          result_json=json.dumps(result_data),
          created_at=datetime.now(timezone.utc),
      )
      session.add(new_cache)
      await session.commit()
    except Exception as e:
      await session.rollback()

    return {"data": result_data}


async def _resolve_project_with_access(
    project_id: str,
    current_user: UserModel,
    session: AsyncSession,
) -> ProjectModel:
    project = await _resolve_project(project_id, session)
    if project.owner_id == current_user.id or current_user.role == "SUPERADMIN":
        return project
    member = (
        await session.execute(
            select(ProjectMemberModel).where(
                (ProjectMemberModel.project_id == project.id)
                & (ProjectMemberModel.user_id == current_user.id)
            )
        )
    ).scalar_one_or_none()
    if not member:
        raise HTTPException(status_code=403, detail="Not authorized for this project")
    return project


@router.post("/projects/{project_id}/scenes/{scene_id}/director-advisor", status_code=status.HTTP_200_OK)
async def advise_scene_director(
    project_id: str,
    scene_id: str,
    payload: DirectorAdvisorRequest = DirectorAdvisorRequest(),
    current_user: UserModel = Depends(get_current_user),
    session: AsyncSession = Depends(get_session),
) -> dict[str, Any]:
    """Non-destructive Polya AI Director Advisor per scene or shot (style + Bible + Director RAG)."""
    project = await _resolve_project_with_access(project_id, current_user, session)

    try:
        s_uuid = uuid.UUID(scene_id)
    except ValueError:
        raise HTTPException(status_code=404, detail="Scene not found")

    scene = (
        await session.execute(
            select(SceneModel).where(SceneModel.id == s_uuid, SceneModel.project_id == project.id)
        )
    ).scalar_one_or_none()
    if not scene:
        raise HTTPException(status_code=404, detail="Scene not found in this project")

    shots = list(
        (
            await session.execute(
                select(ShotModel).where(ShotModel.scene_id == scene.id).order_by(ShotModel.shot_number.asc())
            )
        ).scalars().all()
    )

    target_shot_dict: dict[str, Any] | None = None
    if payload.shot_id:
        try:
            sh_uuid = uuid.UUID(payload.shot_id)
        except ValueError:
            raise HTTPException(status_code=404, detail="Shot not found")
        matched_shot = next((sh for sh in shots if sh.id == sh_uuid), None)
        if not matched_shot:
            raise HTTPException(status_code=404, detail="Shot not found in this scene")
        target_shot_dict = {
            "id": str(matched_shot.id),
            "shot_number": matched_shot.shot_number,
            "duration_seconds": matched_shot.duration_seconds,
            "camera_code": matched_shot.camera_code,
            "lens_code": matched_shot.lens_code,
            "comp_code": matched_shot.comp_code,
            "light_code": matched_shot.light_code,
            "act_code": matched_shot.act_code,
            "speed_code": matched_shot.speed_code,
            "dialogue": matched_shot.dialogue,
            "transition_type": matched_shot.transition_type,
        }

    bible = (
        await session.execute(
            select(MasterProductionBibleModel)
            .where(MasterProductionBibleModel.project_id == project.id)
            .order_by(MasterProductionBibleModel.version.desc())
            .limit(1)
        )
    ).scalar_one_or_none()
    chars_data, _, _ = await _load_cast_with_states(project.id, session)

    try:
        context = extract_project_narrative_context(project, bible=bible, characters=chars_data)
    except ValueError:
        settings = project.settings if isinstance(project.settings, dict) else {}
        bible_styles = bible.style_parameters if (bible and isinstance(bible.style_parameters, dict)) else {}
        bible_rules = bible.world_rules if (bible and isinstance(bible.world_rules, dict)) else {}
        style_code = (
            bible_styles.get("master_style_code")
            or project.target_style_code
            or "#Style 01"
        )
        context = ProjectNarrativeContext(
            project_id=str(project.id),
            title=project.title or "Untitled Production",
            synopsis=str(settings.get("synopsis") or scene.narrative_goal or "Cinematic film production"),
            genre_tone=str(settings.get("genre") or settings.get("tone") or "Cinematic Drama"),
            master_style_code=style_code,
            style_name=style_code,
            aesthetic_directives=str(bible_styles.get("render_pipeline") or ""),
            color_grade_emulation=str(bible_styles.get("color_grade_emulation") or ""),
            world_setting=str(
                bible_rules.get("world_setting")
                or settings.get("world_setting")
                or parse_structured_slugline(scene.slugline).get("location")
                or "Cinematic Set"
            ),
            cast_characters=chars_data,
            environments=bible_rules.get("environments") if isinstance(bible_rules.get("environments"), list) else [],
            props=bible_rules.get("props") if isinstance(bible_rules.get("props"), list) else [],
            continuity_rules=bible_rules.get("continuity_rules") if isinstance(bible_rules.get("continuity_rules"), list) else [],
            cinematic_techniques=effective_project_rag_techniques(project, bible=bible),
        )

    shots_dicts = [
        {
            "id": str(sh.id),
            "shot_number": sh.shot_number,
            "duration_seconds": sh.duration_seconds,
            "camera_code": sh.camera_code,
            "lens_code": sh.lens_code,
            "comp_code": sh.comp_code,
            "light_code": sh.light_code,
            "act_code": sh.act_code,
            "speed_code": sh.speed_code,
            "dialogue": sh.dialogue,
            "transition_type": sh.transition_type,
        }
        for sh in shots
    ]

    writer = PolyaScreenwriterEngine()
    advisory = await writer.advise_scene_direction(
        context=context,
        scene={
            "id": str(scene.id),
            "act_number": scene.act_number,
            "scene_number": scene.scene_number,
            "slugline": scene.slugline,
            "narrative_goal": scene.narrative_goal,
            "duration_target": scene.duration_target,
        },
        shots=shots_dicts,
        target_shot=target_shot_dict,
        focus=payload.focus,
        intent_notes=payload.intent_notes,
        include_rag=payload.include_rag,
    )

    return {
        "status": "success",
        "data": advisory,
    }


@router.post("/scenes/{scene_id}/director-polish", status_code=status.HTTP_200_OK)
@router.post("/projects/{project_id}/scenes/{scene_id}/director-polish", status_code=status.HTTP_200_OK)
async def polish_scene_director(
    scene_id: str,
    payload: DirectorPolishRequest = DirectorPolishRequest(),
    project_id: str | None = None,
    current_user: UserModel = Depends(get_current_user),
    session: AsyncSession = Depends(get_session),
) -> dict[str, Any]:
    """Director Polish: Generates polished suggestions for slugline, narrative goal, dialogue, camera, and lighting without overwriting user manual input."""
    s_uuid = uuid.UUID(scene_id)
    scene = (await session.execute(select(SceneModel).where(SceneModel.id == s_uuid))).scalar_one_or_none()
    if not scene:
        raise HTTPException(status_code=404, detail="Scene not found")

    # Fetch primary shot for existing optical/lighting baselines
    shot_stmt = select(ShotModel).where(ShotModel.scene_id == s_uuid).order_by(ShotModel.shot_number.asc())
    shots = (await session.execute(shot_stmt)).scalars().all()
    prim = shots[0] if shots else None

    current_slugline = payload.slugline or scene.slugline
    current_goal = payload.narrative_goal or scene.narrative_goal
    current_dialogue = payload.dialogue if payload.dialogue is not None else (prim.dialogue if prim else None)
    current_cam = payload.camera_code or (prim.camera_code if prim else "#Cam 01")
    current_light = payload.lighting_code or (prim.light_code if prim else "#Light 01")

    ctx_info = await _resolve_scene_speaker_and_style(
        scene=scene,
        session=session,
        requested_style_code=payload.style_code,
    )

    prev_scene = (
        await session.execute(
            select(SceneModel)
            .where(SceneModel.project_id == scene.project_id, SceneModel.scene_number < scene.scene_number)
            .order_by(SceneModel.scene_number.desc())
            .limit(1)
        )
    ).scalar_one_or_none()
    next_scene = (
        await session.execute(
            select(SceneModel)
            .where(SceneModel.project_id == scene.project_id, SceneModel.scene_number > scene.scene_number)
            .order_by(SceneModel.scene_number.asc())
            .limit(1)
        )
    ).scalar_one_or_none()

    adjacent_scenes: dict[str, Any] = {}
    if prev_scene:
        adjacent_scenes["prev"] = {
            "scene_number": prev_scene.scene_number,
            "slugline": prev_scene.slugline,
            "narrative_goal": prev_scene.narrative_goal,
        }
    if next_scene:
        adjacent_scenes["next"] = {
            "scene_number": next_scene.scene_number,
            "slugline": next_scene.slugline,
            "narrative_goal": next_scene.narrative_goal,
        }

    writer = PolyaScreenwriterEngine()
    polished = await writer.polish_scene_director_cut(
        scene_number=scene.scene_number,
        slugline=current_slugline,
        narrative_goal=current_goal,
        dialogue=current_dialogue,
        style_code=ctx_info["style_code"],
        camera_code=current_cam,
        lighting_code=current_light,
        project_context=ctx_info["project_ctx"],
        voice_dna_profile=ctx_info["voice_dna_profile"],
        active_state=ctx_info["active_state"],
        adjacent_scenes=adjacent_scenes or None,
        act_number=scene.act_number,
        speaking_character=ctx_info["speaker_name"],
        cinematic_techniques=ctx_info.get("cinematic_techniques"),
    )

    # Non-destructive: DB is NOT updated; suggestions returned as preview for user Apply / Discard
    return {
        "status": "success",
        "data": {
            "scene_id": str(scene.id),
            "scene_number": scene.scene_number,
            "original": {
                "slugline": current_slugline,
                "narrative_goal": current_goal,
                "dialogue": current_dialogue,
                "camera_code": current_cam,
                "lighting_code": current_light,
            },
            "suggestions": {
                "slugline": polished["slugline"],
                "narrative_goal": polished["narrative_goal"],
                "dialogue": polished["dialogue"],
                "camera_code": polished["camera_code"],
                "lighting_code": polished["lighting_code"],
                "transition_type": polished.get("transition_type", "L_CUT"),
                "director_notes": polished["director_notes"],
            },
            "options": polished.get("options", []),
            "message": "Director polish takes ready. Select a take and click 'Apply Selected Take' to update your scene & primary shot.",
        },
    }
