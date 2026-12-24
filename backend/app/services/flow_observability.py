"""Structured per-attempt observability and secret redaction for Google Flow jobs."""

from __future__ import annotations

import hashlib
import json
import os
import re
from typing import Any

_KV_SECRET_RE = re.compile(
    r"(?i)(api[_-]?key|password|passwd|secret|token|authorization|cookie|session[_-]?id)"
    r"(\s*[:=]\s*)(?:Bearer\s+)?([^\s,;\"'&]+)"
)
_BEARER_RE = re.compile(r"(?i)\b(Bearer|Basic)\s+[A-Za-z0-9._~+/=-]{8,}")
_URL_CREDS_RE = re.compile(r"(?i)([a-z0-9+.-]+://)([^:@/\s]+):([^@/\s]+)@")
_QUERY_SECRET_RE = re.compile(r"(?i)([?&](?:api_key|key|token|secret|auth|password)=)([^&\s]+)")
_HTTP_STATUS_RE = re.compile(r"(?i)\b(?:http|status)\s*[:=]?\s*(\d{3})\b")


def sanitize_provider_error(message: str | None, *, max_len: int = 500) -> str | None:
    """Redact credentials/tokens/cookies from error strings and bound length."""
    if not message:
        return None
    cleaned = _URL_CREDS_RE.sub(r"\1[REDACTED]:[REDACTED]@", str(message))
    cleaned = _KV_SECRET_RE.sub(r"\1\2[REDACTED]", cleaned)
    cleaned = _QUERY_SECRET_RE.sub(r"\1[REDACTED]", cleaned)
    cleaned = _BEARER_RE.sub(r"\1 [REDACTED]", cleaned)
    cleaned = " ".join(cleaned.split())
    if len(cleaned) > max_len:
        cleaned = f"{cleaned[: max_len - 1]}…"
    return cleaned or None


def extract_http_status_from_error(
    error_message: str | None,
    *,
    default_status: int | None = None,
) -> int | None:
    """Extract an HTTP status code from error text or return default_status."""
    if error_message:
        m = _HTTP_STATUS_RE.search(error_message)
        if m:
            try:
                code = int(m.group(1))
                if 100 <= code <= 599:
                    return code
            except ValueError:
                pass
    return default_status


def extract_source_fields_used(job_or_source_map: Any) -> list[str]:
    """Return sorted list of non-empty source_map keys used to compile a Flow prompt."""
    source_map: Any = None
    if isinstance(job_or_source_map, dict) and (
        "scene_scope" in job_or_source_map
        or "camera" in job_or_source_map
        or "character_dna" in job_or_source_map
    ):
        source_map = job_or_source_map
    else:
        keys = set(job_or_source_map.keys()) if hasattr(job_or_source_map, "keys") else set()
        for attr in ("source_map_json", "prompt_source_map", "source_map"):
            val = None
            if hasattr(job_or_source_map, "keys") and attr in keys:
                val = job_or_source_map[attr]
            elif hasattr(job_or_source_map, attr):
                val = getattr(job_or_source_map, attr)
            if val:
                source_map = val
                break
        if source_map is None and hasattr(job_or_source_map, "keys") and "prompt_snapshot" in keys:
            snap = job_or_source_map["prompt_snapshot"]
            if isinstance(snap, str):
                try:
                    snap = json.loads(snap)
                except Exception:
                    snap = None
            if isinstance(snap, dict):
                source_map = snap.get("source_map")

    if isinstance(source_map, str):
        try:
            source_map = json.loads(source_map)
        except Exception:
            source_map = None

    if not isinstance(source_map, dict):
        return []
    return sorted(str(k) for k, v in source_map.items() if v is not None and str(v).strip())


def resolve_job_trace_id(job: Any) -> str:
    """Resolve correlated trace_id from job columns/snapshot or deterministic fallback."""
    keys = set(job.keys()) if hasattr(job, "keys") else set()
    for attr in ("trace_id", "prompt_trace_id"):
        val = job[attr] if (hasattr(job, "keys") and attr in keys) else getattr(job, attr, None)
        if val and str(val).strip():
            return str(val).strip()
    job_id = job["id"] if (hasattr(job, "keys") and "id" in keys) else getattr(job, "id", "")
    return hashlib.sha256(str(job_id).encode("utf-8")).hexdigest()[:32]


def resolve_job_prompt_hash(job: Any, prompt: str = "") -> str:
    """Resolve canonical SHA-256 prompt hash from job columns or compute from prompt."""
    keys = set(job.keys()) if hasattr(job, "keys") else set()
    for attr in ("final_prompt_sha256", "prompt_final_sha256"):
        val = job[attr] if (hasattr(job, "keys") and attr in keys) else getattr(job, attr, None)
        if val and str(val).strip():
            return str(val).strip()
    return hashlib.sha256((prompt or "").encode("utf-8")).hexdigest()


def build_flow_attempt_event(
    *,
    trace_id: str,
    job_id: str,
    scene_id: str | None,
    shot_id: str | None,
    attempt: int,
    provider: str = "google_flow",
    prompt: str = "",
    prompt_hash: str | None = None,
    source_fields_used: list[str] | None = None,
    egress_mode: str = "socks5",
    http_status: int | None = None,
    provider_error_code: str | None = None,
    provider_error_message: str | None = None,
    duration_ms: float = 0.0,
) -> dict[str, Any]:
    """Construct the structured per-attempt telemetry payload (raw prompts opt-in only)."""
    effective_prompt = prompt or ""
    event: dict[str, Any] = {
        "trace_id": trace_id,
        "job_id": str(job_id),
        "scene_id": str(scene_id) if scene_id else None,
        "shot_id": str(shot_id) if shot_id else None,
        "attempt": int(attempt),
        "provider": provider,
        "prompt_hash": prompt_hash or hashlib.sha256(effective_prompt.encode("utf-8")).hexdigest(),
        "prompt_char_len": len(effective_prompt),
        "source_fields_used": list(source_fields_used or []),
        "egress_mode": egress_mode,
        "http_status": http_status,
        "provider_error_code": provider_error_code,
        "provider_error_message_sanitized": sanitize_provider_error(provider_error_message),
        "duration_ms": round(max(0.0, float(duration_ms)), 2),
    }
    if os.getenv("PROMPT_AUDIT_LOGGING") == "1":
        event["raw_prompt"] = sanitize_provider_error(effective_prompt, max_len=4000) or ""
    return event


def emit_flow_attempt_log(
    logger_obj: Any,
    event: dict[str, Any],
    *,
    level: str = "info",
) -> dict[str, Any]:
    """Emit structured flow_attempt log line to stdlib logging or structlog."""
    log_fn = getattr(logger_obj, level, None) or getattr(logger_obj, "info")
    # Structlog loggers expose .bind(); stdlib logging.Logger expects %-formatted message.
    if hasattr(logger_obj, "bind"):
        log_fn("flow_attempt", **event)
    else:
        log_fn("flow_attempt %s", json.dumps(event, sort_keys=True, separators=(",", ":"), default=str))
    return event


import threading

_METRICS_LOCK = threading.Lock()
_FLOW_METRICS: dict[str, float | int] = {
    "jobs_submitted": 0,
    "jobs_running": 0,
    "jobs_completed": 0,
    "jobs_failed": 0,
    "jobs_timed_out": 0,
    "retry_attempts": 0,
    "account_failovers": 0,
    "account_cooldowns": 0,
    "lease_recoveries": 0,
    "generation_duration_ms_total": 0.0,
    "generation_duration_count": 0,
    "asset_persistence_failures": 0,
}


def record_flow_metric(name: str, delta: int | float = 1) -> None:
    """Thread-safe increment/update of a Flow worker telemetry counter or gauge."""
    with _METRICS_LOCK:
        if name not in _FLOW_METRICS:
            _FLOW_METRICS[name] = 0
        new_val = _FLOW_METRICS[name] + delta
        if name == "jobs_running" and new_val < 0:
            new_val = 0
        _FLOW_METRICS[name] = new_val


def record_generation_duration_ms(duration_ms: float) -> None:
    """Record a completed generation duration in milliseconds."""
    with _METRICS_LOCK:
        _FLOW_METRICS["generation_duration_ms_total"] = float(
            _FLOW_METRICS["generation_duration_ms_total"]
        ) + max(0.0, float(duration_ms))
        _FLOW_METRICS["generation_duration_count"] = int(_FLOW_METRICS["generation_duration_count"]) + 1


def get_flow_metrics_snapshot() -> dict[str, Any]:
    """Return a consistent snapshot of worker telemetry counters and avg duration."""
    with _METRICS_LOCK:
        snap = dict(_FLOW_METRICS)
    cnt = int(snap.get("generation_duration_count", 0) or 0)
    total_ms = float(snap.get("generation_duration_ms_total", 0.0) or 0.0)
    snap["avg_generation_duration_ms"] = round(total_ms / cnt, 2) if cnt > 0 else 0.0
    return snap


def reset_flow_metrics() -> None:
    """Reset in-memory worker telemetry counters (primarily for tests)."""
    with _METRICS_LOCK:
        for k in list(_FLOW_METRICS.keys()):
            _FLOW_METRICS[k] = 0.0 if k == "generation_duration_ms_total" else 0
