"""Infrastructure adapter for the dashboard data-source port.

Runs a small set of aggregate queries against the existing schema and returns a
plain :class:`DashboardSnapshot`. No domain logic lives here beyond extracting
the stored creative brief, which is rehydrated by the domain value object.
"""

from __future__ import annotations

from datetime import datetime, timezone
from uuid import UUID

from sqlalchemy import case, func, select
from sqlalchemy.ext.asyncio import AsyncSession

from backend.app.application.project.dashboard import (
    DashboardSnapshot,
    DashboardDataSource,
)
from backend.app.domain.creative_brief import CreativeBrief
from backend.app.infrastructure.database.models.character import CharacterModel
from backend.app.infrastructure.database.models.pipeline import (
    AssetModel,
    ProductionJobModel,
    QCReportModel,
)
from backend.app.infrastructure.database.models.project import ProjectModel
from backend.app.infrastructure.database.models.story import SceneModel, ShotModel
from backend.app.domain.stages import STAGE_NAMES

# Work states that count as finished for a scene/shot.
COMPLETED_SCENE_STATUSES = ("COMPLETED", "APPROVED")
COMPLETED_SHOT_STATUSES = ("COMPLETED", "APPROVED", "QC_PASSED")
COMPLETED_JOB_STATUSES = ("COMPLETED", "SUCCEEDED")


def _coerce_aware(value: datetime | None) -> datetime:
    if value is None:
        return datetime.now(timezone.utc)
    if value.tzinfo is None:
        from datetime import timedelta

        return value.replace(tzinfo=timezone.utc)
    return value


class SqlAlchemyDashboardDataSource(DashboardDataSource):
    """Dashboard data source backed by an async SQLAlchemy session."""

    def __init__(self, session: AsyncSession) -> None:
        self._session = session

    async def load_snapshot(self, project_id: UUID) -> DashboardSnapshot | None:
        project = await self._session.get(ProjectModel, project_id)
        if project is None:
            return None

        settings = project.settings if isinstance(project.settings, dict) else {}
        brief = self._extract_brief(settings)

        scenes_total, scenes_completed, acts_total = (
            await self._session.execute(
                select(
                    func.count(SceneModel.id),
                    func.count(
                        case(
                            (
                                SceneModel.status.in_(COMPLETED_SCENE_STATUSES),
                                1,
                            ),
                            else_=None,
                        )
                    ),
                    func.count(func.distinct(SceneModel.act_number)),
                ).where(SceneModel.project_id == project_id)
            )
        ).one()

        shots_total, shots_completed = (
            await self._session.execute(
                select(
                    func.count(ShotModel.id),
                    func.count(
                        case(
                            (
                                ShotModel.status.in_(COMPLETED_SHOT_STATUSES),
                                1,
                            ),
                            else_=None,
                        )
                    ),
                )
                .join(SceneModel, ShotModel.scene_id == SceneModel.id)
                .where(SceneModel.project_id == project_id)
            )
        ).one()

        characters_total, with_face, with_voice = (
            await self._session.execute(
                select(
                    func.count(CharacterModel.id),
                    func.count(
                        case(
                            (
                                CharacterModel.closeup_image_url.is_not(None),
                                1,
                            ),
                            else_=None,
                        )
                    ),
                    func.count(
                        case(
                            (
                                CharacterModel.voice_dna_profile.is_not(None),
                                1,
                            ),
                            else_=None,
                        )
                    ),
                ).where(CharacterModel.project_id == project_id)
            )
        ).one()

        qc_total, qc_passed = (
            await self._session.execute(
                select(
                    func.count(QCReportModel.id),
                    func.count(case((QCReportModel.passed.is_(True), 1), else_=None)),
                )
                .join(ShotModel, QCReportModel.shot_id == ShotModel.id)
                .join(SceneModel, ShotModel.id == ShotModel.scene_id)
                .where(SceneModel.project_id == project_id)
            )
        ).one()

        assets_total = (
            await self._session.execute(
                select(func.count(AssetModel.id)).where(
                    AssetModel.project_id == project_id
                )
            )
        ).scalar() or 0

        jobs_total, jobs_completed = (
            await self._session.execute(
                select(
                    func.count(ProductionJobModel.id),
                    func.count(
                        case(
                            (
                                ProductionJobModel.status.in_(
                                    COMPLETED_JOB_STATUSES
                                ),
                                1,
                            ),
                            else_=None,
                        )
                    ),
                )
                .join(ShotModel, ProductionJobModel.shot_id == ShotModel.id)
                .join(SceneModel, ShotModel.scene_id == SceneModel.id)
                .where(SceneModel.project_id == project_id)
            )
        ).one()

        return DashboardSnapshot(
            project_id=project.id,
            title=project.title,
            slug=project.slug,
            status=project.status,
            aspect_ratio=project.aspect_ratio,
            operational_stage=int(project.operational_stage),
            stage_name=STAGE_NAMES.get(int(project.operational_stage), "Unknown Stage"),
            updated_at=_coerce_aware(project.updated_at),
            creative_brief=brief,
            scenes_total=int(scenes_total or 0),
            scenes_completed=int(scenes_completed or 0),
            acts_total=int(acts_total or 0),
            shots_total=int(shots_total or 0),
            shots_completed=int(shots_completed or 0),
            characters_total=int(characters_total or 0),
            characters_with_face=int(with_face or 0),
            characters_with_voice=int(with_voice or 0),
            qc_total=int(qc_total or 0),
            qc_passed=int(qc_passed or 0),
            assets_total=int(assets_total or 0),
            jobs_total=int(jobs_total or 0),
            jobs_completed=int(jobs_completed or 0),
            approved_stages=self._count_approved_stages(settings),
        )

    # -- helpers -------------------------------------------------------------

    @staticmethod
    def _extract_brief(settings: dict) -> dict | None:
        raw = settings.get("creative_brief")
        if raw is None:
            return None
        try:
            return CreativeBrief.from_dict(raw).to_dict()
        except Exception:  # noqa: BLE001 - corrupt optional payload must not break the dashboard
            return None

    @staticmethod
    def _count_approved_stages(settings: dict) -> int:
        signoffs = settings.get("gate_signoffs")
        if not isinstance(signoffs, dict):
            return 0
        return sum(
            1
            for entry in signoffs.values()
            if isinstance(entry, dict) and entry.get("action") == "APPROVE"
        )