"""Provider rate-limit hardening for _call_llm.

A 200-450 scene run fires dozens of back-to-back calls through one
credential. These tests pin the anti-ban contract: the provider's own
reset window is honoured in full (no capped 25s retry storm), calls are
paced per model, cooldowns persist across calls, and provider-mandated
pauses earn batch-deadline credit instead of burning it.
"""

from __future__ import annotations

import asyncio
import json
import time
from contextlib import asynccontextmanager

import pytest

from backend.app.domain import screenwriter as sw
from backend.app.domain.screenwriter import PolyaScreenwriterEngine


class _FakeResp:
    def __init__(self, status=200, body="", headers=None, finish_reason=None, content=None):
        self.status_code = status
        self.text = body
        self.headers = headers or {}
        self._payload = (
            {
                "choices": [
                    {
                        "message": {
                            "content": content
                            if content is not None
                            else json.dumps({"ok": True})
                        },
                        "finish_reason": finish_reason,
                    }
                ]
            }
            if status == 200
            else {}
        )

    def json(self):
        return self._payload

    async def aread(self):
        return self.text.encode()

    async def aiter_lines(self):
        if self.status_code != 200:
            return
        content = self._payload["choices"][0]["message"]["content"]
        finish = self._payload["choices"][0].get("finish_reason")
        step = 97
        for i in range(0, len(content), step):
            last = i + step >= len(content)
            obj = {
                "choices": [
                    {
                        "delta": {"content": content[i : i + step]},
                        "finish_reason": finish if last else None,
                    }
                ]
            }
            yield f"data: {json.dumps(obj)}"
        yield "data: [DONE]"


class _FakeClient:
    queue: list[_FakeResp] = []
    calls: list[str] = []
    errors: list[Exception] = []
    timeouts: list[float] = []
    urls: list[str] = []
    headers_seen: list[dict] = []

    def __init__(self, timeout=None):
        _FakeClient.timeouts.append(timeout)

    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc):
        return False

    async def post(self, url, headers=None, json=None):
        _FakeClient.urls.append(url)
        _FakeClient.headers_seen.append(dict(headers or {}))
        _FakeClient.calls.append((json or {}).get("model"))
        if _FakeClient.errors:
            raise _FakeClient.errors.pop(0)
        return _FakeClient.queue.pop(0)

    @asynccontextmanager
    async def stream(self, method, url, headers=None, json=None):
        _FakeClient.urls.append(url)
        _FakeClient.headers_seen.append(dict(headers or {}))
        _FakeClient.calls.append((json or {}).get("model"))
        if _FakeClient.errors:
            raise _FakeClient.errors.pop(0)
        yield _FakeClient.queue.pop(0)


@pytest.fixture(autouse=True)
def _clean_provider_state(monkeypatch, tmp_path):
    # Failure records go to a tmp file so tests never pollute the real log.
    monkeypatch.setattr(sw, "_MODEL_FAILURE_LOG", tmp_path / "llm-model-failures.log")
    sw._MODEL_LAST_CALL_AT.clear()
    sw._MODEL_COOLDOWN_UNTIL.clear()
    monkeypatch.setenv("POLYA_LLM_MIN_INTERVAL_S", "0")
    _FakeClient.queue = []
    _FakeClient.calls = []
    _FakeClient.errors = []
    _FakeClient.timeouts = []
    _FakeClient.urls = []
    _FakeClient.headers_seen = []
    yield
    _FakeClient.queue = []
    _FakeClient.calls = []
    _FakeClient.errors = []
    _FakeClient.timeouts = []
    _FakeClient.urls = []
    _FakeClient.headers_seen = []


def _engine(monkeypatch) -> PolyaScreenwriterEngine:
    engine = PolyaScreenwriterEngine.__new__(PolyaScreenwriterEngine)
    engine.base_url = "http://llm.test/v1"
    engine.api_key = "test-key"
    engine.model = "geminis"
    engine._explicit_model_override = False
    engine.timeout = 5.0
    engine.batch_timeout = 0
    engine.cancel_event = None
    engine.last_call_provenance = {}
    engine.provider_name = "TestProvider"
    engine._explicit_card_credentials = False
    engine._explicit_offrouter = False
    engine._configured_base_url = engine.base_url
    engine._configured_api_key = engine.api_key
    monkeypatch.setattr(sw.httpx, "AsyncClient", _FakeClient)
    return engine


def test_explicit_card_api_key_is_preserved_and_fallback_disabled(monkeypatch):
    engine = _engine(monkeypatch)
    engine.base_url = "https://card.example/v1"
    engine.api_key = "card-secret"
    engine.model = "Mixtral"
    engine.provider_name = "NineRouter"
    engine._explicit_model_override = True
    engine._explicit_card_credentials = True
    engine._explicit_offrouter = False
    engine._configured_base_url = "https://settings.example/v1"
    engine._configured_api_key = "settings-secret"
    engine.model_fallbacks = "open1"
    engine._respect_provider_pacing = lambda *args: asyncio.sleep(0)
    _FakeClient.queue = [_FakeResp(status=200, content='{"ok":true}')]
    asyncio.run(engine._call_llm(MSG, phase="dialogue"))
    assert _FakeClient.calls == ["Mixtral"]
    assert _FakeClient.urls == ["https://card.example/v1/chat/completions"]
    assert _FakeClient.headers_seen[0]["Authorization"] == "Bearer card-secret"


def test_attempt_provenance_and_logs_are_redacted(monkeypatch, caplog):
    engine = _engine(monkeypatch)
    engine.model = "Mixtral"
    engine.provider_name = "NineRouter"
    engine._explicit_model_override = True
    engine.api_key = "bearer-secret"
    engine._explicit_card_credentials = True
    engine.base_url = "https://user:pass@llm.test/v1?token=url-secret"
    engine._respect_provider_pacing = lambda *args: asyncio.sleep(0)
    _FakeClient.queue = [_FakeResp(status=200, content='{"ok":true}')]
    prompt = "private raw prompt text"
    caplog.set_level("INFO", logger="polya.screenwriter")
    asyncio.run(engine._call_llm([{"role": "user", "content": prompt}], phase="dialogue"))
    provenance = engine.last_call_provenance
    assert provenance["model_requested"] == "Mixtral"
    assert provenance["model_resolved"] == "Mixtral"
    assert provenance["model_actual"] == "Mixtral"
    assert provenance["http_status"] == 200
    assert "user:pass" not in str(provenance)
    assert "url-secret" not in str(provenance)
    captured = caplog.text
    for secret in ("bearer-secret", "url-secret", "private raw prompt text", "Authorization", "Cookie"):
        assert secret not in captured
    assert "model_actual=Mixtral" in captured
    assert "base_url=https://llm.test/v1" in captured


def _recording_sleep(engine, sleeps: list[float]):
    async def record(seconds, deadline, phase, model):
        sleeps.append(float(seconds))

    engine._interruptible_sleep = record


MSG = [{"role": "user", "content": "hi"}]


def test_parse_provider_retry_delay(monkeypatch):
    assert sw._parse_provider_retry_delay(_FakeResp(429, "", {"retry-after": "90"})) == 90.0
    assert sw._parse_provider_retry_delay(_FakeResp(429, "reset after 120s")) == 120.0
    assert sw._parse_provider_retry_delay(_FakeResp(429, "try again in 7s")) == 7.0
    assert sw._parse_provider_retry_delay(_FakeResp(429, "busy")) is None


def test_429_body_reset_honored_without_25s_cap(monkeypatch):
    engine = _engine(monkeypatch)
    sleeps: list[float] = []
    _recording_sleep(engine, sleeps)
    _FakeClient.queue = [_FakeResp(429, "quota reset after 120s"), _FakeResp(200)]

    result = asyncio.run(engine._call_llm(MSG, phase="scene"))

    assert result == {"ok": True}
    # The old code capped this sleep at 25s and hammered the provider.
    assert any(s >= 120.0 for s in sleeps)
    model = engine.last_call_provenance["model"]
    assert sw._MODEL_COOLDOWN_UNTIL[model] - time.monotonic() >= 120.0
    assert engine.last_call_provenance["provider_cooldown_s"] >= 120.0


def test_429_retry_after_header_honored(monkeypatch):
    engine = _engine(monkeypatch)
    sleeps: list[float] = []
    _recording_sleep(engine, sleeps)
    _FakeClient.queue = [
        _FakeResp(429, "busy", {"retry-after": "90"}),
        _FakeResp(200),
    ]

    asyncio.run(engine._call_llm(MSG, phase="scene"))

    assert any(s >= 90.0 for s in sleeps)


def test_429_without_delay_uses_bounded_backoff(monkeypatch):
    engine = _engine(monkeypatch)
    sleeps: list[float] = []
    _recording_sleep(engine, sleeps)
    _FakeClient.queue = [_FakeResp(429, "rate limited"), _FakeResp(200)]

    asyncio.run(engine._call_llm(MSG, phase="scene"))

    assert any(2.0 <= s <= 4.0 for s in sleeps)


def test_min_interval_pacing_between_calls(monkeypatch):
    monkeypatch.setenv("POLYA_LLM_MIN_INTERVAL_S", "30")
    engine = _engine(monkeypatch)
    sleeps: list[float] = []
    _recording_sleep(engine, sleeps)
    _FakeClient.queue = [_FakeResp(200), _FakeResp(200)]

    async def main():
        await engine._call_llm(MSG, phase="scene")
        mark = len(sleeps)
        await engine._call_llm(MSG, phase="scene")
        return sleeps[mark:]

    second_call_sleeps = asyncio.run(main())
    assert second_call_sleeps and max(second_call_sleeps) >= 25.0


def test_cooldown_persists_into_next_call(monkeypatch):
    engine = _engine(monkeypatch)
    sleeps: list[float] = []
    _recording_sleep(engine, sleeps)
    _FakeClient.queue = [_FakeResp(429, "reset after 60s"), _FakeResp(200), _FakeResp(200)]

    async def main():
        await engine._call_llm(MSG, phase="scene")
        mark = len(sleeps)
        await engine._call_llm(MSG, phase="scene")
        return sleeps[mark:]

    second_call_sleeps = asyncio.run(main())
    # Next call waits out the remembered cooldown before firing.
    assert second_call_sleeps and max(second_call_sleeps) >= 50.0


def test_provider_pause_earns_deadline_credit(monkeypatch):
    engine = _engine(monkeypatch)  # real _interruptible_sleep
    deadline = time.monotonic() + 0.15

    asyncio.run(engine._provider_pause(0.25, deadline, "scene", "geminis"))
    # Past the raw deadline, but the pause is provider-mandated credit.
    engine._check_cancelled("scene", "geminis", deadline)

    with pytest.raises(TimeoutError):
        engine._check_cancelled("scene", "geminis", time.monotonic() - 1.0)


def _fallback_engine(monkeypatch, fallbacks="muse,open1"):
    engine = _engine(monkeypatch)
    engine._explicit_model_override = True
    engine.model = "geminis"
    engine.model_fallbacks = fallbacks
    return engine


def test_primary_success_no_fallback(monkeypatch):
    engine = _fallback_engine(monkeypatch)
    _FakeClient.queue = [_FakeResp(200)]

    asyncio.run(engine._call_llm(MSG, phase="scene"))

    assert _FakeClient.calls == ["geminis"]
    assert engine.last_call_provenance["model"] == "geminis"
    assert "fallback_from" not in engine.last_call_provenance


def test_fallback_on_404_dead_member(monkeypatch):
    engine = _fallback_engine(monkeypatch)
    _FakeClient.queue = [
        _FakeResp(404, '{"error":{"message":"No active credentials","code":"model_not_found"}}'),
        _FakeResp(200),
    ]

    result = asyncio.run(engine._call_llm(MSG, phase="scene"))

    assert result == {"ok": True}
    assert _FakeClient.calls == ["geminis", "muse"]
    assert engine.last_call_provenance["model"] == "muse"
    assert engine.last_call_provenance["fallback_from"] == "geminis"
    assert engine.last_call_provenance["candidates_tried"] == ["geminis", "muse"]


def test_long_429_rotates_without_long_sleep(monkeypatch):
    engine = _fallback_engine(monkeypatch)
    sleeps: list[float] = []
    _recording_sleep(engine, sleeps)
    _FakeClient.queue = [_FakeResp(429, "reset after 120s"), _FakeResp(200)]

    result = asyncio.run(engine._call_llm(MSG, phase="scene"))

    assert result == {"ok": True}
    assert _FakeClient.calls == ["geminis", "muse"]
    # Rotated immediately instead of idling out the 120s reset...
    assert all(s < 30.0 for s in sleeps)
    # ...but the throttled combo keeps its cooldown for later calls.
    assert sw._MODEL_COOLDOWN_UNTIL["geminis"] - time.monotonic() >= 120.0


def test_all_candidates_fail_raises_last_http(monkeypatch):
    engine = _fallback_engine(monkeypatch, fallbacks="muse")
    sleeps: list[float] = []
    _recording_sleep(engine, sleeps)
    _FakeClient.queue = [
        _FakeResp(404, "no member here"),
        _FakeResp(500, "gateway down"),
        _FakeResp(500, "gateway still down"),
    ]

    with pytest.raises(RuntimeError, match=r"HTTP 500.*model=muse"):
        asyncio.run(engine._call_llm(MSG, phase="scene"))

    assert _FakeClient.calls == ["geminis", "muse", "muse"]


def test_hot_primary_deprioritized_behind_cooled_fallback(monkeypatch):
    engine = _fallback_engine(monkeypatch, fallbacks="muse")
    sw._MODEL_COOLDOWN_UNTIL["geminis"] = time.monotonic() + 300.0
    _FakeClient.queue = [_FakeResp(200)]

    asyncio.run(engine._call_llm(MSG, phase="scene"))

    # Primary is in a long cooldown: the cooled fallback serves first.
    assert _FakeClient.calls == ["muse"]
    assert engine.last_call_provenance["fallback_from"] == "geminis"


def test_transport_timeout_rotates_immediately(monkeypatch):
    # Regression: the transport-error logger referenced the removed
    # `attempts` variable (NameError) and aborted the whole batch.
    # A full timeout also rotated too late: attempt 1 burned 600s of the
    # 900s beat_sheet batch deadline retrying the hanging combo.
    engine = _fallback_engine(monkeypatch, fallbacks="muse")
    sleeps: list[float] = []
    _recording_sleep(engine, sleeps)
    req = sw.httpx.Request("POST", "http://llm.test/v1/chat/completions")
    _FakeClient.errors = [sw.httpx.ReadTimeout("t1", request=req)]
    _FakeClient.queue = [_FakeResp(200)]

    result = asyncio.run(engine._call_llm(MSG, phase="scene"))

    assert result == {"ok": True}
    assert _FakeClient.calls == ["geminis", "muse"]


def test_transport_connect_error_rotates_immediately(monkeypatch):
    # Any transport failure falls back to the next combo at once when
    # fallbacks remain (no same-combo retry), and the failed combo
    # earns a short cooldown.
    engine = _fallback_engine(monkeypatch, fallbacks="muse")
    sleeps: list[float] = []
    _recording_sleep(engine, sleeps)
    req = sw.httpx.Request("POST", "http://llm.test/v1/chat/completions")
    _FakeClient.errors = [sw.httpx.ConnectError("refused", request=req)]
    _FakeClient.queue = [_FakeResp(200)]

    result = asyncio.run(engine._call_llm(MSG, phase="scene"))

    assert result == {"ok": True}
    assert _FakeClient.calls == ["geminis", "muse"]
    assert sw._MODEL_COOLDOWN_UNTIL["geminis"] > time.monotonic()


def test_short_429_rotates_immediately(monkeypatch):
    engine = _fallback_engine(monkeypatch, fallbacks="muse")
    sleeps: list[float] = []
    _recording_sleep(engine, sleeps)
    _FakeClient.queue = [_FakeResp(429, "rate limited"), _FakeResp(200)]

    result = asyncio.run(engine._call_llm(MSG, phase="scene"))

    assert result == {"ok": True}
    assert _FakeClient.calls == ["geminis", "muse"]
    assert sleeps == []  # rotated instead of sleeping+retrying same combo


def test_phase_attempt_timeout_caps(monkeypatch):
    engine = _fallback_engine(monkeypatch, fallbacks="")
    engine.timeout = 600.0
    _FakeClient.queue = [_FakeResp(200), _FakeResp(200)]

    async def main():
        await engine._call_llm(MSG, phase="beat_sheet")
        await engine._call_llm(MSG, phase="treatment")

    asyncio.run(main())

    assert _FakeClient.timeouts == [240.0, 600.0]


def test_model_failure_recorded_to_log_file(monkeypatch, tmp_path):
    log_file = tmp_path / "llm-model-failures.log"
    monkeypatch.setattr(sw, "_MODEL_FAILURE_LOG", log_file)
    engine = _fallback_engine(monkeypatch, fallbacks="muse")
    _FakeClient.queue = [_FakeResp(404, "no member here"), _FakeResp(200)]

    asyncio.run(engine._call_llm(MSG, phase="scene"))

    text = log_file.read_text(encoding="utf-8")
    assert "model=geminis" in text
    assert "error=http_404" in text
    assert "action=fallback:muse" in text


def test_offrouter_card_falls_back_to_configured_endpoint(monkeypatch):
    # Explicit generate-page card on a non-9Router endpoint: candidate 0
    # hits the card endpoint; on failure the next combo rotates to the
    # configured 9Router endpoint/key.
    engine = _fallback_engine(monkeypatch, fallbacks="muse")
    engine.base_url = "https://api.meta.test/v1"
    engine.api_key = "card-key"
    engine._explicit_offrouter = True
    engine._configured_base_url = "http://127.0.0.1:8080/v1"
    engine._configured_api_key = "router-key"
    _FakeClient.queue = [_FakeResp(404, "no model"), _FakeResp(200)]

    result = asyncio.run(engine._call_llm(MSG, phase="scene"))

    assert result == {"ok": True}
    assert _FakeClient.urls[0].startswith("https://api.meta.test/v1")
    assert _FakeClient.urls[1].startswith("http://127.0.0.1:8080/v1")
    assert _FakeClient.calls == ["geminis", "muse"]
    assert engine.last_call_provenance["base_url"].startswith("http://127.0.0.1:8080/v1")


def test_truncated_output_detected_and_recorded(monkeypatch, tmp_path):
    engine = _engine(monkeypatch)
    _FakeClient.queue = [_FakeResp(200, finish_reason="length")]

    asyncio.run(engine._call_llm(MSG, phase="scene"))

    assert engine.last_call_provenance["finish_reason"] == "length"
    text = (tmp_path / "llm-model-failures.log").read_text(encoding="utf-8")
    assert "error=truncated" in text


def test_scene_phase_streams_and_assembles(monkeypatch):
    engine = _engine(monkeypatch)
    heartbeats = []
    engine._genlog = lambda stage, msg, level="info": heartbeats.append((stage, msg))
    padded = json.dumps({"ok": True, "pad": "x" * 5000})
    _FakeClient.queue = [_FakeResp(200, content=padded, finish_reason="stop")]

    result = asyncio.run(engine._call_llm(MSG, phase="scene"))

    assert result == {"ok": True, "pad": "x" * 5000}
    assert engine.last_call_provenance["finish_reason"] == "stop"
    assert heartbeats and heartbeats[0][0] == "stream" and "streaming" in heartbeats[0][1]


def test_all_transport_errors_raise_runtimeerror_not_nameerror(monkeypatch):
    engine = _fallback_engine(monkeypatch, fallbacks="muse")
    sleeps: list[float] = []
    _recording_sleep(engine, sleeps)
    req = sw.httpx.Request("POST", "http://llm.test/v1/chat/completions")
    _FakeClient.errors = [sw.httpx.ReadTimeout(f"t{i}", request=req) for i in range(4)]

    with pytest.raises(RuntimeError, match=r"Screenwriter call failed.*model=muse"):
        asyncio.run(engine._call_llm(MSG, phase="scene"))

    # geminis rotates after one timeout; muse (last candidate) keeps its
    # second attempt before the final raise.
    assert _FakeClient.calls == ["geminis", "muse", "muse"]


def _explicit_engine(monkeypatch, fallbacks="muse"):
    """On-router explicit card: caller-chosen model + key, same base URL."""
    engine = _engine(monkeypatch)
    engine.model = "Mixtral"
    engine._explicit_model_override = True
    engine._explicit_route = True
    engine._explicit_card_credentials = True
    engine._explicit_offrouter = False
    engine.model_fallbacks = fallbacks
    engine._respect_provider_pacing = lambda *args: asyncio.sleep(0)
    return engine


@pytest.mark.parametrize("status", [400, 401, 403, 404])
def test_explicit_route_does_not_rotate_on_client_errors(monkeypatch, status):
    engine = _explicit_engine(monkeypatch)
    _FakeClient.queue = [_FakeResp(status, '{"error":{"message":"nope"}}'), _FakeResp(200)]

    with pytest.raises(RuntimeError, match=rf"HTTP {status}.*model=Mixtral"):
        asyncio.run(engine._call_llm(MSG, phase="treatment"))

    # Exactly one outbound call: the error surfaces, no silent rotation.
    assert _FakeClient.calls == ["Mixtral"]
    assert engine.last_call_provenance["fallback_used"] is False
    assert engine.last_call_provenance["attempts"] == 1


@pytest.mark.parametrize("status", [429, 500, 502, 503, 504])
def test_explicit_route_rotates_on_transient_http(monkeypatch, status):
    engine = _explicit_engine(monkeypatch)
    sleeps: list[float] = []
    _recording_sleep(engine, sleeps)
    _FakeClient.queue = [_FakeResp(status, "transient"), _FakeResp(200)]

    result = asyncio.run(engine._call_llm(MSG, phase="treatment"))

    assert result == {"ok": True}
    assert _FakeClient.calls == ["Mixtral", "muse"]
    assert engine.last_call_provenance["fallback_used"] is True
    assert engine.last_call_provenance["fallback_from"] == "Mixtral"
    assert engine.last_call_provenance["candidates_tried"] == ["Mixtral", "muse"]


def test_explicit_route_rotates_on_transport_timeout(monkeypatch):
    engine = _explicit_engine(monkeypatch)
    req = sw.httpx.Request("POST", "http://llm.test/v1/chat/completions")
    _FakeClient.errors = [sw.httpx.ReadTimeout("t1", request=req)]
    _FakeClient.queue = [_FakeResp(200)]

    result = asyncio.run(engine._call_llm(MSG, phase="treatment"))

    assert result == {"ok": True}
    assert _FakeClient.calls == ["Mixtral", "muse"]
    assert engine.last_call_provenance["fallback_used"] is True


def test_treatment_timeout_cap_reaches_600_not_clamped_180(monkeypatch):
    # P0-1 regression: default engine timeout is 180s, but the finite
    # treatment phase cap (600s) must be the per-attempt timeout.
    engine = _explicit_engine(monkeypatch, fallbacks="")
    engine.timeout = 180.0
    engine._explicit_timeout = False
    _FakeClient.queue = [_FakeResp(200), _FakeResp(200), _FakeResp(200)]

    async def main():
        await engine._call_llm(MSG, phase="treatment")
        await engine._call_llm(MSG, phase="beat_sheet")
        await engine._call_llm(MSG, phase="scene")

    asyncio.run(main())

    # Buffered phases pass a plain float; the streaming scene phase wraps
    # it in httpx.Timeout(timeout_s, connect=10) — normalize via .read.
    got = [t.read if hasattr(t, "read") else t for t in _FakeClient.timeouts]
    assert got == [600.0, 240.0, 300.0]


def test_explicit_constructor_timeout_overrides_phase_cap(monkeypatch):
    engine = _explicit_engine(monkeypatch, fallbacks="")
    engine.timeout = 42.0
    engine._explicit_timeout = True
    _FakeClient.queue = [_FakeResp(200)]

    asyncio.run(engine._call_llm(MSG, phase="treatment"))

    assert _FakeClient.timeouts == [42.0]


def test_explicit_route_total_transient_failure_stays_strict_no_mock(monkeypatch):
    engine = _explicit_engine(monkeypatch, fallbacks="muse")
    sleeps: list[float] = []
    _recording_sleep(engine, sleeps)
    _FakeClient.queue = [
        _FakeResp(502, "bad gateway"),
        _FakeResp(502, "bad gateway"),
        _FakeResp(502, "bad gateway"),
        _FakeResp(502, "bad gateway"),
    ]

    with pytest.raises(RuntimeError, match=r"HTTP 502.*model=muse"):
        asyncio.run(engine._call_llm(MSG, phase="treatment"))

    # Real attempts on both combos, then a hard failure — no fabricated
    # payload is ever returned under strict no-mock mode.
    assert _FakeClient.calls == ["Mixtral", "muse", "muse"]
    assert len(_FakeClient.queue) == 1  # unused tail never consumed as data
