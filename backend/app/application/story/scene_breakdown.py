"""50-scene structural breakdown engine (TASKS.md TASK-012).

Turns a story arc into the canonical scene list: exactly ``total_scenes``
scenes (50 by default), every scene strictly calibrated to 5.0 seconds,
each carrying an act code, beat type, slugline and timecode range.

Design rules
------------
* Pure application service: no database, no provider calls in
  :func:`build_scene_breakdown`. The same input always produces the same
  breakdown, so it is safe to cache, diff and persist.
* Act ranges and key turns come from :mod:`backend.app.domain.story_arc`
  (TASK-011); this module never redefines the curve, it only expands it
  into scenes.
* ``SceneBreakdownService`` is the single write path: it reads the premise
  from the project, builds the breakdown, stores it in the project
  settings bag and commits through the transactor port. Any failure rolls
  back and nothing is saved.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from typing import Any, Mapping
from uuid import UUID

from backend.app.application.common.use_case import BaseUseCase
from backend.app.domain.common.constants import MAX_PREMISE_LENGTH
from backend.app.domain.common.exceptions import (
    BusinessRuleValidationException,
    EntityNotFoundException,
)
from backend.app.domain.common.value_object import ValueObject
from backend.app.domain.story_arc import (
    KEY_SCENE_TYPES,
    MAX_TOTAL_SCENES,
    MIN_TOTAL_SCENES,
    StoryArc,
    generate_story_arc,
)

#: Canonical premise used by the production pipeline examples and tests.
PREMISE = (
    "A smuggler in a flooded city must choose between the cargo she was hired "
    "to move and the child carrying it."
)

CANONICAL_TOTAL_SCENES = 50
CANONICAL_SCENE_DURATION_SECONDS = 5.0
DEFAULT_SLUG = "INT./EXT. - UNNAMED LOCATION - DAY"


# ---------------------------------------------------------------------------
# Value objects
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class BreakdownScene(ValueObject):
    """One scene of the structural breakdown."""

    scene_number: int
    act_code: str
    act_number: int
    beat_type: str
    is_key_turn: bool
    slugline: str
    duration_seconds: float
    timecode_in: str
    timecode_out: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "scene_number": self.scene_number,
            "act_code": self.act_code,
            "act_number": self.act_number,
            "beat_type": self.beat_type,
            "is_key_turn": self.is_key_turn,
            "slugline": self.slugline,
            "duration_seconds": self.duration_seconds,
            "timecode_in": self.timecode_in,
            "timecode_out": self.timecode_out,
        }

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> "BreakdownScene":
        """Rebuild a scene from ``to_dict`` output."""
        required = (
            "scene_number",
            "act_code",
            "act_number",
            "beat_type",
            "is_key_turn",
            "slugline",
            "duration_seconds",
            "timecode_in",
            "timecode_out",
        )
        missing = [key for key in required if key not in data]
        if missing:
            raise BusinessRuleValidationException(
                "Breakdown scene is missing required fields.",
                code="SCENE_BREAKDOWN_INVALID_SCENE",
                details={"missing": missing},
            )
        return cls(
            scene_number=int(data["scene_number"]),
            act_code=str(data["act_code"]),
            act_number=int(data["act_number"]),
            beat_type=str(data["beat_type"]),
            is_key_turn=bool(data["is_key_turn"]),
            slugline=str(data["slugline"]),
            duration_seconds=float(data["duration_seconds"]),
            timecode_in=str(data["timecode_in"]),
            timecode_out=str(data["timecode_out"]),
        )


@dataclass(frozen=True)
class BreakdownAct(ValueObject):
    """One act of the breakdown: a contiguous scene range."""

    code: str
    ordinal: int
    scene_start: int
    scene_end: int

    @property
    def scene_count(self) -> int:
        """Number of scenes in the act."""
        return self.scene_end - self.scene_start + 1

    def to_dict(self) -> dict[str, Any]:
        return {
            "code": self.code,
            "ordinal": self.ordinal,
            "scene_start": self.scene_start,
            "scene_end": self.scene_end,
            "scene_count": self.scene_count,
        }

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> "BreakdownAct":
        """Rebuild an act from ``to_dict`` output."""
        required = ("code", "ordinal", "scene_start", "scene_end")
        missing = [key for key in required if key not in data]
        if missing:
            raise BusinessRuleValidationException(
                "Breakdown act is missing required fields.",
                code="SCENE_BREAKDOWN_INVALID_ACT",
                details={"missing": missing},
            )
        return cls(
            code=str(data["code"]),
            ordinal=int(data["ordinal"]),
            scene_start=int(data["scene_start"]),
            scene_end=int(data["scene_end"]),
        )


@dataclass(frozen=True)
class SceneBreakdown(ValueObject):
    """Immutable 50-scene structural breakdown of a story arc."""

    premise: str
    title: str
    logline: str
    duration_per_scene_seconds: float
    scenes: tuple[BreakdownScene, ...]
    acts: tuple[BreakdownAct, ...]

    # -- derived shape -------------------------------------------------------

    @property
    def total_scenes(self) -> int:
        """Total scene count (derived from the scene list)."""
        return len(self.scenes)

    @property
    def scene_count(self) -> int:
        """Number of scenes in the breakdown."""
        return len(self.scenes)

    @property
    def act_count(self) -> int:
        """Number of acts in the breakdown."""
        return len(self.acts)

    @property
    def total_duration_seconds(self) -> float:
        """Sum of every scene duration, in seconds."""
        return float(sum(scene.duration_seconds for scene in self.scenes))

    # -- queries -------------------------------------------------------------

    def scene_by_number(self, scene_number: int) -> BreakdownScene:
        """Return the scene numbered ``scene_number``."""
        if (
            isinstance(scene_number, bool)
            or not isinstance(scene_number, int)
            or not 1 <= scene_number <= self.total_scenes
        ):
            raise BusinessRuleValidationException(
                f"Scene {scene_number!r} is outside this breakdown.",
                code="SCENE_BREAKDOWN_SCENE_NOT_FOUND",
                details={"scene_number": scene_number},
            )
        return self.scenes[scene_number - 1]

    def act_for_scene(self, scene_number: int) -> BreakdownAct:
        """Return the act entry that owns ``scene_number``."""
        if (
            isinstance(scene_number, bool)
            or not isinstance(scene_number, int)
            or not 1 <= scene_number <= self.total_scenes
        ):
            raise BusinessRuleValidationException(
                f"Scene {scene_number!r} is outside this breakdown.",
                code="SCENE_BREAKDOWN_SCENE_NOT_FOUND",
                details={"scene_number": scene_number},
            )
        for act in self.acts:
            if act.scene_start <= scene_number <= act.scene_end:
                return act
        raise BusinessRuleValidationException(
            f"Scene {scene_number} is not covered by any act.",
            code="SCENE_BREAKDOWN_SCENE_NOT_FOUND",
            details={"scene_number": scene_number},
        )

    def key_scene_number(self, beat_type: str) -> int:
        """Return the scene number of a pinned key turn."""
        for scene in self.scenes:
            if scene.is_key_turn and scene.beat_type == beat_type:
                return scene.scene_number
        raise BusinessRuleValidationException(
            f"Breakdown has no key scene of type {beat_type!r}.",
            code="SCENE_BREAKDOWN_KEY_SCENE_MISSING",
            details={"beat_type": beat_type},
        )

    # -- serialization -------------------------------------------------------

    def to_dict(self) -> dict[str, Any]:
        return {
            "premise": self.premise,
            "title": self.title,
            "logline": self.logline,
            "total_scenes": self.total_scenes,
            "scene_count": self.scene_count,
            "act_count": self.act_count,
            "duration_per_scene_seconds": self.duration_per_scene_seconds,
            "total_duration_seconds": self.total_duration_seconds,
            "scenes": [scene.to_dict() for scene in self.scenes],
            "acts": [act.to_dict() for act in self.acts],
        }

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> "SceneBreakdown":
        """Rebuild and validate a breakdown from ``to_dict`` output."""
        if not isinstance(data, dict):
            raise BusinessRuleValidationException(
                "Scene breakdown payload must be an object.",
                code="SCENE_BREAKDOWN_INVALID",
                details={"expected": "dict"},
            )
        required = ("premise", "scenes", "acts")
        missing = [key for key in required if key not in data]
        if missing:
            raise BusinessRuleValidationException(
                "Scene breakdown payload is missing required fields.",
                code="SCENE_BREAKDOWN_INVALID",
                details={"missing": missing},
            )
        scene_dicts = data["scenes"]
        expected_total = data.get("total_scenes", data.get("scene_count"))
        if expected_total is not None and len(scene_dicts) != int(expected_total):
            raise BusinessRuleValidationException(
                "Scene breakdown scenes do not cover the expected total.",
                code="SCENE_BREAKDOWN_COUNT_MISMATCH",
                details={
                    "expected": int(expected_total),
                    "actual": len(scene_dicts),
                },
            )
        breakdown = cls(
            premise=str(data["premise"]),
            title=str(data.get("title", "")),
            logline=str(data.get("logline", "")),
            duration_per_scene_seconds=float(
                data.get(
                    "duration_per_scene_seconds", CANONICAL_SCENE_DURATION_SECONDS
                )
            ),
            scenes=tuple(BreakdownScene.from_dict(item) for item in scene_dicts),
            acts=tuple(BreakdownAct.from_dict(item) for item in data["acts"]),
        )
        breakdown.validate()
        return breakdown

    # -- invariants ----------------------------------------------------------

    def validate(self) -> None:
        """Raise ``BusinessRuleValidationException`` if a contract is broken."""
        if self.duration_per_scene_seconds != CANONICAL_SCENE_DURATION_SECONDS:
            raise BusinessRuleValidationException(
                "Scene duration must be calibrated to 5.0 seconds.",
                code="SCENE_BREAKDOWN_INVALID_DURATION",
                details={
                    "scene_duration_seconds": self.duration_per_scene_seconds
                },
            )
        for scene in self.scenes:
            if scene.duration_seconds != CANONICAL_SCENE_DURATION_SECONDS:
                raise BusinessRuleValidationException(
                    f"Scene {scene.scene_number} must be exactly 5.0 seconds.",
                    code="SCENE_BREAKDOWN_INVALID_DURATION",
                    details={
                        "scene_duration_seconds": scene.duration_seconds,
                        "scene_number": scene.scene_number,
                    },
                )
        if [scene.scene_number for scene in self.scenes] != list(
            range(1, self.total_scenes + 1)
        ):
            raise BusinessRuleValidationException(
                "Scene numbers must be contiguous from 1.",
                code="SCENE_BREAKDOWN_COUNT_MISMATCH",
                details={"scene_count": self.total_scenes},
            )
        covered = self.acts[-1].scene_end if self.acts else 0
        if self.total_scenes != covered:
            raise BusinessRuleValidationException(
                "Scenes do not cover the act ranges.",
                code="SCENE_BREAKDOWN_COUNT_MISMATCH",
                details={
                    "scene_count": self.total_scenes,
                    "covered_scenes": covered,
                },
            )


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def normalize_slugline(value: Any) -> str:
    """Normalize a slugline to trimmed, single-spaced, upper-case form.

    ``"ext. flooded market - dawn"`` -> ``"EXT. FLOODED MARKET - DAWN"`` and
    ``"EXT/INT ROOF - DAY"`` -> ``"EXT./INT. ROOF - DAY"``.
    """
    if value is None:
        return ""
    text = " ".join(str(value).split()).upper()
    text = re.sub(r"\b(INT|EXT)/(INT|EXT)\b", r"\1./\2.", text)
    text = re.sub(r"^(INT|EXT)(?=\s|$)", r"\1.", text)
    return text.strip()


def compute_scene_timing(
    scene_number: int,
    scene_duration_seconds: float = CANONICAL_SCENE_DURATION_SECONDS,
    *,
    available_seconds: float | None = None,
) -> tuple[float, float]:
    """Return ``(start_seconds, end_seconds)`` for a 1-based scene number."""
    if isinstance(scene_number, bool) or not isinstance(scene_number, int):
        raise BusinessRuleValidationException(
            "scene_number must be an integer.",
            code="SCENE_BREAKDOWN_INVALID_SCENE",
            details={"scene_number": scene_number},
        )
    if scene_number < 1:
        raise BusinessRuleValidationException(
            "scene_number must be at least 1.",
            code="SCENE_BREAKDOWN_INVALID_SCENE",
            details={"scene_number": scene_number},
        )
    start = float((scene_number - 1) * scene_duration_seconds)
    return start, float(start + scene_duration_seconds)


def _format_timecode(total_seconds: float) -> str:
    """Format seconds as ``HH:MM:SS.mmm``."""
    total_millis = int(round(total_seconds * 1000))
    hours, remainder = divmod(total_millis, 3_600_000)
    minutes, remainder = divmod(remainder, 60_000)
    seconds, millis = divmod(remainder, 1000)
    return f"{hours:02d}:{minutes:02d}:{seconds:02d}.{millis:03d}"


def _clean_premise(premise: Any) -> str:
    if premise is None or not str(premise).strip():
        raise BusinessRuleValidationException(
            "premise is required.",
            code="SCENE_BREAKDOWN_PREMISE_REQUIRED",
            details={"field": "premise"},
        )
    cleaned = str(premise).strip()
    if len(cleaned) > MAX_PREMISE_LENGTH:
        raise BusinessRuleValidationException(
            f"premise exceeds {MAX_PREMISE_LENGTH} characters.",
            code="SCENE_BREAKDOWN_PREMISE_REQUIRED",
            details={"field": "premise", "max_length": MAX_PREMISE_LENGTH},
        )
    return cleaned


def _validate_duration(value: Any) -> float:
    if isinstance(value, bool) or value != CANONICAL_SCENE_DURATION_SECONDS:
        raise BusinessRuleValidationException(
            "Scene duration must be calibrated to exactly 5.0 seconds.",
            code="SCENE_BREAKDOWN_INVALID_DURATION",
            details={"scene_duration_seconds": value},
        )
    return float(value)


def _validate_total_scenes(value: Any) -> int:
    if (
        isinstance(value, bool)
        or not isinstance(value, int)
        or not MIN_TOTAL_SCENES <= value <= MAX_TOTAL_SCENES
    ):
        raise BusinessRuleValidationException(
            "total_scenes is outside the supported range.",
            code="SCENE_BREAKDOWN_INVALID_TOTAL_SCENES",
            details={
                "total_scenes": value,
                "min": MIN_TOTAL_SCENES,
                "max": MAX_TOTAL_SCENES,
            },
        )
    return value


# ---------------------------------------------------------------------------
# Construction
# ---------------------------------------------------------------------------


def build_scene_breakdown(
    premise: str,
    *,
    title: str = "",
    logline: str = "",
    total_scenes: int | None = None,
    scene_duration_seconds: float = CANONICAL_SCENE_DURATION_SECONDS,
    arc: StoryArc | None = None,
    sluglines: Mapping[int, str | None] | None = None,
) -> SceneBreakdown:
    """Expand a premise into the canonical scene breakdown.

    Args:
        premise: Story premise. Required.
        title: Working title carried onto the breakdown.
        logline: Optional expanded logline.
        total_scenes: Scene count (12-500, canonical 50). Ignored when an
            ``arc`` is supplied, unless it conflicts with the arc total.
        scene_duration_seconds: Per-scene duration; must be exactly 5.0.
        arc: Pre-built story arc driving act ranges and key turns.
        sluglines: Optional per-scene sluglines, keyed by scene number.
            Blank entries fall back to the deterministic default slugline.
    """
    premise_text = _clean_premise(premise)
    duration = _validate_duration(scene_duration_seconds)
    if arc is not None and not isinstance(arc, StoryArc):
        raise BusinessRuleValidationException(
            "arc must be a StoryArc instance.",
            code="SCENE_BREAKDOWN_INVALID_ARC",
            details={"expected": "StoryArc"},
        )
    if arc is not None:
        total = arc.total_scenes
        if total_scenes is not None and total_scenes != total:
            raise BusinessRuleValidationException(
                "total_scenes conflicts with the supplied arc total.",
                code="SCENE_BREAKDOWN_INVALID_TOTAL_SCENES",
                details={
                    "total_scenes": total_scenes,
                    "min": MIN_TOTAL_SCENES,
                    "max": MAX_TOTAL_SCENES,
                },
            )
        arc_obj = arc
    else:
        total = _validate_total_scenes(
            CANONICAL_TOTAL_SCENES if total_scenes is None else total_scenes
        )
        arc_obj = generate_story_arc(
            premise_text,
            total_scenes=total,
            title=title,
            logline=logline,
        )

    supplied = dict(sluglines or {})
    for key in supplied:
        if (
            isinstance(key, bool)
            or not isinstance(key, int)
            or not 1 <= key <= total
        ):
            raise BusinessRuleValidationException(
                f"Slugline key {key!r} is not a scene in this breakdown.",
                code="SCENE_BREAKDOWN_INVALID_SCENE",
                details={"scene_number": key, "min": 1, "max": total},
            )

    acts = tuple(
        BreakdownAct(
            code=act.code,
            ordinal=act.ordinal,
            scene_start=act.scene_start,
            scene_end=act.scene_end,
        )
        for act in arc_obj.acts
    )
    beats_by_scene: dict[int, Any] = {}
    for beat in arc_obj.beats:
        beats_by_scene.setdefault(beat.scene, beat)

    scenes: list[BreakdownScene] = []
    for act in acts:
        carry_beat_type = ""
        for scene_number in range(act.scene_start, act.scene_end + 1):
            beat = beats_by_scene.get(scene_number)
            if beat is not None:
                carry_beat_type = beat.beat_type
                beat_type = beat.beat_type
                is_key_turn = beat.beat_type in KEY_SCENE_TYPES
            else:
                beat_type = carry_beat_type or "development"
                is_key_turn = False
            normalized = normalize_slugline(supplied.get(scene_number))
            start, end = compute_scene_timing(scene_number, duration)
            scenes.append(
                BreakdownScene(
                    scene_number=scene_number,
                    act_code=act.code,
                    act_number=act.ordinal,
                    beat_type=beat_type,
                    is_key_turn=is_key_turn,
                    slugline=normalized or DEFAULT_SLUG,
                    duration_seconds=duration,
                    timecode_in=_format_timecode(start),
                    timecode_out=_format_timecode(end),
                )
            )

    breakdown = SceneBreakdown(
        premise=premise_text,
        title=str(title or "").strip(),
        logline=str(logline or "").strip(),
        duration_per_scene_seconds=duration,
        scenes=tuple(scenes),
        acts=acts,
    )
    breakdown.validate()
    return breakdown


# ---------------------------------------------------------------------------
# Application service
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class SceneBreakdownCommand:
    """Input for :class:`SceneBreakdownService`."""

    project_id: UUID
    total_scenes: int | None = None
    duration_seconds: float = CANONICAL_SCENE_DURATION_SECONDS
    sluglines: Mapping[int, str | None] | None = None


class SceneBreakdownService(BaseUseCase[SceneBreakdownCommand, SceneBreakdown]):
    """Build a scene breakdown for a project and persist it in its settings."""

    def __init__(self, projects: Any, transactor: Any) -> None:
        self._projects = projects
        self._transactor = transactor

    async def execute(self, command: SceneBreakdownCommand) -> SceneBreakdown:
        try:
            project = await self._projects.get_by_id(command.project_id)
            if project is None:
                raise EntityNotFoundException(
                    f"Project {command.project_id} not found.",
                    code="PROJECT_NOT_FOUND",
                    details={"project_id": str(command.project_id)},
                )

            premise, logline = self._premise_and_logline(project)
            breakdown = build_scene_breakdown(
                premise,
                title=project.title,
                logline=logline,
                total_scenes=command.total_scenes,
                scene_duration_seconds=command.duration_seconds,
                sluglines=command.sluglines,
            )
            # persist_settings() is the single serialization path for the
            # settings bag; there is no generic setter on the aggregate.
            project._settings["scene_breakdown"] = breakdown.to_dict()
            await self._projects.save(project)
            await self._transactor.commit()
        except BaseException:
            await self._transactor.rollback()
            raise
        return breakdown

    @staticmethod
    def _premise_and_logline(project: Any) -> tuple[str, str]:
        """Resolve premise/logline from settings, falling back to the brief."""
        settings = project.settings if isinstance(project.settings, dict) else {}
        brief = project.creative_brief

        def _first(*values: Any) -> str:
            for value in values:
                if value is not None and str(value).strip():
                    return str(value).strip()
            return ""

        logline = _first(
            getattr(brief, "logline", None), settings.get("logline")
        )
        premise = _first(
            settings.get("premise"),
            getattr(brief, "premise", None),
            settings.get("logline"),
            getattr(brief, "logline", None),
        )
        return premise, logline


__all__ = [
    "CANONICAL_SCENE_DURATION_SECONDS",
    "CANONICAL_TOTAL_SCENES",
    "DEFAULT_SLUG",
    "PREMISE",
    "BreakdownAct",
    "BreakdownScene",
    "SceneBreakdown",
    "SceneBreakdownCommand",
    "SceneBreakdownService",
    "build_scene_breakdown",
    "compute_scene_timing",
    "normalize_slugline",
]
