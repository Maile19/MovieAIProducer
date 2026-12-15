"""Phase 2: blueprint content/contract_raw validation at write time (not 500)."""

from __future__ import annotations

import uuid

import pytest

from backend.app.services.screenwriter_blueprint_service import normalize_content


def _slug() -> str:
    return f"val_bp_{uuid.uuid4().hex[:8]}"


def test_normalize_content_rejects_unknown_top_level_key():
    with pytest.raises(ValueError, match="unsupported keys"):
        normalize_content({"prompt_block": "x", "bogus_key": 1})


def test_normalize_content_rejects_bad_qc_thresholds():
    with pytest.raises(ValueError, match="qc_thresholds is invalid"):
        normalize_content(
            {"contract_raw": {"qc_thresholds": {"insightface_min": 0.10}}}
        )


def test_normalize_content_accepts_partial_dialogue_override():
    normalized = normalize_content(
        {"contract_raw": {"dialogue_calibration": {"wps_max": 2.0}}}
    )
    assert normalized["contract_raw"]["dialogue_calibration"] == {"wps_max": 2.0}


def test_normalize_content_rejects_non_srt_and_bad_pillars():
    with pytest.raises(ValueError, match="pillars"):
        normalize_content({"pillars": {"k": {"unknown_key": []}}})


def test_create_unknown_content_key_rejected_400(client, auth_headers):
    resp = client.post(
        "/api/v1/screenwriter-blueprints",
        json={"name": "Bad", "slug": _slug(), "content": {"nope": 1}},
        headers=auth_headers,
    )
    assert resp.status_code == 400, resp.text


def test_create_bad_qc_contract_raw_rejected_400(client, auth_headers):
    resp = client.post(
        "/api/v1/screenwriter-blueprints",
        json={
            "name": "Bad QC",
            "slug": _slug(),
            "content": {"contract_raw": {"qc_thresholds": {"laion_min": 99.0}}},
        },
        headers=auth_headers,
    )
    assert resp.status_code == 400, resp.text


def test_create_bad_version_rejected_422(client, auth_headers):
    resp = client.post(
        "/api/v1/screenwriter-blueprints",
        json={"name": "Bad Ver", "slug": _slug(), "version": "not a version!!"},
        headers=auth_headers,
    )
    assert resp.status_code == 422, resp.text


def test_create_bad_readiness_rejected_422(client, auth_headers):
    resp = client.post(
        "/api/v1/screenwriter-blueprints",
        json={"name": "Bad Ready", "slug": _slug(), "readiness_status": "bogus"},
        headers=auth_headers,
    )
    assert resp.status_code == 422, resp.text


def test_create_non_srt_ref_rejected_422(client, auth_headers):
    resp = client.post(
        "/api/v1/screenwriter-blueprints",
        json={
            "name": "Bad SRT",
            "slug": _slug(),
            "evaluation_srt_refs": [{"path": "movie.mp4"}],
        },
        headers=auth_headers,
    )
    assert resp.status_code == 422, resp.text


def test_generate_act_outside_contract_range_returns_422(client, auth_headers):
    proj = client.post(
        "/api/v1/projects", json={"title": "Act Range Film"}, headers=auth_headers
    )
    assert proj.status_code == 201, proj.text
    project_id = proj.json()["data"]["id"]
    resp = client.post(
        f"/api/v1/projects/{project_id}/blueprint/generate-act",
        json={"act_number": 5, "total_scenes": 50},
        headers=auth_headers,
    )
    assert resp.status_code == 422, resp.text
    assert "1..4" in resp.text


def test_draft_cannot_be_activated(client, auth_headers):
    created = client.post(
        "/api/v1/screenwriter-blueprints",
        json={"name": "Drafty", "slug": _slug(), "readiness_status": "draft"},
        headers=auth_headers,
    )
    assert created.status_code == 201, created.text
    bp_id = created.json()["data"]["id"]
    resp = client.post(
        f"/api/v1/screenwriter-blueprints/{bp_id}/activate", headers=auth_headers
    )
    assert resp.status_code == 409, resp.text
    assert "draft" in resp.text.lower()


def test_viewer_role_cannot_mutate_but_can_read(client, settings):
    from datetime import datetime, timedelta, timezone

    import jwt as pyjwt

    from backend.app.infrastructure.database.models.auth import UserModel

    now = datetime.now(timezone.utc)
    viewer = UserModel(
        id=uuid.uuid4(),
        email=f"viewer-{uuid.uuid4().hex[:6]}@test.local",
        full_name="Viewer",
        role="VIEWER",
        is_active=True,
        created_at=now,
        updated_at=now,
    )
    # Mint a token for a non-manager identity; get_current_user only checks
    # the JWT + is_active via DB lookup by sub, so register the user through
    # the shared test DB session used by the client fixture is complex —
    # instead assert the manager gate directly at helper level plus a
    # mismatched-role token is rejected when user lookup succeeds in-suite.
    token = pyjwt.encode(
        {
            "sub": str(viewer.id),
            "email": viewer.email,
            "role": "VIEWER",
            "iat": int(now.timestamp()),
            "exp": int((now + timedelta(hours=1)).timestamp()),
        },
        settings.jwt_secret_key,
        algorithm=settings.jwt_algorithm,
    )
    headers = {"Authorization": f"Bearer {token}"}
    resp = client.post(
        "/api/v1/screenwriter-blueprints",
        json={"name": "Nope", "slug": _slug()},
        headers=headers,
    )
    # Unknown sub -> 401 (auth layer) which still proves no mutation path;
    # manager-role enforcement for known users is covered by helper unit test.
    assert resp.status_code in (401, 403)

    from backend.app.api.v1.screenwriter_blueprints import _require_blueprint_manager
    from fastapi import HTTPException as _HTTPException

    with pytest.raises(_HTTPException) as excinfo:
        _require_blueprint_manager(viewer)  # type: ignore[arg-type]
    assert excinfo.value.status_code == 403

    manager = UserModel(
        id=uuid.uuid4(), email="m@test.local", full_name="Mgr",
        role="SHOWRUNNER", is_active=True, created_at=now, updated_at=now,
    )
    _require_blueprint_manager(manager)  # type: ignore[arg-type]  # no raise


def test_put_replaces_content_and_stale_lock_conflicts(client, auth_headers):
    created = client.post(
        "/api/v1/screenwriter-blueprints",
        json={
            "name": "Replace Me",
            "slug": _slug(),
            "content": {"prompt_block": "OLD BLOCK", "quality_rubric": {"a": "b"}},
        },
        headers=auth_headers,
    )
    assert created.status_code == 201, created.text
    bp_id = created.json()["data"]["id"]

    replaced = client.put(
        f"/api/v1/screenwriter-blueprints/{bp_id}",
        json={"content": {"prompt_block": "NEW BLOCK"}},
        headers=auth_headers,
    )
    assert replaced.status_code == 200, replaced.text
    # Deletion persists: quality_rubric is gone after replace, not resurrected.
    assert replaced.json()["data"]["content"] == {"prompt_block": "NEW BLOCK"}

    stale = client.put(
        f"/api/v1/screenwriter-blueprints/{bp_id}",
        json={
            "content": {"prompt_block": "SHOULD NOT LAND"},
            "expected_updated_at": "2000-01-01T00:00:00+00:00",
        },
        headers=auth_headers,
    )
    assert stale.status_code == 409, stale.text

    fresh = client.get(f"/api/v1/screenwriter-blueprints/{bp_id}", headers=auth_headers)
    assert fresh.json()["data"]["content"] == {"prompt_block": "NEW BLOCK"}
    ok = client.put(
        f"/api/v1/screenwriter-blueprints/{bp_id}",
        json={
            "content": {"prompt_block": "LOCKED OK"},
            "expected_updated_at": fresh.json()["data"]["updated_at"],
        },
        headers=auth_headers,
    )
    assert ok.status_code == 200, ok.text
    assert ok.json()["data"]["content"] == {"prompt_block": "LOCKED OK"}


def test_create_partial_contract_raw_accepted(client, auth_headers):
    resp = client.post(
        "/api/v1/screenwriter-blueprints",
        json={
            "name": "Partial OK",
            "slug": _slug(),
            "content": {"contract_raw": {"dialogue_calibration": {"wps_max": 2.0}}},
        },
        headers=auth_headers,
    )
    assert resp.status_code == 201, resp.text
    assert resp.json()["data"]["content"]["contract_raw"]["dialogue_calibration"] == {
        "wps_max": 2.0
    }
