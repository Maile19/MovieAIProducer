"""Runtime + .srt evaluation integration tests for the active Master Blueprint.

Verifies that:
* read endpoints (blueprint/status, blueprint/presets) expose the blueprint
  that is currently active in the DB instead of a stale project snapshot,
* drift between the stored snapshot and the active row is reported,
* subtitle export stamps provenance headers naming the active blueprint,
* the .srt review endpoint returns the render plus active-blueprint identity,
* recording an .srt evaluation appends/replaces refs and moves readiness.
"""

from __future__ import annotations

from datetime import datetime, timezone
import uuid

import pytest
import pytest_asyncio
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from backend.app.api.v1.audio import (
    _active_blueprint_review_block,
    get_project_subtitles,
    review_project_subtitles,
)
from backend.app.api.v1.scenes import (
    _blueprint_drift,
    _resolve_current_blueprint_contract,
    get_blueprint_master_presets,
    get_blueprint_status,
)
from backend.app.infrastructure.database import models as _models  # noqa: F401
from backend.app.infrastructure.database.base import Base
from backend.app.infrastructure.database.models.project import ProjectModel
from backend.app.services.screenwriter_blueprint_service import (
    activate_blueprint,
    create_blueprint,
    record_srt_evaluation,
    update_blueprint,
)


def _unique(prefix: str) -> str:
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


async def _active_blueprint(session, *, prompt_block: str, version: str = "2.0.0"):
    row = await create_blueprint(
        session,
        name="Runtime Active Blueprint",
        slug=_unique("runtime_bp"),
        version=version,
        content={"prompt_block": prompt_block},
        readiness_status="siap_pakai",
    )
    await session.commit()
    await activate_blueprint(session, str(row.id))
    await session.commit()
    await session.refresh(row)
    return row


async def _project(session, *, settings: dict | None = None) -> ProjectModel:
    project = ProjectModel(
        id=uuid.uuid4(),
        title="Runtime SRT Project",
        slug=_unique("runtime_srt_project"),
        settings=settings if settings is not None else {},
        created_at=datetime.now(timezone.utc),
        updated_at=datetime.now(timezone.utc),
    )
    session.add(project)
    await session.commit()
    await session.refresh(project)
    return project


class _User:
    id = uuid.uuid4()
    email = "runtime-tests@example.com"


# ---------------------------------------------------------------------------
# .srt evaluation recording
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_record_srt_evaluation_appends_replaces_and_updates_readiness(bp_session):
    row = await create_blueprint(
        bp_session,
        name="Evaluation Blueprint",
        slug=_unique("eval_bp"),
        version="1.0.0",
        content={"prompt_block": "EVAL PROMPT"},
        readiness_status="draft",
    )
    await bp_session.commit()

    updated, summary = await record_srt_evaluation(
        bp_session,
        str(row.id),
        srt_refs=[{"path": "renders/ep01_full.srt", "label": "EP01 full", "project_id": "p-1"}],
        readiness_status="siap_pakai",
        quality_evaluation={"fair_play_twist": "pass"},
        evaluated_by="reviewer@example.com",
        note="Acts 1-2 clean",
    )
    await bp_session.commit()

    assert updated.readiness_status == "siap_pakai"
    assert len(updated.evaluation_srt_refs) == 1
    first = updated.evaluation_srt_refs[0]
    assert first["path"] == "renders/ep01_full.srt"
    assert first["evaluated_by"] == "reviewer@example.com"
    assert first["evaluated_at"]
    assert updated.quality_evaluation["fair_play_twist"] == "pass"
    assert updated.quality_evaluation["srt_evaluation_count"] == 1
    assert summary["refs_appended"] == 1 and summary["refs_replaced"] == 0
    assert summary["previous_readiness_status"] == "draft"

    # Same path + project replaces instead of duplicating; a new file appends.
    updated, summary = await record_srt_evaluation(
        bp_session,
        str(row.id),
        srt_refs=[
            {"path": "renders/ep01_full.srt", "label": "EP01 full v2", "project_id": "p-1"},
            {"path": "renders/ep02_full.srt", "label": "EP02 full", "project_id": "p-2"},
        ],
        readiness_status="sempurna",
    )
    await bp_session.commit()
    paths = sorted(ref["path"] for ref in updated.evaluation_srt_refs)
    assert paths == ["renders/ep01_full.srt", "renders/ep02_full.srt"]
    labels = {ref["path"]: ref["label"] for ref in updated.evaluation_srt_refs}
    assert labels["renders/ep01_full.srt"] == "EP01 full v2"
    assert updated.readiness_status == "sempurna"
    assert summary["refs_appended"] == 1 and summary["refs_replaced"] == 1
    assert updated.quality_evaluation["srt_evaluation_count"] == 2


@pytest.mark.asyncio
async def test_record_srt_evaluation_rejects_invalid_input(bp_session):
    row = await create_blueprint(
        bp_session,
        name="Bad Eval Blueprint",
        slug=_unique("bad_eval_bp"),
        version="1.0.0",
        content={"prompt_block": "X"},
        readiness_status="draft",
    )
    await bp_session.commit()

    with pytest.raises(ValueError, match="\\.srt"):
        await record_srt_evaluation(bp_session, str(row.id), srt_refs=[{"path": "notes.txt"}])

    with pytest.raises(ValueError, match="At least one"):
        await record_srt_evaluation(bp_session, str(row.id), srt_refs=[])


@pytest.mark.asyncio
async def test_update_blueprint_can_clear_and_rewrite_refs(bp_session):
    row = await create_blueprint(
        bp_session,
        name="Editable Refs Blueprint",
        slug=_unique("editable_bp"),
        version="1.0.0",
        content={"prompt_block": "Y"},
        readiness_status="siap_pakai",
        evaluation_srt_refs=[{"path": "old/render.srt"}],
    )
    await bp_session.commit()

    row = await update_blueprint(
        bp_session,
        str(row.id),
        evaluation_srt_refs=[{"path": "new/render.srt", "label": "New"}],
        readiness_status="sempurna",
    )
    await bp_session.commit()
    assert [ref["path"] for ref in row.evaluation_srt_refs] == ["new/render.srt"]
    assert row.readiness_status == "sempurna"

    row = await update_blueprint(bp_session, str(row.id), evaluation_srt_refs=[])
    await bp_session.commit()
    assert row.evaluation_srt_refs == []


# ---------------------------------------------------------------------------
# Runtime read endpoints: active DB blueprint beats the stored snapshot
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_presets_and_status_endpoints_use_active_db_blueprint(bp_session):
    stale_snapshot = {
        "preset_id": "blueprint-stale-v1",
        "preset_version": "0.9.0",
        "blueprint_db_id": "00000000-0000-0000-0000-000000000000",
        "blueprint_slug": "stale_blueprint",
        "blueprint_manifest": {"prompt_block": "STALE SNAPSHOT PROMPT"},
    }
    project = await _project(bp_session, settings={"blueprint_contract": stale_snapshot})
    active = await _active_blueprint(bp_session, prompt_block="FRESH ACTIVE DB PROMPT", version="3.1.0")

    presets = await get_blueprint_master_presets(
        project_id=str(project.id), current_user=_User(), session=bp_session
    )
    data = presets["data"]
    assert data["contract_source"] == "db_active"
    assert data["active_blueprint"]["id"] == str(active.id)
    assert data["active_blueprint"]["version"] == "3.1.0"
    assert data["active_blueprint"]["readiness_label"] == "Siap Pakai"
    assert data["blueprint_drift"]["is_stale"] is True
    assert data["active_contract"]["blueprint_manifest"]["prompt_block"] == "FRESH ACTIVE DB PROMPT"

    status = await get_blueprint_status(
        project_id=str(project.id), current_user=_User(), session=bp_session
    )
    status_data = status["data"]
    assert status_data["contract_source"] == "db_active"
    assert status_data["active_blueprint"]["slug"] == active.slug
    assert status_data["blueprint_contract"]["blueprint_manifest"]["prompt_block"] == "FRESH ACTIVE DB PROMPT"
    # The persisted snapshot is still reported separately for audit.
    assert status_data["blueprint_contract_snapshot"] == stale_snapshot
    assert status_data["blueprint_drift"]["is_stale"] is True


@pytest.mark.asyncio
async def test_read_endpoints_degrade_to_snapshot_without_active_row(bp_session):
    snapshot = {"preset_id": "blueprint-static", "preset_version": "2.0.0"}
    project = await _project(bp_session, settings={"blueprint_contract": snapshot})

    active_db, contract = await _resolve_current_blueprint_contract(project, bp_session)
    assert active_db is None and contract is None

    presets = await get_blueprint_master_presets(
        project_id=str(project.id), current_user=_User(), session=bp_session
    )
    assert presets["data"]["contract_source"] == "snapshot"
    assert presets["data"]["active_contract"] == snapshot
    assert presets["data"]["active_blueprint"] is None
    assert presets["data"]["blueprint_drift"]["is_stale"] is False


def test_blueprint_drift_helper_matches_identity_and_version():
    active = {"id": "abc", "slug": "same", "version": "1.0.0"}
    assert _blueprint_drift(active, {"blueprint_db_id": "abc", "preset_version": "1.0.0"})["is_stale"] is False
    assert _blueprint_drift(active, {"blueprint_db_id": "abc", "preset_version": "2.0.0"})["is_stale"] is True
    assert _blueprint_drift(active, {"blueprint_db_id": "zzz", "preset_version": "1.0.0"})["is_stale"] is True
    assert _blueprint_drift(active, None)["is_stale"] is False


# ---------------------------------------------------------------------------
# .srt export + review
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_subtitle_review_reports_active_blueprint_and_refs(bp_session):
    project = await _project(bp_session)
    active = await _active_blueprint(bp_session, prompt_block="REVIEW PROMPT", version="4.2.1")
    await update_blueprint(
        bp_session,
        str(active.id),
        evaluation_srt_refs=[{"path": "evals/ep01.srt", "label": "EP01"}],
    )
    await bp_session.commit()

    block = await _active_blueprint_review_block(bp_session)
    assert block is not None and block["id"] == str(active.id)
    assert [ref["path"] for ref in block["evaluation_srt_refs"]] == ["evals/ep01.srt"]

    review = await review_project_subtitles(
        project_id=str(project.id),
        subtitle_format="srt",
        include_sfx=False,
        current_user=_User(),
        session=bp_session,
    )
    data = review["data"]
    assert data["format"] == "srt"
    assert data["active_blueprint"]["id"] == str(active.id)
    assert data["active_blueprint"]["version"] == "4.2.1"
    assert data["active_blueprint"]["readiness_label"] == "Siap Pakai"
    assert [ref["path"] for ref in data["active_blueprint"]["evaluation_srt_refs"]] == ["evals/ep01.srt"]
    assert data["cue_count"] == 0  # project has no scenes yet
    assert data["subtitle_text"] == ""
    assert "evaluation-srt" in data["review_endpoint"]


@pytest.mark.asyncio
async def test_subtitle_export_stamps_active_blueprint_headers(bp_session):
    project = await _project(bp_session)
    active = await _active_blueprint(bp_session, prompt_block="HEADER PROMPT", version="5.0.0")

    response = await get_project_subtitles(
        project_id=str(project.id),
        subtitle_format="srt",
        include_sfx=False,
        current_user=_User(),
        session=bp_session,
    )
    headers = {k.lower(): v for k, v in response.headers.items()}
    assert headers["content-disposition"].endswith('.srt"')
    assert headers["x-blueprint-id"] == str(active.id)
    assert headers["x-blueprint-slug"] == active.slug
    assert headers["x-blueprint-version"] == "5.0.0"
    assert headers["x-blueprint-readiness"] == "siap_pakai"


# ---------------------------------------------------------------------------
# HTTP-level coverage for the evaluation endpoint (shared client fixtures)
# ---------------------------------------------------------------------------


def test_api_record_srt_evaluation_updates_refs_and_readiness(client, auth_headers):
    slug = _unique("api_eval_bp")
    created = client.post(
        "/api/v1/screenwriter-blueprints",
        headers=auth_headers,
        json={
            "name": "API Evaluation Blueprint",
            "slug": slug,
            "version": "1.0.0",
            "content": {"prompt_block": "API EVAL"},
            "readiness_status": "siap_pakai",
        },
    )
    assert created.status_code == 201, created.text
    blueprint_id = created.json()["data"]["id"]

    recorded = client.post(
        f"/api/v1/screenwriter-blueprints/{blueprint_id}/evaluation-srt",
        headers=auth_headers,
        json={
            "srt_refs": [{"path": "renders/api_eval.srt", "label": "API eval"}],
            "readiness_status": "sempurna",
            "quality_evaluation": {"cold_open": "pass"},
            "note": "Reviewed via API",
        },
    )
    assert recorded.status_code == 200, recorded.text
    body = recorded.json()
    assert body["data"]["readiness_status"] == "sempurna"
    assert [ref["path"] for ref in body["data"]["evaluation_srt_refs"]] == ["renders/api_eval.srt"]
    assert body["data"]["evaluation_srt_refs"][0]["evaluated_by"]
    assert body["data"]["quality_evaluation"]["cold_open"] == "pass"
    assert body["evaluation"]["refs_appended"] == 1

    listed = client.get(
        f"/api/v1/screenwriter-blueprints/{blueprint_id}", headers=auth_headers
    )
    assert listed.status_code == 200
    assert listed.json()["data"]["readiness_label"] == "Sempurna"
    assert listed.json()["data"]["evaluation_srt_refs"][0]["path"] == "renders/api_eval.srt"

    bad_suffix = client.post(
        f"/api/v1/screenwriter-blueprints/{blueprint_id}/evaluation-srt",
        headers=auth_headers,
        json={"srt_refs": [{"path": "renders/api_eval.txt"}]},
    )
    # Phase 2: .srt suffix is validated at the request boundary (422).
    assert bad_suffix.status_code == 422

    empty_refs = client.post(
        f"/api/v1/screenwriter-blueprints/{blueprint_id}/evaluation-srt",
        headers=auth_headers,
        json={"srt_refs": [], "readiness_status": "sempurna"},
    )
    assert empty_refs.status_code == 400

    missing = client.post(
        "/api/v1/screenwriter-blueprints/does-not-exist/evaluation-srt",
        headers=auth_headers,
        json={"srt_refs": [{"path": "renders/x.srt"}]},
    )
    assert missing.status_code == 404

    # Full-suite runs share the TestClient cookie jar across tests; clear it
    # so this request is genuinely unauthenticated (isolation fix).
    client.cookies.clear()
    unauthenticated = client.post(
        f"/api/v1/screenwriter-blueprints/{blueprint_id}/evaluation-srt",
        json={"srt_refs": [{"path": "renders/x.srt"}]},
    )
    assert unauthenticated.status_code == 401

    cleanup = client.delete(
        f"/api/v1/screenwriter-blueprints/{blueprint_id}", headers=auth_headers
    )
    assert cleanup.status_code == 200


@pytest.mark.asyncio
async def test_plain_update_preserves_recorded_evaluation_metadata(bp_session):
    row = await create_blueprint(
        bp_session,
        name="Metadata Blueprint",
        slug=_unique("meta_bp"),
        version="1.0.0",
        content={"prompt_block": "Z"},
        readiness_status="draft",
    )
    await bp_session.commit()

    row, _ = await record_srt_evaluation(
        bp_session,
        str(row.id),
        srt_refs=[{"path": "renders/meta.srt", "label": "Meta EP"}],
        readiness_status="siap_pakai",
        evaluated_by="reviewer@example.com",
        note="looks good",
    )
    await bp_session.commit()
    stamped_at = row.evaluation_srt_refs[0]["evaluated_at"]

    # A UI-style PUT only carries path/label; metadata must survive.
    row = await update_blueprint(
        bp_session,
        str(row.id),
        evaluation_srt_refs=[{"path": "renders/meta.srt", "label": "Meta EP"}],
        readiness_status="sempurna",
    )
    await bp_session.commit()
    ref = row.evaluation_srt_refs[0]
    assert ref["evaluated_at"] == stamped_at
    assert ref["evaluated_by"] == "reviewer@example.com"
    assert ref["note"] == "looks good"
    assert ref["label"] == "Meta EP"
    assert row.readiness_status == "sempurna"
