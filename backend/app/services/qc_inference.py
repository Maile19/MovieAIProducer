"""Perceptual QC Inference Readiness & Contracts (Phase 8.6).

Separates package installation, model configuration, and validated inference
so placeholder or uncalibrated scores can never masquerade as live QC.
"""

from __future__ import annotations

from dataclasses import dataclass, field
import enum
import importlib.util
import os
from typing import Any, Callable, Dict, Optional


class InferenceReadinessStatus(str, enum.Enum):
    NOT_INSTALLED = "NOT_INSTALLED"
    INSTALLED_UNCONFIGURED = "INSTALLED_UNCONFIGURED"
    CONFIGURED_UNVALIDATED = "CONFIGURED_UNVALIDATED"
    READY = "READY"


_ENGINE_SPECS: dict[str, dict[str, str]] = {
    "insightface": {"module": "insightface", "model_env": "INSIGHTFACE_MODEL_PATH"},
    "clip": {"module": "open_clip", "model_env": "CLIP_MODEL_NAME"},
    "laion_aesthetic": {"module": "transformers", "model_env": "LAION_AESTHETIC_MODEL_PATH"},
    "optical_flow": {"module": "cv2", "model_env": "OPTICAL_FLOW_METHOD"},
}


@dataclass(frozen=True)
class PerceptualInferenceRequest:
    engine: str
    media_path: str
    reference_path: Optional[str] = None
    prompt_text: Optional[str] = None


@dataclass(frozen=True)
class PerceptualInferenceResult:
    engine: str
    status: str
    calibration_status: str
    score: Optional[float]
    certification_eligible: bool
    error: Optional[str] = None
    metadata: Dict[str, Any] = field(default_factory=dict)


def get_inference_engine_readiness(
    engine: str,
    *,
    validated_engines: frozenset[str] = frozenset(),
) -> Dict[str, Any]:
    """Return honest readiness separating install, model config, and validated inference."""
    spec = _ENGINE_SPECS.get(engine)
    if spec is None:
        return {
            "engine": engine,
            "installed": False,
            "model_configured": False,
            "inference_validated": False,
            "status": InferenceReadinessStatus.NOT_INSTALLED.value,
        }
    installed = importlib.util.find_spec(spec["module"]) is not None
    model_configured = bool((os.environ.get(spec["model_env"]) or "").strip())
    validated = installed and model_configured and (engine in validated_engines)
    if not installed:
        st = InferenceReadinessStatus.NOT_INSTALLED.value
    elif not model_configured:
        st = InferenceReadinessStatus.INSTALLED_UNCONFIGURED.value
    elif not validated:
        st = InferenceReadinessStatus.CONFIGURED_UNVALIDATED.value
    else:
        st = InferenceReadinessStatus.READY.value
    return {
        "engine": engine,
        "module": spec["module"],
        "model_env": spec["model_env"],
        "installed": installed,
        "model_configured": model_configured,
        "inference_validated": validated,
        "status": st,
    }


def get_all_inference_readiness(
    *,
    validated_engines: frozenset[str] = frozenset(),
) -> Dict[str, Any]:
    engines = {
        name: get_inference_engine_readiness(name, validated_engines=validated_engines)
        for name in _ENGINE_SPECS
    }
    return {
        "engines": engines,
        "any_ready": any(e["status"] == InferenceReadinessStatus.READY.value for e in engines.values()),
        "all_ready": all(e["status"] == InferenceReadinessStatus.READY.value for e in engines.values()),
    }


def validate_calibrated_inference_result(result: PerceptualInferenceResult) -> tuple[bool, Optional[str]]:
    """Validate that an inference result is genuinely eligible for certification."""
    if result.status != "OK":
        return False, f"inference_status={result.status}"
    if result.calibration_status != "CALIBRATED":
        return False, f"calibration_status={result.calibration_status}"
    if result.score is None or not isinstance(result.score, (int, float)):
        return False, "missing_numeric_score"
    if result.error:
        return False, f"inference_error={result.error}"
    if not result.certification_eligible:
        return False, "certification_eligible=False"
    return True, None


def run_perceptual_inference(
    request: PerceptualInferenceRequest,
    *,
    validated_engines: frozenset[str] = frozenset(),
    runner: Optional[Callable[[PerceptualInferenceRequest], PerceptualInferenceResult]] = None,
) -> PerceptualInferenceResult:
    """Fail-closed inference runner: never fabricates perceptual scores when unavailable or failing."""
    info = get_inference_engine_readiness(request.engine, validated_engines=validated_engines)
    if info["status"] != InferenceReadinessStatus.READY.value:
        return PerceptualInferenceResult(
            engine=request.engine,
            status="UNAVAILABLE",
            calibration_status="UNCALIBRATED",
            score=None,
            certification_eligible=False,
            error=f"Engine '{request.engine}' is {info['status']}",
            metadata=info,
        )
    if runner is None:
        return PerceptualInferenceResult(
            engine=request.engine,
            status="UNAVAILABLE",
            calibration_status="UNCALIBRATED",
            score=None,
            certification_eligible=False,
            error="No live inference adapter bound for this engine",
            metadata=info,
        )
    try:
        raw = runner(request)
    except Exception as exc:
        return PerceptualInferenceResult(
            engine=request.engine,
            status="ERROR",
            calibration_status="UNCALIBRATED",
            score=None,
            certification_eligible=False,
            error=f"{type(exc).__name__}: {exc}",
            metadata=info,
        )
    if not isinstance(raw, PerceptualInferenceResult):
        return PerceptualInferenceResult(
            engine=request.engine,
            status="ERROR",
            calibration_status="UNCALIBRATED",
            score=None,
            certification_eligible=False,
            error="Invalid inference runner output contract",
            metadata=info,
        )
    return raw
