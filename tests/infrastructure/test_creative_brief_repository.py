"""Repository tests for Creative Brief persistence.

Verifies that the brief round-trips through the single ``projects.settings``
JSON column, survives legacy rows that already carry the key, and is removed
when cleared without leaving stale payload behind.
"""

from __future__ import annotations

import asyncio
import uuid

import pytest
from sqlalchemy import select
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine
from sqlalchemy.pool import StaticPool

import backend.app.infrastructure.database.models  # noqa: F401  (register all tables)

from backend.app.domain.common.exceptions import BusinessRuleValidationException
from backend.app.domain.creative_brief import CreativeBrief
from backend.app.domain.project import Project, ProjectStatus
from backend.app.infrastructure.database.base import Base
from backend.app.infrastructure.database.project_repository import (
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
            f"sqlite+aiosqlite:///{tmp_path / 'brief_test.db'}",
            poolclass=StaticPool,
        )
        async with engine.begin() as conn:
            await conn.run_sync(Base.metadata.create_all)
        return engine, async_sessionmaker(engine, expire_on_commit=False)

    engine, factory = asyncio.run(_setup())
    yield factory
    asyncio.run(engine.dispose())


BRIEF_16x9 = {
    "genre": "Sci-Fi",
    "sub_genre": "space opera",
    "emotional_arc": {
        "primary": "Isolation to belonging",
        "secondary": "dread",
    },
    "aspect_ratio": "16:9",
}


async def _seed_project(
    session_factory,
    *,
    settings: dict | None = None,
    aspect_ratio: str = "16:9",
    slug: str = "brief-project",
) -> Project:
    project = Project.create(
        title="Brief Project",
        slug=slug,
        aspect_ratio=aspect_ratio,
        settings=settings,
    )
    async with session_factory() as session:
        repo = get_project_repository(session)
        await repo.save(project)
        await session.commit()
    return project


async def _load(session_factory, project_id: uuid.UUID) -> Project:
    async with session_factory() as session:
        loaded = await get_project_repository(session).get_by_id(project_id)
    assert loaded is not None
    return loaded


# ---------------------------------------------------------------------------
# Round trip
# ---------------------------------------------------------------------------


async def test_brief_roundtrips_through_settings_column(session_factory):
    project = await _seed_project(session_factory)
    brief = CreativeBrief.from_dict(BRIEF_16x9)
    project.set_creative_brief(brief)

    async with session_factory() as session:
        await get_project_repository(session).save(project)
        await session.commit()

    loaded = await _load(session_factory, project.id)
    assert loaded.creative_brief == brief
    assert loaded.creative_brief is not None
    assert loaded.creative_brief.emotional_arc.secondary == "dread"
    assert loaded.creative_brief.aspect_ratio == "16:9"
    # The brief is not duplicated into the free-form bag.
    assert "creative_brief" not in loaded.settings


async def test_persisted_json_column_holds_brief_payload(session_factory):
    project = await _seed_project(session_factory)
    project.set_creative_brief(CreativeBrief.from_dict(BRIEF_16x9))

    async with session_factory() as session:
        await get_project_repository(session).save(project)
        await session.commit()
        row = await session.get(ProjectModel, project.id)

    assert row is not None
    assert row.settings["creative_brief"]["genre"] == "Sci-Fi"
    assert row.settings["creative_brief"]["emotional_arc"]["secondary"] == "dread"


async def test_brief_survives_multiple_updates_and_clears(session_factory):
    project = await _seed_project(session_factory)

    async with session_factory() as session:
        repo = get_project_repository(session)
        loaded = await repo.get_by_id(project.id)
        assert loaded is not None
        loaded.set_creative_brief(CreativeBrief.from_dict(BRIEF_16x9))
        await repo.save(loaded)
        await session.commit()

    # Update a non-brief field afterwards; brief must persist untouched.
    async with session_factory() as session:
        repo = get_project_repository(session)
        loaded = await repo.get_by_id(project.id)
        assert loaded is not None
        loaded.activate()
        await repo.save(loaded)
        await session.commit()

    loaded = await _load(session_factory, project.id)
    assert loaded.creative_brief == CreativeBrief.from_dict(BRIEF_16x9)
    assert loaded.status is ProjectStatus.ACTIVE

    # Clearing removes the payload from the JSON column, not just the attribute.
    async with session_factory() as session:
        repo = get_project_repository(session)
        loaded = await repo.get_by_id(project.id)
        assert loaded is not None
        loaded.clear_creative_brief()
        await repo.save(loaded)
        await session.commit()

    loaded = await _load(session_factory, project.id)
    assert loaded.creative_brief is None
    assert "creative_brief" not in loaded.persist_settings()


async def test_brief_without_sub_genre_and_secondary_roundtrips(session_factory):
    minimal = {
        "genre": "Drama",
        "emotional_arc": {"primary": "Grief"},
        "aspect_ratio": "16:9",
    }
    project = await _seed_project(session_factory)
    project.set_creative_brief(CreativeBrief.from_dict(minimal))

    async with session_factory() as session:
        await get_project_repository(session).save(project)
        await session.commit()

    loaded = await _load(session_factory, project.id)
    assert loaded.creative_brief is not None
    assert loaded.creative_brief.sub_genre is None
    assert loaded.creative_brief.emotional_arc.secondary is None


# ---------------------------------------------------------------------------
# Legacy / edge compatibility
# ---------------------------------------------------------------------------


async def test_legacy_project_without_brief_loads_as_none(session_factory):
    project = await _seed_project(session_factory, settings={"migrated": True})

    loaded = await _load(session_factory, project.id)
    assert loaded.creative_brief is None
    assert loaded.settings == {"migrated": True}


async def test_legacy_row_stored_with_brief_key_loads_it(session_factory):
    """Rows written before the typed property still hydrate correctly."""
    legacy_brief = dict(BRIEF_16x9, genre="Noir")
    async with session_factory() as session:
        session.add(
            ProjectModel(
                id=uuid.uuid4(),
                title="Legacy Brief Row",
                slug="legacy-brief-row",
                status="PLANNING",
                aspect_ratio="16:9",
                operational_stage=1,
                settings={"creative_brief": legacy_brief, "source": "import"},
            )
        )
        await session.commit()

    async with session_factory() as session:
        loaded = await get_project_repository(session).get_by_slug(
            "legacy-brief-row"
        )

    assert loaded is not None
    assert loaded.creative_brief is not None
    assert loaded.creative_brief.genre == "Noir"
    assert loaded.settings == {"source": "import"}


async def test_brief_with_mismatched_ratio_is_not_attached_silently(session_factory):
    async with session_factory() as session:
        session.add(
            ProjectModel(
                id=uuid.uuid4(),
                title="Broken Brief Row",
                slug="broken-brief-row",
                status="PLANNING",
                aspect_ratio="16:9",
                operational_stage=1,
                settings={
                    "creative_brief": {
                        "genre": "Drama",
                        "emotional_arc": {"primary": "Hope"},
                        "aspect_ratio": "9:16",  # conflicts with the project
                    }
                },
            )
        )
        await session.commit()

    async with session_factory() as session:
        loaded = await get_project_repository(session).get_by_slug("broken-brief-row")

    assert loaded is not None
    assert loaded.creative_brief is not None
    # A brief whose ratio differs from the project cannot be attached silently;
    # the domain contract rejects it when used as a project brief.
    with pytest.raises(BusinessRuleValidationException) as exc:
        loaded.set_creative_brief(loaded.creative_brief)  # type: ignore[arg-type]
    assert exc.value.code == "CREATIVE_BRIEF_ASPECT_MISMATCH"



async def _seed_project_with_brief(session_factory) -> Project:
    project = await _seed_project(session_factory)
    project.set_creative_brief(CreativeBrief.from_dict(BRIEF_16x9))
    async with session_factory() as session:
        await get_project_repository(session).save(project)
        await session.commit()
    return project


async def test_change_aspect_ratio_aligns_brief_and_persists(session_factory):
    project = await _seed_project_with_brief(session_factory)

    async with session_factory() as session:
        repo = get_project_repository(session)
        loaded = await repo.get_by_id(project.id)
        assert loaded is not None
        loaded.change_aspect_ratio("9:16", align_brief=True)
        await repo.save(loaded)
        await session.commit()

    loaded = await _load(session_factory, project.id)
    assert loaded.aspect_ratio == "9:16"
    assert loaded.creative_brief is not None
    assert loaded.creative_brief.aspect_ratio == "9:16"
    assert loaded.creative_brief.genre == "Sci-Fi"


async def test_change_aspect_ratio_clears_brief_and_persists(session_factory):
    project = await _seed_project_with_brief(session_factory)

    async with session_factory() as session:
        repo = get_project_repository(session)
        loaded = await repo.get_by_id(project.id)
        assert loaded is not None
        loaded.change_aspect_ratio("9:16", clear_brief=True)
        await repo.save(loaded)
        await session.commit()

    loaded = await _load(session_factory, project.id)
    assert loaded.aspect_ratio == "9:16"
    assert loaded.creative_brief is None
    assert "creative_brief" not in loaded.persist_settings()


async def test_aspect_ratio_conflict_is_not_persisted(session_factory):
    project = await _seed_project_with_brief(session_factory)

    async with session_factory() as session:
        repo = get_project_repository(session)
        loaded = await repo.get_by_id(project.id)
        assert loaded is not None
        with pytest.raises(BusinessRuleValidationException):
            loaded.change_aspect_ratio("9:16")
        await session.rollback()

    loaded = await _load(session_factory, project.id)
    assert loaded.aspect_ratio == "16:9"
    assert loaded.creative_brief is not None
    assert loaded.creative_brief.aspect_ratio == "16:9"
