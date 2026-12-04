"""SQLAlchemy persistence adapter for the Project aggregate root.

Implements the ``ProjectRepository`` port declared in the Domain layer while
keeping the ORM mapping and the pure domain entity strictly separated.

Legacy data compatibility
------------------------
The ``projects`` table predates the domain layer and contains rows written by
earlier pipelines, notably ``operational_stage`` values stored as text labels
(e.g. ``'development'``) and statuses such as ``'active'`` (lowercase). Loading
never fails on those rows: the label is preserved in
``settings['legacy_operational_stage']`` and normalized to stage 1, while wire
statuses are mapped through ``ProjectStatus.from_wire``. Writes continue to use
validated integer stages and canonical enum members.
"""

from __future__ import annotations

import uuid

from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from backend.app.domain.common.exceptions import ConflictException
from backend.app.domain.project import (
    Project,
    ProjectRepository,
    ProjectStatus,
    from_wire_status,
)
from backend.app.infrastructure.database.models.project import ProjectModel
from backend.app.infrastructure.database.repository import SqlAlchemyRepository

LEGACY_STAGE_LABEL_KEY = "legacy_operational_stage"


class SqlAlchemyProjectRepository(
    SqlAlchemyRepository[Project, ProjectModel, uuid.UUID]
):
    """Project repository backed by an async SQLAlchemy session."""

    def __init__(self, session: AsyncSession) -> None:
        super().__init__(session=session, model_cls=ProjectModel)

    # -- mapping ------------------------------------------------------------

    def to_domain(self, model: ProjectModel) -> Project:
        return Project(
            id_=model.id,
            title=model.title,
            slug=model.slug,
            status=from_wire_status(model.status),
            aspect_ratio=model.aspect_ratio,
            special_genre_slug=model.special_genre_slug,
            visual_style_mode=model.visual_style_mode,
            target_style_code=model.target_style_code,
            operational_stage=self._coerce_stage(model.operational_stage),
            owner_id=model.owner_id,
            settings=self._coerce_settings(model.settings, model.operational_stage),
            created_at=model.created_at,
            updated_at=model.updated_at,
        )

    def to_model(self, entity: Project) -> ProjectModel:
        return ProjectModel(
            id=entity.id,
            title=entity.title,
            slug=entity.slug,
            status=entity.status.value,
            aspect_ratio=entity.aspect_ratio,
            special_genre_slug=entity.special_genre_slug,
            visual_style_mode=entity.visual_style_mode,
            target_style_code=entity.target_style_code,
            operational_stage=entity.operational_stage,
            owner_id=entity.owner_id,
            settings=entity.persist_settings(),
            created_at=entity.created_at,
            updated_at=entity.updated_at,
        )

    def update_model(self, model: ProjectModel, entity: Project) -> None:
        """Copy aggregate state onto an attached model instance (identity preserved)."""
        model.title = entity.title
        model.slug = entity.slug
        model.status = entity.status.value
        model.aspect_ratio = entity.aspect_ratio
        model.special_genre_slug = entity.special_genre_slug
        model.visual_style_mode = entity.visual_style_mode
        model.target_style_code = entity.target_style_code
        model.operational_stage = entity.operational_stage
        model.owner_id = entity.owner_id
        model.settings = entity.persist_settings()
        model.updated_at = entity.updated_at

    # -- translation helpers ------------------------------------------------

    @staticmethod
    def _coerce_stage(value: object) -> int:
        if isinstance(value, bool):
            return int(value)
        if isinstance(value, int):
            return value
        if isinstance(value, str) and value.strip().lstrip("+-").isdigit():
            return int(value)
        return 1

    @staticmethod
    def _coerce_settings(
        raw: object, stage: object
    ) -> dict[str, object]:
        settings: dict[str, object] = dict(raw or {}) if isinstance(raw, dict) else {}
        if not isinstance(stage, int) and str(stage or "").strip() not in (
            "",
            "1",
        ):
            settings[LEGACY_STAGE_LABEL_KEY] = str(stage)
        return settings

    # -- queries ------------------------------------------------------------

    async def get_by_slug(self, slug: str) -> Project | None:
        stmt = select(ProjectModel).where(ProjectModel.slug == slug)
        result = await self._session.execute(stmt)
        model = result.scalar_one_or_none()
        return self.to_domain(model) if model is not None else None

    async def exists_by_slug(self, slug: str) -> bool:
        stmt = select(ProjectModel.id).where(ProjectModel.slug == slug)
        result = await self._session.execute(stmt)
        return result.first() is not None

    async def list_by_owner(self, owner_id: uuid.UUID) -> list[Project]:
        stmt = select(ProjectModel).where(ProjectModel.owner_id == owner_id)
        result = await self._session.execute(stmt)
        return [self.to_domain(m) for m in result.scalars().all()]

    # -- persistence --------------------------------------------------------

    async def save(self, entity: Project) -> None:
        """Persist the aggregate, translating slug collisions into domain errors."""
        existing = await self._session.get(ProjectModel, entity.id)
        if existing is not None:
            self.update_model(existing, entity)
        else:
            self._session.add(self.to_model(entity))

        try:
            await self._session.flush()
        except IntegrityError as exc:
            raise ConflictException(
                f"Project slug {entity.slug!r} is already in use.",
                code="PROJECT_SLUG_CONFLICT",
                details={"slug": entity.slug},
            ) from exc

    async def delete(self, id_: uuid.UUID) -> None:
        model = await self._session.get(ProjectModel, id_)
        if model is not None:
            await self._session.delete(model)
            await self._session.flush()


def get_project_repository(session: AsyncSession) -> SqlAlchemyProjectRepository:
    """Composition helper: build the project repository for a session."""
    return SqlAlchemyProjectRepository(session)