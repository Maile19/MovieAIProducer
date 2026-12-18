"""50-scene structural breakdown engine (TASKS.md TASK-012).

Turns a story arc into the canonical scene list: exactly ``total_scenes``
scenes (50 by default), each carrying an act code, beat type, slugline and
timecode range. Scene durations follow the Screenwriter v6.1 dynamic
convention (``< 10s`` per scene): an explicit valid duration is preserved
verbatim, values ``>= 10s`` clamp to ``9.0s`` with a
``scene_duration_clamped`` warning/flag, and missing/invalid values derive
a per-scene duration from act pacing and beat content in ``[6.0, 9.5]``.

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

import logging
import math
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

logger = logging.getLogger(__name__)

CANONICAL_TOTAL_SCENES = 50
#: Legacy flat duration retained only so persisted payloads and imports
#: referencing it keep working; breakdowns no longer default to or pin to it.
CANONICAL_SCENE_DURATION_SECONDS = 5.0
#: Dynamic ``< 10s`` convention, mirroring Screenwriter v6.1
#: (``screenwriter.SCENE_DURATION_*``): derived durations band to
#: ``[SCENE_DURATION_MIN_SECONDS, SCENE_DURATION_MAX_SECONDS]`` and explicit
#: values ``>= SCENE_DURATION_STRICT_MAX_SECONDS`` clamp to
#: ``SCENE_DURATION_CLAMP_SECONDS``.
SCENE_DURATION_STRICT_MAX_SECONDS = 10.0
SCENE_DURATION_MAX_SECONDS = 9.5
SCENE_DURATION_MIN_SECONDS = 6.0
SCENE_DURATION_CLAMP_SECONDS = 9.0
#: Per-act pacing bases, mirroring ``screenwriter._determine_scene_duration``.
_ACT_DURATION_BASE_SECONDS: dict[int, float] = {1: 7.0, 2: 8.0, 3: 8.5, 4: 9.0}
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
    """Immutable 50-scene structural breakdown of a story arc.

    ``duration_per_scene_seconds`` is the uniform scene duration when an
    explicit duration was supplied (or clamped); for derived dynamic
    breakdowns it is the rounded mean of the per-scene durations.
    ``scene_duration_clamped`` is True when an explicit ``>= 10s`` input
    was clamped to the ``9.0s`` dynamic ceiling.
    """

    premise: str
    title: str
    logline: str
    duration_per_scene_seconds: float
    scenes: tuple[BreakdownScene, ...]
    acts: tuple[BreakdownAct, ...]
    scene_duration_clamped: bool = False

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
            "scene_duration_clamped": self.scene_duration_clamped,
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
        rebuilt_scenes = tuple(BreakdownScene.from_dict(item) for item in scene_dicts)
        raw_per_scene = data.get("duration_per_scene_seconds")
        if raw_per_scene is None:
            # Legacy payloads without the field: infer from the scenes
            # (uniform value, else rounded mean) instead of assuming 5.0s.
            if rebuilt_scenes:
                per_scene = round(
                    sum(s.duration_seconds for s in rebuilt_scenes)
                    / len(rebuilt_scenes),
                    2,
                )
            else:
                per_scene = SCENE_DURATION_CLAMP_SECONDS
        elif isinstance(raw_per_scene, bool):
            raise BusinessRuleValidationException(
                "Scene duration must be a number strictly under 10 seconds.",
                code="SCENE_BREAKDOWN_INVALID_DURATION",
                details={"scene_duration_seconds": raw_per_scene},
            )
        else:
            per_scene = float(raw_per_scene)
        breakdown = cls(
            premise=str(data["premise"]),
            title=str(data.get("title", "")),
            logline=str(data.get("logline", "")),
            duration_per_scene_seconds=per_scene,
            scenes=rebuilt_scenes,
            acts=tuple(BreakdownAct.from_dict(item) for item in data["acts"]),
            scene_duration_clamped=bool(
                data.get("scene_duration_clamped", data.get("duration_clamped", False))
            ),
        )
        breakdown.validate()
        return breakdown

    # -- invariants ----------------------------------------------------------

    def validate(self) -> None:
        """Raise ``BusinessRuleValidationException`` if a contract is broken."""
        per_scene = self.duration_per_scene_seconds
        if (
            isinstance(per_scene, bool)
            or not isinstance(per_scene, (int, float))
            or not math.isfinite(per_scene)
            or not 0 < per_scene < SCENE_DURATION_STRICT_MAX_SECONDS
        ):
            raise BusinessRuleValidationException(
                "Scene duration must be positive and strictly under 10 seconds.",
                code="SCENE_BREAKDOWN_INVALID_DURATION",
                details={"scene_duration_seconds": per_scene},
            )
        for scene in self.scenes:
            duration = scene.duration_seconds
            if (
                isinstance(duration, bool)
                or not isinstance(duration, (int, float))
                or not math.isfinite(duration)
                or not 0 < duration < SCENE_DURATION_STRICT_MAX_SECONDS
            ):
                raise BusinessRuleValidationException(
                    f"Scene {scene.scene_number} duration must be positive "
                    "and strictly under 10 seconds.",
                    code="SCENE_BREAKDOWN_INVALID_DURATION",
                    details={
                        "scene_duration_seconds": duration,
                        "scene_number": scene.scene_number,
                    },
                )
        if self.scenes:
            unique = {round(s.duration_seconds, 2) for s in self.scenes}
            if len(unique) == 1:
                expected = next(iter(unique))
            else:
                expected = round(
                    sum(s.duration_seconds for s in self.scenes) / len(self.scenes),
                    2,
                )
            if round(per_scene, 2) != expected:
                raise BusinessRuleValidationException(
                    "duration_per_scene_seconds must match the scene durations.",
                    code="SCENE_BREAKDOWN_INVALID_DURATION",
                    details={
                        "scene_duration_seconds": per_scene,
                        "expected": expected,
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


def _resolve_explicit_duration(value: Any) -> tuple[float | None, bool]:
    """Resolve an explicit per-scene duration to a strict ``< 10s`` value.

    Returns ``(seconds, clamped)``. A positive finite value ``< 10`` is
    preserved (rounded to 2dp, ``clamped=False``). Values ``>= 10`` clamp
    to ``9.0s`` with a ``scene_duration_clamped`` warning. ``None``,
    booleans, non-numeric and non-positive values return ``(None, False)``
    meaning "no explicit duration": callers derive one dynamically.
    Mirrors ``screenwriter.resolve_dynamic_duration`` semantics.
    """
    if value is None or isinstance(value, bool):
        return None, False
    try:
        numeric = float(value)  # type: ignore[arg-type]
    except (TypeError, ValueError):
        return None, False
    if math.isnan(numeric) or math.isinf(numeric) or numeric <= 0:
        return None, False
    if numeric >= SCENE_DURATION_STRICT_MAX_SECONDS:
        logger.warning(
            "scene_duration_clamped raw=%s resolved=%s reason=>=10s",
            value,
            SCENE_DURATION_CLAMP_SECONDS,
        )
        return SCENE_DURATION_CLAMP_SECONDS, True
    return round(numeric, 2), False


def derive_breakdown_scene_duration(
    act_number: int,
    *,
    narrative_function: str = "",
    is_key_turn: bool = False,
    position_in_act: int = 0,
    act_scene_count: int = 1,
) -> float:
    """Derive one scene's dynamic duration from act pacing and beat content.

    Starts from the per-act base (mirroring
    ``screenwriter._determine_scene_duration``), adds a beat-content term
    from the narrative-function length, a within-act pacing ramp, and a
    key-turn bump, then bands the result to ``[6.0, 9.5]`` so it is always
    strictly ``< 10s`` and varies by scene instead of pinning to a flat
    constant. Deterministic: the same inputs always yield the same value.
    """
    base = _ACT_DURATION_BASE_SECONDS.get(act_number, 8.0)
    content_words = len(str(narrative_function or "").split())
    content_seconds = content_words / 20.0
    if act_scene_count > 1:
        ramp = 0.8 * (position_in_act / (act_scene_count - 1))
    else:
        ramp = 0.0
    key_bump = 0.5 if is_key_turn else 0.0
    raw = base + content_seconds * 0.5 + ramp * 0.5 + key_bump
    return round(
        max(SCENE_DURATION_MIN_SECONDS, min(SCENE_DURATION_MAX_SECONDS, raw)), 2
    )


def compute_scene_timing(
    scene_number: int,
    scene_duration_seconds: Any = None,
    *,
    available_seconds: float | None = None,
    durations: Any = None,
) -> tuple[float, float]:
    """Return ``(start_seconds, end_seconds)`` for a 1-based scene number.

    With ``durations`` (a per-scene duration sequence) the timing is the
    cumulative sum of preceding scenes, matching dynamic breakdowns.
    Otherwise ``scene_duration_seconds`` is the explicit uniform duration
    (``>= 10s`` clamps to ``9.0s``); it is required in that mode since a
    bare scene number carries no act/beat context to derive from.
    """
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
    if durations is not None:
        sequence = [float(d) for d in durations]
        for index, duration in enumerate(sequence, start=1):
            if (
                not math.isfinite(duration)
                or not 0 < duration < SCENE_DURATION_STRICT_MAX_SECONDS
            ):
                raise BusinessRuleValidationException(
                    "Scene durations must be positive and strictly under 10 seconds.",
                    code="SCENE_BREAKDOWN_INVALID_DURATION",
                    details={
                        "scene_duration_seconds": duration,
                        "scene_number": index,
                    },
                )
        if scene_number > len(sequence):
            raise BusinessRuleValidationException(
                "scene_number is outside the durations sequence.",
                code="SCENE_BREAKDOWN_INVALID_SCENE",
                details={"scene_number": scene_number},
            )
        start = round(sum(sequence[: scene_number - 1]), 2)
        return start, round(start + sequence[scene_number - 1], 2)
    uniform, _clamped = _resolve_explicit_duration(scene_duration_seconds)
    if uniform is None:
        raise BusinessRuleValidationException(
            "scene_duration_seconds must be a positive duration strictly "
            "under 10 seconds (or pass durations for cumulative timing).",
            code="SCENE_BREAKDOWN_INVALID_DURATION",
            details={"scene_duration_seconds": scene_duration_seconds},
        )
    start = round(float((scene_number - 1) * uniform), 2)
    return start, round(start + uniform, 2)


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
    scene_duration_seconds: float | None = None,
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
        scene_duration_seconds: Optional uniform per-scene duration. A
            positive value strictly under 10s is preserved verbatim;
            values ``>= 10s`` clamp to ``9.0s`` (flagged via
            ``scene_duration_clamped``); ``None``/missing/invalid values
            derive each scene's duration dynamically from act pacing and
            beat content, always strictly ``< 10s``.
        arc: Pre-built story arc driving act ranges and key turns.
        sluglines: Optional per-scene sluglines, keyed by scene number.
            Blank entries fall back to the deterministic default slugline.
    """
    premise_text = _clean_premise(premise)
    uniform_duration, duration_clamped = _resolve_explicit_duration(
        scene_duration_seconds
    )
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
    cursor_seconds = 0.0
    for act in acts:
        carry_beat: Any = None
        for position_in_act, scene_number in enumerate(
            range(act.scene_start, act.scene_end + 1)
        ):
            beat = beats_by_scene.get(scene_number)
            if beat is not None:
                carry_beat = beat
                beat_type = beat.beat_type
                is_key_turn = beat.beat_type in KEY_SCENE_TYPES
            else:
                beat_type = (
                    carry_beat.beat_type if carry_beat is not None else "development"
                )
                is_key_turn = False
            normalized = normalize_slugline(supplied.get(scene_number))
            if uniform_duration is not None:
                scene_duration = uniform_duration
            else:
                scene_duration = derive_breakdown_scene_duration(
                    act.ordinal,
                    narrative_function=(
                        carry_beat.narrative_function if carry_beat is not None else ""
                    ),
                    is_key_turn=is_key_turn,
                    position_in_act=position_in_act,
                    act_scene_count=act.scene_count,
                )
            start = cursor_seconds
            end = cursor_seconds + scene_duration
            cursor_seconds = end
            scenes.append(
                BreakdownScene(
                    scene_number=scene_number,
                    act_code=act.code,
                    act_number=act.ordinal,
                    beat_type=beat_type,
                    is_key_turn=is_key_turn,
                    slugline=normalized or DEFAULT_SLUG,
                    duration_seconds=scene_duration,
                    timecode_in=_format_timecode(start),
                    timecode_out=_format_timecode(end),
                )
            )

    if uniform_duration is not None:
        per_scene_seconds = uniform_duration
    elif scenes:
        per_scene_seconds = round(
            sum(scene.duration_seconds for scene in scenes) / len(scenes), 2
        )
    else:
        per_scene_seconds = SCENE_DURATION_CLAMP_SECONDS
    breakdown = SceneBreakdown(
        premise=premise_text,
        title=str(title or "").strip(),
        logline=str(logline or "").strip(),
        duration_per_scene_seconds=per_scene_seconds,
        scenes=tuple(scenes),
        acts=acts,
        scene_duration_clamped=duration_clamped,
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
    duration_seconds: float | None = None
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
    "SCENE_DURATION_CLAMP_SECONDS",
    "SCENE_DURATION_MAX_SECONDS",
    "SCENE_DURATION_MIN_SECONDS",
    "SCENE_DURATION_STRICT_MAX_SECONDS",
    "BreakdownAct",
    "BreakdownScene",
    "SceneBreakdown",
    "SceneBreakdownCommand",
    "SceneBreakdownService",
    "build_scene_breakdown",
    "compute_scene_timing",
    "derive_breakdown_scene_duration",
    "normalize_slugline",
]
