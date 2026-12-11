"""Phase 1: time_segments persistence in fg_bg_layers + transpile wiring."""

from unittest.mock import AsyncMock, patch

from fastapi.testclient import TestClient

from backend.app.domain.director_rag import DirectorRAGClient
from backend.app.services.screenwriter_rag import ScreenwriterRAGClient

SEGS_10 = [
    {
        "start_sec": 0,
        "end_sec": 3,
        "action": "enters frame",
        "camera_code": "#Cam 18",
        "lens_code": "#Lens 04",
        "speed_code": "#Speed 05",
        "camera_motion": "slow dolly push",
    },
    {"start_sec": 3, "end_sec": 10, "action": "crosses to rail"},
]


def _project_scene(client, auth_headers, title):
    project_id = client.post(
        "/api/v1/projects", json={"title": title}, headers=auth_headers
    ).json()["data"]["id"]
    scene_id = client.post(
        f"/api/v1/projects/{project_id}/scenes",
        json={
            "act_number": 1,
            "scene_number": 1,
            "slugline": "EXT. HARBOR - NIGHT",
            "narrative_goal": "Ren crosses the wet catwalk.",
            "duration_target": 10.0,
        },
        headers=auth_headers,
    ).json()["data"]["id"]
    return project_id, scene_id


def test_shot_create_persists_time_segments_with_camera_lock(client: TestClient, auth_headers):
    _, scene_id = _project_scene(client, auth_headers, "TimeSeg Create Film")
    resp = client.post(
        f"/api/v1/scenes/{scene_id}/shots",
        json={
            "shot_number": 1,
            "duration_seconds": 10.0,
            "camera_code": "#Cam 07",
            "lens_code": "#Lens 02",
            "time_segments": SEGS_10,
        },
        headers=auth_headers,
    )
    assert resp.status_code == 201, resp.text
    data = resp.json()["data"]
    segs = data["time_segments"]
    assert [(s["start_sec"], s["end_sec"]) for s in segs] == [(0.0, 3.0), (3.0, 10.0)]
    # Standard shot: angle/lens override stripped, motion/speed kept.
    assert segs[0].get("camera_code") is None
    assert segs[0].get("lens_code") is None
    assert segs[0]["speed_code"] == "#Speed 05"
    assert segs[0]["camera_motion"] == "slow dolly push"
    assert data["is_oner"] is False
    # Persisted inside fg_bg_layers, not a new column.
    assert data["fg_bg_layers"]["time_segments"][0]["action"] == "enters frame"


def test_shot_create_oner_keeps_segment_camera(client: TestClient, auth_headers):
    _, scene_id = _project_scene(client, auth_headers, "TimeSeg Oner Film")
    resp = client.post(
        f"/api/v1/scenes/{scene_id}/shots",
        json={
            "shot_number": 1,
            "duration_seconds": 10.0,
            "camera_code": "#Cam 07",
            "lens_code": "#Lens 02",
            "is_oner": True,
            "time_segments": SEGS_10,
        },
        headers=auth_headers,
    )
    assert resp.status_code == 201, resp.text
    data = resp.json()["data"]
    assert data["is_oner"] is True
    assert data["time_segments"][0]["camera_code"] == "#Cam 18"
    assert data["time_segments"][0]["lens_code"] == "#Lens 04"


def test_shot_create_rejects_noncontiguous_segments(client: TestClient, auth_headers):
    _, scene_id = _project_scene(client, auth_headers, "TimeSeg Reject Film")
    bad = [
        {"start_sec": 0, "end_sec": 3, "action": "a"},
        {"start_sec": 4, "end_sec": 10, "action": "b"},
    ]
    resp = client.post(
        f"/api/v1/scenes/{scene_id}/shots",
        json={"shot_number": 1, "duration_seconds": 10.0, "time_segments": bad},
        headers=auth_headers,
    )
    assert resp.status_code in (400, 422)
    listed = client.get(f"/api/v1/scenes/{scene_id}/shots", headers=auth_headers)
    assert listed.json()["data"] == []


def test_shot_update_replaces_time_segments(client: TestClient, auth_headers):
    _, scene_id = _project_scene(client, auth_headers, "TimeSeg Update Film")
    shot_id = client.post(
        f"/api/v1/scenes/{scene_id}/shots",
        json={"shot_number": 1, "duration_seconds": 10.0, "time_segments": SEGS_10},
        headers=auth_headers,
    ).json()["data"]["id"]

    resp = client.put(
        f"/api/v1/shots/{shot_id}",
        json={
            "duration_seconds": 5.0,
            "time_segments": [
                {"start_sec": 0, "end_sec": 2, "action": "enter"},
                {"start_sec": 2, "end_sec": 5, "action": "stop"},
            ],
        },
        headers=auth_headers,
    )
    assert resp.status_code == 200, resp.text
    data = resp.json()["data"]
    assert [(s["start_sec"], s["end_sec"]) for s in data["time_segments"]] == [(0.0, 2.0), (2.0, 5.0)]


def _mock_rag():
    mock_dir = {"director_context": "", "grammars": [], "shots": []}
    mock_sw = {"writing_directives": {}, "items": [], "style_family": "photorealistic"}
    return (
        patch.object(DirectorRAGClient, "retrieve", new=AsyncMock(return_value=mock_dir)),
        patch.object(
            ScreenwriterRAGClient, "retrieve_scene_craft", new=AsyncMock(return_value=mock_sw)
        ),
    )


def test_transpile_timecoded_scene_level_is_cumulative(client: TestClient, auth_headers):
    project_id, scene_id = _project_scene(client, auth_headers, "TimeSeg Transpile Film")
    # Shot 1: 5s stored segments 0-2, 2-5. Shot 2: 5s without stored segments.
    client.post(
        f"/api/v1/scenes/{scene_id}/shots",
        json={
            "shot_number": 1,
            "duration_seconds": 5.0,
            "camera_code": "#Cam 07",
            "time_segments": [
                {"start_sec": 0, "end_sec": 2, "action": "enter"},
                {"start_sec": 2, "end_sec": 5, "action": "advance"},
            ],
        },
        headers=auth_headers,
    )
    client.post(
        f"/api/v1/scenes/{scene_id}/shots",
        json={
            "shot_number": 2,
            "duration_seconds": 5.0,
            "camera_code": "#Cam 02",
            "prompt_override": "reaction hold",
        },
        headers=auth_headers,
    )

    p_dir, p_sw = _mock_rag()
    with p_dir, p_sw:
        resp = client.post(
            "/api/v1/transpile",
            json={
                "provider_target": "veo",
                "project_id": project_id,
                "scene_id": scene_id,
                "compile_mode": "timecoded",
            },
            headers=auth_headers,
        )
    assert resp.status_code == 200, resp.text
    data = resp.json()["data"]
    assert data["metadata"]["compile_mode"] == "timecoded"
    assert data["metadata"]["engine_params"]["duration_seconds"] == 10.0
    # Shot-relative storage, scene-cumulative render: shot 2 starts at 00:05.
    assert "[00:00.0-00:02.0]" in data["positive_prompt"]
    assert "[00:05.0-00:10.0]" in data["positive_prompt"]
    assert "reaction hold" in data["positive_prompt"]
    assert data["metadata"]["segment_count"] == 3


def test_transpile_default_single_block_ignores_stored_segments(client: TestClient, auth_headers):
    project_id, scene_id = _project_scene(client, auth_headers, "TimeSeg Default Film")
    client.post(
        f"/api/v1/scenes/{scene_id}/shots",
        json={"shot_number": 1, "duration_seconds": 10.0, "time_segments": SEGS_10},
        headers=auth_headers,
    )
    p_dir, p_sw = _mock_rag()
    with p_dir, p_sw:
        resp = client.post(
            "/api/v1/transpile",
            json={"provider_target": "veo", "project_id": project_id, "scene_id": scene_id},
            headers=auth_headers,
        )
    assert resp.status_code == 200, resp.text
    data = resp.json()["data"]
    assert data["metadata"]["compile_mode"] == "single_block"
    assert "[00:" not in data["positive_prompt"]


def test_transpile_explicit_duration_and_shot(client: TestClient, auth_headers):
    project_id, scene_id = _project_scene(client, auth_headers, "TimeSeg Shot Film")
    shot_id = client.post(
        f"/api/v1/scenes/{scene_id}/shots",
        json={"shot_number": 1, "duration_seconds": 5.0},
        headers=auth_headers,
    ).json()["data"]["id"]
    p_dir, p_sw = _mock_rag()
    with p_dir, p_sw:
        resp = client.post(
            "/api/v1/transpile",
            json={
                "provider_target": "veo",
                "project_id": project_id,
                "scene_id": scene_id,
                "shot_id": shot_id,
                "duration_seconds": 5.0,
            },
            headers=auth_headers,
        )
    assert resp.status_code == 200, resp.text
    assert resp.json()["data"]["metadata"]["engine_params"]["duration_seconds"] == 5.0
