"""Contract: a complete treatment llm_config card reaches the outbound request.

Regression for the production incident where the generate-page card was set to
NineRouter + ``muse`` but the treatment phase called another combo (``open1``).
This test drives the real contract used by the treatment handler --
``_full_card_kwargs(payload.llm_config)`` -> ``PolyaScreenwriterEngine(...)`` ->
``_call_llm(phase="treatment")`` -- against a fake HTTP client and asserts the
request that leaves the process, the structured ``llm_attempt`` log line, the
recorded provenance and the redaction of card secrets / raw prompts.
"""

from __future__ import annotations

import asyncio
import json
import logging
from contextlib import asynccontextmanager

import pytest

from backend.app.api.v1 import scenes as scenes_api
from backend.app.api.v1.scenes import BlueprintTreatmentRequest, LlmConfigOverride
from backend.app.domain import screenwriter as sw
from backend.app.domain.screenwriter import PolyaScreenwriterEngine

CARD_PROVIDER = "ninerouter"
CARD_BASE = "http://127.0.0.1:8080/v1"
CARD_KEY = "sk-card-muse-secret-DO-NOT-LEAK"
CARD_MODEL = "muse"
SECRET_PROMPT = "PRIVATE PROMPT TEXT DO NOT LOG"
MSG = [{"role": "user", "content": SECRET_PROMPT}]


class _Resp:
    def __init__(self, status=200, body=""):
        self.status_code = status
        self.text = body
        self.headers: dict = {}

    def json(self):
        if self.status_code != 200:
            return {}
        return {
            "choices": [
                {
                    "message": {"content": json.dumps({"ok": True})},
                    "finish_reason": "stop",
                }
            ]
        }


class _Client:
    calls: list[dict] = []
    queue: list = []

    def __init__(self, timeout=None):
        self.timeout = timeout

    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc):
        return False

    def _next(self):
        return _Client.queue.pop(0) if _Client.queue else _Resp()

    async def post(self, url, headers=None, json=None):
        _Client.calls.append(
            {"url": url, "headers": dict(headers or {}), "json": json}
        )
        return self._next()

    @asynccontextmanager
    async def stream(self, method, url, headers=None, json=None):
        _Client.calls.append(
            {"url": url, "headers": dict(headers or {}), "json": json}
        )
        yield self._next()


@pytest.fixture(autouse=True)
def _clean_provider_state(monkeypatch, tmp_path):
    monkeypatch.setattr(sw, "_MODEL_FAILURE_LOG", tmp_path / "llm-model-failures.log")
    sw._MODEL_LAST_CALL_AT.clear()
    sw._MODEL_COOLDOWN_UNTIL.clear()
    monkeypatch.setenv("POLYA_LLM_MIN_INTERVAL_S", "0")
    _Client.calls = []
    _Client.queue = []
    yield
    _Client.calls = []
    _Client.queue = []


def test_treatment_payload_card_model_muse_reaches_outbound_request(monkeypatch, caplog):
    payload = BlueprintTreatmentRequest(
        total_scenes=12,
        llm_config=LlmConfigOverride(
            provider_name=CARD_PROVIDER,
            base_url=CARD_BASE,
            api_key=CARD_KEY,
            model=CARD_MODEL,
        ),
    )
    engine_kwargs = scenes_api._full_card_kwargs(payload.llm_config)
    assert engine_kwargs == {
        "provider_name": CARD_PROVIDER,
        "base_url": CARD_BASE,
        "api_key": CARD_KEY,
        "model": CARD_MODEL,
    }

    engine = PolyaScreenwriterEngine(**engine_kwargs)
    assert engine._phase_model("treatment") == CARD_MODEL
    assert engine.provider_name == CARD_PROVIDER

    monkeypatch.setattr(sw.httpx, "AsyncClient", _Client)
    caplog.set_level(logging.INFO, logger="polya.screenwriter")

    asyncio.run(engine._call_llm(MSG, phase="treatment"))

    assert len(_Client.calls) == 1
    sent = _Client.calls[0]
    assert sent["url"] == f"{CARD_BASE}/chat/completions"
    assert sent["json"]["model"] == CARD_MODEL
    assert sent["headers"]["Authorization"] == f"Bearer {CARD_KEY}"

    attempts = [
        r.getMessage()
        for r in caplog.records
        if r.name == "polya.screenwriter" and "llm_attempt" in r.getMessage()
    ]
    assert len(attempts) == 1
    line = attempts[0]
    assert "phase=treatment" in line
    assert "provider_name=ninerouter" in line
    assert "model_requested=muse" in line
    assert "model_resolved=muse" in line
    assert "model_actual=muse" in line
    assert "fallback_used=False" in line
    assert "http_status=200" in line

    provenance = engine.last_call_provenance
    assert provenance["model_requested"] == CARD_MODEL
    assert provenance["model_resolved"] == CARD_MODEL
    assert provenance["model_actual"] == CARD_MODEL
    assert provenance["fallback_used"] is False
    assert provenance["http_status"] == 200

    # Redaction: no card secret, bearer header, or raw prompt in logs/provenance.
    assert CARD_KEY not in line
    assert CARD_KEY not in caplog.text
    assert CARD_KEY not in repr(provenance)
    assert "Bearer" not in line
    assert "Authorization" not in caplog.text
    assert SECRET_PROMPT not in caplog.text
    assert SECRET_PROMPT not in repr(provenance)


def test_treatment_card_with_masked_api_key_keeps_muse(monkeypatch, caplog):
    """A card whose api_key was masked/blank still routes treatment to its model.

    The browser stores a mask-only placeholder as empty (normalizeLlmConfig),
    so the card reaches the backend with api_key="". The model/endpoint must
    still win, and retries must not rotate onto open1.
    """
    payload = BlueprintTreatmentRequest(
        total_scenes=12,
        llm_config=LlmConfigOverride(
            provider_name=CARD_PROVIDER,
            base_url=CARD_BASE,
            api_key="",
            model=CARD_MODEL,
        ),
    )
    engine_kwargs = scenes_api._full_card_kwargs(payload.llm_config)
    assert engine_kwargs["model"] == CARD_MODEL
    assert engine_kwargs["base_url"] == CARD_BASE
    assert "api_key" not in engine_kwargs

    engine = PolyaScreenwriterEngine(**engine_kwargs)
    assert engine._phase_model("treatment") == CARD_MODEL

    monkeypatch.setattr(sw.httpx, "AsyncClient", _Client)
    caplog.set_level(logging.INFO, logger="polya.screenwriter")

    # Upstream rejects the requested model: no fallback to other combos.
    _Client.queue = [_Resp(status=401, body='{"error":{"message":"denied"}}'),
                     _Resp(status=401, body='{"error":{"message":"denied"}}')]
    with pytest.raises(Exception) as excinfo:
        asyncio.run(engine._call_llm(MSG, phase="treatment"))

    assert [c["json"]["model"] for c in _Client.calls] == [CARD_MODEL]
    assert "open1" not in str(excinfo.value)
    assert engine.last_call_provenance["fallback_used"] is False
    assert CARD_KEY not in caplog.text
