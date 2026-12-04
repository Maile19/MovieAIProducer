"""Use case: update a project's Creative Brief (and optional aspect ratio).

The use case is the single write path for brief changes. It composes the Project
aggregate (which owns the aspect-ratio invariant) with a Transactor port, so the
domain rules, persistence and the HTTP contract stay in their own layers.

Contract (HTTP ``PATCH /projects/{id}``):
  * ``creative_brief`` only          -> attach/replace brief (must match current ratio)
  * ``aspect_ratio`` only            -> change ratio (rejected while a mismatched brief exists)
  * both, consistent                 -> applied atomically
  * both, contradictory              -> ``CREATIVE_BRIEF_ASPECT_MISMATCH``
  * ``creative_brief: null``         -> clear the brief (optionally with a new ratio)
  * empty payload                    -> ``PROJECT_EMPTY_PAYLOAD``
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any
from uuid import UUID

from backend.app.application.common.use_case import BaseUseCase
from backend.app.application.common.ports import Transactor
from backend.app.domain.common.exceptions import (
    BusinessRuleValidationException,
    ConflictException,
    EntityNotFoundException,
)
from backend.app.domain.creative_brief import CreativeBrief
from backend.app.domain.project import Project, ProjectRepository


@dataclass(frozen=True)
class CreativeBriefUpdateCommand:
    """Input for :class:`UpdateProjectCreativeBriefUseCase`."""

    project_id: UUID
    creative_brief: dict[str, Any] | None = None
    aspect_ratio: str | None = None
    clear_brief: bool = False


class UpdateProjectCreativeBriefUseCase(
    BaseUseCase[CreativeBriefUpdateCommand, Project]
):
    """Apply a validated brief/ratio update to a project aggregate."""

    def __init__(
        self,
        projects: ProjectRepository,
        transactor: Transactor,
    ) -> None:
        self._projects = projects
        self._transactor = transactor

    async def execute(self, request: CreativeBriefUpdateCommand) -> Project:
        if not request.clear_brief and request.creative_brief is None and request.aspect_ratio is None:
            raise BusinessRuleValidationException(
                "No update fields provided. Send creative_brief and/or aspect_ratio.",
                code="PROJECT_EMPTY_PAYLOAD",
                details={"fields": []},
            )

        if request.clear_brief and request.creative_brief is not None:
            raise ConflictException(
                "creative_brief cannot be set and cleared in the same request.",
                code="PROJECT_CONFLICTING_BRIEF_OPERATIONS",
                details={"fields": ["creative_brief"]},
            )

        try:
            project = await self._projects.get_by_id(request.project_id)
            if project is None:
                raise EntityNotFoundException(
                    f"Project {request.project_id} not found.",
                    code="PROJECT_NOT_FOUND",
                    details={"project_id": str(request.project_id)},
                )

            if request.clear_brief:
                if request.aspect_ratio is None:
                    project.clear_creative_brief()
                else:
                    project.change_aspect_ratio(
                        request.aspect_ratio, clear_brief=True
                    )
            elif request.creative_brief is None:
                assert request.aspect_ratio is not None
                project.change_aspect_ratio(request.aspect_ratio)
            elif request.aspect_ratio is None:
                project.set_creative_brief(
                    CreativeBrief.from_dict(request.creative_brief)
                )
            else:
                brief = CreativeBrief.from_dict(request.creative_brief)
                if brief.aspect_ratio != request.aspect_ratio:
                    raise BusinessRuleValidationException(
                        "creative_brief.aspect_ratio must match aspect_ratio "
                        "when both are provided.",
                        code="CREATIVE_BRIEF_ASPECT_MISMATCH",
                        details={
                            "brief": brief.aspect_ratio,
                            "project": request.aspect_ratio,
                        },
                    )
                # Align first so a stale brief cannot block the combined update,
                # then replace it with the client's validated brief.
                project.change_aspect_ratio(
                    request.aspect_ratio, align_brief=True
                )
                project.set_creative_brief(brief)

            await self._projects.save(project)
            await self._transactor.commit()
        except BaseException:
            await self._transactor.rollback()
            raise

        return project