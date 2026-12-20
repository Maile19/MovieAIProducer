"""Opt-in, permission-restricted prompt lineage audit records."""
from __future__ import annotations

import json
import os
import re
from pathlib import Path
from typing import Any

_SECRET = re.compile(r"(?i)(api[_-]?key|password|secret|token|authorization)(\s*[:=]\s*)([^\s,;]+)")


def _redact(value: Any) -> Any:
    if isinstance(value, str):
        return _SECRET.sub(r"\1\2[REDACTED]", value)
    if isinstance(value, dict):
        return {str(k): ("[REDACTED]" if re.search(r"(?i)key|password|secret|token|credential|authorization", str(k)) else _redact(v)) for k, v in value.items()}
    if isinstance(value, (list, tuple)):
        return [_redact(v) for v in value]
    return value


def write_prompt_audit(job: Any, compiled: dict[str, Any]) -> bool:
    """Append one JSONL record iff PROMPT_AUDIT_LOGGING=1; return enabled state."""
    if os.getenv("PROMPT_AUDIT_LOGGING") != "1":
        return False
    path = Path(os.getenv("PROMPT_AUDIT_LOG_FILE", "var/log/prompt-audit.jsonl")).expanduser()
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    try:
        os.chmod(path.parent, 0o700)
    except OSError:
        pass
    snap = compiled.get("snapshot") or {}
    record = _redact({
        "job_id": str(getattr(job, "id", "")), "trace_id": compiled.get("trace_id"),
        "project_id": compiled.get("project_id"), "scene_id": compiled.get("scene_id"),
        "shot_id": compiled.get("shot_id"), "final_prompt": compiled.get("final_prompt", compiled.get("prompt", "")),
        "negative_prompt": compiled.get("negative_prompt", ""), "source_map": compiled.get("source_map", {}),
        "seed": compiled.get("seed"), "aspect_ratio": compiled.get("aspect_ratio"),
        "anchors": compiled.get("anchor_refs", []), "anchor_status": compiled.get("anchor_status"),
        "final_prompt_sha256": compiled.get("final_prompt_sha256"), "snapshot_hash": compiled.get("snapshot_hash"),
        "compiler_version": compiled.get("compiler_version", snap.get("compiler_version")),
    })
    encoded = (json.dumps(record, sort_keys=True, separators=(",", ":"), default=str) + "\n").encode()
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_APPEND, 0o600)
    try:
        os.fchmod(fd, 0o600)
        with os.fdopen(fd, "ab", closefd=False) as stream:
            stream.write(encoded)
    finally:
        os.close(fd)
    return True