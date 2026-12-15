"""Project aggregate root and its persistence port.

The Project aggregate owns the lifecycle of a film production project and enforces
that state changes happen only through explicit, declared transitions
(CDA-0003: terminal states are protected, arbitrary status assignment is prohibited).

Canonical lifecycle states per TASKS.md / ADR-0006:
    Draft -> Active -> (Approved | Revision | Locked) -> Archived

The persistence layer stores the platform's operational status vocabulary. The
mapping below keeps every previously persisted row readable while the domain
works with canonical names:

    DRAFT      <- "PLANNING" | "draft"
    ACTIVE     <- "IN_PRODUCTION" | "active" | "production"
    APPROVED   <- "APPROVED"
    REVISION   <- "REVISION"
    LOCKED     <- "LOCKED"
    ARCHIVED   <- "ARCHIVED"

Domain boundary: this module is pure Python (no FastAPI/SQLAlchemy imports), so it
remains reusable by infrastructure adapters, tests and future use cases.
"""

from __future__ import annotations

from dataclasses import replace
from enum import Enum
from typing import Any
from uuid import UUID

from backend.app.domain.common.constants import (
    MAX_OPERATIONAL_STAGE,
    MAX_SLUG_LENGTH,
    MAX_TITLE_LENGTH,
    MIN_OPERATIONAL_STAGE,
    VALID_ASPECT_RATIOS,
)
from backend.app.domain.common.entity import Entity
from backend.app.domain.common.exceptions import (
    BusinessRuleValidationException,
    ConflictException,
)
from backend.app.domain.common.repository import BaseRepository
from backend.app.domain.creative_brief import CreativeBrief


class ProjectStatus(str, Enum):
    """Canonical lifecycle states of a project."""

    DRAFT = "PLANNING"
    ACTIVE = "IN_PRODUCTION"
    APPROVED = "APPROVED"
    REVISION = "REVISION"
    LOCKED = "LOCKED"
    ARCHIVED = "ARCHIVED"

    @property
    def is_terminal(self) -> bool:
        """Return True when the state admits no further business transitions."""
        return self is ProjectStatus.ARCHIVED


# Canonical spec name -> member, used by callers that prefer readable aliases.
DRAFT = ProjectStatus.DRAFT
ACTIVE = ProjectStatus.ACTIVE
ARCHIVED = ProjectStatus.ARCHIVED

_WIRE_TO_STATUS: dict[str, ProjectStatus] = {
    "draft": ProjectStatus.DRAFT,
    "planning": ProjectStatus.DRAFT,
    "pre_production": ProjectStatus.DRAFT,
    "active": ProjectStatus.ACTIVE,
    "in_production": ProjectStatus.ACTIVE,
    "production": ProjectStatus.ACTIVE,
    "approved": ProjectStatus.APPROVED,
    "revision": ProjectStatus.REVISION,
    "locked": ProjectStatus.LOCKED,
    "archived": ProjectStatus.ARCHIVED,
    "archive": ProjectStatus.ARCHIVED,
}

# Explicit transition table. Any pair not listed is a business-rule violation.
_ALLOWED_TRANSITIONS: dict[ProjectStatus, frozenset[ProjectStatus]] = {
    ProjectStatus.DRAFT: frozenset({ProjectStatus.ACTIVE}),
    ProjectStatus.ACTIVE: frozenset(
        {
            ProjectStatus.APPROVED,
            ProjectStatus.REVISION,
            ProjectStatus.LOCKED,
            ProjectStatus.ARCHIVED,
        }
    ),
    ProjectStatus.APPROVED: frozenset({ProjectStatus.ARCHIVED}),
    ProjectStatus.REVISION: frozenset(
        {ProjectStatus.ACTIVE, ProjectStatus.ARCHIVED}
    ),
    ProjectStatus.LOCKED: frozenset({ProjectStatus.ARCHIVED}),
    ProjectStatus.ARCHIVED: frozenset(),
}


def from_wire_status(raw: str | None) -> ProjectStatus:
    """Normalize a persisted status value into a canonical ``ProjectStatus``.

    Accepts case-insensitive wire values and legacy aliases. Raises
    ``BusinessRuleValidationException`` for unrecognized values so integrity
    problems surface loudly instead of being silently coerced.
    """
    key = str(raw or "").strip().lower()
    try:
        return _WIRE_TO_STATUS[key]
    except KeyError:
        raise BusinessRuleValidationException(
            f"Unrecognized project status: {raw!r}.",
            code="PROJECT_UNKNOWN_STATUS",
            details={"raw_status": raw},
        ) from None


class ProjectRepository(BaseRepository["Project", UUID]):
    """Persistence port for the Project aggregate root."""

    async def get_by_slug(self, slug: str) -> "Project | None":
        """Retrieve a project by its unique slug, or None when absent."""
        ...

    async def exists_by_slug(self, slug: str) -> bool:
        """Return True when another project already claims the slug."""
        ...

    async def list_by_owner(self, owner_id: UUID) -> list["Project"]:
        """Return all projects owned by ``owner_id``."""
        ...


class Project(Entity):
    """Aggregate root representing a film production project.

    Invariants enforced on every construction and mutation:
      * title and slug are non-empty and bounded by column length;
      * aspect ratio belongs to the supported cinematic set;
      * operational stage lies within the 16-stage Hollywood pipeline;
      * status transitions follow the declared state machine.
    """

    def __init__(
        self,
        title: str,
        slug: str,
        status: ProjectStatus | str = ProjectStatus.DRAFT,
        aspect_ratio: str = "16:9",
        special_genre_slug: str | None = None,
        visual_style_mode: str = "hollywood_style",
        target_style_code: str = "#Style 01",
        operational_stage: int = MIN_OPERATIONAL_STAGE,
        owner_id: UUID | None = None,
        settings: dict[str, Any] | None = None,
        creative_brief: CreativeBrief | None = None,
        id_: UUID | None = None,
        created_at=None,
        updated_at=None,
    ) -> None:
        super().__init__(id_=id_, created_at=created_at, updated_at=updated_at)
        self._title = self._validate_required(title, "title", MAX_TITLE_LENGTH)
        self._slug = self._validate_required(slug, "slug", MAX_SLUG_LENGTH)
        self._status = (
            status if isinstance(status, ProjectStatus) else from_wire_status(status)
        )
        self._aspect_ratio = self._validate_aspect_ratio(aspect_ratio)
        self._special_genre_slug = special_genre_slug
        self._visual_style_mode = self._validate_required(
            visual_style_mode, "visual_style_mode", 32
        )
        self._target_style_code = self._validate_required(
            target_style_code, "target_style_code", 32
        )
        self._operational_stage = self._validate_stage(operational_stage)
        self._owner_id = owner_id

        # The brief lives in settings under a reserved key when read from the
        # database, so a single JSON column suffices and legacy rows without the
        # key simply map to None.
        merged_settings = dict(settings or {})
        if creative_brief is None and "creative_brief" in merged_settings:
            raw_brief = merged_settings.pop("creative_brief")
            # An explicit null brief is a legacy row with no brief attached,
            # not a malformed payload.
            creative_brief = (
                CreativeBrief.from_dict(raw_brief) if raw_brief is not None else None
            )
        elif creative_brief is not None and "creative_brief" in merged_settings:
            raise BusinessRuleValidationException(
                "creative_brief supplied both explicitly and inside settings.",
                code="CREATIVE_BRIEF_CONFLICT",
                details={"field": "creative_brief"},
            )
        self._creative_brief = creative_brief
        self._settings = merged_settings

    # -- construction -------------------------------------------------------

    @classmethod
    def create(
        cls,
        title: str,
        slug: str,
        *,
        owner_id: UUID | None = None,
        aspect_ratio: str = "16:9",
        special_genre_slug: str | None = None,
        visual_style_mode: str = "hollywood_style",
        target_style_code: str = "#Style 01",
        operational_stage: int = MIN_OPERATIONAL_STAGE,
        settings: dict[str, Any] | None = None,
        creative_brief: CreativeBrief | None = None,
    ) -> "Project":
        """Create a project in its initial Draft state."""
        return cls(
            title=title,
            slug=slug,
            status=ProjectStatus.DRAFT,
            owner_id=owner_id,
            aspect_ratio=aspect_ratio,
            special_genre_slug=special_genre_slug,
            visual_style_mode=visual_style_mode,
            target_style_code=target_style_code,
            operational_stage=operational_stage,
            settings=settings,
            creative_brief=creative_brief,
        )

    # -- validation helpers -------------------------------------------------

    @staticmethod
    def _validate_required(value: str, field: str, max_length: int) -> str:
        if value is None:
            raise BusinessRuleValidationException(
                f"{field} is required.",
                code="PROJECT_INVALID_FIELD",
                details={"field": field},
            )
        cleaned = str(value).strip()
        if not cleaned:
            raise BusinessRuleValidationException(
                f"{field} must not be empty.",
                code="PROJECT_INVALID_FIELD",
                details={"field": field},
            )
        if len(cleaned) > max_length:
            raise BusinessRuleValidationException(
                f"{field} exceeds {max_length} characters.",
                code="PROJECT_INVALID_FIELD",
                details={"field": field, "max_length": max_length},
            )
        return cleaned

    def _validate_aspect_ratio(self, value: str) -> str:
        normalized = str(value or "").strip()
        if normalized not in VALID_ASPECT_RATIOS:
            raise BusinessRuleValidationException(
                f"Unsupported aspect ratio: {value!r}.",
                code="PROJECT_INVALID_ASPECT_RATIO",
                details={"allowed": sorted(VALID_ASPECT_RATIOS)},
            )
        return normalized

    def _validate_stage(self, value: int) -> int:
        try:
            stage = int(value)
        except (TypeError, ValueError):
            raise BusinessRuleValidationException(
                "operational_stage must be an integer.",
                code="PROJECT_INVALID_STAGE",
            ) from None
        if not MIN_OPERATIONAL_STAGE <= stage <= MAX_OPERATIONAL_STAGE:
            raise BusinessRuleValidationException(
                f"operational_stage must be between "
                f"{MIN_OPERATIONAL_STAGE} and {MAX_OPERATIONAL_STAGE}.",
                code="PROJECT_INVALID_STAGE",
                details={"stage": stage},
            )
        return stage

    # -- state machine -------------------------------------------------------

    @property
    def status(self) -> ProjectStatus:
        return self._status

    @property
    def is_terminal(self) -> bool:
        return self._status.is_terminal

    def can_transition_to(self, target: ProjectStatus | str) -> bool:
        target_status = (
            target
            if isinstance(target, ProjectStatus)
            else from_wire_status(target)
        )
        return target_status in _ALLOWED_TRANSITIONS[self._status]

    def transition(
        self,
        target: ProjectStatus | str,
        reason: str | None = None,
    ) -> ProjectStatus:
        """Move the aggregate to ``target`` or raise a domain violation."""
        target_status = (
            target if isinstance(target, ProjectStatus) else from_wire_status(target)
        )
        if target_status is self._status:
            raise ConflictException(
                f"Project is already in state {self._status.value}.",
                code="PROJECT_ALREADY_IN_STATE",
                details={"status": self._status.value},
            )
        allowed = _ALLOWED_TRANSITIONS[self._status]
        if target_status not in allowed:
            raise BusinessRuleValidationException(
                f"Cannot transition project from {self._status.value} to "
                f"{target_status.value}.",
                code="PROJECT_INVALID_TRANSITION",
                details={
                    "current": self._status.value,
                    "target": target_status.value,
                    "allowed": sorted(s.value for s in allowed),
                },
            )
        self._status = target_status
        if reason:
            self._settings["last_transition_reason"] = reason[:255]
        self.touch()
        return target_status

    def activate(self, reason: str = "Project moved to active production") -> ProjectStatus:
        """Transition Draft -> Active."""
        return self.transition(ProjectStatus.ACTIVE, reason=reason)

    def approve(self, reason: str = "Production approved at pipeline gate") -> ProjectStatus:
        """Transition Active -> Approved (terminal for production work)."""
        return self.transition(ProjectStatus.APPROVED, reason=reason)

    def request_revision(self, reason: str = "Revision requested") -> ProjectStatus:
        """Transition Active -> Revision."""
        return self.transition(ProjectStatus.REVISION, reason=reason)

    def resume(self, reason: str = "Revision reintegrated into production") -> ProjectStatus:
        """Transition Revision -> Active."""
        return self.transition(ProjectStatus.ACTIVE, reason=reason)

    def lock(self, reason: str = "Project locked for delivery") -> ProjectStatus:
        """Transition Active -> Locked (protected from edits)."""
        return self.transition(ProjectStatus.LOCKED, reason=reason)

    def archive(self, reason: str = "Project archived") -> ProjectStatus:
        """Transition any non-terminal state -> Archived (terminal)."""
        return self.transition(ProjectStatus.ARCHIVED, reason=reason)

    # -- read model ----------------------------------------------------------

    @property
    def title(self) -> str:
        return self._title

    @property
    def slug(self) -> str:
        return self._slug

    @property
    def aspect_ratio(self) -> str:
        return self._aspect_ratio

    @property
    def special_genre_slug(self) -> str | None:
        return self._special_genre_slug

    @property
    def visual_style_mode(self) -> str:
        return self._visual_style_mode

    @property
    def target_style_code(self) -> str:
        return self._target_style_code

    @property
    def operational_stage(self) -> int:
        return self._operational_stage

    @property
    def owner_id(self) -> UUID | None:
        return self._owner_id

    @property
    def settings(self) -> dict[str, Any]:
        """Return a defensive copy of the aggregate's settings bag.

        The reserved ``creative_brief`` key is excluded here because the brief
        has its own typed property; ``persist_settings`` is the single place
        that writes it back for persistence.
        """
        return dict(self._settings)

    @property
    def creative_brief(self) -> CreativeBrief | None:
        """The project's creative brief, or None when unset."""
        return self._creative_brief

    def set_creative_brief(self, brief: CreativeBrief) -> CreativeBrief:
        """Attach a creative brief, enforcing aspect-ratio compatibility.

        The brief is a strategic constraint, so a mismatch with the project's
        locked aspect ratio is a business-rule violation rather than a silent
        co-existence.
        """
        if not isinstance(brief, CreativeBrief):
            raise BusinessRuleValidationException(
                "brief must be a CreativeBrief instance.",
                code="CREATIVE_BRIEF_INVALID_FIELD",
                details={"field": "creative_brief"},
            )
        if brief.aspect_ratio != self._aspect_ratio:
            raise BusinessRuleValidationException(
                f"Creative brief aspect ratio {brief.aspect_ratio!r} does not "
                f"match project aspect ratio {self._aspect_ratio!r}.",
                code="CREATIVE_BRIEF_ASPECT_MISMATCH",
                details={
                    "brief": brief.aspect_ratio,
                    "project": self._aspect_ratio,
                },
            )
        self._creative_brief = brief
        self.touch()
        return brief

    def clear_creative_brief(self) -> None:
        """Remove the creative brief, if any."""
        self._creative_brief = None
        self.touch()

    def change_aspect_ratio(
        self,
        new_ratio: str,
        *,
        align_brief: bool = False,
        clear_brief: bool = False,
    ) -> str:
        """Change the project aspect ratio, keeping the brief consistent.

        Aspect ratio is a structural constraint on the brief, so changing it
        while a brief is attached is rejected by default with
        ``CREATIVE_BRIEF_ASPECT_MISMATCH``. The caller must resolve the
        contradiction inside the same operation:

        * ``align_brief=True``  -> the brief is re-stamped with the new ratio;
        * ``clear_brief=True``  -> the brief is removed;
        * both flags            -> rejected (``PROJECT_INVALID_ARGUMENT``);
        * no flag               -> rejected (``CREATIVE_BRIEF_ASPECT_MISMATCH``).

        An invalid ratio is rejected before any state is mutated.
        """
        if align_brief and clear_brief:
            raise BusinessRuleValidationException(
                "align_brief and clear_brief are mutually exclusive.",
                code="PROJECT_INVALID_ARGUMENT",
                details={"flags": {"align_brief": True, "clear_brief": True}},
            )

        normalized = self._validate_aspect_ratio(new_ratio)
        brief = self._creative_brief

        if brief is not None and brief.aspect_ratio != normalized:
            if align_brief:
                self._creative_brief = replace(
                    brief, aspect_ratio=normalized
                )
            elif clear_brief:
                self._creative_brief = None
            else:
                raise BusinessRuleValidationException(
                    f"Cannot change aspect ratio to {normalized!r} while a "
                    f"creative brief with {brief.aspect_ratio!r} is attached.",
                    code="CREATIVE_BRIEF_ASPECT_MISMATCH",
                    details={
                        "brief": brief.aspect_ratio,
                        "project": normalized,
                        "hint": "pass align_brief=True or clear_brief=True",
                    },
                )

        self._aspect_ratio = normalized
        self.touch()
        return normalized

    def persist_settings(self) -> dict[str, Any]:
        """Settings plus the serialized brief, for a single JSON column."""
        data = dict(self._settings)
        if self._creative_brief is not None:
            data["creative_brief"] = self._creative_brief.to_dict()
        return data

    def to_dict(self) -> dict[str, Any]:
        """Serialize the aggregate for read models and API responses."""
        return {
            "id": str(self.id),
            "title": self.title,
            "slug": self.slug,
            "status": self.status.value,
            "status_name": self.status.name,
            "aspect_ratio": self.aspect_ratio,
            "special_genre_slug": self.special_genre_slug,
            "visual_style_mode": self.visual_style_mode,
            "target_style_code": self.target_style_code,
            "operational_stage": self.operational_stage,
            "owner_id": str(self.owner_id) if self.owner_id else None,
            "creative_brief": (
                self._creative_brief.to_dict() if self._creative_brief else None
            ),
            "settings": self.settings,
            "created_at": self.created_at.isoformat(),
            "updated_at": self.updated_at.isoformat(),
        }

    def __repr__(self) -> str:  # pragma: no cover - debugging aid
        return (
            f"<Project {self.slug!r} status={self.status.value} "
            f"stage={self.operational_stage} id={self.id}>"
        )
