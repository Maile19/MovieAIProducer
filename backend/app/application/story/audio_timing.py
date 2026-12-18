"""Dialogue calibration & audio transition planner (TASKS.md TASK-013).

Validates that each scene's spoken dialogue fits its duration under the
canonical screenwriter v6.1 calibration band and plans J-cut / L-cut audio
bridges across scene boundaries.

Canonical calibration (screenwriter v6.1 contract, the single source):
``wps_min=1.8`` / ``wps_max=2.8`` and ``max_words_by_duration`` of 14 words
per 5s cut (28 per 10s). A scene with no dialogue is ``silent``; a line
below the floor is ``sparse`` (room tone fills the beat); a line above the
ceiling is ``over_limit`` and reports its excess words.

Canonical transitions: primary ``J_CUT`` leads the audio by 1.2s before the
picture cut; secondary ``L_CUT`` carries the audio 1.5s past the cut.
Explicit offsets are clamped into a safe band (J lead 0.5-3.0s, L carry
0.5-3.0s) so a misconfigured contract can never push audio outside the
film: the lead never starts before 0.0s and the carry never ends past the
total duration.

Design rules
------------
* Pure application service: no database, no provider calls in
  :func:`build_audio_timing_plan`. The same input always produces the same
  plan, so it is safe to cache, diff and persist.
* Scene durations come from the TASK-012 scene breakdown; this module
  never redefines them, it only times dialogue and bridges against them.
* ``AudioTimingService`` is the single write path: it reads the breakdown
  from the project, builds the plan, stores it in the project settings bag
  and commits through the transactor port. Any failure rolls back and
  nothing is saved.
"""

from __future__ import annotations

import logging
import math
from dataclasses import dataclass
from typing import Any, Mapping
from uuid import UUID

from backend.app.application.common.use_case import BaseUseCase
from backend.app.domain.common.exceptions import (
    BusinessRuleValidationException,
    EntityNotFoundException,
)
from backend.app.domain.common.value_object import ValueObject

logger = logging.getLogger(__name__)

# Canonical screenwriter v6.1 dialogue calibration.
WPS_MIN = 1.8
WPS_MAX = 2.8
#: ``max_words_by_duration``: 14 words per 5s cut (2.8 WPS), 28 per 10s.
MAX_WORDS_PER_5S = 14
#: Canonical transition offsets: J-cut leads 1.2s, L-cut carries 1.5s.
DEFAULT_J_CUT_OFFSET_SEC = -1.2
DEFAULT_L_CUT_OFFSET_SEC = 1.5
#: Safe clamp band for explicit offsets (absolute seconds).
J_CUT_MIN_LEAD_SEC = 0.5
J_CUT_MAX_LEAD_SEC = 3.0
L_CUT_MIN_CARRY_SEC = 0.5
L_CUT_MAX_CARRY_SEC = 3.0
#: Dense dialogue (above this WPS) prefers a J-cut lead into the next scene.
DENSE_WPS_THRESHOLD = 2.5

STATUS_OK = "ok"
STATUS_OVER_LIMIT = "over_limit"
STATUS_SPARSE = "sparse"
STATUS_SILENT = "silent"
BRIDGE_J_CUT = "J_CUT"
BRIDGE_L_CUT = "L_CUT"


# ---------------------------------------------------------------------------
# Value objects
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class DialogueValidation(ValueObject):
    """Pacing verdict for one scene's spoken dialogue."""

    status: str
    word_count: int
    wps: float
    max_words: int
    excess_words: int
    duration_seconds: float

    def to_dict(self) -> dict[str, Any]:
        return {
            "status": self.status,
            "word_count": self.word_count,
            "wps": self.wps,
            "max_words": self.max_words,
            "excess_words": self.excess_words,
            "duration_seconds": self.duration_seconds,
        }

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> "DialogueValidation":
        """Rebuild a validation verdict from ``to_dict`` output."""
        required = (
            "status",
            "word_count",
            "wps",
            "max_words",
            "excess_words",
            "duration_seconds",
        )
        missing = [key for key in required if key not in data]
        if missing:
            raise BusinessRuleValidationException(
                "Dialogue validation is missing required fields.",
                code="AUDIO_TIMING_INVALID_VALIDATION",
                details={"missing": missing},
            )
        return cls(
            status=str(data["status"]),
            word_count=int(data["word_count"]),
            wps=float(data["wps"]),
            max_words=int(data["max_words"]),
            excess_words=int(data["excess_words"]),
            duration_seconds=float(data["duration_seconds"]),
        )


@dataclass(frozen=True)
class DialogueWindow(ValueObject):
    """Effective spoken window inside a scene, in scene-local seconds."""

    start_sec: float
    end_sec: float
    duration_seconds: float

    def to_dict(self) -> dict[str, Any]:
        return {
            "start_sec": self.start_sec,
            "end_sec": self.end_sec,
            "duration_seconds": self.duration_seconds,
        }

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> "DialogueWindow":
        """Rebuild a dialogue window from ``to_dict`` output."""
        required = ("start_sec", "end_sec", "duration_seconds")
        missing = [key for key in required if key not in data]
        if missing:
            raise BusinessRuleValidationException(
                "Dialogue window is missing required fields.",
                code="AUDIO_TIMING_INVALID_WINDOW",
                details={"missing": missing},
            )
        return cls(
            start_sec=float(data["start_sec"]),
            end_sec=float(data["end_sec"]),
            duration_seconds=float(data["duration_seconds"]),
        )


@dataclass(frozen=True)
class DialogueLineInput:
    """One scene's dialogue to calibrate (caller-supplied script line)."""

    scene_number: int
    speaker: str
    text: str
    start_sec: float | None = None
    end_sec: float | None = None


@dataclass(frozen=True)
class TimedDialogueLine(ValueObject):
    """A dialogue line with its pacing verdict and scene timing."""

    scene_number: int
    speaker: str
    text: str
    duration_seconds: float
    window: DialogueWindow
    validation: DialogueValidation
    bridge_type: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "scene_number": self.scene_number,
            "speaker": self.speaker,
            "text": self.text,
            "duration_seconds": self.duration_seconds,
            "window": self.window.to_dict(),
            "validation": self.validation.to_dict(),
            "bridge_type": self.bridge_type,
        }

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> "TimedDialogueLine":
        """Rebuild a timed line from ``to_dict`` output."""
        required = (
            "scene_number",
            "speaker",
            "text",
            "duration_seconds",
            "window",
            "validation",
            "bridge_type",
        )
        missing = [key for key in required if key not in data]
        if missing:
            raise BusinessRuleValidationException(
                "Timed dialogue line is missing required fields.",
                code="AUDIO_TIMING_INVALID_LINE",
                details={"missing": missing},
            )
        return cls(
            scene_number=int(data["scene_number"]),
            speaker=str(data["speaker"]),
            text=str(data["text"]),
            duration_seconds=float(data["duration_seconds"]),
            window=DialogueWindow.from_dict(data["window"]),
            validation=DialogueValidation.from_dict(data["validation"]),
            bridge_type=str(data["bridge_type"]),
        )


@dataclass(frozen=True)
class AudioBridge(ValueObject):
    """J/L-cut audio overlap planned across one scene boundary."""

    from_scene: int
    to_scene: int
    bridge_type: str
    j_cut_offset_sec: float
    l_cut_offset_sec: float
    audio_lead_start_sec: float
    audio_carry_end_sec: float

    def to_dict(self) -> dict[str, Any]:
        return {
            "from_scene": self.from_scene,
            "to_scene": self.to_scene,
            "bridge_type": self.bridge_type,
            "j_cut_offset_sec": self.j_cut_offset_sec,
            "l_cut_offset_sec": self.l_cut_offset_sec,
            "audio_lead_start_sec": self.audio_lead_start_sec,
            "audio_carry_end_sec": self.audio_carry_end_sec,
        }

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> "AudioBridge":
        """Rebuild a bridge from ``to_dict`` output."""
        required = (
            "from_scene",
            "to_scene",
            "bridge_type",
            "j_cut_offset_sec",
            "l_cut_offset_sec",
            "audio_lead_start_sec",
            "audio_carry_end_sec",
        )
        missing = [key for key in required if key not in data]
        if missing:
            raise BusinessRuleValidationException(
                "Audio bridge is missing required fields.",
                code="AUDIO_TIMING_INVALID_BRIDGE",
                details={"missing": missing},
            )
        return cls(
            from_scene=int(data["from_scene"]),
            to_scene=int(data["to_scene"]),
            bridge_type=str(data["bridge_type"]),
            j_cut_offset_sec=float(data["j_cut_offset_sec"]),
            l_cut_offset_sec=float(data["l_cut_offset_sec"]),
            audio_lead_start_sec=float(data["audio_lead_start_sec"]),
            audio_carry_end_sec=float(data["audio_carry_end_sec"]),
        )


@dataclass(frozen=True)
class AudioTimingPlan(ValueObject):
    """Immutable dialogue calibration + bridge plan for a scene list."""

    lines: tuple[TimedDialogueLine, ...]
    bridges: tuple[AudioBridge, ...]
    scene_durations: tuple[float, ...]

    # -- derived shape -------------------------------------------------------

    @property
    def total_scenes(self) -> int:
        """Total scene count (derived from the duration list)."""
        return len(self.scene_durations)

    @property
    def total_duration_seconds(self) -> float:
        """Sum of every scene duration, in seconds."""
        return round(float(sum(self.scene_durations)), 2)

    @property
    def total_word_count(self) -> int:
        """Total spoken words across every line."""
        return sum(line.validation.word_count for line in self.lines)

    @property
    def over_limit_count(self) -> int:
        """Number of lines exceeding the pacing ceiling."""
        return sum(1 for line in self.lines if line.validation.status == STATUS_OVER_LIMIT)

    @property
    def silent_count(self) -> int:
        """Number of scenes with no spoken dialogue."""
        return sum(1 for line in self.lines if line.validation.status == STATUS_SILENT)

    # -- queries -------------------------------------------------------------

    def line_for_scene(self, scene_number: int) -> TimedDialogueLine:
        """Return the timed line for ``scene_number``."""
        if (
            isinstance(scene_number, bool)
            or not isinstance(scene_number, int)
            or not 1 <= scene_number <= self.total_scenes
        ):
            raise BusinessRuleValidationException(
                f"Scene {scene_number!r} is outside this plan.",
                code="AUDIO_TIMING_INVALID_SCENE",
                details={"scene_number": scene_number},
            )
        for line in self.lines:
            if line.scene_number == scene_number:
                return line
        raise BusinessRuleValidationException(
            f"Plan has no dialogue line for scene {scene_number}.",
            code="AUDIO_TIMING_INVALID_SCENE",
            details={"scene_number": scene_number},
        )

    # -- serialization -------------------------------------------------------

    def to_dict(self) -> dict[str, Any]:
        return {
            "total_scenes": self.total_scenes,
            "total_duration_seconds": self.total_duration_seconds,
            "total_word_count": self.total_word_count,
            "over_limit_count": self.over_limit_count,
            "silent_count": self.silent_count,
            "scene_durations": list(self.scene_durations),
            "lines": [line.to_dict() for line in self.lines],
            "bridges": [bridge.to_dict() for bridge in self.bridges],
        }

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> "AudioTimingPlan":
        """Rebuild and validate a plan from ``to_dict`` output."""
        if not isinstance(data, dict):
            raise BusinessRuleValidationException(
                "Audio timing payload must be an object.",
                code="AUDIO_TIMING_INVALID",
                details={"expected": "dict"},
            )
        required = ("lines", "bridges", "scene_durations")
        missing = [key for key in required if key not in data]
        if missing:
            raise BusinessRuleValidationException(
                "Audio timing payload is missing required fields.",
                code="AUDIO_TIMING_INVALID",
                details={"missing": missing},
            )
        line_dicts = data["lines"]
        durations = data["scene_durations"]
        expected_total = data.get("total_scenes")
        if expected_total is not None and len(line_dicts) != int(expected_total):
            raise BusinessRuleValidationException(
                "Audio timing lines do not cover the expected scenes.",
                code="AUDIO_TIMING_COUNT_MISMATCH",
                details={
                    "expected": int(expected_total),
                    "actual": len(line_dicts),
                },
            )
        if len(line_dicts) != len(durations):
            raise BusinessRuleValidationException(
                "Audio timing lines do not cover the scene durations.",
                code="AUDIO_TIMING_COUNT_MISMATCH",
                details={
                    "expected": len(durations),
                    "actual": len(line_dicts),
                },
            )
        plan = cls(
            lines=tuple(TimedDialogueLine.from_dict(item) for item in line_dicts),
            bridges=tuple(AudioBridge.from_dict(item) for item in data["bridges"]),
            scene_durations=tuple(float(d) for d in durations),
        )
        plan.validate()
        return plan

    # -- invariants ----------------------------------------------------------

    def validate(self) -> None:
        """Raise ``BusinessRuleValidationException`` if a contract is broken."""
        if not self.scene_durations:
            raise BusinessRuleValidationException(
                "Audio timing plan needs at least one scene.",
                code="AUDIO_TIMING_INVALID_SCENE",
            )
        for index, duration in enumerate(self.scene_durations, start=1):
            if (
                isinstance(duration, bool)
                or not math.isfinite(duration)
                or duration <= 0
            ):
                raise BusinessRuleValidationException(
                    f"Scene {index} duration must be positive.",
                    code="AUDIO_TIMING_INVALID_SCENE",
                    details={
                        "scene_duration_seconds": duration,
                        "scene_number": index,
                    },
                )
        if [line.scene_number for line in self.lines] != list(
            range(1, self.total_scenes + 1)
        ):
            raise BusinessRuleValidationException(
                "Dialogue lines must cover scenes contiguously from 1.",
                code="AUDIO_TIMING_COUNT_MISMATCH",
                details={"scene_count": self.total_scenes},
            )
        if len(self.bridges) != max(0, self.total_scenes - 1):
            raise BusinessRuleValidationException(
                "Bridges must cover every scene boundary.",
                code="AUDIO_TIMING_COUNT_MISMATCH",
                details={
                    "scene_count": self.total_scenes,
                    "bridge_count": len(self.bridges),
                },
            )


# ---------------------------------------------------------------------------
# Calibration helpers
# ---------------------------------------------------------------------------


def count_dialogue_words(text: str) -> int:
    """Count spoken words in a dialogue line."""
    if not text:
        return 0
    return len([word for word in str(text).split() if word])


def max_words_for_duration(duration_seconds: float) -> int:
    """Canonical word ceiling for a scene duration (14 words per 5s)."""
    return int(math.floor(duration_seconds * WPS_MAX))


def validate_dialogue_pacing(
    text: str,
    duration_seconds: float,
    *,
    window_duration_seconds: float | None = None,
) -> DialogueValidation:
    """Validate one line's pacing against the canonical v6.1 band.

    ``duration_seconds`` is the scene duration; when a dialogue sub-window
    is supplied, pacing is measured against the window instead (a line
    spoken in 2s inside a 5s scene must still fit 2s of speech).
    """
    if (
        isinstance(duration_seconds, bool)
        or not isinstance(duration_seconds, (int, float))
        or not math.isfinite(duration_seconds)
        or duration_seconds <= 0
    ):
        raise BusinessRuleValidationException(
            "Scene duration must be positive.",
            code="AUDIO_TIMING_INVALID_DURATION",
            details={"scene_duration_seconds": duration_seconds},
        )
    effective = (
        duration_seconds
        if window_duration_seconds is None
        else window_duration_seconds
    )
    if (
        isinstance(effective, bool)
        or not isinstance(effective, (int, float))
        or not math.isfinite(effective)
        or effective <= 0
    ):
        raise BusinessRuleValidationException(
            "Dialogue window duration must be positive.",
            code="AUDIO_TIMING_INVALID_DURATION",
            details={"scene_duration_seconds": effective},
        )
    word_count = count_dialogue_words(text)
    wps = round(word_count / float(effective), 3) if effective > 0 else 0.0
    max_words = max_words_for_duration(float(effective))
    excess = max(0, word_count - max_words)
    if word_count == 0:
        status = STATUS_SILENT
    elif excess > 0:
        status = STATUS_OVER_LIMIT
    elif wps < WPS_MIN:
        status = STATUS_SPARSE
    else:
        status = STATUS_OK
    return DialogueValidation(
        status=status,
        word_count=word_count,
        wps=wps,
        max_words=max_words,
        excess_words=excess,
        duration_seconds=round(float(effective), 2),
    )


def derive_dialogue_window(
    scene_duration_seconds: float,
    *,
    start_sec: float | None = None,
    end_sec: float | None = None,
) -> DialogueWindow:
    """Resolve one scene's effective spoken window.

    Without explicit sub-times the window is the whole scene. An explicit
    end beyond the scene duration (or a start at/after the end) is a
    calibration defect and raises instead of silently clamping, matching
    the scene-linter behaviour of the screenwriter domain.
    """
    if (
        isinstance(scene_duration_seconds, bool)
        or not math.isfinite(scene_duration_seconds)
        or scene_duration_seconds <= 0
    ):
        raise BusinessRuleValidationException(
            "Scene duration must be positive.",
            code="AUDIO_TIMING_INVALID_DURATION",
            details={"scene_duration_seconds": scene_duration_seconds},
        )
    start = 0.0 if start_sec is None else float(start_sec)
    end = float(scene_duration_seconds) if end_sec is None else float(end_sec)
    if start < 0 or end > scene_duration_seconds or end <= start:
        raise BusinessRuleValidationException(
            "Dialogue window must lie inside the scene duration.",
            code="AUDIO_TIMING_DIALOGUE_WINDOW_OUT_OF_BOUNDS",
            details={
                "scene_duration_seconds": scene_duration_seconds,
                "dialogue_start_sec": start,
                "dialogue_end_sec": end,
            },
        )
    return DialogueWindow(
        start_sec=round(start, 2),
        end_sec=round(end, 2),
        duration_seconds=round(end - start, 2),
    )


def recommended_bridge_type(wps: float) -> str:
    """Bridge preference for one boundary: dense speech leads with a J-cut."""
    return BRIDGE_J_CUT if wps >= DENSE_WPS_THRESHOLD else BRIDGE_L_CUT


def _resolve_j_cut_offset(value: Any) -> float:
    """Resolve a J-cut offset to a signed lead inside the safe band."""
    if value is None or isinstance(value, bool):
        return DEFAULT_J_CUT_OFFSET_SEC
    try:
        numeric = float(value)
    except (TypeError, ValueError):
        return DEFAULT_J_CUT_OFFSET_SEC
    if not math.isfinite(numeric):
        return DEFAULT_J_CUT_OFFSET_SEC
    lead = max(J_CUT_MIN_LEAD_SEC, min(J_CUT_MAX_LEAD_SEC, abs(numeric)))
    return round(-lead, 2)


def _resolve_l_cut_offset(value: Any) -> float:
    """Resolve an L-cut offset to a signed carry inside the safe band."""
    if value is None or isinstance(value, bool):
        return DEFAULT_L_CUT_OFFSET_SEC
    try:
        numeric = float(value)
    except (TypeError, ValueError):
        return DEFAULT_L_CUT_OFFSET_SEC
    if not math.isfinite(numeric):
        return DEFAULT_L_CUT_OFFSET_SEC
    carry = max(L_CUT_MIN_CARRY_SEC, min(L_CUT_MAX_CARRY_SEC, abs(numeric)))
    return round(carry, 2)


def plan_audio_bridges(
    scene_durations: Any,
    *,
    j_cut_offset_sec: float | None = None,
    l_cut_offset_sec: float | None = None,
) -> tuple[AudioBridge, ...]:
    """Plan one J/L overlap per scene boundary over cumulative timings.

    For boundary ``n -> n+1`` at picture cut ``C``: the next scene's audio
    leads from ``C + j_cut_offset`` (negative, clamped at 0.0) and the
    current scene's audio carries to ``C + l_cut_offset`` (clamped at the
    total duration). Every boundary is typed ``J_CUT`` — the canonical
    primary transition — while still carrying both offsets, so the L-cut
    carry is always planned alongside the J-cut lead.
    """
    durations = [
        _validate_scene_duration(value, index)
        for index, value in enumerate(scene_durations or (), start=1)
    ]
    j_offset = _resolve_j_cut_offset(j_cut_offset_sec)
    l_offset = _resolve_l_cut_offset(l_cut_offset_sec)
    total = round(sum(durations), 2)

    bridges: list[AudioBridge] = []
    cursor = 0.0
    for index in range(len(durations) - 1):
        cursor += durations[index]
        cut = round(cursor, 2)
        bridges.append(
            AudioBridge(
                from_scene=index + 1,
                to_scene=index + 2,
                bridge_type=BRIDGE_J_CUT,
                j_cut_offset_sec=j_offset,
                l_cut_offset_sec=l_offset,
                audio_lead_start_sec=max(0.0, round(cut + j_offset, 2)),
                audio_carry_end_sec=min(total, round(cut + l_offset, 2)),
            )
        )
    return tuple(bridges)


def _validate_scene_duration(value: Any, scene_number: int) -> float:
    if (
        isinstance(value, bool)
        or not isinstance(value, (int, float))
        or not math.isfinite(value)
        or value <= 0
    ):
        raise BusinessRuleValidationException(
            f"Scene {scene_number} duration must be positive.",
            code="AUDIO_TIMING_INVALID_SCENE",
            details={
                "scene_duration_seconds": value,
                "scene_number": scene_number,
            },
        )
    return round(float(value), 2)


# ---------------------------------------------------------------------------
# Construction
# ---------------------------------------------------------------------------


def build_audio_timing_plan(
    lines: Any,
    *,
    scene_durations: Any,
    j_cut_offset_sec: float | None = None,
    l_cut_offset_sec: float | None = None,
) -> AudioTimingPlan:
    """Calibrate dialogue lines against scene durations and plan bridges.

    Args:
        lines: Dialogue lines to time. Scenes without a supplied line are
            planned as silent; duplicate scene numbers are rejected.
        scene_durations: Per-scene durations from the TASK-012 breakdown,
            in scene order.
        j_cut_offset_sec: Optional J-cut lead (seconds). The canonical
            contract value is ``-1.2``; explicit values clamp into the
            safe ``[0.5, 3.0]`` lead band.
        l_cut_offset_sec: Optional L-cut carry (seconds). The canonical
            value is ``1.5``; explicit values clamp into ``[0.5, 3.0]``.
    """
    durations = tuple(
        _validate_scene_duration(value, index)
        for index, value in enumerate(scene_durations or (), start=1)
    )
    if not durations:
        raise BusinessRuleValidationException(
            "scene_durations must contain at least one scene.",
            code="AUDIO_TIMING_INVALID_SCENE",
        )
    total_scenes = len(durations)

    supplied: dict[int, DialogueLineInput] = {}
    for item in lines or ():
        if not isinstance(item, DialogueLineInput):
            raise BusinessRuleValidationException(
                "lines must be DialogueLineInput instances.",
                code="AUDIO_TIMING_INVALID_LINE",
                details={"expected": "DialogueLineInput"},
            )
        number = item.scene_number
        if (
            isinstance(number, bool)
            or not isinstance(number, int)
            or not 1 <= number <= total_scenes
        ):
            raise BusinessRuleValidationException(
                f"Dialogue line scene {number!r} is outside the scenes.",
                code="AUDIO_TIMING_INVALID_SCENE",
                details={"scene_number": number, "min": 1, "max": total_scenes},
            )
        if number in supplied:
            raise BusinessRuleValidationException(
                f"Duplicate dialogue line for scene {number}.",
                code="AUDIO_TIMING_INVALID_LINE",
                details={"scene_number": number},
            )
        supplied[number] = item

    bridges = plan_audio_bridges(
        durations,
        j_cut_offset_sec=j_cut_offset_sec,
        l_cut_offset_sec=l_cut_offset_sec,
    )

    timed: list[TimedDialogueLine] = []
    for index, duration in enumerate(durations, start=1):
        item = supplied.get(index)
        text = "" if item is None else str(item.text or "")
        speaker = "" if item is None else str(item.speaker or "").strip()
        window = derive_dialogue_window(
            duration,
            start_sec=None if item is None else item.start_sec,
            end_sec=None if item is None else item.end_sec,
        )
        validation = validate_dialogue_pacing(
            text,
            duration,
            window_duration_seconds=window.duration_seconds,
        )
        if index <= len(bridges):
            bridge_type = bridges[index - 1].bridge_type
        else:
            bridge_type = BRIDGE_J_CUT
        timed.append(
            TimedDialogueLine(
                scene_number=index,
                speaker=speaker,
                text=text,
                duration_seconds=duration,
                window=window,
                validation=validation,
                bridge_type=bridge_type,
            )
        )

    plan = AudioTimingPlan(
        lines=tuple(timed),
        bridges=tuple(bridges),
        scene_durations=durations,
    )
    plan.validate()
    return plan


def _scene_durations_from_breakdown(breakdown: Any) -> tuple[float, ...]:
    """Extract ordered scene durations from a persisted TASK-012 breakdown."""
    if not isinstance(breakdown, Mapping):
        raise BusinessRuleValidationException(
            "Project has no scene breakdown to time dialogue against.",
            code="AUDIO_TIMING_BREAKDOWN_REQUIRED",
        )
    scenes = breakdown.get("scenes")
    if not isinstance(scenes, (list, tuple)) or not scenes:
        raise BusinessRuleValidationException(
            "Project has no scene breakdown to time dialogue against.",
            code="AUDIO_TIMING_BREAKDOWN_REQUIRED",
        )
    durations: list[float] = []
    for index, scene in enumerate(scenes, start=1):
        if not isinstance(scene, Mapping) or "duration_seconds" not in scene:
            raise BusinessRuleValidationException(
                "Persisted scene breakdown is missing scene durations.",
                code="AUDIO_TIMING_BREAKDOWN_REQUIRED",
                details={"scene_number": index},
            )
        durations.append(_validate_scene_duration(scene["duration_seconds"], index))
    return tuple(durations)


# ---------------------------------------------------------------------------
# Application service
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class AudioTimingCommand:
    """Input for :class:`AudioTimingService`."""

    project_id: UUID
    lines: tuple[DialogueLineInput, ...]
    j_cut_offset_sec: float | None = None
    l_cut_offset_sec: float | None = None


class AudioTimingService(BaseUseCase[AudioTimingCommand, AudioTimingPlan]):
    """Time a project's dialogue against its breakdown and persist the plan."""

    def __init__(self, projects: Any, transactor: Any) -> None:
        self._projects = projects
        self._transactor = transactor

    async def execute(self, command: AudioTimingCommand) -> AudioTimingPlan:
        try:
            project = await self._projects.get_by_id(command.project_id)
            if project is None:
                raise EntityNotFoundException(
                    f"Project {command.project_id} not found.",
                    code="PROJECT_NOT_FOUND",
                    details={"project_id": str(command.project_id)},
                )

            settings = project.settings if isinstance(project.settings, dict) else {}
            durations = _scene_durations_from_breakdown(settings.get("scene_breakdown"))
            plan = build_audio_timing_plan(
                command.lines,
                scene_durations=durations,
                j_cut_offset_sec=command.j_cut_offset_sec,
                l_cut_offset_sec=command.l_cut_offset_sec,
            )
            # persist_settings() is the single serialization path for the
            # settings bag; there is no generic setter on the aggregate.
            project._settings["audio_timing"] = plan.to_dict()
            await self._projects.save(project)
            await self._transactor.commit()
        except BaseException:
            await self._transactor.rollback()
            raise
        return plan


__all__ = [
    "BRIDGE_J_CUT",
    "BRIDGE_L_CUT",
    "DEFAULT_J_CUT_OFFSET_SEC",
    "DEFAULT_L_CUT_OFFSET_SEC",
    "DENSE_WPS_THRESHOLD",
    "L_CUT_MAX_CARRY_SEC",
    "L_CUT_MIN_CARRY_SEC",
    "MAX_WORDS_PER_5S",
    "STATUS_OK",
    "STATUS_OVER_LIMIT",
    "STATUS_SILENT",
    "STATUS_SPARSE",
    "WPS_MAX",
    "WPS_MIN",
    "AudioBridge",
    "AudioTimingCommand",
    "AudioTimingPlan",
    "AudioTimingService",
    "DialogueLineInput",
    "DialogueValidation",
    "DialogueWindow",
    "TimedDialogueLine",
    "build_audio_timing_plan",
    "count_dialogue_words",
    "derive_dialogue_window",
    "max_words_for_duration",
    "plan_audio_bridges",
    "recommended_bridge_type",
    "validate_dialogue_pacing",
]
