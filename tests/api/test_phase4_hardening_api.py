"""Phase 4 API hardening edges for /transpile time-coded mode."""

from unittest.mock import AsyncMock, patch

from fastapi.testclient import TestClient

from backend.app.domain.director_rag import DirectorRAGClient
from backend.app.services.screenwriter_rag import ScreenwriterRAGClient


def _mock_rag():
    return (
        patch.object(DirectorRAGClient, "retrieve", new=AsyncMock(return_value={"shots": []})),
        patch.object(
            ScreenwriterRAGClient, "retrieve_scene_craft",
            new=AsyncMock(return_value={"writing_directives": {}, "items": [], "style_family": "photorealistic"}),
        ),
    )


def _project_scene(client, auth_headers, title, duration=10.0):
    project_id = client.post(
        "/api/v1/projects", json={"title": title}, headers=auth_headers
    ).json()["data"]["id"]
    scene_id = client.post(
        f"/api/v1/projects/{project_id}/scenes",
        json={
            "act_number": 1, "scene_number": 1, "slugline": "EXT. HARBOR - NIGHT",
            "narrative_goal": "Ren crosses the catwalk.", "duration_target": duration,
        },
        headers=auth_headers,
    ).json()["data"]["id"]
    return project_id, scene_id


def test_transpile_explicit_malformed_segments_rejected_422(client: TestClient, auth_headers):
    project_id, scene_id = _project_scene(client, auth_headers, "Phase4 Reject Film")
    p_dir, p_sw = _mock_rag()
    with p_dir, p_sw:
        resp = client.post(
            "/api/v1/transpile",
            json={
                "provider_target": "veo", "project_id": project_id, "scene_id": scene_id,
                "compile_mode": "timecoded", "duration_seconds": 10.0,
                "time_segments": [
                    {"start_sec": 0, "end_sec": 3, "action": "a"},
                    {"start_sec": 5, "end_sec": 10, "action": "b"},
                ],
            },
            headers=auth_headers,
        )
    assert resp.status_code == 422, resp.text


def test_transpile_cumulative_duration_follows_shot_sum_not_scene_target(
    client: TestClient, auth_headers
):
    project_id, scene_id = _project_scene(client, auth_headers, "Phase4 Sum Film", duration=10.0)
    for number in (1, 2):
        client.post(
            f"/api/v1/scenes/{scene_id}/shots",
            json={"shot_number": number, "duration_seconds": 3.0, "prompt_override": f"beat {number}"},
            headers=auth_headers,
        )
    p_dir, p_sw = _mock_rag()
    with p_dir, p_sw:
        resp = client.post(
            "/api/v1/transpile",
            json={
                "provider_target": "veo", "project_id": project_id, "scene_id": scene_id,
                "compile_mode": "timecoded",
            },
            headers=auth_headers,
        )
    assert resp.status_code == 200, resp.text
    data = resp.json()["data"]
    assert data["metadata"]["engine_params"]["duration_seconds"] == 6.0
    assert "[00:03.0-00:06.0]" in data["positive_prompt"]
    assert data["metadata"]["segment_count"] == 2
