"""Integration tests for PATCH /projects/{id} and GET /projects/{id}/dashboard."""

from __future__ import annotations

import uuid
from uuid import uuid4

BRIEF_16_9 = {
    "genre": "Sci-Fi",
    "sub_genre": "Dystopian",
    "emotional_arc": {"primary": "redemption"},
    "aspect_ratio": "16:9",
}


def _create_project(client, auth_headers, title="Dashboard Project") -> str:
    response = client.post(
        "/api/v1/projects", json={"title": title}, headers=auth_headers
    )
    assert response.status_code == 201, response.text
    return response.json()["data"]["id"]


def _patch(client, auth_headers, project_id, payload):
    return client.patch(
        f"/api/v1/projects/{project_id}", json=payload, headers=auth_headers
    )


def _dashboard(client, auth_headers, project_id):
    response = client.get(
        f"/api/v1/projects/{project_id}/dashboard", headers=auth_headers
    )
    assert response.status_code == 200, response.text
    return response.json()["data"]


# ---------------------------------------------------------------------------
# PATCH: set
# ---------------------------------------------------------------------------


def test_patch_sets_creative_brief(client, auth_headers):
    project_id = _create_project(client, auth_headers)
    response = _patch(client, auth_headers, project_id, {"creative_brief": BRIEF_16_9})
    assert response.status_code == 200, response.text

    dashboard = _dashboard(client, auth_headers, project_id)
    assert dashboard["creative_brief"]["genre"] == "Sci-Fi"
    assert dashboard["creative_brief"]["aspect_ratio"] == "16:9"
    assert dashboard["aspect_ratio"] == "16:9"


def test_patch_replaces_existing_brief(client, auth_headers):
    project_id = _create_project(client, auth_headers)
    _patch(client, auth_headers, project_id, {"creative_brief": BRIEF_16_9})

    replacement = {**BRIEF_16_9, "genre": "Noir", "sub_genre": "Neo-Noir"}
    response = _patch(client, auth_headers, project_id, {"creative_brief": replacement})
    assert response.status_code == 200, response.text

    dashboard = _dashboard(client, auth_headers, project_id)
    assert dashboard["creative_brief"]["genre"] == "Noir"
    assert dashboard["creative_brief"]["sub_genre"] == "Neo-Noir"


# ---------------------------------------------------------------------------
# PATCH: aspect ratio alone / together with the brief
# ---------------------------------------------------------------------------


def test_patch_allows_ratio_change_without_brief(client, auth_headers):
    project_id = _create_project(client, auth_headers)
    response = _patch(client, auth_headers, project_id, {"aspect_ratio": "9:16"})
    assert response.status_code == 200, response.text
    assert _dashboard(client, auth_headers, project_id)["aspect_ratio"] == "9:16"


def test_patch_changes_ratio_and_brief_consistently(client, auth_headers):
    project_id = _create_project(client, auth_headers)
    response = _patch(
        client,
        auth_headers,
        project_id,
        {"aspect_ratio": "9:16", "creative_brief": {**BRIEF_16_9, "aspect_ratio": "9:16"}},
    )
    assert response.status_code == 200, response.text

    dashboard = _dashboard(client, auth_headers, project_id)
    assert dashboard["aspect_ratio"] == "9:16"
    assert dashboard["creative_brief"]["aspect_ratio"] == "9:16"


def test_patch_rejects_ratio_change_while_brief_mismatches(client, auth_headers):
    project_id = _create_project(client, auth_headers)
    _patch(client, auth_headers, project_id, {"creative_brief": BRIEF_16_9})

    response = _patch(client, auth_headers, project_id, {"aspect_ratio": "9:16"})
    assert response.status_code == 422, response.text
    assert response.json()["error"]["code"] == "CREATIVE_BRIEF_ASPECT_MISMATCH"

    # unchanged
    dashboard = _dashboard(client, auth_headers, project_id)
    assert dashboard["aspect_ratio"] == "16:9"


def test_patch_rejects_contradictory_brief_and_ratio(client, auth_headers):
    project_id = _create_project(client, auth_headers)
    response = _patch(
        client,
        auth_headers,
        project_id,
        {"aspect_ratio": "9:16", "creative_brief": BRIEF_16_9},
    )
    assert response.status_code == 422, response.text
    assert response.json()["error"]["code"] == "CREATIVE_BRIEF_ASPECT_MISMATCH"


# ---------------------------------------------------------------------------
# PATCH: clear
# ---------------------------------------------------------------------------


def test_patch_clears_brief_with_null(client, auth_headers):
    project_id = _create_project(client, auth_headers)
    _patch(client, auth_headers, project_id, {"creative_brief": BRIEF_16_9})

    response = _patch(client, auth_headers, project_id, {"creative_brief": None})
    assert response.status_code == 200, response.text

    dashboard = _dashboard(client, auth_headers, project_id)
    assert dashboard["creative_brief"] is None
    assert dashboard["aspect_ratio"] == "16:9"


def test_patch_clears_brief_and_changes_ratio_together(client, auth_headers):
    project_id = _create_project(client, auth_headers)
    _patch(client, auth_headers, project_id, {"creative_brief": BRIEF_16_9})

    response = _patch(
        client, auth_headers, project_id, {"creative_brief": None, "aspect_ratio": "1:1"}
    )
    assert response.status_code == 200, response.text

    dashboard = _dashboard(client, auth_headers, project_id)
    assert dashboard["creative_brief"] is None
    assert dashboard["aspect_ratio"] == "1:1"


# ---------------------------------------------------------------------------
# PATCH: validation errors
# ---------------------------------------------------------------------------


def test_patch_rejects_empty_payload(client, auth_headers):
    project_id = _create_project(client, auth_headers)
    response = _patch(client, auth_headers, project_id, {})
    assert response.status_code == 422, response.text


def test_patch_rejects_invalid_aspect_ratio(client, auth_headers):
    project_id = _create_project(client, auth_headers)
    response = _patch(client, auth_headers, project_id, {"aspect_ratio": "3:2"})
    assert response.status_code == 422, response.text


def test_patch_unknown_project_returns_404(client, auth_headers):
    response = _patch(client, auth_headers, str(uuid4()), {"creative_brief": BRIEF_16_9})
    assert response.status_code == 404, response.text


def test_dashboard_unknown_project_returns_404(client, auth_headers):
    response = client.get(
        f"/api/v1/projects/{uuid4()}/dashboard", headers=auth_headers
    )
    assert response.status_code == 404, response.text


def test_patch_requires_authentication(client, auth_headers):
    project_id = _create_project(client, auth_headers, "Authz Project")
    client.cookies.clear()
    response = client.patch(
        f"/api/v1/projects/{project_id}", json={"creative_brief": BRIEF_16_9}
    )
    assert response.status_code == 401, response.text


# ---------------------------------------------------------------------------
# GET dashboard
# ---------------------------------------------------------------------------


def test_dashboard_reports_zeroed_metrics_for_new_project(client, auth_headers):
    project_id = _create_project(client, auth_headers)
    dashboard = _dashboard(client, auth_headers, project_id)

    assert dashboard["title"] == "Dashboard Project"
    assert dashboard["status"]
    assert dashboard["operational_stage"] == 1
    assert dashboard["creative_brief"] is None
    assert dashboard["metrics"]["scenes"]["total"] == 0
    assert dashboard["metrics"]["characters"]["total"] == 0
    assert dashboard["metrics"]["jobs"]["total"] == 0
    assert dashboard["metrics"]["stages"]["approved"] == 0
    assert dashboard["completion"]["overall_percent"] == 0.0
    assert dashboard["completion"]["stages_tracked"] == 0
    assert dashboard["completion"]["stage_gates"] == 0.0
    assert dashboard["generated_at"]


def test_dashboard_requires_authentication(client):
    client.cookies.clear()
    response = client.get(f"/api/v1/projects/{uuid4()}/dashboard")
    assert response.status_code == 401, response.text
