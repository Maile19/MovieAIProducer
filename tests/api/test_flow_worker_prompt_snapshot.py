import hashlib
import json

import pytest

from backend.workers.flow_image_worker import _execution_prompt_from_job


class Job(dict):
    pass


def _envelope(prompt: str) -> dict:
    snapshot = {
        "final_prompt": prompt,
        "final_prompt_sha256": hashlib.sha256(prompt.encode("utf-8")).hexdigest(),
        "negative_prompt": "avoid artifacts",
        "seed": 12,
        "aspect_ratio": "16:9",
        "anchor_refs": ["/refs/hero.png"],
        "anchor_status": "present",
        "compiler_version": "flow-image-v2",
    }
    digest = hashlib.sha256(
        json.dumps(snapshot, sort_keys=True, separators=(",", ":")).encode("utf-8")
    ).hexdigest()
    snapshot["snapshot_hash"] = digest
    return snapshot


def _job(prompt: str) -> Job:
    snap = _envelope(prompt)
    return Job(
        prompt=prompt, prompt_snapshot=snap,
        prompt_snapshot_hash=snap["snapshot_hash"],
        final_prompt_sha256=snap["final_prompt_sha256"],
        negative_prompt_snapshot=snap["negative_prompt"],
        seed=snap["seed"], aspect_ratio=snap["aspect_ratio"],
        anchor_refs_json=snap["anchor_refs"],
        anchor_status_json=snap["anchor_status"],
        compiler_version=snap["compiler_version"],
    )


def test_snapshot_job_verifies_full_envelope_and_returns_exact_prompt():
    prompt = "Canonical compiled prompt\nwith lines"
    assert _execution_prompt_from_job(_job(prompt)) == prompt


def test_prompt_or_snapshot_hash_mismatch_fails_closed():
    job = _job("Canonical")
    job["prompt"] = "tampered"
    with pytest.raises(ValueError, match="Prompt hash"):
        _execution_prompt_from_job(job)

    job = _job("Canonical")
    job["prompt_snapshot_hash"] = "bad"
    with pytest.raises(ValueError, match="snapshot"):
        _execution_prompt_from_job(job)


@pytest.mark.parametrize(("row_key", "snapshot_key", "bad_value"), [
    ("negative_prompt_snapshot", "negative_prompt", "changed negative"),
    ("seed", "seed", 99),
    ("aspect_ratio", "aspect_ratio", "9:16"),
    ("anchor_refs_json", "anchor_refs", ["/refs/other.png"]),
    ("anchor_status_json", "anchor_status", {"status": "anchor_degraded"}),
    ("compiler_version", "compiler_version", "other-version"),
])
def test_execution_field_mismatch_fails_closed(row_key, snapshot_key, bad_value):
    job = _job("Canonical")
    job[row_key] = bad_value
    with pytest.raises(ValueError, match="differs|snapshot"):
        _execution_prompt_from_job(job)


def test_snapshot_hash_is_verified_even_when_prompt_matches():
    job = _job("Canonical")
    job["prompt_snapshot"]["seed"] = 13
    with pytest.raises(ValueError, match="snapshot"):
        _execution_prompt_from_job(job)


def test_legacy_job_uses_stored_prompt():
    assert _execution_prompt_from_job(Job(prompt="legacy unchanged")) == "legacy unchanged"


def test_malformed_snapshot_json_and_none_prompt_fail_closed_as_deterministic():
    from backend.workers import flow_image_worker as fiw

    bad_json_job = _job("Canonical")
    bad_json_job["prompt_snapshot"] = "{invalid-json"
    with pytest.raises(ValueError, match="Prompt snapshot is invalid JSON") as exc_info:
        _execution_prompt_from_job(bad_json_job)
    code, status_code, flags = fiw._classify_attempt_error(exc_info.value, str(exc_info.value))
    assert code == "SNAPSHOT_MISMATCH"
    assert status_code == 400
    assert flags.get("is_prompt_rejected") is True

    none_prompt_job = _job("Canonical")
    none_prompt_job["prompt"] = None
    with pytest.raises(ValueError, match="Stored prompt differs from snapshot final_prompt") as exc_info2:
        _execution_prompt_from_job(none_prompt_job)
    code2, status_code2, flags2 = fiw._classify_attempt_error(exc_info2.value, str(exc_info2.value))
    assert code2 == "SNAPSHOT_MISMATCH"
    assert status_code2 == 400
    assert flags2.get("is_prompt_rejected") is True


def test_snapshot_mismatch_never_penalizes_or_fails_over_five_accounts(tmp_path):
    import sqlite3
    from datetime import datetime, timezone
    from backend.workers import flow_image_worker as fiw

    db_path = tmp_path / "five_acc_snapshot.db"
    conn = sqlite3.connect(str(db_path))
    conn.row_factory = sqlite3.Row
    conn.execute(
        """
        CREATE TABLE flow_accounts (
            id INTEGER PRIMARY KEY,
            label TEXT,
            status TEXT,
            cooldown_until TEXT,
            consecutive_failures INTEGER DEFAULT 0,
            last_error TEXT,
            last_used_at TEXT,
            updated_at TEXT
        )
        """
    )
    conn.execute(
        """
        CREATE TABLE flow_image_jobs (
            id TEXT PRIMARY KEY,
            status TEXT,
            retry_count INTEGER DEFAULT 0,
            max_retries INTEGER DEFAULT 4,
            preferred_account_id INTEGER,
            error_message TEXT,
            debug_screenshot_url TEXT,
            completed_at TEXT,
            failed_account_ids TEXT DEFAULT '[]'
        )
        """
    )
    now_iso = datetime.now(timezone.utc).isoformat()
    for acc_id in range(1, 6):
        conn.execute(
            "INSERT INTO flow_accounts (id, label, status, consecutive_failures, updated_at) VALUES (?, ?, 'active', 0, ?)",
            (acc_id, f"Akun Pro {acc_id}", now_iso),
        )
    conn.execute(
        "INSERT INTO flow_image_jobs (id, status, retry_count, max_retries, failed_account_ids) VALUES ('j-snap-1', 'processing', 0, 4, '[]')"
    )
    conn.commit()

    err_msg = "Stored prompt differs from snapshot final_prompt"
    code, http_status, flags = fiw._classify_attempt_error(ValueError(err_msg), err_msg)
    assert code == "SNAPSHOT_MISMATCH"
    assert http_status == 400
    assert flags == {"is_prompt_rejected": True}

    outcome = fiw.handle_job_failure_and_failover(conn, "j-snap-1", 1, err_msg, **flags)
    assert outcome == "failed"

    job = conn.execute("SELECT status, retry_count, error_message, failed_account_ids FROM flow_image_jobs WHERE id = 'j-snap-1'").fetchone()
    assert job["status"] == "failed"
    assert job["retry_count"] == 0
    assert "PROMPT_REJECTED" in job["error_message"]
    assert "Stored prompt differs from snapshot final_prompt" in job["error_message"]
    assert job["failed_account_ids"] in ("[]", None)

    accounts = conn.execute("SELECT id, status, consecutive_failures, cooldown_until, last_error FROM flow_accounts ORDER BY id").fetchall()
    assert len(accounts) == 5
    for acc in accounts:
        assert acc["status"] == "active"
        assert acc["consecutive_failures"] == 0
        assert acc["cooldown_until"] is None
        assert acc["last_error"] is None
    conn.close()
