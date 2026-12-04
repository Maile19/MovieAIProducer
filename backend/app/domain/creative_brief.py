"""Creative Brief domain model.

The Creative Brief fixes the strategic creative constraints of a project before
story architecture begins: genre, sub-genre, emotional arc and aspect ratio.

``CreativeBrief`` and ``EmotionalArc`` are frozen dataclasses: attributes cannot
be reassigned (``FrozenInstanceError``) and ``__eq__``/``__hash__`` are derived
from immutable field values, so they are safe as dict keys, set members and
cache entries.

The module stays framework-free and deliberately does not import the Project
aggregate. Aspect-ratio compatibility with a project is enforced by Project
(``Project.set_creative_brief`` / ``Project.change_aspect_ratio``), which keeps
this module cycle-free.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any

from backend.app.domain.common.constants import (
    MAX_EMOTIONAL_ARC_LENGTH,
    MAX_GENRE_LENGTH,
    MAX_SUBD_GENRE_LENGTH,
    VALID_ASPECT_RATIOS,
)
from backend.app.domain.common.exceptions import BusinessRuleValidationException
from backend.app.domain.common.value_object import ValueObject


def _clean_text(value: Any, field: str, max_length: int) -> str:
    """Trim and length-check a required text value."""
    if value is None:
        raise BusinessRuleValidationException(
            f"{field} is required.",
            code="CREATIVE_BRIEF_INVALID_FIELD",
            details={"field": field},
        )
    cleaned = str(value).strip()
    if not cleaned:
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


def _clean_optional_text(value: Any, field: str, max_length: int) -> str | None:
    """Trim and length-check an optional text value; blank becomes None."""
    if value is None:
        return None
    cleaned = str(value).strip()
    if not cleaned:
        return None
    if len(cleaned) > max_length:
        raise BusinessRuleValidationException(
            f"{field} exceeds {max_length} characters.",
            code="CREATIVE_BRIEF_INVALID_FIELD",
            details={"field": field, "max_length": max_length},
        )
    return cleaned


def _validated_aspect_ratio(value: Any) -> str:
    normalized = str(value or "").strip()
    if normalized not in VALID_ASPECT_RATIOS:
        raise BusinessRuleValidationException(
            f"Unsupported aspect ratio: {value!r}.",
            code="CREATIVE_BRIEF_INVALID_ASPECT_RATIO",
            details={"allowed": sorted(VALID_ASPECT_RATIOS)},
        )
    return normalized


@dataclass(frozen=True)
class EmotionalArc(ValueObject):
    """Emotional trajectory of the narrative: a primary and optional secondary arc."""

    primary: str
    secondary: str | None = None

    def __post_init__(self) -> None:
        object.__setattr__(
            self,
            "primary",
            _clean_text(self.primary, "primary", MAX_EMOTIONAL_ARC_LENGTH),
        )
        object.__setattr__(
            self,
            "secondary",
            _clean_optional_text(
                self.secondary, "secondary", MAX_EMOTIONAL_ARC_LENGTH
            ),
        )

    def to_dict(self) -> dict[str, Any]:
        return {
            "primary": self.primary,
            "secondary": self.secondary,
        }

    @classmethod
    def from_dict(cls, data: dict[str, Any] | None) -> "EmotionalArc":
        if not isinstance(data, dict):
            raise BusinessRuleValidationException(
                "Emotional arc must be a mapping with a 'primary' entry.",
                code="CREATIVE_BRIEF_INVALID_FIELD",
                details={"field": "emotional_arc"},
            )
        if data.get("primary") is None:
            raise BusinessRuleValidationException(
                "Emotional arc is missing its 'primary' entry.",
                code="CREATIVE_BRIEF_INVALID_FIELD",
                details={"field": "emotional_arc"},
            )
        return cls(
            primary=data["primary"],
            secondary=data.get("secondary"),
        )


@dataclass(frozen=True)
class CreativeBrief(ValueObject):
    """Strategic creative constraints for a project."""

    genre: str
    emotional_arc: EmotionalArc
    aspect_ratio: str
    sub_genre: str | None = None

    def __post_init__(self) -> None:
        object.__setattr__(
            self, "genre", _clean_text(self.genre, "genre", MAX_GENRE_LENGTH)
        )
        object.__setattr__(
            self,
            "sub_genre",
            _clean_optional_text(
                self.sub_genre, "sub_genre", MAX_SUBD_GENRE_LENGTH
            ),
        )
        if not isinstance(self.emotional_arc, EmotionalArc):
            raise BusinessRuleValidationException(
                "emotional_arc must be an EmotionalArc instance.",
                code="CREATIVE_BRIEF_INVALID_FIELD",
                details={"field": "emotional_arc"},
            )
        object.__setattr__(
            self, "aspect_ratio", _validated_aspect_ratio(self.aspect_ratio)
        )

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
            emotional_arc=EmotionalArc(
                emotional_arc_primary, emotional_arc_secondary
            ),
            aspect_ratio=aspect_ratio,
            sub_genre=sub_genre,
        )

    # -- read model ----------------------------------------------------------

    def to_dict(self) -> dict[str, Any]:
        """Serialize to a JSON-safe mapping (stable key order for auditing)."""
        return {
            "genre": self.genre,
            "sub_genre": self.sub_genre,
            "emotional_arc": self.emotional_arc.to_dict(),
            "aspect_ratio": self.aspect_ratio,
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