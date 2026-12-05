"""4-Act story curve generator (TASKS.md TASK-011).

Builds the dramatic skeleton of a film before a single scene is written: four
acts, the key plot turns (inciting incident, plot points, midpoint, all-is-lost,
climax and resolution) and the scene range of every act.

Design rules
------------
* Pure domain logic: no I/O, no clock, no randomness, no provider calls. The
  same input always produces the same arc, so it is safe to cache, diff and
  persist.
* The canonical blueprint is the 50-scene / 4-act structure used by the
  production pipeline (PROMPTS.md Step 3, UI_UX.md 4.2, guide.md):

      Act I    Scenes 01-12   The Setup & Catalyst
      Act II-A Scenes 13-25   Rising Action & Promise of Premise
      Act II-B Scenes 26-38   Descent & Dark Night of the Soul
      Act III  Scenes 39-50   Climax, Final Battle & Resolution

  Key turns: inciting incident 06, plot point 1 12, midpoint 25, all is
  lost 35, plot point 2 38, climax 45, resolution 50.

* Other totals (12-500) scale the same curve proportionally: acts split
  25/25/25/25 and every beat is mapped inside its own act. The canonical
  scene numbers above are preserved exactly for 50 scenes.
* Beats are structure, not prose. This module places dramatic beats and
  scene ranges; it never writes dialogue, camera language or shot lists.
  Downstream scene generation fills in the content.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any

from backend.app.domain.common.constants import (
    MAX_GENRE_TONE_LENGTH,
    MAX_LOGLINE_LENGTH,
    MAX_PREMISE_LENGTH,
    MAX_TITLE_LENGTH,
)
from backend.app.domain.common.exceptions import BusinessRuleValidationException
from backend.app.domain.common.value_object import ValueObject

CANONICAL_TOTAL_SCENES = 50
SUPPORTED_STRUCTURE_TYPES: tuple[str, ...] = ("4_act",)
MIN_TOTAL_SCENES = 12
MAX_TOTAL_SCENES = 500
ACT_COUNT = 4
ACT_CODES: tuple[str, ...] = ("I", "II-A", "II-B", "III")

#: Beat types that carry a named turn of the story; each must exist exactly once.
KEY_SCENE_TYPES: tuple[str, ...] = (
    "inciting_incident",
    "plot_point_1",
    "midpoint",
    "all_is_lost",
    "plot_point_2",
    "climax",
    "final_resolution",
)

KEY_SCENE_LABELS: dict[str, str] = {
    "inciting_incident": "Inciting Incident",
    "plot_point_1": "Plot Point 1",
    "midpoint": "Midpoint",
    "all_is_lost": "All Is Lost",
    "plot_point_2": "Plot Point 2",
    "climax": "Climax",
    "final_resolution": "Final Resolution",
}

#: Scene numbers of the canonical 50-scene blueprint, by beat type.
CANONICAL_KEY_SCENES: dict[str, int] = {
    "inciting_incident": 6,
    "plot_point_1": 12,
    "midpoint": 25,
    "all_is_lost": 35,
    "plot_point_2": 38,
    "climax": 45,
    "final_resolution": 50,
}


@dataclass(frozen=True)
class _BeatTemplate:
    """One dramatic beat in the canonical 50-scene blueprint."""

    code: str
    name: str
    narrative_function: str
    beat_type: str
    canonical_scene: int
    anchor: bool


@dataclass(frozen=True)
class _ActTemplate:
    """One act of the canonical 4-act blueprint."""

    code: str
    ordinal: int
    title: str
    summary: str
    accent: str
    scene_start: int
    scene_end: int
    beats: tuple[_BeatTemplate, ...]


_ACT_TEMPLATES: tuple[_ActTemplate, ...] = (
    _ActTemplate(
        code="I",
        ordinal=1,
        title="The Setup & Catalyst",
        summary="Ordinary World, Inciting Incident & Threshold Crossing",
        accent="slate",
        scene_start=1,
        scene_end=12,
        beats=(
            _BeatTemplate(
                "ORIGINAL_WORLD",
                "Ordinary World",
                "Establish the protagonist's normal life and the rules of the world.",
                "ordinary_world",
                1,
                False,
            ),
            _BeatTemplate(
                "WOUND_AND_WANT",
                "Wound & Want",
                "Reveal the protagonist's past wound and the desire that drives them.",
                "wound_and_want",
                2,
                False,
            ),
            _BeatTemplate(
                "WORLD_RULES",
                "World & Rules",
                "Show the tone, social order and quiet stakes of the story world.",
                "world_rules",
                3,
                False,
            ),
            _BeatTemplate(
                "HERO_INTRO",
                "Hero Introduction",
                "Introduce the protagonist through action and choice, not exposition.",
                "hero_introduction",
                4,
                False,
            ),
            _BeatTemplate(
                "ANTAGONIST_SHADOW",
                "Antagonist Shadow",
                "Plant the opposing force and the threat aimed at the protagonist's desire.",
                "antagonist_shadow",
                5,
                False,
            ),
            _BeatTemplate(
                "INCITING_INCIDENT",
                "Inciting Incident",
                "Break the ordinary world with the event that makes change unavoidable.",
                "inciting_incident",
                6,
                True,
            ),
            _BeatTemplate(
                "REFUSAL",
                "Refusal of the Call",
                "Show the cost of change and the protagonist's hesitation.",
                "refusal_of_the_call",
                7,
                False,
            ),
            _BeatTemplate(
                "ALLIES_OBSTACLES",
                "Allies & First Obstacles",
                "Introduce allies and the first complication of the new goal.",
                "allies_obstacles",
                8,
                False,
            ),
            _BeatTemplate(
                "DECISION_TO_ACT",
                "Decision to Act",
                "The protagonist commits to the goal and chooses the story.",
                "decision_to_act",
                9,
                False,
            ),
            _BeatTemplate(
                "STAKES_RAISED",
                "Stakes Raised",
                "Make failure costly and the goal urgent.",
                "stakes_raised",
                10,
                False,
            ),
            _BeatTemplate(
                "THRESHOLD_CROSSING",
                "Threshold Crossing",
                "Leave the ordinary world behind; there is no going back.",
                "threshold_crossing",
                11,
                False,
            ),
            _BeatTemplate(
                "PLOT_POINT_1",
                "Plot Point 1 / Break into Two",
                "Close Act I with a decisive turn into Act II.",
                "plot_point_1",
                12,
                True,
            ),
        ),
    ),
    _ActTemplate(
        code="II-A",
        ordinal=2,
        title="Rising Action & Promise of Premise",
        summary="Trials, First Obstacles & Midpoint Reversal",
        accent="cyan",
        scene_start=13,
        scene_end=25,
        beats=(
            _BeatTemplate(
                "NEW_WORLD",
                "New World / New Rules",
                "Establish the rules and pressures of the act's new environment.",
                "new_world",
                13,
                True,
            ),
            _BeatTemplate(
                "TRIALS",
                "Trials & Tests",
                "Escalate obstacles and force the protagonist to adapt.",
                "trials",
                15,
                False,
            ),
            _BeatTemplate(
                "ALLY_GROWTH",
                "Ally Development",
                "Deepen relationships and gather the capability the climax will need.",
                "ally_growth",
                17,
                False,
            ),
            _BeatTemplate(
                "COMPLICATIONS_MULTIPLY",
                "Complications Multiply",
                "Secondary conflicts tighten the pressure around the main goal.",
                "complications_multiply",
                19,
                False,
            ),
            _BeatTemplate(
                "STAKES_ESCALATE",
                "Stakes Escalate",
                "Raise the cost of failure beyond the original goal.",
                "stakes_escalate",
                21,
                False,
            ),
            _BeatTemplate(
                "ALLIES_ENDANGERED",
                "Allies Endangered",
                "Endanger a relationship to raise the emotional tension.",
                "allies_endangered",
                23,
                False,
            ),
            _BeatTemplate(
                "MIDPOINT_REVERSAL",
                "Midpoint Reversal",
                "Flip the story's stakes with a false victory or false defeat that redefines the goal.",
                "midpoint",
                25,
                True,
            ),
        ),
    ),
    _ActTemplate(
        code="II-B",
        ordinal=3,
        title="Descent & Dark Night of the Soul",
        summary="Midpoint Shift & The Crisis: All Is Lost, Plot Point 2",
        accent="violet",
        scene_start=26,
        scene_end=38,
        beats=(
            _BeatTemplate(
                "BAD_GUYS_CLOSE_IN",
                "Bad Guys Close In",
                "The antagonist gains the upper hand and the original plan fails.",
                "bad_guys_close_in",
                26,
                True,
            ),
            _BeatTemplate(
                "MAJOR_SETBACK",
                "Major Setback",
                "Lose a key resource, ally or hard-won advantage.",
                "major_setback",
                28,
                False,
            ),
            _BeatTemplate(
                "BETRAYAL",
                "Betrayal / Ally Loss",
                "A trusted character or alliance turns on the protagonist.",
                "betrayal",
                30,
                False,
            ),
            _BeatTemplate(
                "DESCENT_INTO_ABYSS",
                "Into the Abyss",
                "The protagonist faces the lowest point and complete isolation.",
                "abyss_descent",
                32,
                False,
            ),
            _BeatTemplate(
                "ALL_IS_LOST",
                "All Is Lost",
                "Everything valuable is lost and the goal seems impossible.",
                "all_is_lost",
                35,
                True,
            ),
            _BeatTemplate(
                "DARK_NIGHT_OF_THE_SOUL",
                "Dark Night of the Soul",
                "Confront the wound and choose a new understanding of the goal.",
                "dark_night_of_the_soul",
                37,
                False,
            ),
            _BeatTemplate(
                "PLOT_POINT_2",
                "Plot Point 2 / Revelation",
                "A revelation or new resolve reopens the goal for Act III.",
                "plot_point_2",
                38,
                True,
            ),
        ),
    ),
    _ActTemplate(
        code="III",
        ordinal=4,
        title="Climax, Final Battle & Resolution",
        summary="Climax & Final Resolution",
        accent="rose",
        scene_start=39,
        scene_end=50,
        beats=(
            _BeatTemplate(
                "STORM_BEFORE_CALM",
                "Storm Before the Calm",
                "Gather the team, make the final plan and prepare for confrontation.",
                "storm_before_the_calm",
                39,
                True,
            ),
            _BeatTemplate(
                "FINAL_PLAN",
                "Final Plan / Assembly",
                "Assemble the resources, allies and plan required for the climax.",
                "final_plan",
                41,
                False,
            ),
            _BeatTemplate(
                "CONFRONTATION_BEGINS",
                "Confrontation Begins",
                "The protagonist and the antagonist collide.",
                "confrontation_begins",
                43,
                False,
            ),
            _BeatTemplate(
                "CLIMAX",
                "Climax",
                "The decisive confrontation resolves the central conflict.",
                "climax",
                45,
                True,
            ),
            _BeatTemplate(
                "TURNING_THE_TIDE",
                "Turning the Tide",
                "The cost of victory is paid and the outcome is secured.",
                "turning_the_tide",
                47,
                False,
            ),
            _BeatTemplate(
                "VICTORY_RESOLVED",
                "Victory / Defeat Resolved",
                "The immediate conflict is resolved and its consequences land.",
                "victory_resolved",
                49,
                False,
            ),
            _BeatTemplate(
                "RESOLUTION",
                "Final Resolution / New Normal",
                "Show the new normal and the emotional payoff of the journey.",
                "final_resolution",
                50,
                True,
            ),
        ),
    ),
)


@dataclass(frozen=True)
class StoryBeat(ValueObject):
    """A single dramatic beat placed at a scene number."""

    code: str
    name: str
    narrative_function: str
    beat_type: str
    scene: int
    anchor: bool = False

    def to_dict(self) -> dict[str, Any]:
        return {
            "code": self.code,
            "name": self.name,
            "narrative_function": self.narrative_function,
            "beat_type": self.beat_type,
            "scene": self.scene,
            "anchor": self.anchor,
        }

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> StoryBeat:
        """Rebuild a beat from ``to_dict`` output."""
        required = ("code", "name", "narrative_function", "beat_type", "scene")
        missing = [key for key in required if key not in data]
        if missing:
            raise BusinessRuleValidationException(
                "Story beat is missing required fields.",
                code="STORY_ARC_INVALID",
                details={"missing": missing, "beat": data.get("code")},
            )
        scene = data["scene"]
        if isinstance(scene, bool) or not isinstance(scene, int):
            raise BusinessRuleValidationException(
                "Story beat scene must be an integer.",
                code="STORY_ARC_INVALID",
                details={"code": data["code"], "scene": scene},
            )
        return cls(
            code=str(data["code"]),
            name=str(data["name"]),
            narrative_function=str(data["narrative_function"]),
            beat_type=str(data["beat_type"]),
            scene=scene,
            anchor=bool(data.get("anchor", False)),
        )


@dataclass(frozen=True)
class ActStructure(ValueObject):
    """One act of the story curve, including the beats it contains."""

    code: str
    ordinal: int
    title: str
    description: str
    accent: str
    scene_start: int
    scene_end: int
    beats: tuple[StoryBeat, ...]

    @property
    def scene_count(self) -> int:
        """Number of scenes in the act."""
        return self.scene_end - self.scene_start + 1

    def to_dict(self) -> dict[str, Any]:
        return {
            "code": self.code,
            "ordinal": self.ordinal,
            "title": self.title,
            "description": self.description,
            "accent": self.accent,
            "scene_start": self.scene_start,
            "scene_end": self.scene_end,
            "scene_count": self.scene_count,
            "beats": [beat.to_dict() for beat in self.beats],
        }

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> ActStructure:
        """Rebuild an act from ``to_dict`` output."""
        required = (
            "code",
            "ordinal",
            "title",
            "scene_start",
            "scene_end",
            "beats",
        )
        missing = [key for key in required if key not in data]
        if missing:
            raise BusinessRuleValidationException(
                "Story act is missing required fields.",
                code="STORY_ARC_INVALID",
                details={"missing": missing, "act": data.get("code")},
            )
        beats = tuple(StoryBeat.from_dict(item) for item in data["beats"])
        return cls(
            code=str(data["code"]),
            ordinal=int(data["ordinal"]),
            title=str(data["title"]),
            description=str(data.get("description", "")),
            accent=str(data.get("accent", "")),
            scene_start=int(data["scene_start"]),
            scene_end=int(data["scene_end"]),
            beats=beats,
        )


@dataclass(frozen=True)
class StoryArc(ValueObject):
    """The 4-act story curve of a project.

    Immutable value object: the generator returns a new instance for every
    call and no method mutates an existing arc.
    """

    structure_type: str
    title: str
    logline: str
    premise: str
    genre_tone: str
    total_scenes: int
    acts: tuple[ActStructure, ...]

    # -- queries ------------------------------------------------------------

    @property
    def beats(self) -> tuple[StoryBeat, ...]:
        """All beats flattened in act and scene order."""
        return tuple(beat for act in self.acts for beat in act.beats)

    @property
    def key_scenes(self) -> dict[str, int]:
        """Map each key turn type (not every beat) to its scene number."""
        return {
            beat.beat_type: beat.scene
            for beat in self.beats
            if beat.beat_type in KEY_SCENE_TYPES
        }

    def key_scene(self, beat_type: str) -> int:
        """Return the scene number of a named key turn."""
        try:
            return self.key_scenes[beat_type]
        except KeyError as exc:
            raise BusinessRuleValidationException(
                f"Story arc has no beat of type {beat_type!r}.",
                code="STORY_ARC_KEY_SCENE_MISSING",
                details={"beat_type": beat_type},
            ) from exc

    def beat_by_code(self, code: str) -> StoryBeat:
        """Return the beat with the given stable code."""
        for beat in self.beats:
            if beat.code == code:
                return beat
        raise BusinessRuleValidationException(
            f"Story arc has no beat with code {code!r}.",
            code="STORY_ARC_BEAT_NOT_FOUND",
            details={"code": code},
        )

    def act_for_scene(self, scene_number: int) -> ActStructure:
        """Return the act that owns ``scene_number``."""
        self._ensure_valid_scene(scene_number)
        for act in self.acts:
            if act.scene_start <= scene_number <= act.scene_end:
                return act
        # Unreachable when the arc is valid; kept for clarity of failure mode.
        raise BusinessRuleValidationException(
            f"Scene {scene_number} is not covered by any act.",
            code="STORY_ARC_SCENE_OUT_OF_RANGE",
            details={"scene_number": scene_number},
        )

    def beat_for_scene(self, scene_number: int) -> StoryBeat | None:
        """Return the first beat placed at ``scene_number``, if any."""
        if not isinstance(scene_number, int) or isinstance(scene_number, bool):
            raise BusinessRuleValidationException(
                "scene_number must be an integer.",
                code="STORY_ARC_SCENE_INVALID",
                details={"scene_number": scene_number},
            )
        for beat in self.beats:
            if beat.scene == scene_number:
                return beat
        return None

    def _ensure_valid_scene(self, scene_number: int) -> None:
        if isinstance(scene_number, bool) or not isinstance(scene_number, int):
            raise BusinessRuleValidationException(
                "scene_number must be an integer.",
                code="STORY_ARC_SCENE_INVALID",
                details={"scene_number": scene_number},
            )
        if not 1 <= scene_number <= self.total_scenes:
            raise BusinessRuleValidationException(
                f"Scene {scene_number} is outside the 1-{self.total_scenes} range of this arc.",
                code="STORY_ARC_SCENE_OUT_OF_RANGE",
                details={
                    "scene_number": scene_number,
                    "total_scenes": self.total_scenes,
                },
            )

    # -- serialization -------------------------------------------------------

    def to_dict(self) -> dict[str, Any]:
        return {
            "structure_type": self.structure_type,
            "title": self.title,
            "logline": self.logline,
            "premise": self.premise,
            "genre_tone": self.genre_tone,
            "total_scenes": self.total_scenes,
            "key_scenes": self.key_scenes,
            "acts": [act.to_dict() for act in self.acts],
        }

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> StoryArc:
        """Rebuild and validate an arc from ``to_dict`` output."""
        if not isinstance(data, dict):
            raise BusinessRuleValidationException(
                "Story arc payload must be an object.",
                code="STORY_ARC_INVALID",
                details={"expected": "dict"},
            )
        required = (
            "structure_type",
            "title",
            "logline",
            "premise",
            "genre_tone",
            "total_scenes",
            "acts",
        )
        missing = [key for key in required if key not in data]
        if missing:
            raise BusinessRuleValidationException(
                "Story arc is missing required fields.",
                code="STORY_ARC_INVALID",
                details={"missing": missing},
            )
        acts = tuple(ActStructure.from_dict(item) for item in data["acts"])
        arc = cls(
            structure_type=str(data["structure_type"]),
            title=str(data["title"]),
            logline=str(data["logline"]),
            premise=str(data["premise"]),
            genre_tone=str(data["genre_tone"]),
            total_scenes=int(data["total_scenes"]),
            acts=acts,
        )
        arc.validate()
        return arc

    # -- invariants ----------------------------------------------------------

    def validate(self) -> None:
        """Raise ``BusinessRuleValidationException`` if the arc violates a contract."""
        if self.structure_type not in SUPPORTED_STRUCTURE_TYPES:
            raise BusinessRuleValidationException(
                f"Unsupported story structure {self.structure_type!r}.",
                code="STORY_ARC_STRUCTURE_UNSUPPORTED",
                details={
                    "structure_type": self.structure_type,
                    "supported": list(SUPPORTED_STRUCTURE_TYPES),
                },
            )
        if (
            isinstance(self.total_scenes, bool)
            or not isinstance(self.total_scenes, int)
            or not MIN_TOTAL_SCENES <= self.total_scenes <= MAX_TOTAL_SCENES
        ):
            raise BusinessRuleValidationException(
                "total_scenes is outside the supported range.",
                code="STORY_ARC_TOTAL_SCENES_INVALID",
                details={
                    "total_scenes": self.total_scenes,
                    "min": MIN_TOTAL_SCENES,
                    "max": MAX_TOTAL_SCENES,
                },
            )
        if len(self.acts) != ACT_COUNT:
            raise BusinessRuleValidationException(
                f"A 4-act arc must contain exactly {ACT_COUNT} acts.",
                code="STORY_ARC_INVALID",
                details={"acts": len(self.acts)},
            )

        expected_ranges = partition_acts(self.total_scenes)
        seen_codes: set[str] = set()
        for index, (act, (start, end)) in enumerate(
            zip(self.acts, expected_ranges), start=1
        ):
            if act.ordinal != index or act.code != ACT_CODES[index - 1]:
                raise BusinessRuleValidationException(
                    f"Act {index} has an unexpected code or ordinal.",
                    code="STORY_ARC_INVALID",
                    details={"expected_code": ACT_CODES[index - 1], "act": act.code},
                )
            if (act.scene_start, act.scene_end) != (start, end):
                raise BusinessRuleValidationException(
                    "Act scene range does not match the scaled 4-act partition.",
                    code="STORY_ARC_INVALID",
                    details={
                        "act": act.code,
                        "expected": [start, end],
                        "actual": [act.scene_start, act.scene_end],
                    },
                )
            if not act.beats:
                raise BusinessRuleValidationException(
                    f"Act {act.code} contains no beats.",
                    code="STORY_ARC_INVALID",
                    details={"act": act.code},
                )
            scenes = [beat.scene for beat in act.beats]
            if any(beat.code in seen_codes for beat in act.beats):
                raise BusinessRuleValidationException(
                    f"Duplicate beat code in act {act.code}.",
                    code="STORY_ARC_INVALID",
                    details={"act": act.code},
                )
            seen_codes.update(beat.code for beat in act.beats)
            if any(scene < start or scene > end for scene in scenes):
                raise BusinessRuleValidationException(
                    f"Act {act.code} contains a beat outside its scene range.",
                    code="STORY_ARC_INVALID",
                    details={"act": act.code, "range": [start, end], "scenes": scenes},
                )
            if any(scenes[i] > scenes[i + 1] for i in range(len(scenes) - 1)):
                raise BusinessRuleValidationException(
                    f"Beats in act {act.code} are not in scene order.",
                    code="STORY_ARC_INVALID",
                    details={"act": act.code, "scenes": scenes},
                )

        missing_keys = [key for key in KEY_SCENE_TYPES if key not in self.key_scenes]
        if missing_keys:
            raise BusinessRuleValidationException(
                "Story arc is missing required key turns.",
                code="STORY_ARC_INVALID",
                details={"missing": missing_keys},
            )
        if self.total_scenes == CANONICAL_TOTAL_SCENES:
            for beat_type, scene in CANONICAL_KEY_SCENES.items():
                if self.key_scenes.get(beat_type) != scene:
                    raise BusinessRuleValidationException(
                        f"Canonical {beat_type} must land on scene {scene}, "
                        f"got {self.key_scenes.get(beat_type)}.",
                        code="STORY_ARC_CANONICAL_MISMATCH",
                        details={"beat_type": beat_type, "expected": scene},
                    )

    def describe(self) -> str:
        """Render a human-readable outline of the curve."""
        lines = [
            f"{self.structure_type.upper()} story curve — {self.title}",
            f"{self.total_scenes} scenes",
            "",
        ]
        for act in self.acts:
            lines.append(
                f"Act {act.code} — {act.title} "
                f"(Scenes {act.scene_start:02d}-{act.scene_end:02d}, "
                f"{act.scene_count} scenes)"
            )
            for beat in act.beats:
                marker = "*" if beat.anchor else " "
                lines.append(
                    f" {marker} {beat.scene:02d}  {beat.name}  [{beat.beat_type}]"
                )
            lines.append("")
        key_turns = " | ".join(
            f"{KEY_SCENE_LABELS[key]} {self.key_scenes[key]:02d}"
            for key in KEY_SCENE_TYPES
            if key in self.key_scenes
        )
        lines.append(f"Key turns: {key_turns}")
        return "\n".join(lines)


# ---------------------------------------------------------------------------
# Construction
# ---------------------------------------------------------------------------


def _clean_required_text(value: Any, field: str, max_length: int, code: str) -> str:
    """Trim and length-check a required text value."""
    if value is None or not str(value).strip():
        raise BusinessRuleValidationException(
            f"{field} is required.",
            code=code,
            details={"field": field},
        )
    cleaned = str(value).strip()
    if len(cleaned) > max_length:
        raise BusinessRuleValidationException(
            f"{field} exceeds {max_length} characters.",
            code=code,
            details={"field": field, "max_length": max_length},
        )
    return cleaned


def _clean_optional_text(value: Any, field: str, max_length: int) -> str:
    """Trim and length-check an optional text value."""
    if value is None:
        return ""
    cleaned = str(value).strip()
    if len(cleaned) > max_length:
        raise BusinessRuleValidationException(
            f"{field} exceeds {max_length} characters.",
            code="STORY_ARC_INVALID_FIELD",
            details={"field": field, "max_length": max_length},
        )
    return cleaned


def _normalize_structure_type(value: str | None) -> str:
    normalized = (value or "4_act").strip().lower().replace("-", "_").replace(" ", "_")
    if normalized not in SUPPORTED_STRUCTURE_TYPES:
        raise BusinessRuleValidationException(
            f"Unsupported story structure {value!r}; "
            f"supported: {', '.join(SUPPORTED_STRUCTURE_TYPES)}.",
            code="STORY_ARC_STRUCTURE_UNSUPPORTED",
            details={
                "structure_type": value,
                "supported": list(SUPPORTED_STRUCTURE_TYPES),
            },
        )
    return normalized


def _validate_total_scenes(value: int) -> int:
    if isinstance(value, bool) or not isinstance(value, int):
        raise BusinessRuleValidationException(
            "total_scenes must be an integer.",
            code="STORY_ARC_TOTAL_SCENES_INVALID",
            details={"total_scenes": value},
        )
    if not MIN_TOTAL_SCENES <= value <= MAX_TOTAL_SCENES:
        raise BusinessRuleValidationException(
            f"total_scenes must be between {MIN_TOTAL_SCENES} and {MAX_TOTAL_SCENES}.",
            code="STORY_ARC_TOTAL_SCENES_INVALID",
            details={
                "total_scenes": value,
                "min": MIN_TOTAL_SCENES,
                "max": MAX_TOTAL_SCENES,
            },
        )
    return value


def partition_acts(total_scenes: int) -> list[tuple[int, int]]:
    """Split ``total_scenes`` into four contiguous acts of equal size.

    The last act absorbs rounding remainder, so ranges are always contiguous,
    gap-free and cover ``1..total_scenes`` exactly.
    """
    if isinstance(total_scenes, bool) or not isinstance(total_scenes, int):
        raise BusinessRuleValidationException(
            "total_scenes must be an integer.",
            code="STORY_ARC_TOTAL_SCENES_INVALID",
            details={"total_scenes": total_scenes},
        )
    if total_scenes < ACT_COUNT:
        raise BusinessRuleValidationException(
            f"total_scenes must be at least {ACT_COUNT} to form four non-empty acts.",
            code="STORY_ARC_TOTAL_SCENES_INVALID",
            details={"total_scenes": total_scenes, "min": ACT_COUNT},
        )
    if not 1 <= total_scenes:
        raise BusinessRuleValidationException(
            "total_scenes must be positive.",
            code="STORY_ARC_TOTAL_SCENES_INVALID",
            details={"total_scenes": total_scenes},
        )

    ranges: list[tuple[int, int]] = []
    previous_end = 0
    for index in range(ACT_COUNT):
        if index == ACT_COUNT - 1:
            end = total_scenes
        else:
            end = round(total_scenes * (index + 1) / ACT_COUNT)
            remaining_acts = ACT_COUNT - 1 - index
            end = min(end, total_scenes - remaining_acts)
            end = max(end, previous_end + 1)
        ranges.append((previous_end + 1, end))
        previous_end = end
    return ranges


def _evenly_spaced_indices(indices: list[int], count: int) -> list[int]:
    """Return up to ``count`` indices spread evenly across ``indices``."""
    if count <= 0 or not indices:
        return []
    if count >= len(indices):
        return list(indices)
    if count == 1:
        return [indices[len(indices) // 2]]

    picked: list[int] = []
    for position in range(count):
        candidate = indices[round(position * (len(indices) - 1) / (count - 1))]
        if candidate not in picked:
            picked.append(candidate)
    # Deterministic fill if rounding produced duplicates.
    for candidate in indices:
        if len(picked) >= count:
            break
        if candidate not in picked:
            picked.append(candidate)
    return sorted(picked[:count])


def _map_beat(
    beat: _BeatTemplate, act: _ActTemplate, start: int, end: int
) -> StoryBeat:
    """Map a canonical beat into the act's target scene range."""
    canonical_span = max(1, act.scene_end - act.scene_start)
    target_span = max(1, end - start)
    if canonical_span == target_span:
        offset = beat.canonical_scene - act.scene_start
    else:
        offset = round(
            (beat.canonical_scene - act.scene_start) * target_span / canonical_span
        )
    return StoryBeat(
        code=beat.code,
        name=beat.name,
        narrative_function=beat.narrative_function,
        beat_type=beat.beat_type,
        scene=start + offset,
        anchor=beat.anchor,
    )


def _build_act_beats(act: _ActTemplate, start: int, end: int) -> tuple[StoryBeat, ...]:
    """Build an act's beats, protecting anchors when scenes must be compressed."""
    span = end - start + 1
    templates = list(act.beats)
    if len(templates) > span:
        protected = {
            index
            for index, beat in enumerate(templates)
            if beat.anchor or index in (0, len(templates) - 1)
        }
        supporting = [
            index for index in range(len(templates)) if index not in protected
        ]
        slots = max(0, span - len(protected))
        selected = protected | set(_evenly_spaced_indices(supporting, slots))
    else:
        selected = set(range(len(templates)))
    return tuple(
        _map_beat(templates[index], act, start, end) for index in sorted(selected)
    )


def generate_story_arc(
    premise: str,
    *,
    total_scenes: int = CANONICAL_TOTAL_SCENES,
    title: str = "",
    logline: str = "",
    genre_tone: str = "",
    structure_type: str = "4_act",
) -> StoryArc:
    """Generate the 4-act story curve for a project premise.

    Args:
        premise: Short logline-style premise of the film. Required.
        total_scenes: Target scene count, 12-500 (canonical: 50).
        title: Working title; defaults to ``"Untitled Story"``.
        logline: Optional expanded logline.
        genre_tone: Optional genre/tone label stored with the arc.
        structure_type: Only ``"4_act"`` is supported today.

    Returns:
        A validated, immutable :class:`StoryArc`.

    Raises:
        BusinessRuleValidationException: If the premise is empty, the scene
            count or structure type is unsupported, or the generated arc
            violates a structural invariant.
    """
    structure = _normalize_structure_type(structure_type)
    total = _validate_total_scenes(total_scenes)
    premise_text = _clean_required_text(
        premise, "premise", MAX_PREMISE_LENGTH, "STORY_ARC_PREMISE_REQUIRED"
    )
    arc_title = (
        _clean_optional_text(title, "title", MAX_TITLE_LENGTH) or "Untitled Story"
    )
    logline_text = _clean_optional_text(logline, "logline", MAX_LOGLINE_LENGTH)
    genre_text = _clean_optional_text(genre_tone, "genre_tone", MAX_GENRE_TONE_LENGTH)

    acts: list[ActStructure] = []
    for template, (start, end) in zip(_ACT_TEMPLATES, partition_acts(total)):
        acts.append(
            ActStructure(
                code=template.code,
                ordinal=template.ordinal,
                title=template.title,
                description=(f"{template.summary} (Scenes {start:02d}-{end:02d})."),
                accent=template.accent,
                scene_start=start,
                scene_end=end,
                beats=_build_act_beats(template, start, end),
            )
        )

    arc = StoryArc(
        structure_type=structure,
        title=arc_title,
        logline=logline_text,
        premise=premise_text,
        genre_tone=genre_text,
        total_scenes=total,
        acts=tuple(acts),
    )
    arc.validate()
    return arc


__all__ = [
    "ACT_CODES",
    "ACT_COUNT",
    "CANONICAL_KEY_SCENES",
    "CANONICAL_TOTAL_SCENES",
    "KEY_SCENE_TYPES",
    "MAX_TOTAL_SCENES",
    "MIN_TOTAL_SCENES",
    "ActStructure",
    "StoryArc",
    "StoryBeat",
    "generate_story_arc",
    "partition_acts",
]
