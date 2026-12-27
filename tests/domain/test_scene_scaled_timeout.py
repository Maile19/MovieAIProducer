"""Unit & regression tests for scene-scaled treatment timeout and attempt-budget reservation."""

from __future__ import annotations

import asyncio
import json

import httpx

import backend.app.domain.screenwriter as sw
from backend.app.domain.screenwriter import (
    PolyaScreenwriterEngine,
    compute_scene_scaled_batch_timeout,
)


def test_compute_scene_scaled_batch_timeout_defaults_and_clamping(monkeypatch) -> None:
    for var in (
        "LLM_TREATMENT_TIMEOUT_BASE_SECONDS",
        "LLM_TREATMENT_TIMEOUT_PER_SCENE_SECONDS",
        "LLM_TREATMENT_TIMEOUT_MIN_SECONDS",
        "LLM_TREATMENT_TIMEOUT_MAX_SECONDS",
    ):
        monkeypatch.delenv(var, raising=False)

    assert compute_scene_scaled_batch_timeout(5) == 180.0
    assert compute_scene_scaled_batch_timeout(15) == 270.0
    assert compute_scene_scaled_batch_timeout(50) == 620.0
    assert compute_scene_scaled_batch_timeout(200) == 900.0
    assert compute_scene_scaled_batch_timeout(None) == 900.0


def test_compute_scene_scaled_batch_timeout_env_overrides(monkeypatch) -> None:
    monkeypatch.setenv("LLM_TREATMENT_TIMEOUT_BASE_SECONDS", "60")
    monkeypatch.setenv("LLM_TREATMENT_TIMEOUT_PER_SCENE_SECONDS", "15")
    monkeypatch.setenv("LLM_TREATMENT_TIMEOUT_MIN_SECONDS", "100")
    monkeypatch.setenv("LLM_TREATMENT_TIMEOUT_MAX_SECONDS", "500")

    assert compute_scene_scaled_batch_timeout(2) == 100.0
    assert compute_scene_scaled_batch_timeout(10) == 210.0
    assert compute_scene_scaled_batch_timeout(50) == 500.0


def test_call_llm_reserves_retry_budget_and_records_prompt_telemetry(monkeypatch) -> None:
    recorded_timeouts: list[float] = []

    class _FakeResp:
        status_code = 200
        headers: dict[str, str] = {}
        text = '{"ok": true}'

        def json(self) -> dict:
            return {"choices": [{"message": {"content": json.dumps({"ok": True})}}]}

    class _BudgetClient:
        def __init__(self, timeout: float = 60.0):
            recorded_timeouts.append(float(timeout))

        async def __aenter__(self):
            return self

        async def __aexit__(self, *args):
            return False

        async def post(self, *args, **kwargs):
            if len(recorded_timeouts) == 1:
                raise httpx.ReadTimeout("simulated first-attempt hang")
            return _FakeResp()

    async def _no_sleep(*args, **kwargs):
        return None

    monkeypatch.setattr(sw.httpx, "AsyncClient", _BudgetClient)
    monkeypatch.setattr(sw, "_llm_min_interval_s", lambda: 0.0)
    monkeypatch.setattr(sw, "_MODEL_COOLDOWN_UNTIL", {})

    engine = PolyaScreenwriterEngine(
        base_url="http://127.0.0.1:8080/v1",
        api_key="test-key",
        model="geminis",
        timeout=600.0,
        batch_timeout=180.0,
    )
    engine.model_fallbacks = ""
    monkeypatch.setattr(engine, "_interruptible_sleep", _no_sleep)

    result = asyncio.run(
        engine._call_llm(
            [{"role": "user", "content": "Generate 5-scene treatment"}],
            phase="treatment",
            scene_count=5,
        )
    )

    assert result == {"ok": True}
    assert len(recorded_timeouts) == 2
    # First attempt must reserve retry budget (~65% of 180s = ~117s), never 180s
    assert 100.0 <= recorded_timeouts[0] <= 125.0
    # Second attempt gets remaining budget (> 125s since no real sleep occurred)
    assert recorded_timeouts[1] > recorded_timeouts[0]

    prov = engine.last_call_provenance
    assert prov["scene_count"] == 5
    assert prov["prompt_chars"] > 0
    assert prov["prompt_tokens_est"] >= 1
    assert prov["computed_deadline_s"] is not None
