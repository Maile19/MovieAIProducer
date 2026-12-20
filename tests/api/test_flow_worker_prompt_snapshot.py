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
