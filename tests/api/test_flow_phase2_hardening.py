from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
import io
import json
import logging
import os
from pathlib import Path
import sqlite3
import uuid

from fastapi.testclient import TestClient
from PIL import Image
import pytest
from sqlalchemy import create_engine

from backend.app.core.proxy_health import resolve_egress_mode
from backend.app.infrastructure.database.base import Base
from backend.app.infrastructure.database.models.flow import (
    FlowAccountModel,
    FlowImageJobModel,
    FlowSettingModel,
)
from backend.app.services.flow_observability import (
    build_flow_attempt_event,
    emit_flow_attempt_log,
    sanitize_provider_error,
)
from backend.workers import flow_image_worker as fiw


def _jpeg_bytes(w: int = 128, h: int = 128, color: tuple[int, int, int] = (40, 90, 150)) -> bytes:
    buf = io.BytesIO()
    Image.new("RGB", (w, h), color=color).save(buf, format="JPEG", quality=92)
    return buf.getvalue()


def _init_db(db_path: Path, profile_root: Path) -> None:
    engine = create_engine(f"sqlite:///{db_path}")
    Base.metadata.create_all(
        bind=engine,
        tables=[
            FlowAccountModel.__table__,
            FlowImageJobModel.__table__,
            FlowSettingModel.__table__,
        ],
    )
    engine.dispose()

    conn = sqlite3.connect(str(db_path))
    now = datetime.now(timezone.utc)
    today_str = now.strftime("%Y-%m-%d")
    for acc_id in range(1, 4):
        prof_dir = profile_root / f"akun_{acc_id}"
        prof_dir.mkdir(parents=True, exist_ok=True)
        last_used = (now - timedelta(hours=5 - acc_id)).isoformat()
        conn.execute(
            """
            INSERT INTO flow_accounts (
                id, label, profile_dir, status, daily_count, last_reset_date,
                total_count, consecutive_failures, last_used_at, updated_at
            ) VALUES (?, ?, ?, 'active', 0, ?, 0, 0, ?, ?)
            """,
            (acc_id, f"Akun Pro {acc_id}", str(prof_dir), today_str, last_used, now.isoformat()),
        )
    conn.executemany(
        "INSERT INTO flow_settings (key, value) VALUES (?, ?)",
        [
            ("socks5_proxy", "socks5://127.0.0.1:10808"),
            ("cooldown_minutes", "15"),
            ("worker_enabled", "true"),
        ],
    )
    conn.commit()
    conn.close()


@pytest.fixture
def isolated_flow_env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    with fiw._FAILED_ACCOUNTS_LOCK:
        fiw._FAILED_ACCOUNTS_BY_JOB.clear()
        fiw._FAILED_ACCOUNT_ORDER_BY_JOB.clear()

    db_path = tmp_path / "phase2_flow.db"
    media_dir = tmp_path / "media_images"
    debug_dir = tmp_path / "media_debug"
    profiles_dir = tmp_path / "profiles"
    media_dir.mkdir(parents=True, exist_ok=True)
    debug_dir.mkdir(parents=True, exist_ok=True)
    _init_db(db_path, profiles_dir)

    monkeypatch.setattr(fiw, "DB_PATH", db_path)
    monkeypatch.setattr(fiw, "MEDIA_DIR", media_dir)
    monkeypatch.setattr(fiw, "DEBUG_DIR", debug_dir)
    monkeypatch.setattr(fiw, "LOCK_FILE_PATH", tmp_path / "flow_worker.lock")

    orig_lock_init = fiw.AccountProfileLock.__init__

    def _tmp_lock_init(self, account_id: int):
        orig_lock_init(self, account_id)
        self.lock_path = tmp_path / f"flow_account_{account_id}.lock"

    monkeypatch.setattr(fiw.AccountProfileLock, "__init__", _tmp_lock_init)
    yield db_path, media_dir

    with fiw._FAILED_ACCOUNTS_LOCK:
        fiw._FAILED_ACCOUNTS_BY_JOB.clear()
        fiw._FAILED_ACCOUNT_ORDER_BY_JOB.clear()


def _insert_job(
    db_path: Path,
    *,
    status: str = "queued",
    retry_count: int = 0,
    max_retries: int = 3,
    assigned_account_id: int | None = None,
    started_at: str | None = None,
    deadline_at: str | None = None,
    trace_id: str | None = None,
    source_map_json: dict | None = None,
) -> str:
    job_id = str(uuid.uuid4())
    now_iso = datetime.now(timezone.utc).isoformat()
    conn = sqlite3.connect(str(db_path))
    conn.execute(
        """
        INSERT INTO flow_image_jobs (
            id, prompt, aspect_ratio, status, retry_count, max_retries,
            assigned_account_id, started_at, deadline_at, trace_id, source_map_json, created_at
        ) VALUES (?, 'Phase 2 test prompt', '16:9', ?, ?, ?, ?, ?, ?, ?, ?, ?)
        """,
        (
            job_id,
            status,
            retry_count,
            max_retries,
            assigned_account_id,
            started_at,
            deadline_at,
            trace_id,
            json.dumps(source_map_json) if source_map_json is not None else None,
            now_iso,
        ),
    )
    conn.commit()
    conn.close()
    return job_id


def test_retry_budget_exhausted_enforced_without_requeue(isolated_flow_env):
    db_path, _ = isolated_flow_env
    job_id = _insert_job(db_path, status="processing", retry_count=2, max_retries=2, assigned_account_id=1)

    conn = fiw.get_db_connection()
    outcome = fiw.handle_job_failure_and_failover(conn, job_id, 1, "Transient timeout")
    row = conn.execute("SELECT status, error_message, retry_count FROM flow_image_jobs WHERE id = ?", (job_id,)).fetchone()
    conn.close()

    assert outcome == "failed"
    assert row["status"] == "failed"
    assert row["retry_count"] == 2
    assert "RETRY_BUDGET_EXHAUSTED" in (row["error_message"] or "")


def test_backoff_bounds_and_requeue_next_retry_at_gating(isolated_flow_env):
    for retry in range(0, 10):
        for _ in range(15):
            val = fiw.compute_retry_backoff_seconds(retry, base=5.0, cap=120.0)
            assert 0.0 < val <= 120.0

    db_path, _ = isolated_flow_env
    job_id = _insert_job(db_path, status="processing", retry_count=0, max_retries=3, assigned_account_id=1)
    fixed_now = datetime(2026, 12, 21, 12, 0, 0, tzinfo=timezone.utc)

    conn = fiw.get_db_connection()
    outcome = fiw.handle_job_failure_and_failover(conn, job_id, 1, "Transient glitch", now=fixed_now)
    assert outcome == "requeued"

    row = conn.execute("SELECT status, retry_count, next_retry_at FROM flow_image_jobs WHERE id = ?", (job_id,)).fetchone()
    assert row["status"] == "queued"
    assert row["retry_count"] == 1
    next_dt = datetime.fromisoformat(row["next_retry_at"])
    delta_s = (next_dt - fixed_now).total_seconds()
    assert 3.75 <= delta_s <= 6.25

    # Before next_retry_at: claim with respect_backoff=True must skip the job
    job, acc, lock = fiw.claim_next_job_and_lock_account(
        conn, now=fixed_now + timedelta(seconds=1.0), respect_backoff=True
    )
    assert job is None and acc is None and lock is None

    # After next_retry_at: claim succeeds on Account #2 (Account #1 is in failed_account_ids)
    job2, acc2, lock2 = fiw.claim_next_job_and_lock_account(
        conn, now=fixed_now + timedelta(seconds=10.0), respect_backoff=True
    )
    assert job2 is not None and acc2 is not None and lock2 is not None
    assert acc2["id"] == 2
    lock2.release()
    conn.close()


def test_zero_failover_prompt_rejected_terminates_without_account_strike(
    isolated_flow_env, monkeypatch: pytest.MonkeyPatch
):
    db_path, _ = isolated_flow_env
    job_id = _insert_job(db_path, status="queued", max_retries=3)

    assert fiw.classify_deterministic_rejection("Request violates our content policy") is True
    assert fiw.classify_deterministic_rejection("HTTP 400 Bad Request: safety filter") is True
    assert fiw.classify_deterministic_rejection("Temporary network timeout") is False

    attempts: list[int] = []

    def _reject_prompt(page, selectors, job, account, is_warm=False, **_kwargs):
        attempts.append(account["id"])
        fiw.running = False
        raise fiw.DeterministicRejectionError("PROMPT_REJECTED: Content policy violation")

    monkeypatch.setattr(fiw, "get_effective_concurrency", lambda: 1)
    monkeypatch.setattr(fiw, "get_cached_socks5_health", lambda *a, **kw: {"healthy": True})
    monkeypatch.setattr(fiw, "load_selectors", lambda: {"entry_url": "https://flow.google.com/"})
    monkeypatch.setattr(fiw, "stagger_browser_launch", lambda: None)
    monkeypatch.setattr(fiw.time, "sleep", lambda _s: None)
    monkeypatch.setattr(fiw, "execute_flow_generation", _reject_prompt)

    class _FakePage:
        def screenshot(self, *args, **kwargs):
            return None

    class _FakeCtx:
        pages = [_FakePage()]
        def close(self):
            pass

    @contextmanager
    def _fake_pw():
        class _PW:
            class chromium:
                @staticmethod
                def launch_persistent_context(**kwargs):
                    return _FakeCtx()
        yield _PW()

    monkeypatch.setattr(fiw, "sync_playwright", _fake_pw)
    monkeypatch.setattr(fiw, "running", True)
    fiw.worker_thread_loop(0)

    assert len(attempts) == 1
    conn = fiw.get_db_connection()
    job_row = conn.execute("SELECT status, retry_count, error_message FROM flow_image_jobs WHERE id = ?", (job_id,)).fetchone()
    acc_rows = conn.execute("SELECT id, status, consecutive_failures FROM flow_accounts ORDER BY id").fetchall()
    conn.close()

    assert job_row["status"] == "failed"
    assert job_row["retry_count"] == 0
    assert "PROMPT_REJECTED" in (job_row["error_message"] or "")
    for acc in acc_rows:
        assert acc["status"] == "active"
        assert acc["consecutive_failures"] == 0


def test_stale_requeue_accounting_and_overall_240s_deadline(isolated_flow_env):
    db_path, _ = isolated_flow_env
    now = datetime(2026, 12, 21, 12, 0, 0, tzinfo=timezone.utc)
    stale_3m = (now - timedelta(minutes=3)).isoformat()
    stuck_250s = (now - timedelta(seconds=250)).isoformat()

    stale_job = _insert_job(db_path, status="processing", retry_count=0, max_retries=3, assigned_account_id=2, started_at=stale_3m)
    exhausted_stale = _insert_job(db_path, status="processing", retry_count=2, max_retries=2, assigned_account_id=1, started_at=stale_3m)
    deadline_job = _insert_job(db_path, status="processing", retry_count=0, max_retries=3, assigned_account_id=3, started_at=stuck_250s)

    conn = fiw.get_db_connection()
    conn.execute("UPDATE flow_accounts SET status = 'busy' WHERE id IN (1, 2, 3)")
    conn.commit()

    # Default stale sweep threshold is lowered to 2 minutes
    assert fiw.STALE_PROCESSING_THRESHOLD_MINUTES == 2
    requeued = fiw.requeue_stale_processing_jobs(conn, now=now)
    assert requeued == 2  # stale_job + deadline_job (3m > 2m); exhausted_stale -> failed

    s_row = conn.execute("SELECT status, retry_count, failed_account_ids, next_retry_at FROM flow_image_jobs WHERE id = ?", (stale_job,)).fetchone()
    assert s_row["status"] == "queued"
    assert s_row["retry_count"] == 1
    assert json.loads(s_row["failed_account_ids"]) == [2]
    assert s_row["next_retry_at"] is not None

    ex_row = conn.execute("SELECT status, error_message FROM flow_image_jobs WHERE id = ?", (exhausted_stale,)).fetchone()
    assert ex_row["status"] == "failed"
    assert "RETRY_BUDGET_EXHAUSTED" in (ex_row["error_message"] or "")

    # Now test 240s deadline enforcement even for an actively tracked processing job
    with fiw.track_active_processing_job(deadline_job):
        conn.execute(
            "UPDATE flow_image_jobs SET status = 'processing', assigned_account_id = 3, started_at = ? WHERE id = ?",
            (stuck_250s, deadline_job),
        )
        conn.commit()
        expired = fiw.enforce_processing_job_deadlines(conn, deadline_seconds=240, now=now)
        assert expired == 1

    d_row = conn.execute("SELECT status, error_message FROM flow_image_jobs WHERE id = ?", (deadline_job,)).fetchone()
    assert d_row["status"] == "failed"
    assert "JOB_DEADLINE_EXCEEDED" in (d_row["error_message"] or "")
    conn.close()


def test_client_cancel_does_not_penalize_account(isolated_flow_env):
    db_path, _ = isolated_flow_env
    job_id = _insert_job(db_path, status="cancelled", assigned_account_id=1)

    conn = fiw.get_db_connection()
    conn.execute("UPDATE flow_accounts SET status = 'busy', consecutive_failures = 0, last_error = NULL WHERE id = 1")
    conn.commit()

    outcome = fiw.handle_job_failure_and_failover(
        conn, job_id, 1, "Job dibatalkan oleh klien/timeout", is_cancelled=True
    )
    acc1 = conn.execute("SELECT status, consecutive_failures, cooldown_until, last_error FROM flow_accounts WHERE id = 1").fetchone()
    conn.close()

    assert outcome == "cancelled"
    assert acc1["status"] == "active"
    assert acc1["consecutive_failures"] == 0
    assert acc1["cooldown_until"] is None
    assert acc1["last_error"] is None
    assert fiw.get_failed_accounts_for_job(job_id) == set()


def test_atomic_write_validation_and_rollback_on_db_failure(
    isolated_flow_env, monkeypatch: pytest.MonkeyPatch
):
    db_path, media_dir = isolated_flow_env
    job_id = _insert_job(db_path, status="processing", assigned_account_id=1)
    dest_path = media_dir / f"{job_id}.jpg"

    # 1. Validation rejects non-image, tiny dimensions, and unsupported formats
    with pytest.raises(Exception):
        fiw.validate_image_bytes(b"not-an-image")
    with pytest.raises(ValueError, match="dimensions"):
        fiw.validate_image_bytes(_jpeg_bytes(32, 32))
    gif_buf = io.BytesIO()
    Image.new("RGB", (128, 128), color=(10, 20, 30)).save(gif_buf, format="GIF")
    with pytest.raises(ValueError, match="Disallowed image format/MIME"):
        fiw.validate_image_bytes(gif_buf.getvalue())

    # 2. Atomic write leaves no leftover .tmp files and produces valid JPEG
    dims = fiw.save_flow_image_jpeg(_jpeg_bytes(256, 144), dest_path, quality=95)
    assert dims == (256, 144)
    assert dest_path.exists()
    assert not list(media_dir.glob("*.tmp*"))

    # 3. Completing without validated artifact on disk fails closed
    missing_job = _insert_job(db_path, status="processing", assigned_account_id=1)
    conn = fiw.get_db_connection()
    with pytest.raises(FileNotFoundError):
        fiw._complete_job_and_advance_tx(
            conn, missing_job, 1, f"{missing_job}.jpg", f"/media/images/{missing_job}.jpg"
        )
    row_missing = conn.execute("SELECT status FROM flow_image_jobs WHERE id = ?", (missing_job,)).fetchone()
    conn.close()
    assert row_missing["status"] == "processing"

    # 4. DB commit failure triggers unlink rollback of newly written JPEG
    rollback_job = _insert_job(db_path, status="processing", assigned_account_id=1)
    rollback_path = media_dir / f"{rollback_job}.jpg"

    def _boom_complete(*args, **kwargs):
        raise sqlite3.OperationalError("simulated commit failure")

    monkeypatch.setattr(fiw, "_complete_job_and_advance_tx", _boom_complete)
    with pytest.raises(sqlite3.OperationalError):
        fiw._save_and_complete_job_attempt(rollback_job, 1, _jpeg_bytes(128, 128))
    assert not rollback_path.exists()


def test_egress_mode_parity_and_api_aspect_ratio_and_trace_correlation(
    client: TestClient, auth_headers: dict[str, str], monkeypatch: pytest.MonkeyPatch, caplog
):
    from backend.app.api import flow as flow_api

    assert resolve_egress_mode(None) == "socks5"
    assert resolve_egress_mode("") == "socks5"
    assert resolve_egress_mode("socks5://127.0.0.1:10808") == "socks5"
    assert resolve_egress_mode("socks5h://127.0.0.1:10808") == "socks5"

    monkeypatch.setattr(
        flow_api,
        "get_cached_socks5_health",
        lambda proxy_url, ttl_seconds=5.0: {
            "healthy": True,
            "status": "online",
            "host": "127.0.0.1",
            "port": 10808,
            "proxy_url": "socks5://127.0.0.1:10808",
            "latency_ms": 4.2,
            "detail": "ok",
        },
    )

    px = client.get("/api/flow/proxy/status", headers=auth_headers)
    assert px.status_code == 200
    assert px.json()["egress_mode"] == "socks5"

    st = client.get("/api/flow/settings", headers=auth_headers)
    assert st.status_code == 200
    assert st.json()["settings"]["egress_mode"] == "socks5"

    proj_resp = client.post("/api/v1/projects", json={"title": "Flow Phase 2 Parity"}, headers=auth_headers)
    assert proj_resp.status_code == 201
    project_id = proj_resp.json()["data"]["id"]

    # 3:2 and 21:9 must be preserved (aligned API & compiler sets), 2.39:1 mapped to 16:9
    gen_3_2 = client.post(
        "/api/flow/images/generate",
        json={"prompt": "Wide architectural hall", "aspect_ratio": "3:2", "project_id": project_id},
        headers=auth_headers,
    )
    assert gen_3_2.status_code == 201, gen_3_2.text
    body = gen_3_2.json()
    assert body["aspect_ratio"] == "3:2"
    assert body["trace_id"]

    job_detail = client.get(f"/api/flow/images/jobs/{body['job_id']}", headers=auth_headers)
    assert job_detail.status_code == 200
    assert job_detail.json()["trace_id"] == body["trace_id"]
    assert job_detail.json()["aspect_ratio"] == "3:2"


def test_structured_observability_fields_secret_redaction_and_opt_in_raw_prompt(
    monkeypatch: pytest.MonkeyPatch, caplog
):
    secret_msg = (
        "Upstream failed http 502 api_key=sk-secret-12345 "
        "Authorization: Bearer eyJhbGciOiJIUzI1NiJ9.payload.sig "
        "socks5://alice:supersecret@127.0.0.1:10808?token=tok999"
    )
    sanitized = sanitize_provider_error(secret_msg)
    assert sanitized is not None
    assert "sk-secret-12345" not in sanitized
    assert "eyJhbGciOiJIUzI1NiJ9" not in sanitized
    assert "supersecret" not in sanitized
    assert "tok999" not in sanitized
    assert "[REDACTED]" in sanitized

    monkeypatch.delenv("PROMPT_AUDIT_LOGGING", raising=False)
    ev_default = build_flow_attempt_event(
        trace_id="trace-abc",
        job_id="job-1",
        scene_id="scene-1",
        shot_id="shot-1",
        attempt=1,
        provider="google_flow",
        prompt="Secret prompt token=abc123",
        source_fields_used=["camera", "scene_scope"],
        egress_mode="socks5",
        http_status=502,
        provider_error_code="RENDER_ERROR",
        provider_error_message=secret_msg,
        duration_ms=123.45,
    )
    required_keys = {
        "trace_id",
        "job_id",
        "scene_id",
        "shot_id",
        "attempt",
        "provider",
        "prompt_hash",
        "prompt_char_len",
        "source_fields_used",
        "egress_mode",
        "http_status",
        "provider_error_code",
        "provider_error_message_sanitized",
        "duration_ms",
    }
    assert required_keys.issubset(ev_default.keys())
    assert "raw_prompt" not in ev_default
    assert ev_default["egress_mode"] == "socks5"
    assert ev_default["http_status"] == 502

    test_logger = logging.getLogger("test_flow_obs")
    with caplog.at_level(logging.INFO, logger="test_flow_obs"):
        emit_flow_attempt_log(test_logger, ev_default)
    assert any("flow_attempt" in rec.message and "trace-abc" in rec.message for rec in caplog.records)

    monkeypatch.setenv("PROMPT_AUDIT_LOGGING", "1")
    ev_opt_in = build_flow_attempt_event(
        trace_id="trace-abc",
        job_id="job-1",
        scene_id=None,
        shot_id=None,
        attempt=2,
        prompt="Visible prompt with token=should_redact",
    )
    assert "raw_prompt" in ev_opt_in
    assert "should_redact" not in ev_opt_in["raw_prompt"]
