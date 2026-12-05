"""Shared domain constants.

Kept free of layer-specific imports so aggregates and value objects can both
depend on them without creating circular imports.
"""

from __future__ import annotations

# Aspect ratios supported by the cinematic pipeline (TASKS.md: 16:9 / 9:16 plus
# the square and anamorphic formats used by the preset catalog).
VALID_ASPECT_RATIOS = frozenset({"16:9", "9:16", "1:1", "2.39:1"})

MAX_TITLE_LENGTH = 255
MAX_SLUG_LENGTH = 255
MIN_OPERATIONAL_STAGE = 1
MAX_OPERATIONAL_STAGE = 16

MAX_GENRE_LENGTH = 64
MAX_SUBD_GENRE_LENGTH = 64
MAX_EMOTIONAL_ARC_LENGTH = 128
MAX_PREMISE_LENGTH = 4000
MAX_LOGLINE_LENGTH = 500
MAX_GENRE_TONE_LENGTH = 128
