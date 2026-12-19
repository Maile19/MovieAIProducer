"""Export blueprint pipeline: Optimizer -> Validator, request-scoped.

Runs ``optimize_universal_blueprint`` then
``validate_universal_blueprint`` (the reference file-based functions)
against one export payload inside a per-request temporary directory
(unique per call, always cleaned up), so concurrent requests never
share files or process state. Neither stage calls ``sys.exit``;
failures are reported as structured stage results. The optimized
payload is returned for download only when the validator certifies it
(score 100, per the reference variable-penalty scheme — not a flat
100 - 10 per issue).
"""

from __future__ import annotations

import contextlib
import io
import json
import tempfile
import time
from pathlib import Path
from typing import Any

from backend.app.domain.universal_blueprint_optimizer import (
    optimize_universal_blueprint,
)
from backend.app.domain.universal_blueprint_validator import (
    validate_blueprint_payload,
    validate_universal_blueprint,
)


def _write_json(path: Path, payload: Any) -> None:
    path.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")


def _read_json(path: Path) -> Any:
    return json.loads(path.read_text(encoding="utf-8"))


def run_blueprint_pipeline(payload: Any, variant: str = "full_package") -> dict[str, Any]:
    """Optimize then validate one export payload; return the full report."""
    stages: list[dict[str, Any]] = []
    with tempfile.TemporaryDirectory(prefix="blueprint-pipeline-") as tmp:
        tmp_path = Path(tmp)
        input_path = tmp_path / "input.json"
        optimized_path = tmp_path / "optimized.json"
        _write_json(input_path, payload)

        started = time.perf_counter()
        try:
            # The reference optimizer prints a CLI summary; capture it so
            # server logs stay clean (the first line rides on the stage).
            captured = io.StringIO()
            with contextlib.redirect_stdout(captured):
                optimize_universal_blueprint(str(input_path), str(optimized_path))
            optimized = _read_json(optimized_path)
        except Exception as exc:  # surfaced as a failed stage, never a crash
            stages.append({
                "name": "optimizer",
                "status": "failed",
                "duration_ms": round((time.perf_counter() - started) * 1000, 2),
                "message": f"{type(exc).__name__}: {exc}",
            })
            stages.append({"name": "validator", "status": "skipped", "duration_ms": 0})
            return {
                "variant": variant,
                "status": "fail",
                "certified": False,
                "score": 0,
                "stages": stages,
                "optimizer": {"status": "failed"},
                "validator": {
                    "score": 0,
                    "certified": False,
                    "status": "fail",
                    "issues": [],
                    "scene_count": 0,
                },
                "result_payload": None,
            }
        summary_lines = [line for line in captured.getvalue().splitlines() if line.strip()]
        stages.append({
            "name": "optimizer",
            "status": "succeeded",
            "duration_ms": round((time.perf_counter() - started) * 1000, 2),
            "message": summary_lines[0].strip() if summary_lines else "Optimizer selesai.",
        })

        started = time.perf_counter()
        project_title, file_score, _raw_issues = validate_universal_blueprint(
            str(optimized_path)
        )
        # Structured report (codes/paths) from the same validator core,
        # so frontend issue rendering stays stable.
        report = validate_blueprint_payload(optimized)
        report["project_title"] = project_title
        report["score"] = file_score
        report["certified"] = bool(file_score == 100 and not report["issues"])
        report["status"] = "pass" if report["certified"] else "fail"
        stages.append({
            "name": "validator",
            "status": "succeeded" if report["certified"] else "failed",
            "duration_ms": round((time.perf_counter() - started) * 1000, 2),
            "score": report["score"],
            "certified": report["certified"],
        })

    return {
        "variant": variant,
        "status": "pass" if report["certified"] else "fail",
        "certified": bool(report["certified"]),
        "score": report["score"],
        "stages": stages,
        "optimizer": {"status": "succeeded"},
        "validator": report,
        "result_payload": optimized,
    }
