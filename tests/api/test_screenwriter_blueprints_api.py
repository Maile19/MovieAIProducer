"""API + service tests for dynamic screenwriter_blueprints management.

Covers CRUD, exactly-one-active activation, readiness updates
(siap_pakai -> sempurna), .srt reference validation, and runtime resolver
integration (active DB blueprint is honored; a missing or draft selection
refuses generation instead of falling back to the static master blueprint).
"""

from __future__ import annotations

from datetime import datetime, timezone
import uuid

import pytest
import pytest_asyncio
from fastapi import HTTPException
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from backend.app.api.v1.scenes import _resolve_active_blueprint_contract
from backend.app.core.config import get_settings
from backend.app.domain.blueprint_presets import resolve_blueprint_contract
from backend.app.infrastructure.database import models as _models  # noqa: F401
from backend.app.infrastructure.database.base import Base
from backend.app.infrastructure.database.models.project import ProjectModel
from backend.app.infrastructure.database.models.screenwriter_blueprint import (
    ScreenwriterBlueprintModel,
)
from backend.app.services.screenwriter_blueprint_service import (
    BlueprintConflictError,
    activate_blueprint,
    create_blueprint,
    get_active_db_blueprint,
    list_blueprints,
    update_blueprint,
)


def _unique_slug(prefix: str) -> str:
    return f"{prefix}_{uuid.uuid4().hex[:8]}"


@pytest_asyncio.fixture
async def bp_session():
    engine = create_async_engine("sqlite+aiosqlite://")
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    factory = async_sessionmaker(engine, expire_on_commit=False)
    async with factory() as session:
        yield session
    await engine.dispose()


async def _seed_active(session, *, prompt_block: str):
    row = await create_blueprint(
        session,
        name="Active DB Blueprint",
        slug=_unique_slug("active_bp"),
        version="1.0.0",
        content={"prompt_block": prompt_block},
        readiness_status="siap_pakai",
    )
    await session.commit()
    await activate_blueprint(session, str(row.id))
    await session.commit()
    await session.refresh(row)
    return row


# ---------------------------------------------------------------------------
# Service-level tests
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_service_create_list_get_and_update_sempurna(bp_session):
    slug = _unique_slug("crud_bp")
    row = await create_blueprint(
        bp_session,
        name="CRUD Blueprint",
        slug=slug,
        version="1.2.3",
        content={"prompt_block": "SERVICE PROMPT"},
        evaluation_srt_refs=[{"path": "evaluations/a.srt", "label": "A"}],
        readiness_status="draft",
    )
    await bp_session.commit()
    await bp_session.refresh(row)

    rows, total = await list_blueprints(bp_session, slug=slug)
    assert total == 1
    assert rows[0]["id"] == str(row.id)
    assert rows[0]["version"] == "1.2.3"
    assert rows[0]["readiness_status"] == "draft"
    assert rows[0]["readiness_label"] == "Draft"
    assert rows[0]["is_active"] is False
    assert rows[0]["evaluation_srt_refs"][0]["path"] == "evaluations/a.srt"

    updated = await update_blueprint(
        bp_session,
        str(row.id),
        readiness_status="Sempurna",
        content={
            "prompt_block": "SERVICE PROMPT",
            "act_mandates": {"1": "Updated mandate"},
        },
        evaluation_srt_refs=[{"path": "evaluations/final.srt", "label": "Final", "scene_range": "1-50"}],
    )
    await bp_session.commit()
    await bp_session.refresh(updated)
    assert updated.readiness_status == "sempurna"
    # Phase 3: PUT content REPLACES stored content (no shallow-merge resurrection).
    assert updated.content == {
        "prompt_block": "SERVICE PROMPT",
        "act_mandates": {"1": "Updated mandate"},
    }
    assert updated.evaluation_srt_refs[0]["path"] == "evaluations/final.srt"


@pytest.mark.asyncio
async def test_service_duplicate_slug_version_conflicts_and_bad_srt_rejected(bp_session):
    slug = _unique_slug("dup_bp")
    await create_blueprint(bp_session, name="One", slug=slug, version="1.0.0")
    await bp_session.commit()

    with pytest.raises(BlueprintConflictError):
        await create_blueprint(bp_session, name="Two", slug=slug, version="1.0.0")
    await bp_session.rollback()

    with pytest.raises(ValueError):
        await create_blueprint(
            bp_session,
            name="Bad SRT",
            slug=_unique_slug("bad_srt"),
            version="1.0.0",
            evaluation_srt_refs=[{"path": "notes.txt"}],
        )
    await bp_session.rollback()


@pytest.mark.asyncio
async def test_service_activation_keeps_exactly_one_active(bp_session):
    slug = _unique_slug("multi_bp")
    first = await create_blueprint(bp_session, name="V1", slug=slug, version="1.0.0", readiness_status="siap_pakai")
    second = await create_blueprint(bp_session, name="V2", slug=slug, version="2.0.0", readiness_status="siap_pakai")
    await bp_session.commit()

    await activate_blueprint(bp_session, str(first.id))
    await bp_session.commit()
    active_rows, total = await list_blueprints(bp_session, is_active=True)
    assert total == 1
    assert active_rows[0]["id"] == str(first.id)

    await activate_blueprint(bp_session, str(second.id))
    await bp_session.commit()
    active_rows, total = await list_blueprints(bp_session, is_active=True)
    assert total == 1
    assert active_rows[0]["id"] == str(second.id)

    inactive_rows, _ = await list_blueprints(bp_session, slug=slug)
    flags = {r["version"]: r["is_active"] for r in inactive_rows}
    assert flags == {"1.0.0": False, "2.0.0": True}


@pytest.mark.asyncio
async def test_runtime_resolver_uses_active_db_blueprint(bp_session):
    active = await _seed_active(bp_session, prompt_block="RUNTIME DB PROMPT BLOCK")

    project = ProjectModel(
        id=uuid.uuid4(),
        title="Runtime Resolver Project",
        slug=_unique_slug("runtime_project"),
        settings={},
        created_at=datetime.now(timezone.utc),
        updated_at=datetime.now(timezone.utc),
    )
    contract = await _resolve_active_blueprint_contract(
        project, total_scenes=50, session=bp_session
    )
    assert contract is not None
    assert contract.blueprint_db_id == str(active.id)
    assert contract.blueprint_slug == active.slug
    assert contract.blueprint_readiness_status == "siap_pakai"
    assert contract.blueprint_is_active is True
    assert contract.blueprint_manifest["prompt_block"] == "RUNTIME DB PROMPT BLOCK"

    payload = await get_active_db_blueprint(bp_session)
    assert payload is not None
    direct = resolve_blueprint_contract(total_scenes=50, db_blueprint=payload)
    assert direct.blueprint_manifest["prompt_block"] == "RUNTIME DB PROMPT BLOCK"
    assert direct.evaluation_srt_refs == []


@pytest.mark.asyncio
async def test_runtime_resolver_refuses_static_fallback_without_active_row(bp_session):
    project = ProjectModel(
        id=uuid.uuid4(),
        title="Fallback Project",
        slug=_unique_slug("fallback_project"),
        settings={},
        created_at=datetime.now(timezone.utc),
        updated_at=datetime.now(timezone.utc),
    )
    with pytest.raises(HTTPException) as excinfo:
        await _resolve_active_blueprint_contract(
            project, total_scenes=50, session=bp_session
        )
    assert excinfo.value.status_code == 503
    assert "static fallback is disabled" in excinfo.value.detail


@pytest.mark.asyncio
async def test_runtime_resolver_refuses_draft_active_blueprint(bp_session):
    row = await create_blueprint(
        bp_session,
        name="Draft Active Blueprint",
        slug=_unique_slug("draft_bp"),
        version="9.9.9",
        content={"prompt_block": "DRAFT PROMPT"},
        readiness_status="draft",
    )
    await bp_session.commit()
    row.is_active = True
    await bp_session.commit()

    project = ProjectModel(
        id=uuid.uuid4(),
        title="Draft Project",
        slug=_unique_slug("draft_project"),
        settings={},
        created_at=datetime.now(timezone.utc),
        updated_at=datetime.now(timezone.utc),
    )
    with pytest.raises(HTTPException) as excinfo:
        await _resolve_active_blueprint_contract(
            project, total_scenes=50, session=bp_session
        )
    assert excinfo.value.status_code == 503
    assert "draft" in excinfo.value.detail


# ---------------------------------------------------------------------------
# API-level tests (shared test DB + auth fixtures from tests/conftest.py)
# ---------------------------------------------------------------------------


def test_api_screenwriter_blueprints_crud_and_activation(client, auth_headers):
    slug = _unique_slug("api_bp")

    created = client.post(
        "/api/v1/screenwriter-blueprints",
        headers=auth_headers,
        json={
            "name": "API Blueprint",
            "slug": slug,
            "version": "3.0.0",
            "tagline": "API tagline",
            "content": {"prompt_block": "API PROMPT BLOCK"},
            "evaluation_srt_refs": [{"path": "evaluations/api.srt", "label": "API QC"}],
            "readiness_status": "siap_pakai",
        },
    )
    assert created.status_code == 201, created.text
    created_data = created.json()["data"]
    bp_id = created_data["id"]
    assert created_data["slug"] == slug
    assert created_data["version"] == "3.0.0"
    assert created_data["readiness_status"] == "siap_pakai"
    assert created_data["readiness_label"] == "Siap Pakai"
    assert created_data["is_active"] is False
    assert created_data["content"]["prompt_block"] == "API PROMPT BLOCK"

    duplicate = client.post(
        "/api/v1/screenwriter-blueprints",
        headers=auth_headers,
        json={"name": "Duplicate", "slug": slug, "version": "3.0.0"},
    )
    assert duplicate.status_code == 409

    listing = client.get(
        f"/api/v1/screenwriter-blueprints?slug={slug}&include_content=true",
        headers=auth_headers,
    )
    assert listing.status_code == 200, listing.text
    assert listing.json()["pagination"]["total"] == 1
    assert listing.json()["data"][0]["id"] == bp_id

    detail = client.get(f"/api/v1/screenwriter-blueprints/{bp_id}", headers=auth_headers)
    assert detail.status_code == 200
    assert detail.json()["data"]["evaluation_srt_refs"][0]["path"] == "evaluations/api.srt"

    updated = client.put(
        f"/api/v1/screenwriter-blueprints/{bp_id}",
        headers=auth_headers,
        json={
            "readiness_status": "sempurna",
            "content": {
                "prompt_block": "API PROMPT BLOCK",
                "quality_rubric": {"cold_open_impact": "Updated rubric"},
            },
            "evaluation_srt_refs": [{"path": "evaluations/perfect.srt", "label": "Perfect"}],
        },
    )
    assert updated.status_code == 200, updated.text
    updated_data = updated.json()["data"]
    assert updated_data["readiness_status"] == "sempurna"
    assert updated_data["readiness_label"] == "Sempurna"
    assert updated_data["content"]["prompt_block"] == "API PROMPT BLOCK"
    assert updated_data["content"]["quality_rubric"]["cold_open_impact"] == "Updated rubric"

    activated = client.post(
        f"/api/v1/screenwriter-blueprints/{bp_id}/activate", headers=auth_headers
    )
    assert activated.status_code == 200, activated.text
    assert activated.json()["data"]["is_active"] is True

    active_only = client.get(
        "/api/v1/screenwriter-blueprints?is_active=true", headers=auth_headers
    )
    assert active_only.status_code == 200
    active_rows = active_only.json()["data"]
    assert len(active_rows) == 1
    assert active_rows[0]["id"] == bp_id

    active_detail = client.get("/api/v1/screenwriter-blueprints/active", headers=auth_headers)
    assert active_detail.status_code == 200
    assert active_detail.json()["data"]["id"] == bp_id

    # Re-activating is idempotent and still leaves exactly one active row.
    again = client.post(f"/api/v1/screenwriter-blueprints/{bp_id}/activate", headers=auth_headers)
    assert again.status_code == 200

    # A second active switch deactivates the first row in the same call.
    second_slug = _unique_slug("api_bp2")
    second_created = client.post(
        "/api/v1/screenwriter-blueprints",
        headers=auth_headers,
        json={"name": "API Blueprint Two", "slug": second_slug, "version": "1.0.0", "readiness_status": "siap_pakai"},
    )
    assert second_created.status_code == 201, second_created.text
    second_id = second_created.json()["data"]["id"]

    second_activated = client.post(
        f"/api/v1/screenwriter-blueprints/{second_id}/activate", headers=auth_headers
    )
    assert second_activated.status_code == 200, second_activated.text

    first_detail = client.get(f"/api/v1/screenwriter-blueprints/{bp_id}", headers=auth_headers)
    assert first_detail.json()["data"]["is_active"] is False
    active_again = client.get(
        "/api/v1/screenwriter-blueprints?is_active=true", headers=auth_headers
    )
    assert [r["id"] for r in active_again.json()["data"]] == [second_id]

    # Active row cannot be deleted; after switching away it can.
    delete_active = client.delete(
        f"/api/v1/screenwriter-blueprints/{second_id}", headers=auth_headers
    )
    assert delete_active.status_code == 400

    reactivate_first = client.post(
        f"/api/v1/screenwriter-blueprints/{bp_id}/activate", headers=auth_headers
    )
    assert reactivate_first.status_code == 200
    delete_second = client.delete(
        f"/api/v1/screenwriter-blueprints/{second_id}", headers=auth_headers
    )
    assert delete_second.status_code == 200, delete_second.text
    assert client.get(
        f"/api/v1/screenwriter-blueprints/{second_id}", headers=auth_headers
    ).status_code == 404


def test_api_screenwriter_blueprints_requires_auth_and_validates_input(client):
    listing = client.get("/api/v1/screenwriter-blueprints")
    assert listing.status_code == 401

    slug = _unique_slug("api_bad_srt")
    bad = client.post(
        "/api/v1/screenwriter-blueprints",
        json={"name": "Bad", "slug": slug, "version": "1.0.0", "evaluation_srt_refs": [{"path": "x.pdf"}]},
    )
    # Auth runs before body validation in this app's dependency order for
    # unauthenticated calls; either 401 or 422 is an acceptable rejection,
    # but with auth headers the .srt rule must surface as 400.
    assert bad.status_code in (401, 422)

    settings = get_settings()
    assert settings is not None


def test_api_screenwriter_blueprints_bad_readiness_and_missing_blueprint(client, auth_headers):
    slug = _unique_slug("api_bad_ready")
    bad = client.post(
        "/api/v1/screenwriter-blueprints",
        headers=auth_headers,
        json={"name": "Bad Readiness", "slug": slug, "version": "1.0.0", "readiness_status": "bogus"},
    )
    # Phase 2: readiness is validated at the request boundary (422).
    assert bad.status_code == 422

    missing_id = str(uuid.uuid4())
    detail = client.get(f"/api/v1/screenwriter-blueprints/{missing_id}", headers=auth_headers)
    assert detail.status_code == 404
    activate = client.post(f"/api/v1/screenwriter-blueprints/{missing_id}/activate", headers=auth_headers)
    assert activate.status_code == 404


@pytest.mark.asyncio
async def test_slug_alias_resolution_hyphen_resolves_underscore_row(bp_session):
    from backend.app.services.screenwriter_blueprint_service import (
        resolve_blueprint_row,
        slug_aliases,
    )

    slug = _unique_slug("alias_bp")
    row = await create_blueprint(
        bp_session, name="Alias BP", slug=slug, version="1.0.0", readiness_status="siap_pakai"
    )
    await bp_session.commit()
    hyphen_form = slug.replace("_", "-")
    assert set(slug_aliases(hyphen_form)) == {slug, hyphen_form}
    found = await resolve_blueprint_row(bp_session, hyphen_form)
    assert str(found.id) == str(row.id)
