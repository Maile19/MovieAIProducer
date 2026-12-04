"""Integration tests for the Project persistence adapter.

Uses a real async SQLite database (file-backed per test) so transactions,
unique constraints and JSON round-trips are exercised for real.
"""

from __future__ import annotations

import asyncio
import uuid

import pytest
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine
from sqlalchemy.pool import StaticPool

import backend.app.infrastructure.database.models  # noqa: F401  (register all tables)

from backend.app.domain.common.exceptions import ConflictException
from backend.app.domain.project import Project, ProjectStatus
from backend.app.infrastructure.database.base import Base
from backend.app.infrastructure.database.project_repository import (
    LEGACY_STAGE_LABEL_KEY,
    SqlAlchemyProjectRepository,
    get_project_repository,
)
from backend.app.infrastructure.database.models.project import ProjectModel


pytestmark = pytest.mark.anyio


@pytest.fixture
def session_factory(tmp_path):
    """Build a fresh async SQLite database per test (project convention: anyio)."""

    async def _setup():
        engine = create_async_engine(
            f"sqlite+aiosqlite:///{tmp_path / 'projects_test.db'}",
            poolclass=StaticPool,
        )
        async with engine.begin() as conn:
            await conn.run_sync(Base.metadata.create_all)
        return engine, async_sessionmaker(engine, expire_on_commit=False)

    engine, factory = asyncio.run(_setup())
    yield factory
    asyncio.run(engine.dispose())


async def _seed(session_factory, **overrides) -> Project:
    params = {
        "title": "The Long Silence",
        "slug": "the-long-silence",
        "owner_id": uuid.UUID(int=1),
    }
    params.update(overrides)
    project = Project.create(**params)
    async with session_factory() as session:
        repo = get_project_repository(session)
        await repo.save(project)
        await session.commit()
    return project


# ---------------------------------------------------------------------------
# Round trip
# ---------------------------------------------------------------------------


async def test_save_and_get_roundtrip_preserves_state(session_factory):
    original = await _seed(
        session_factory,
        aspect_ratio="9:16",
        operational_stage=7,
        special_genre_slug="sci_fi",
        settings={"wps": 2.4, "mood": "melancholic"},
    )

    async with session_factory() as session:
        loaded = await get_project_repository(session).get_by_id(original.id)

    assert loaded is not None
    assert loaded == original
    assert loaded.status is ProjectStatus.DRAFT
    assert loaded.aspect_ratio == "9:16"
    assert loaded.operational_stage == 7
    assert loaded.special_genre_slug == "sci_fi"
    assert loaded.settings == {"wps": 2.4, "mood": "melancholic"}
    assert loaded.created_at == original.created_at


async def test_get_by_id_returns_none_for_unknown_id(session_factory):
    async with session_factory() as session:
        assert await get_project_repository(session).get_by_id(uuid.uuid4()) is None


async def test_get_by_slug_and_exists_by_slug(session_factory):
    await _seed(session_factory, slug="slug-lookup")

    async with session_factory() as session:
        repo = get_project_repository(session)
        found = await repo.get_by_slug("slug-lookup")
        assert found is not None and found.slug == "slug-lookup"
        assert await repo.get_by_slug("missing-slug") is None
        assert await repo.exists_by_slug("slug-lookup") is True
        assert await repo.exists_by_slug("missing-slug") is False


async def test_list_by_owner_filters_by_owner(session_factory):
    owner_a = uuid.UUID(int=2)
    owner_b = uuid.UUID(int=3)
    await _seed(session_factory, owner_id=owner_a, slug="owned-by-a")
    await _seed(session_factory, owner_id=owner_a, slug="owned-by-a-two")
    await _seed(session_factory, owner_id=owner_b, slug="owned-by-b")

    async with session_factory() as session:
        repo = get_project_repository(session)
        a_slugs = sorted(p.slug for p in await repo.list_by_owner(owner_a))
        b_slugs = sorted(p.slug for p in await repo.list_by_owner(owner_b))

    assert a_slugs == ["owned-by-a", "owned-by-a-two"]
    assert b_slugs == ["owned-by-b"]


# ---------------------------------------------------------------------------
# Lifecycle persistence
# ---------------------------------------------------------------------------


async def test_transition_is_persisted_and_reloaded(session_factory):
    project = await _seed(session_factory)

    async with session_factory() as session:
        repo = get_project_repository(session)
        loaded = await repo.get_by_id(project.id)
        assert loaded is not None
        loaded.activate()
        await repo.save(loaded)
        await session.commit()

    async with session_factory() as session:
        reloaded = await get_project_repository(session).get_by_id(project.id)

    assert reloaded is not None
    assert reloaded.status is ProjectStatus.ACTIVE


async def test_terminal_archive_is_persisted(session_factory):
    project = await _seed(session_factory)

    async with session_factory() as session:
        repo = get_project_repository(session)
        loaded = await repo.get_by_id(project.id)
        assert loaded is not None
        loaded.activate()
        loaded.archive()
        await repo.save(loaded)
        await session.commit()

    async with session_factory() as session:
        reloaded = await get_project_repository(session).get_by_id(project.id)

    assert reloaded is not None
    assert reloaded.status is ProjectStatus.ARCHIVED
    assert reloaded.is_terminal is True


async def test_domain_violation_is_not_written_to_database(session_factory):
    project = await _seed(session_factory)

    async with session_factory() as session:
        repo = get_project_repository(session)
        loaded = await repo.get_by_id(project.id)
        assert loaded is not None
        with pytest.raises(ConflictException):
            loaded.transition("DRAFT")
        await session.rollback()

    async with session_factory() as session:
        reloaded = await get_project_repository(session).get_by_id(project.id)

    assert reloaded is not None
    assert reloaded.status is ProjectStatus.DRAFT


# ---------------------------------------------------------------------------
# Integrity & legacy compatibility
# ---------------------------------------------------------------------------


async def test_duplicate_slug_raises_conflict(session_factory):
    await _seed(session_factory, slug="duplicate-slug")

    clash = Project.create(title="Other Film", slug="duplicate-slug")
    async with session_factory() as session:
        repo = get_project_repository(session)
        with pytest.raises(ConflictException) as exc:
            await repo.save(clash)
            await session.flush()

    assert exc.value.code == "PROJECT_SLUG_CONFLICT"
    assert exc.value.details["slug"] == "duplicate-slug"


async def test_update_preserves_row_identity_and_idempotent_resave(session_factory):
    project = await _seed(session_factory)

    async with session_factory() as session:
        repo = get_project_repository(session)
        loaded = await repo.get_by_id(project.id)
        assert loaded is not None
        loaded.activate()
        await repo.save(loaded)
        await session.commit()

    async with session_factory() as session:
        repo = get_project_repository(session)
        again = await repo.get_by_id(project.id)
        assert again is not None
        await repo.save(again)  # idempotent re-save of same state
        await session.commit()

    async with session_factory() as session:
        total = await session.scalar(select(func.count()).select_from(ProjectModel))

    assert total == 1


async def test_legacy_text_operational_stage_is_normalized_not_fatal(session_factory):
    legacy_id = uuid.uuid4()
    async with session_factory() as session:
        session.add(
            ProjectModel(
                id=legacy_id,
                title="Legacy Project",
                slug="legacy-project",
                status="active",
                aspect_ratio="16:9",
                operational_stage="development",
                settings={},
            )
        )
        await session.commit()

    async with session_factory() as session:
        loaded = await get_project_repository(session).get_by_id(legacy_id)

    assert loaded is not None
    assert loaded.status is ProjectStatus.ACTIVE
    assert loaded.operational_stage == 1
    assert loaded.settings[LEGACY_STAGE_LABEL_KEY] == "development"


async def test_legacy_lowercase_status_is_normalized(session_factory):
    async with session_factory() as session:
        session.add(
            ProjectModel(
                id=uuid.uuid4(),
                title="Legacy Case",
                slug="legacy-case",
                status="active",
                aspect_ratio="9:16",
                operational_stage=2,
                settings={},
            )
        )
        await session.commit()

    async with session_factory() as session:
        loaded = await get_project_repository(session).get_by_slug("legacy-case")

    assert loaded is not None
    assert loaded.status is ProjectStatus.ACTIVE


async def test_unknown_status_fails_loudly(session_factory):
    async with session_factory() as session:
        session.add(
            ProjectModel(
                id=uuid.uuid4(),
                title="Broken",
                slug="broken-status",
                status="teleport",
                aspect_ratio="16:9",
                operational_stage=1,
                settings={},
            )
        )
        await session.commit()

    async with session_factory() as session:
        with pytest.raises(Exception) as exc:
            await get_project_repository(session).get_by_slug("broken-status")

    assert "PROJECT_UNKNOWN_STATUS" in str(exc.value)


async def test_delete_removes_row(session_factory):
    project = await _seed(session_factory)
    async with session_factory() as session:
        await get_project_repository(session).delete(project.id)
        await session.commit()

    async with session_factory() as session:
        assert await get_project_repository(session).get_by_id(project.id) is None