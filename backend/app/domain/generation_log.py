"""Per-project live generation event log (ring buffer) for the dashboard.

Captures every stage of a blueprint generation (LLM calls, contract
validation, repair retries, RAG retrieval, director planning, DB commit,
heartbeat, final status) with Asia/Jakarta timestamps so the frontend
Live Generation Log panel can render progress in real time via polling
on the generation/status endpoint or via the SSE events endpoint.

In-memory only, by design: it mirrors the in-memory generation registry
in `scenes.py`. It never persists to or mutates the project database.
"""

from __future__ import annotations

import asyncio
import threading
import time
from collections import deque
from datetime import datetime, timedelta, timezone
from typing import Any

try:  # Asia/Jakarta is fixed UTC+7 (no DST); ZoneInfo preferred when present.
    from zoneinfo import ZoneInfo

    WIB = ZoneInfo("Asia/Jakarta")
except Exception:  # pragma: no cover
    WIB = timezone(timedelta(hours=7))

MAX_ENTRIES_PER_PROJECT = 600

_guard = threading.Lock()
_sessions: dict[str, dict[str, Any]] = {}
_subscribers: dict[str, set[asyncio.Queue]] = {}


def _now_wib() -> datetime:
    return datetime.now(WIB)


def _new_session(project_id: str, kind: str | None) -> dict[str, Any]:
    return {
        "project_id": str(project_id),
        "kind": kind,
        "status": "idle",
        "entries": deque(maxlen=MAX_ENTRIES_PER_PROJECT),
        "seq": 0,
        "started_at": None,
        "started_monotonic": None,
        "finished_at": None,
        "finished_monotonic": None,
        "last_message": "",
    }


def _session_for(project_id: str) -> dict[str, Any]:
    key = str(project_id)
    session = _sessions.get(key)
    if session is None:
        session = _new_session(key, None)
        _sessions[key] = session
    return session


def start_session(project_id: str, kind: str | None) -> None:
    """Begin (or continue) a generation session for a project.

    A finished/idle previous session is reset so the panel shows only the
    current run; a session that is still running keeps its entries (a
    multi-chunk auto-run is a sequence of tracked generations).
    """
    with _guard:
        session = _session_for(project_id)
        if session["status"] != "running":
            fresh = _new_session(project_id, kind)
            _sessions[str(project_id)] = fresh
            session = fresh
        session["kind"] = kind or session.get("kind")
        session["status"] = "running"
        now = _now_wib()
        if session["started_at"] is None:
            session["started_at"] = now.isoformat()
            session["started_monotonic"] = time.monotonic()
        session["finished_at"] = None
        session["finished_monotonic"] = None
    emit(project_id, "start", f"Mulai generasi: {kind or 'generation'}")


def finish_session(project_id: str, status: str, detail: str = "") -> None:
    """Mark the session finished (`completed` | `failed` | `cancelled` | `timeout`)."""
    with _guard:
        session = _session_for(project_id)
        session["status"] = status
        session["finished_at"] = _now_wib().isoformat()
        session["finished_monotonic"] = time.monotonic()
    stage = "failed" if status in ("failed", "timeout") else "done"
    level = "error" if stage == "failed" else "success"
    message = f"Status akhir: {status.upper()}"
    if detail:
        message += f" — {detail}"
    emit(project_id, stage, message, level=level)


def emit(
    project_id: str,
    stage: str,
    message: str,
    level: str = "info",
) -> dict[str, Any] | None:
    """Append one entry to the project's ring buffer and fan out to SSE subscribers."""
    if not project_id:
        return None
    now = _now_wib()
    with _guard:
        session = _session_for(project_id)
        session["seq"] += 1
        entry = {
            "seq": session["seq"],
            "timestamp": now.isoformat(),
            "time": now.strftime("%H:%M:%S"),
            "stage": stage,
            "level": level,
            "message": message,
        }
        session["entries"].append(entry)
        session["last_message"] = message
        queues = list(_subscribers.get(str(project_id)) or [])
    for queue in queues:
        try:
            queue.put_nowait(entry)
        except asyncio.QueueFull:  # pragma: no cover - slow consumer, snapshot still available
            pass
    return entry


def elapsed_seconds(project_id: str) -> float | None:
    with _guard:
        session = _sessions.get(str(project_id))
        if not session or session["started_monotonic"] is None:
            return None
        end = session["finished_monotonic"] or time.monotonic()
        return round(max(0.0, end - session["started_monotonic"]), 1)


def snapshot(project_id: str) -> dict[str, Any]:
    """Point-in-time copy of the session for the status endpoint / SSE backlog."""
    with _guard:
        session = _sessions.get(str(project_id))
        if session is None:
            return {
                "entries": [],
                "last_seq": 0,
                "kind": None,
                "started_at": None,
                "finished_at": None,
                "elapsed_seconds": None,
                "last_message": "",
            }
        return {
            "entries": list(session["entries"]),
            "last_seq": session["seq"],
            "kind": session["kind"],
            "started_at": session["started_at"],
            "finished_at": session["finished_at"],
            "elapsed_seconds": elapsed_seconds_locked(session),
            "last_message": session["last_message"],
        }


def elapsed_seconds_locked(session: dict[str, Any]) -> float | None:
    if session["started_monotonic"] is None:
        return None
    end = session["finished_monotonic"] or time.monotonic()
    return round(max(0.0, end - session["started_monotonic"]), 1)


def subscribe(project_id: str) -> asyncio.Queue:
    queue: asyncio.Queue = asyncio.Queue(maxsize=MAX_ENTRIES_PER_PROJECT)
    with _guard:
        _subscribers.setdefault(str(project_id), set()).add(queue)
    return queue


def unsubscribe(project_id: str, queue: asyncio.Queue) -> None:
    with _guard:
        queues = _subscribers.get(str(project_id))
        if queues:
            queues.discard(queue)
            if not queues:
                _subscribers.pop(str(project_id), None)


def record_activity(project_id: str, message: str) -> None:
    """Lightweight emit for endpoints that only need an audit line (e.g. idle cancel)."""
    emit(project_id, "activity", message)


def reset_for_tests(project_id: str) -> None:  # pragma: no cover - test helper
    with _guard:
        _sessions.pop(str(project_id), None)
        _subscribers.pop(str(project_id), None)
