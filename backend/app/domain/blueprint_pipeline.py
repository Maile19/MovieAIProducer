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


def _strict_pipeline_certification() -> bool:
    try:
        from backend.app.core.config import get_settings

        return bool(get_settings().strict_pipeline_certification)
    except Exception:
        return True


def run_blueprint_pipeline(
    payload: Any,
    variant: str = "full_package",
    *,
    export_status_sidecar: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Optimize then validate one export payload; return the full report."""
    strict_cert = _strict_pipeline_certification()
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
                optimize_universal_blueprint(
                    str(input_path),
                    str(optimized_path),
                    variant=variant,
                    strict_certification=strict_cert,
                )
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
            str(optimized_path),
            variant=variant,
            strict_certification=strict_cert,
        )
        # Structured report (codes/paths) from the same validator core,
        # so frontend issue rendering stays stable.
        report = validate_blueprint_payload(
            optimized,
            variant=variant,
            strict_certification=strict_cert,
        )
        report["project_title"] = project_title
        report["score"] = file_score
        structural_ok = bool(file_score == 100 and not report["issues"])
        if strict_cert:
            raw_exp = optimized.get("export_status") if isinstance(optimized, dict) else None
            exp = raw_exp if isinstance(raw_exp, dict) else export_status_sidecar
            exp_ok = (
                isinstance(exp, dict)
                and exp.get("certified") is True
                and exp.get("judge_status") == "evaluated"
                and isinstance(exp.get("effective_score"), (int, float))
                and exp.get("effective_score") >= 90
            )
            certified = bool(structural_ok and exp_ok)
            if not certified and isinstance(optimized, dict):
                for exp_target in (
                    optimized.get("export_status"),
                    (optimized.get("data") or {}).get("export_status")
                    if isinstance(optimized.get("data"), dict)
                    else None,
                ):
                    if isinstance(exp_target, dict):
                        exp_target["certified"] = False
                        if exp_target.get("status") == "COMPLETE":
                            exp_target["status"] = "DRAFT_UNVERIFIED"
                        exp_target["watermark"] = "DRAFT / UNVERIFIED"
                if structural_ok and not exp_ok and not report["issues"]:
                    reasons = exp.get("reasons") if isinstance(exp, dict) else None
                    reason_text = (
                        "; ".join(str(r) for r in reasons if r)
                        if isinstance(reasons, list) and reasons
                        else ""
                    )
                    msg = (
                        f"Draft / unverified: {reason_text}."
                        if reason_text
                        else "Draft / unverified: independent judge evaluation or export_status certification is missing."
                    )
                    report["issues"].append(
                        {
                            "severity": "warning",
                            "code": "export_status_not_evaluated",
                            "message": msg,
                            "path": "$.export_status",
                        }
                    )
        else:
            certified = structural_ok

        report["certified"] = certified
        report["status"] = "pass" if certified else "fail"
        certification_status = (
            "certified"
            if certified
            else ("draft_unverified" if structural_ok else "failed")
        )
        stages.append({
            "name": "validator",
            "status": "succeeded" if structural_ok else "failed",
            "duration_ms": round((time.perf_counter() - started) * 1000, 2),
            "score": report["score"],
            "certified": certified,
        })

    return {
        "variant": variant,
        "status": "pass" if report["certified"] else "fail",
        "certified": bool(report["certified"]),
        "certification_status": certification_status,
        "score": report["score"],
        "stages": stages,
        "optimizer": {"status": "succeeded"},
        "validator": report,
        "result_payload": optimized,
    }
