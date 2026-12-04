"""Studio dashboard read-model (TASK-010).

The dashboard is a read model: it never mutates aggregates. A thin data-source
port supplies raw counts, and :class:`ProjectDashboardService` derives the
completion percentages, so the maths is pure and unit-testable without a
database.

Completion semantics
--------------------
Each workstream reports ``0`` when it has no work, and is *excluded* from the
overall average when it has no data at all (an empty project is 0%, not 100%).
Workstreams: stage gates (16), story scenes, shots, QC pass rate, production
jobs. The overall score is the mean of the available workstreams.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Protocol, runtime_checkable
from uuid import UUID

from backend.app.domain.common.exceptions import EntityNotFoundException

TOTAL_STAGES = 16
SCENE_BLUEPRINT_SIZE = 50


def _percent(part: int, whole: int) -> float:
    return round(100.0 * part / whole, 2) if whole > 0 else 0.0


@dataclass(frozen=True)
class DashboardSnapshot:
    """Raw counts read from the database for a single project."""

    project_id: UUID
    title: str
    slug: str
    status: str
    aspect_ratio: str
    operational_stage: int
    stage_name: str
    updated_at: datetime
    creative_brief: dict | None = None
    scenes_total: int = 0
    scenes_completed: int = 0
    shots_total: int = 0
    shots_completed: int = 0
    characters_total: int = 0
    characters_with_face: int = 0
    characters_with_voice: int = 0
    qc_total: int = 0
    qc_passed: int = 0
    assets_total: int = 0
    jobs_total: int = 0
    jobs_completed: int = 0
    approved_stages: int = 0
    acts_total: int = 0


@runtime_checkable
class DashboardDataSource(Protocol):
    """Port supplying the raw counts behind the studio dashboard."""

    async def load_snapshot(self, project_id: UUID) -> DashboardSnapshot | None:
        """Return the snapshot for ``project_id``, or None when it does not exist."""
        ...


def compute_completion(snapshot: DashboardSnapshot) -> dict[str, object]:
    """Derive per-workstream and overall completion percentages."""
    stage = _percent(snapshot.approved_stages, TOTAL_STAGES)
    story = _percent(snapshot.scenes_completed, snapshot.scenes_total)
    shots = _percent(snapshot.shots_completed, snapshot.shots_total)
    qc = _percent(snapshot.qc_passed, snapshot.qc_total)
    production = _percent(snapshot.jobs_completed, snapshot.jobs_total)

    components: dict[str, float] = {
        "stage_gates": stage,
        "story_scenes": story,
        "shot_shots": shots,
        "qc_pass_rate": qc,
        "production_jobs": production,
    }
    # Drop workstreams that do not exist yet so they neither inflate nor deflate.
    available = [
        value
        for value, total in (
            (stage, snapshot.approved_stages),
            (story, snapshot.scenes_total),
            (shots, snapshot.shots_total),
            (qc, snapshot.qc_total),
            (production, snapshot.jobs_total),
        )
        if total > 0
    ]
    overall = round(sum(available) / len(available), 2) if available else 0.0

    return {
        "overall_percent": overall,
        "stage_gates": stage,
        "story_scenes": story,
        "shot_shots": shots,
        "qc_pass_rate": qc,
        "production_jobs": production,
        "stages_tracked": len(available),
        "blueprint_scenes": snapshot.scenes_total,
        "blueprint_size": SCENE_BLUEPRINT_SIZE,
        "scene_coverage_of_blueprint": _percent(
            min(snapshot.scenes_total, SCENE_BLUEPRINT_SIZE), SCENE_BLUEPRINT_SIZE
        ),
        "characters_tracked": snapshot.characters_total,
        "characters_with_face": snapshot.characters_with_face,
        "characters_with_voice": snapshot.characters_with_voice,
        "assets_tracked": snapshot.assets_total,
        "acts_tracked": snapshot.acts_total,
        "components": components,
    }


@dataclass(frozen=True)
class ProjectDashboard:
    """Read model returned to the studio dashboard."""

    project_id: UUID
    title: str
    slug: str
    status: str
    aspect_ratio: str
    operational_stage: int
    stage_name: str
    creative_brief: dict | None
    metrics: dict[str, object]
    completion: dict[str, object]
    updated_at: datetime
    generated_at: datetime = field(default_factory=lambda: datetime.now(timezone.utc))

    def to_dict(self) -> dict[str, object]:
        return {
            "project_id": str(self.project_id),
            "title": self.title,
            "slug": self.slug,
            "status": self.status,
            "aspect_ratio": self.aspect_ratio,
            "operational_stage": self.operational_stage,
            "stage_name": self.stage_name,
            "creative_brief": self.creative_brief,
            "metrics": self.metrics,
            "completion": self.completion,
            "updated_at": self.updated_at.isoformat(),
            "generated_at": self.generated_at.isoformat(),
        }


class ProjectDashboardService:
    """Assemble the dashboard read model from a data source."""

    def __init__(self, data_source: DashboardDataSource) -> None:
        self._data_source = data_source

    async def get_dashboard(self, project_id: UUID) -> ProjectDashboard:
        snapshot = await self._data_source.load_snapshot(project_id)
        if snapshot is None:
            raise EntityNotFoundException(
                f"Project {project_id} not found.",
                code="PROJECT_NOT_FOUND",
                details={"project_id": str(project_id)},
            )
        return ProjectDashboard(
            project_id=snapshot.project_id,
            title=snapshot.title,
            slug=snapshot.slug,
            status=snapshot.status,
            aspect_ratio=snapshot.aspect_ratio,
            operational_stage=snapshot.operational_stage,
            stage_name=snapshot.stage_name,
            creative_brief=snapshot.creative_brief,
            metrics={
                "scenes": {
                    "total": snapshot.scenes_total,
                    "completed": snapshot.scenes_completed,
                },
                "shots": {
                    "total": snapshot.shots_total,
                    "completed": snapshot.shots_completed,
                },
                "characters": {
                    "total": snapshot.characters_total,
                    "with_face": snapshot.characters_with_face,
                    "with_voice": snapshot.characters_with_voice,
                },
                "qc": {"total": snapshot.qc_total, "passed": snapshot.qc_passed},
                "assets": {"total": snapshot.assets_total},
                "jobs": {
                    "total": snapshot.jobs_total,
                    "completed": snapshot.jobs_completed,
                },
                "stages": {
                    "approved": snapshot.approved_stages,
                    "tracked": TOTAL_STAGES,
                },
                "acts": snapshot.acts_total,
            },
            completion=compute_completion(snapshot),
            updated_at=snapshot.updated_at,
        )