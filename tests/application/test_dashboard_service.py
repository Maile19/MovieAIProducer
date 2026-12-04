"""Unit tests for the studio dashboard read model and the brief use case."""

from __future__ import annotations

import asyncio
from datetime import datetime, timezone
from uuid import uuid4

import pytest

from backend.app.application.project.creative_brief_use_case import (
    CreativeBriefUpdateCommand,
    UpdateProjectCreativeBriefUseCase,
)
from backend.app.application.project.dashboard import (
    DashboardSnapshot,
    ProjectDashboardService,
    compute_completion,
)
from backend.app.domain.common.exceptions import (
    BusinessRuleValidationException,
    EntityNotFoundException,
)
from backend.app.domain.project import Project

SNAPSHOT_AT = datetime(2026, 1, 1, tzinfo=timezone.utc)
BRIEF_16_9 = {
    "genre": "Sci-Fi",
    "sub_genre": "Dystopian",
    "emotional_arc": {"primary": "redemption"},
    "aspect_ratio": "16:9",
}


def make_snapshot(**overrides) -> DashboardSnapshot:
    values = dict(
        project_id=uuid4(),
        title="The Long Silence",
        slug="the-long-silence",
        status="DRAFT",
        aspect_ratio="16:9",
        operational_stage=1,
        stage_name="Concept & Logline Specification",
        updated_at=SNAPSHOT_AT,
    )
    values.update(overrides)
    return DashboardSnapshot(**values)


class FakeDataSource:
    def __init__(self, snapshot: DashboardSnapshot | None) -> None:
        self._snapshot = snapshot
        self.calls: list = []

    async def load_snapshot(self, project_id):
        self.calls.append(project_id)
        return self._snapshot


class FakeProjectRepository:
    def __init__(self, project: Project | None) -> None:
        self._project = project
        self.saved: Project | None = None

    async def get_by_id(self, project_id):
        if self._project is None or str(self._project.id) != str(project_id):
            return None
        return self._project

    async def save(self, project: Project) -> None:
        self.saved = project


class FakeTransactor:
    def __init__(self) -> None:
        self.commits = 0
        self.rollbacks = 0

    async def commit(self) -> None:
        self.commits += 1

    async def rollback(self) -> None:
        self.rollbacks += 1


# ---------------------------------------------------------------------------
# compute_completion
# ---------------------------------------------------------------------------


def test_empty_project_has_zero_completion():
    completion = compute_completion(make_snapshot())
    assert completion["overall_percent"] == 0.0
    assert completion["stages_tracked"] == 0
    assert completion["stage_gates"] == 0.0
    assert completion["components"] == {
        "stage_gates": 0.0,
        "story_scenes": 0.0,
        "shot_shots": 0.0,
        "qc_pass_rate": 0.0,
        "production_jobs": 0.0,
    }


def test_workstreams_without_data_are_excluded_from_average():
    completion = compute_completion(
        make_snapshot(
            scenes_total=5,
            scenes_completed=5,
            jobs_total=3,
            jobs_completed=2,
        )
    )
    # story 100 + production 66.67, average of the two available streams
    assert completion["story_scenes"] == 100.0
    assert completion["production_jobs"] == 66.67
    assert completion["stages_tracked"] == 2
    assert 83.0 <= completion["overall_percent"] <= 84.0


def test_fully_completed_project_scores_hundred():
    completion = compute_completion(
        make_snapshot(
            operational_stage=16,
            approved_stages=16,
            scenes_total=50,
            scenes_completed=50,
            shots_total=100,
            shots_completed=100,
            qc_total=100,
            qc_passed=100,
            jobs_total=10,
            jobs_completed=10,
        )
    )
    assert completion["overall_percent"] == 100.0
    assert completion["stages_tracked"] == 5


def test_scene_coverage_of_blueprint_is_capped():
    completion = compute_completion(make_snapshot(scenes_total=90))
    assert completion["scene_coverage_of_blueprint"] == 100.0
    assert completion["blueprint_size"] == 50


# ---------------------------------------------------------------------------
# ProjectDashboardService
# ---------------------------------------------------------------------------


def test_dashboard_assembles_metrics_and_completion():
    snapshot = make_snapshot(
        scenes_total=4,
        scenes_completed=2,
        qc_total=3,
        qc_passed=2,
    )
    dashboard = asyncio.run(
        ProjectDashboardService(FakeDataSource(snapshot)).get_dashboard(
            snapshot.project_id
        )
    )
    payload = dashboard.to_dict()
    assert payload["project_id"] == str(snapshot.project_id)
    assert payload["title"] == "The Long Silence"
    assert payload["stage_name"] == "Concept & Logline Specification"
    assert payload["metrics"]["scenes"] == {"total": 4, "completed": 2}
    assert payload["metrics"]["qc"] == {"total": 3, "passed": 2}
    assert payload["metrics"]["stages"]["tracked"] == 16
    assert payload["completion"]["story_scenes"] == 50.0
    assert payload["updated_at"] == SNAPSHOT_AT.isoformat()
    assert payload["generated_at"].endswith("+00:00")


def test_dashboard_raises_not_found():
    service = ProjectDashboardService(FakeDataSource(None))
    with pytest.raises(EntityNotFoundException) as excinfo:
        asyncio.run(service.get_dashboard(uuid4()))
    assert excinfo.value.code == "PROJECT_NOT_FOUND"


# ---------------------------------------------------------------------------
# UpdateProjectCreativeBriefUseCase
# ---------------------------------------------------------------------------


def test_use_case_sets_brief():
    project = Project.create(title="T", slug="t")
    repo = FakeProjectRepository(project)
    transactor = FakeTransactor()
    use_case = UpdateProjectCreativeBriefUseCase(repo, transactor)

    updated = asyncio.run(
        use_case.execute(
            CreativeBriefUpdateCommand(
                project_id=project.id, creative_brief=BRIEF_16_9
            )
        )
    )
    assert updated.creative_brief is not None
    assert updated.creative_brief.genre == "Sci-Fi"
    assert repo.saved is updated
    assert (transactor.commits, transactor.rollbacks) == (1, 0)


def test_use_case_clears_brief():
    from backend.app.domain.creative_brief import CreativeBrief

    project = Project.create(title="T", slug="t")
    project.set_creative_brief(CreativeBrief.from_dict(BRIEF_16_9))
    repo = FakeProjectRepository(project)
    transactor = FakeTransactor()

    asyncio.run(
        UpdateProjectCreativeBriefUseCase(repo, transactor).execute(
            CreativeBriefUpdateCommand(project_id=project.id, clear_brief=True)
        )
    )
    assert project.creative_brief is None
    assert (transactor.commits, transactor.rollbacks) == (1, 0)


def test_use_case_aligns_ratio_with_brief_atomically():
    from backend.app.domain.creative_brief import CreativeBrief

    project = Project.create(title="T", slug="t")
    project.set_creative_brief(CreativeBrief.from_dict(BRIEF_16_9))
    repo = FakeProjectRepository(project)
    transactor = FakeTransactor()
    brief_9_16 = {**BRIEF_16_9, "aspect_ratio": "9:16"}

    updated = asyncio.run(
        UpdateProjectCreativeBriefUseCase(repo, transactor).execute(
            CreativeBriefUpdateCommand(
                project_id=project.id,
                aspect_ratio="9:16",
                creative_brief=brief_9_16,
            )
        )
    )
    assert updated.aspect_ratio == "9:16"
    assert updated.creative_brief is not None
    assert updated.creative_brief.aspect_ratio == "9:16"


def test_use_case_rejects_conflicting_ratio():
    from backend.app.domain.creative_brief import CreativeBrief

    project = Project.create(title="T", slug="t")
    project.set_creative_brief(CreativeBrief.from_dict(BRIEF_16_9))
    repo = FakeProjectRepository(project)
    transactor = FakeTransactor()

    with pytest.raises(BusinessRuleValidationException) as excinfo:
        asyncio.run(
            UpdateProjectCreativeBriefUseCase(repo, transactor).execute(
                CreativeBriefUpdateCommand(
                    project_id=project.id, aspect_ratio="9:16"
                )
            )
        )
    assert excinfo.value.code == "CREATIVE_BRIEF_ASPECT_MISMATCH"
    assert repo.saved is None
    assert (transactor.commits, transactor.rollbacks) == (0, 1)


def test_use_case_rejects_unknown_project():
    repo = FakeProjectRepository(None)
    transactor = FakeTransactor()
    with pytest.raises(EntityNotFoundException) as excinfo:
        asyncio.run(
            UpdateProjectCreativeBriefUseCase(repo, transactor).execute(
                CreativeBriefUpdateCommand(project_id=uuid4(), aspect_ratio="9:16")
            )
        )
    assert excinfo.value.code == "PROJECT_NOT_FOUND"
    assert transactor.rollbacks == 1


def test_use_case_rejects_empty_payload():
    project = Project.create(title="T", slug="t")
    repo = FakeProjectRepository(project)
    transactor = FakeTransactor()
    with pytest.raises(BusinessRuleValidationException) as excinfo:
        asyncio.run(
            UpdateProjectCreativeBriefUseCase(repo, transactor).execute(
                CreativeBriefUpdateCommand(project_id=project.id)
            )
        )
    assert excinfo.value.code == "PROJECT_EMPTY_PAYLOAD"
    # validation happens before any transaction is opened
    assert (transactor.commits, transactor.rollbacks) == (0, 0)
