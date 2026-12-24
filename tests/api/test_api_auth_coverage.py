"""Comprehensive authentication and authorization coverage tests for Phase 1 security hardening.

Verifies all 57 endpoints across the 10 hardened API modules:
- providers.py
- render_settings.py
- render_jobs.py
- export.py
- continuous_chains.py
- video_portals.py
- isolated_training.py
- training.py
- qc.py
- transpile.py

Also verifies legitimate public endpoints remain accessible and no raw credentials leak.
"""

from datetime import datetime, timedelta, timezone
import uuid

from fastapi.testclient import TestClient
import jwt
import pytest
from sqlalchemy import create_engine, select, text
from sqlalchemy.orm import Session

from backend.app.core.config import Settings
from backend.app.infrastructure.database.models.auth import UserModel
from backend.app.infrastructure.database.models.project import ProjectModel
from backend.app.infrastructure.database.models.story import SceneModel, ShotModel
from backend.app.services.provider_vault import save_provider_credential


@pytest.fixture
def non_manager_headers(settings: Settings) -> dict[str, str]:
    """Create a VIEWER user (non-manager role) and return Bearer auth headers."""
    engine = create_engine(f"sqlite:///{settings.database_path}")
    now = datetime.now(timezone.utc)
    with Session(engine) as session:
        user = session.execute(
            select(UserModel).where(UserModel.email == "viewer@gmail.com")
        ).scalar_one_or_none()
        if not user:
            user = UserModel(
                id=uuid.uuid4(),
                email="viewer@gmail.com",
                full_name="Viewer User",
                avatar_url="https://producer.apologets.com/viewer.png",
                role="VIEWER",
                is_active=True,
                created_at=now,
                updated_at=now,
            )
            session.add(user)
            session.commit()
            session.refresh(user)
        user_id = user.id
        email = user.email
        role = user.role
    engine.dispose()

    payload = {
        "sub": str(user_id),
        "email": email,
        "role": role,
        "iat": int(now.timestamp()),
        "exp": int((now + timedelta(hours=2)).timestamp()),
    }
    token = jwt.encode(payload, settings.jwt_secret_key, algorithm=settings.jwt_algorithm)
    return {"Authorization": f"Bearer {token}"}


@pytest.fixture
def owned_project_bundle(
    client: TestClient,
    auth_headers: dict[str, str],
    test_user: UserModel,
    settings: Settings,
) -> dict[str, str]:
    """Create a project owned by test_user with a scene, shot, and continuous chain."""
    resp = client.post(
        "/api/v1/projects",
        json={
            "title": f"Auth Coverage Project {uuid.uuid4().hex[:8]}",
            "aspect_ratio": "16:9",
            "target_style_code": "#Style 01",
        },
        headers=auth_headers,
    )
    assert resp.status_code == 201, resp.text
    project_id = resp.json()["data"]["id"]

    engine = create_engine(f"sqlite:///{settings.database_path}")
    scene_id = uuid.uuid4()
    shot_id = uuid.uuid4()
    chain_id = f"chain_{uuid.uuid4().hex[:10]}"
    now = datetime.now(timezone.utc)
    with Session(engine) as session:
        scene = SceneModel(
            id=scene_id,
            project_id=uuid.UUID(project_id),
            act_number=1,
            scene_number=1,
            slugline="INT. LAB - NIGHT",
            narrative_goal="Verify auth isolation",
            duration_target=5.0,
            scene_metadata={},
            created_at=now,
        )
        session.add(scene)
        session.flush()
        shot = ShotModel(
            id=shot_id,
            scene_id=scene_id,
            shot_number=1,
            camera_code="#Cam 01",
            lens_code="#Lens 01",
            comp_code="#Comp 01",
            light_code="#Light 01",
            created_at=now,
        )
        session.add(shot)
        session.execute(
            text(
                "INSERT INTO continuous_chains (chain_id, project_id, total_segments, status) "
                "VALUES (:cid, :pid, 1, 'PENDING')"
            ),
            {"cid": chain_id, "pid": project_id},
        )
        session.commit()
    engine.dispose()

    return {
        "project_id": project_id,
        "scene_id": str(scene_id),
        "shot_id": str(shot_id),
        "chain_id": chain_id,
    }


# ---------------------------------------------------------------------------
# 1. Exhaustive unauthenticated -> 401 check across all 57 target endpoints
# ---------------------------------------------------------------------------
@pytest.mark.parametrize(
    "method,path_template,kwargs",
    [
        # providers.py (2)
        ("GET", "/api/v1/settings/providers", {}),
        ("PUT", "/api/v1/settings/providers/veo", {"json": {"api_key": "secret"}}),
        # render_settings.py (4)
        ("PUT", "/api/v1/projects/{project_id}/render-provider", {"json": {"activeProviderId": "google_flow", "applyToAllScenes": True, "configs": {}}}),
        ("GET", "/api/v1/projects/{project_id}/render-provider", {}),
        ("POST", "/api/v1/projects/{project_id}/render-provider/test-key", {"json": {"providerId": "muse_image", "baseUrl": "https://example.com", "apiKey": "k"}}),
        ("POST", "/api/v1/projects/{project_id}/render-provider/generate", {"json": {"prompt": "test"}}),
        # video_portals.py (3)
        ("GET", "/api/v1/projects/{project_id}/video-portals", {}),
        ("POST", "/api/v1/projects/{project_id}/video-portals", {"json": {"name": "P1", "url": "https://example.com"}}),
        ("DELETE", "/api/v1/projects/{project_id}/video-portals/portal-1", {}),
        # render_jobs.py (4)
        ("POST", "/api/v1/projects/{project_id}/scenes/{scene_id}/render-video", {"json": {"provider_key": "veo", "prompt": "test"}}),
        ("GET", "/api/v1/projects/{project_id}/scenes/{scene_id}/video-status", {}),
        ("GET", "/api/v1/projects/{project_id}/scenes/{scene_id}/audio/stream", {}),
        ("GET", "/api/v1/projects/{project_id}/scenes/{scene_id}/video/stream", {}),
        # export.py (8)
        ("GET", "/api/v1/projects/{project_id}/export", {}),
        ("POST", "/api/v1/projects/{project_id}/export/blueprint-pipeline", {"json": {"payload": {}, "variant": "full_package"}}),
        ("GET", "/api/v1/projects/{project_id}/canon-drift", {}),
        ("POST", "/api/v1/projects/{project_id}/sanitize-canon", {}),
        ("GET", "/api/v1/projects/{project_id}/export-full-movie/readiness", {}),
        ("POST", "/api/v1/projects/{project_id}/export-full-movie", {}),
        ("GET", "/api/v1/projects/{project_id}/export-full-movie/status", {}),
        ("GET", "/api/v1/projects/{project_id}/export-full-movie/download", {}),
        # continuous_chains.py (10)
        ("POST", "/api/v1/chains/compile", {"json": {"project_id": "{project_id}", "placement": "PRE_SCENE_1", "total_segments": 1}}),
        ("GET", "/api/v1/chains/strategy-status", {}),
        ("GET", "/api/v1/chains/{chain_id}", {}),
        ("GET", "/api/v1/workers", {}),
        ("POST", "/api/v1/workers/upsert", {"json": {"worker_id": "w1", "provider": "google_flow"}}),
        ("POST", "/api/v1/workers/recover-leases", {}),
        ("POST", "/api/v1/chains/{chain_id}/run", {}),
        ("POST", "/api/v1/chains/{chain_id}/segments/0/upload-override", {"files": {"file": ("clip.mp4", b"00", "video/mp4")}}),
        ("POST", "/api/v1/chains/{chain_id}/stitch", {}),
        ("GET", "/api/v1/chains/{chain_id}/segments/0/start-frame", {}),
        # isolated_training.py (14)
        ("GET", "/api/v1/isolated-training/styles", {}),
        ("GET", "/api/v1/isolated-training/style_01/datasets", {}),
        ("GET", "/api/v1/isolated-training/style_01/queue", {}),
        ("GET", "/api/v1/isolated-training/style_01/usage", {}),
        ("PUT", "/api/v1/isolated-training/style_01/usage", {"json": {"enabled": True}}),
        ("POST", "/api/v1/isolated-training/style_01/urls", {"json": {"url": "https://youtube.com/watch?v=dQw4w9WgXcQ"}}),
        ("POST", "/api/v1/isolated-training/style_01/files", {"files": {"file": ("ref.txt", b"hello", "text/plain")}}),
        ("POST", "/api/v1/isolated-training/style_01/notes", {"json": {"title": "Note", "content": "Body"}}),
        ("PUT", "/api/v1/isolated-training/style_01/notes/1", {"json": {"title": "Note", "content": "Body"}}),
        ("DELETE", "/api/v1/isolated-training/style_01/urls/1", {}),
        ("DELETE", "/api/v1/isolated-training/style_01/files/1", {}),
        ("DELETE", "/api/v1/isolated-training/style_01/notes/1", {}),
        ("DELETE", "/api/v1/isolated-training/style_01/items/url/1", {}),
        ("POST", "/api/v1/isolated-training/style_01/train", {"json": {"force": False}}),
        # training.py (6)
        ("GET", "/api/v1/training/status", {}),
        ("GET", "/api/v1/training/genres", {}),
        ("GET", "/api/v1/training/jobs", {}),
        ("POST", "/api/v1/training/jobs", {"json": {"url": "https://youtube.com/watch?v=dQw4w9WgXcQ", "genre": "drama"}}),
        ("DELETE", "/api/v1/training/jobs/job-1", {}),
        ("POST", "/api/v1/training/jobs/job-1/retry", {"json": {"force": False}}),
        # qc.py (4)
        ("POST", "/api/v1/projects/{project_id}/continuity-audit", {}),
        ("POST", "/api/v1/qc/audit-scene/{scene_id}", {}),
        ("GET", "/api/v1/projects/{project_id}/qc/summary", {}),
        ("POST", "/api/v1/qc/evaluate", {"json": {"project_id": "{project_id}", "face_similarity": 0.9}}),
        # transpile.py (2)
        ("POST", "/api/v1/flow/dry-run", {"json": {"raw_prompt": "hero stands", "project": {"project_id": "{project_id}"}}}),
        ("POST", "/api/v1/transpile", {"json": {"project_id": "{project_id}"}}),
    ],
)
def test_unauthenticated_requests_rejected_401(
    client: TestClient,
    owned_project_bundle: dict[str, str],
    method: str,
    path_template: str,
    kwargs: dict,
):
    client.cookies.clear()
    path = path_template.format(**owned_project_bundle)
    req_kwargs = dict(kwargs)
    if "json" in req_kwargs and isinstance(req_kwargs["json"], dict):
        body = {}
        for k, v in req_kwargs["json"].items():
            if isinstance(v, str) and "{project_id}" in v:
                body[k] = v.format(**owned_project_bundle)
            elif isinstance(v, dict):
                body[k] = {
                    ik: (iv.format(**owned_project_bundle) if isinstance(iv, str) and "{project_id}" in iv else iv)
                    for ik, iv in v.items()
                }
            else:
                body[k] = v
        req_kwargs["json"] = body

    resp = client.request(method, path, **req_kwargs)
    assert resp.status_code == 401, f"{method} {path} returned {resp.status_code}: {resp.text}"


# ---------------------------------------------------------------------------
# 2. Cross-user project access isolation (negative authorization)
# ---------------------------------------------------------------------------
@pytest.mark.parametrize(
    "method,path_template,kwargs",
    [
        ("GET", "/api/v1/projects/{project_id}/render-provider", {}),
        ("PUT", "/api/v1/projects/{project_id}/render-provider", {"json": {"activeProviderId": "google_flow", "applyToAllScenes": True, "configs": {}}}),
        ("POST", "/api/v1/projects/{project_id}/render-provider/test-key", {"json": {"providerId": "muse_image", "baseUrl": "https://example.com", "apiKey": "k"}}),
        ("POST", "/api/v1/projects/{project_id}/render-provider/generate", {"json": {"prompt": "test"}}),
        ("GET", "/api/v1/projects/{project_id}/video-portals", {}),
        ("POST", "/api/v1/projects/{project_id}/video-portals", {"json": {"name": "P1", "url": "https://example.com"}}),
        ("DELETE", "/api/v1/projects/{project_id}/video-portals/portal-1", {}),
        ("POST", "/api/v1/projects/{project_id}/scenes/{scene_id}/render-video", {"json": {"provider_key": "veo", "prompt": "test"}}),
        ("GET", "/api/v1/projects/{project_id}/scenes/{scene_id}/video-status", {}),
        ("GET", "/api/v1/projects/{project_id}/scenes/{scene_id}/audio/stream", {}),
        ("GET", "/api/v1/projects/{project_id}/scenes/{scene_id}/video/stream", {}),
        ("GET", "/api/v1/projects/{project_id}/export", {}),
        ("POST", "/api/v1/projects/{project_id}/export/blueprint-pipeline", {"json": {"payload": {}, "variant": "full_package"}}),
        ("GET", "/api/v1/projects/{project_id}/canon-drift", {}),
        ("POST", "/api/v1/projects/{project_id}/sanitize-canon", {}),
        ("GET", "/api/v1/projects/{project_id}/export-full-movie/readiness", {}),
        ("POST", "/api/v1/projects/{project_id}/export-full-movie", {}),
        ("GET", "/api/v1/projects/{project_id}/export-full-movie/status", {}),
        ("GET", "/api/v1/projects/{project_id}/export-full-movie/download", {}),
        ("POST", "/api/v1/chains/compile", {"json": {"project_id": "{project_id}", "placement": "PRE_SCENE_1", "total_segments": 1}}),
        ("GET", "/api/v1/chains/{chain_id}", {}),
        ("POST", "/api/v1/chains/{chain_id}/run", {}),
        ("POST", "/api/v1/chains/{chain_id}/stitch", {}),
        ("GET", "/api/v1/chains/{chain_id}/segments/0/start-frame", {}),
        ("POST", "/api/v1/projects/{project_id}/continuity-audit", {}),
        ("POST", "/api/v1/qc/audit-scene/{scene_id}", {}),
        ("GET", "/api/v1/projects/{project_id}/qc/summary", {}),
        ("POST", "/api/v1/qc/evaluate", {"json": {"project_id": "{project_id}", "face_similarity": 0.9}}),
        ("POST", "/api/v1/flow/dry-run", {"json": {"raw_prompt": "hero stands", "project": {"project_id": "{project_id}"}}}),
        ("POST", "/api/v1/transpile", {"json": {"project_id": "{project_id}"}}),
    ],
)
def test_cross_user_project_access_rejected(
    client: TestClient,
    secondary_auth_headers: dict[str, str],
    owned_project_bundle: dict[str, str],
    method: str,
    path_template: str,
    kwargs: dict,
):
    client.cookies.clear()
    path = path_template.format(**owned_project_bundle)
    req_kwargs = dict(kwargs)
    if "json" in req_kwargs and isinstance(req_kwargs["json"], dict):
        body = {}
        for k, v in req_kwargs["json"].items():
            if isinstance(v, str) and "{project_id}" in v:
                body[k] = v.format(**owned_project_bundle)
            elif isinstance(v, dict):
                body[k] = {
                    ik: (iv.format(**owned_project_bundle) if isinstance(iv, str) and "{project_id}" in iv else iv)
                    for ik, iv in v.items()
                }
            else:
                body[k] = v
        req_kwargs["json"] = body

    resp = client.request(method, path, headers=secondary_auth_headers, **req_kwargs)
    assert resp.status_code in (403, 404), (
        f"Cross-user {method} {path} unexpectedly returned {resp.status_code}: {resp.text}"
    )


# ---------------------------------------------------------------------------
# 3. Manager-only role enforcement on provider/worker/training mutations
# ---------------------------------------------------------------------------
@pytest.mark.parametrize(
    "method,path,kwargs",
    [
        ("PUT", "/api/v1/settings/providers/veo", {"json": {"api_key": "secret"}}),
        ("POST", "/api/v1/workers/upsert", {"json": {"worker_id": "w1", "provider": "google_flow"}}),
        ("POST", "/api/v1/workers/recover-leases", {}),
        ("PUT", "/api/v1/isolated-training/style_01/usage", {"json": {"enabled": True}}),
        ("POST", "/api/v1/isolated-training/style_01/urls", {"json": {"url": "https://youtube.com/watch?v=dQw4w9WgXcQ"}}),
        ("POST", "/api/v1/isolated-training/style_01/files", {"files": {"file": ("ref.txt", b"hello", "text/plain")}}),
        ("POST", "/api/v1/isolated-training/style_01/notes", {"json": {"title": "Note", "content": "Body"}}),
        ("PUT", "/api/v1/isolated-training/style_01/notes/1", {"json": {"title": "Note", "content": "Body"}}),
        ("DELETE", "/api/v1/isolated-training/style_01/urls/1", {}),
        ("DELETE", "/api/v1/isolated-training/style_01/files/1", {}),
        ("DELETE", "/api/v1/isolated-training/style_01/notes/1", {}),
        ("DELETE", "/api/v1/isolated-training/style_01/items/url/1", {}),
        ("POST", "/api/v1/isolated-training/style_01/train", {"json": {"force": False}}),
        ("POST", "/api/v1/training/jobs", {"json": {"url": "https://youtube.com/watch?v=dQw4w9WgXcQ", "genre": "drama"}}),
        ("DELETE", "/api/v1/training/jobs/job-1", {}),
        ("POST", "/api/v1/training/jobs/job-1/retry", {"json": {"force": False}}),
    ],
)
def test_non_manager_role_rejected_403(
    client: TestClient,
    non_manager_headers: dict[str, str],
    method: str,
    path: str,
    kwargs: dict,
):
    client.cookies.clear()
    resp = client.request(method, path, headers=non_manager_headers, **kwargs)
    assert resp.status_code == 403, f"Non-manager {method} {path} returned {resp.status_code}: {resp.text}"


# ---------------------------------------------------------------------------
# 4. Authorized functionality & credential masking
# ---------------------------------------------------------------------------
def test_authorized_user_retains_functionality_and_no_credential_leak(
    client: TestClient,
    auth_headers: dict[str, str],
    owned_project_bundle: dict[str, str],
):
    client.cookies.clear()
    pid = owned_project_bundle["project_id"]

    raw_secret = "sk-live-supersecret-provider-key-9999"
    save_provider_credential("veo", raw_secret, None, {})

    # Providers list masks raw API key
    prov_resp = client.get("/api/v1/settings/providers", headers=auth_headers)
    assert prov_resp.status_code == 200
    assert raw_secret not in prov_resp.text

    # Project render settings masks raw API key
    put_rs = client.put(
        f"/api/v1/projects/{pid}/render-provider",
        json={
            "activeProviderId": "muse_image",
            "applyToAllScenes": True,
            "configs": {
                "muse_image": {
                    "baseUrl": "https://api.meta.ai/v1",
                    "apiKey": raw_secret,
                    "modelId": "meta-muse-v1",
                }
            },
        },
        headers=auth_headers,
    )
    assert put_rs.status_code == 200, put_rs.text

    get_rs = client.get(f"/api/v1/projects/{pid}/render-provider", headers=auth_headers)
    assert get_rs.status_code == 200
    assert raw_secret not in get_rs.text
    assert "••••" in get_rs.json()["configs"]["muse_image"]["apiKey"]

    # Authorized reads work
    assert client.get(f"/api/v1/projects/{pid}/video-portals", headers=auth_headers).status_code == 200
    assert client.get("/api/v1/isolated-training/styles", headers=auth_headers).status_code == 200
    assert client.get("/api/v1/chains/strategy-status", headers=auth_headers).status_code == 200
    assert client.get("/api/v1/workers", headers=auth_headers).status_code == 200

    dry_run = client.post(
        "/api/v1/flow/dry-run",
        json={"raw_prompt": "detective in rain", "project": {"project_id": pid}},
        headers=auth_headers,
    )
    assert dry_run.status_code == 200


# ---------------------------------------------------------------------------
# 5. Public endpoints remain accessible without auth
# ---------------------------------------------------------------------------
@pytest.mark.parametrize(
    "path",
    [
        "/health",
        "/ready",
        "/api/v1/catalog/matrix",
        "/api/v1/catalog/special-genres",
        "/api/v1/catalog/cinematic-techniques",
    ],
)
def test_legitimate_public_endpoints_accessible(client: TestClient, path: str):
    client.cookies.clear()
    resp = client.get(path)
    assert resp.status_code == 200, f"Public endpoint {path} returned {resp.status_code}: {resp.text}"
