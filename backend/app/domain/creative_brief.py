"""Creative Brief domain model.

The Creative Brief fixes the strategic creative constraints of a project before
story architecture begins: genre, sub-genre, emotional arc and aspect ratio.

It is a value object (no identity) and remains framework-free. It deliberately
does not import the Project aggregate; Project depends on this module instead.
Aspect-ratio compatibility with a project is therefore enforced by Project
(``Project.set_creative_brief``), which keeps this module free of cycles.
"""

from __future__ import annotations

from typing import Any

from backend.app.domain.common.constants import (
    MAX_EMOTIONAL_ARC_LENGTH,
    MAX_GENRE_LENGTH,
    MAX_SUBD_GENRE_LENGTH,
    VALID_ASPECT_RATIOS,
)
from backend.app.domain.common.exceptions import BusinessRuleValidationException
from backend.app.domain.common.value_object import ValueObject

class EmotionalArc(ValueObject):
    """Emotional trajectory of the narrative: a primary and optional secondary arc."""

    def __init__(self, primary: str, secondary: str | None = None) -> None:
        self._primary = self._validate_arc_text(primary, "primary")
        self._secondary = (
            self._validate_arc_text(secondary, "secondary") if secondary else None
        )

    @staticmethod
    def _validate_arc_text(value: str, field: str) -> str:
        if value is None:
            raise BusinessRuleValidationException(
                f"Emotional arc {field} is required.",
                code="CREATIVE_BRIEF_INVALID_FIELD",
                details={"field": field},
            )
        cleaned = str(value).strip()
        if not cleaned:
            raise BusinessRuleValidationException(
                f"Emotional arc {field} must not be empty.",
                code="CREATIVE_BRIEF_INVALID_FIELD",
                details={"field": field},
            )
        if len(cleaned) > MAX_EMOTIONAL_ARC_LENGTH:
            raise BusinessRuleValidationException(
                f"Emotional arc {field} exceeds {MAX_EMOTIONAL_ARC_LENGTH} characters.",
                code="CREATIVE_BRIEF_INVALID_FIELD",
                details={"field": field, "max_length": MAX_EMOTIONAL_ARC_LENGTH},
            )
        return cleaned

    @property
    def primary(self) -> str:
        return self._primary

    @property
    def secondary(self) -> str | None:
        return self._secondary

    def to_dict(self) -> dict[str, Any]:
        return {
            "primary": self._primary,
            "secondary": self._secondary,
        }

    @classmethod
    def from_dict(cls, data: dict[str, Any] | None) -> "EmotionalArc":
        if not isinstance(data, dict):
            raise BusinessRuleValidationException(
                "Emotional arc must be a mapping with a 'primary' entry.",
                code="CREATIVE_BRIEF_INVALID_FIELD",
                details={"field": "emotional_arc"},
            )
        primary = data.get("primary")
        if primary is None:
            raise BusinessRuleValidationException(
                "Emotional arc is missing its 'primary' entry.",
                code="CREATIVE_BRIEF_INVALID_FIELD",
                details={"field": "emotional_arc"},
            )
        return cls(
            primary=str(primary),
            secondary=(
                str(data["secondary"]) if data.get("secondary") is not None else None
            ),
        )

    def __eq__(self, other: object) -> bool:
        if not isinstance(other, EmotionalArc):
            return NotImplemented
        return (
            self._primary == other._primary
            and self._secondary == other._secondary
        )

    def __hash__(self) -> int:
        return hash((self._primary, self._secondary))

    def __repr__(self) -> str:  # pragma: no cover - debugging aid
        return f"<EmotionalArc primary={self._primary!r} secondary={self._secondary!r}>"


class CreativeBrief(ValueObject):
    """Strategic creative constraints for a project."""

    def __init__(
        self,
        genre: str,
        emotional_arc: EmotionalArc,
        aspect_ratio: str,
        sub_genre: str | None = None,
    ) -> None:
        self._genre = self._validate_text(
            genre, "genre", MAX_GENRE_LENGTH, required=True
        )
        self._sub_genre = (
            self._validate_text(
                sub_genre,
                "sub_genre",
                MAX_SUBD_GENRE_LENGTH,
                required=False,
            )
            if sub_genre
            else None
        )
        if not isinstance(emotional_arc, EmotionalArc):
            raise BusinessRuleValidationException(
                "emotional_arc must be an EmotionalArc instance.",
                code="CREATIVE_BRIEF_INVALID_FIELD",
                details={"field": "emotional_arc"},
            )
        self._emotional_arc = emotional_arc
        self._aspect_ratio = self._validate_aspect_ratio(aspect_ratio)

    # -- validation ---------------------------------------------------------

    @staticmethod
    def _validate_text(
        value: str, field: str, max_length: int, *, required: bool
    ) -> str:
        if value is None or (not required and str(value).strip() == ""):
            if not required:
                return ""
            raise BusinessRuleValidationException(
                f"{field} is required.",
                code="CREATIVE_BRIEF_INVALID_FIELD",
                details={"field": field},
            )
        cleaned = str(value).strip()
        if required and not cleaned:
            raise BusinessRuleValidationException(
                f"{field} must not be empty.",
                code="CREATIVE_BRIEF_INVALID_FIELD",
                details={"field": field},
            )
        if len(cleaned) > max_length:
            raise BusinessRuleValidationException(
                f"{field} exceeds {max_length} characters.",
                code="CREATIVE_BRIEF_INVALID_FIELD",
                details={"field": field, "max_length": max_length},
            )
        return cleaned

    @classmethod
    def _validate_aspect_ratio(cls, value: str) -> str:
        normalized = str(value or "").strip()
        if normalized not in VALID_ASPECT_RATIOS:
            raise BusinessRuleValidationException(
                f"Unsupported aspect ratio: {value!r}.",
                code="CREATIVE_BRIEF_INVALID_ASPECT_RATIO",
                details={"allowed": sorted(VALID_ASPECT_RATIOS)},
            )
        return normalized

    # -- construction --------------------------------------------------------

    @classmethod
    def create(
        cls,
        genre: str,
        emotional_arc_primary: str,
        aspect_ratio: str,
        *,
        sub_genre: str | None = None,
        emotional_arc_secondary: str | None = None,
    ) -> "CreativeBrief":
        """Build a brief from flat inputs (API/use-case friendly entry point)."""
        return cls(
            genre=genre,
            emotional_arc=EmotionalArc(emotional_arc_primary, emotional_arc_secondary),
            aspect_ratio=aspect_ratio,
            sub_genre=sub_genre,
        )

    # -- read model ----------------------------------------------------------

    @property
    def genre(self) -> str:
        return self._genre

    @property
    def sub_genre(self) -> str | None:
        return self._sub_genre

    @property
    def emotional_arc(self) -> EmotionalArc:
        return self._emotional_arc

    @property
    def aspect_ratio(self) -> str:
        return self._aspect_ratio

    def to_dict(self) -> dict[str, Any]:
        """Serialize to a JSON-safe mapping (stable key order for auditing)."""
        return {
            "genre": self._genre,
            "sub_genre": self._sub_genre,
            "emotional_arc": self._emotional_arc.to_dict(),
            "aspect_ratio": self._aspect_ratio,
        }

    @classmethod
    def from_dict(cls, data: Any) -> "CreativeBrief":
        """Rebuild a brief from persisted JSON, tolerating optional fields."""
        if not isinstance(data, dict):
            raise BusinessRuleValidationException(
                "Creative brief must be a mapping.",
                code="CREATIVE_BRIEF_INVALID_FIELD",
                details={"field": "creative_brief"},
            )
        return cls(
            genre=data.get("genre", ""),
            emotional_arc=EmotionalArc.from_dict(data.get("emotional_arc")),
            aspect_ratio=data.get("aspect_ratio", ""),
            sub_genre=data.get("sub_genre"),
        )

    def __eq__(self, other: object) -> bool:
        if not isinstance(other, CreativeBrief):
            return NotImplemented
        return (
            self._genre == other._genre
            and self._sub_genre == other._sub_genre
            and self._emotional_arc == other._emotional_arc
            and self._aspect_ratio == other._aspect_ratio
        )

    def __hash__(self) -> int:
        return hash(
            (self._genre, self._sub_genre, self._emotional_arc, self._aspect_ratio)
        )

    def __repr__(self) -> str:  # pragma: no cover - debugging aid
        return f"<CreativeBrief genre={self._genre!r} ratio={self._aspect_ratio!r}>"