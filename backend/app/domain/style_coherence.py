"""Pre-generation style / genre coherence validation (Master Blueprint v6.1).

Prevents silent clashes between a project's visual style profile
(e.g., ``#Style 07`` Epic High Fantasy) and incompatible sci-fi / modern
terminal sluglines or premises unless an explicit operator override or
blueprint-aligned style profile is active.
"""

from __future__ import annotations

import logging
import re
from typing import Any, Iterable

from backend.app.domain.catalog import STYLE_CATALOG

logger = logging.getLogger(__name__)

_STYLE_NAME_BY_CODE: dict[str, str] = {
    str(item.get("code") or ""): str(item.get("name") or "")
    for item in STYLE_CATALOG
    if isinstance(item, dict) and item.get("code")
}

# Styles whose visual grammar is strictly pre-industrial / historical / fantasy
# unless explicitly paired with a hybrid style profile or operator override.
_FANTASY_HISTORICAL_STYLES: frozenset[str] = frozenset({"#Style 04", "#Style 07"})

_SCI_FI_TERMINAL_PATTERNS: tuple[re.Pattern[str], ...] = tuple(
    re.compile(rf"\b{pat}\b", re.IGNORECASE)
    for pat in (
        r"private terminal",
        r"terminal",
        r"mainframe",
        r"server room",
        r"cyberpunk",
        r"spaceship",
        r"space station",
        r"starship",
        r"android",
        r"hologram",
        r"laser",
        r"gunship",
        r"gunships",
        r"sci-fi",
        r"scifi",
        r"data center",
        r"lockdown network",
        r"override signature",
    )
)

_FANTASY_MYTHIC_PATTERNS: tuple[re.Pattern[str], ...] = tuple(
    re.compile(rf"\b{pat}\b", re.IGNORECASE)
    for pat in (
        r"rune-weaver",
        r"sun-knight",
        r"celestial titan",
        r"temple",
        r"obsidian",
        r"mythic",
        r"arcane",
        r"dragon",
        r"kingdom",
        r"sorcerer",
        r"sorcery",
        r"eclipse",
        r"magic",
        r"knight",
        r"rune",
        r"relic",
        r"ritual",
        r"sword",
        r"citadel",
        r"sanctum",
        r"portal",
        r"wandering",
    )
)

_BLENDED_GENRE_MARKERS: tuple[str, ...] = (
    "science fantasy",
    "sci-fantasy",
    "techno-fantasy",
    "arcane-punk",
    "arcanapunk",
    "steampunk",
    "magitech",
    "aetherpunk",
)


def validate_style_genre_coherence(
    *,
    target_style_code: str | None,
    genre: str | None = None,
    premise: str | None = None,
    sluglines: Iterable[str] | None = None,
    allow_style_genre_mismatch: bool = False,
    style_profile: dict[str, Any] | None = None,
    user_overrides: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Validate that ``target_style_code`` does not silently clash with genre/sluglines.

    Returns a structured report dict:
      ``{"coherent": bool, "style_code": str, "style_name": str,
         "conflicts": list[str], "warnings": list[str], "override_applied": bool,
         "hybrid_detected": bool, "diagnostics": dict}``
    """
    code = str(target_style_code or "#Style 01").strip()
    style_name = _STYLE_NAME_BY_CODE.get(code, code)
    overrides = user_overrides if isinstance(user_overrides, dict) else {}
    profile = style_profile if isinstance(style_profile, dict) else {}

    explicit_override = bool(
        allow_style_genre_mismatch
        or overrides.get("allow_style_genre_mismatch")
        or overrides.get("style_profile_aligned")
        or profile.get("blueprint_aligned")
        or profile.get("allow_hybrid_tech")
    )

    genre_low = str(genre or "").strip().lower()
    premise_low = str(premise or "").strip().lower()
    if any(marker in genre_low or marker in premise_low for marker in _BLENDED_GENRE_MARKERS):
        explicit_override = True

    slugline_list = [str(s) for s in sluglines if s] if sluglines else []
    corpus_parts: list[str] = []
    if premise:
        corpus_parts.append(str(premise))
    corpus_parts.extend(slugline_list)
    corpus = " \n ".join(corpus_parts)

    conflicts: list[str] = []
    warnings: list[str] = []
    matched_sci_fi: list[str] = []
    matched_fantasy: list[str] = []
    hybrid_detected = False

    if code in _FANTASY_HISTORICAL_STYLES and corpus.strip():
        for pat in _SCI_FI_TERMINAL_PATTERNS:
            m = pat.search(corpus)
            if m:
                tok = m.group(0).lower()
                if tok not in matched_sci_fi:
                    matched_sci_fi.append(tok)
        for pat in _FANTASY_MYTHIC_PATTERNS:
            m = pat.search(corpus)
            if m:
                tok = m.group(0).lower()
                if tok not in matched_fantasy:
                    matched_fantasy.append(tok)

        if matched_sci_fi:
            # A genuine blended science-fantasy narrative has BOTH mythic/fantasy
            # and sci-fi/tech markers co-occurring in the story corpus.
            if matched_fantasy and ("fantasy" in genre_low or len(matched_fantasy) >= 2):
                hybrid_detected = True
                warnings.append(
                    f"Hybrid science-fantasy narrative detected ({', '.join(matched_fantasy[:4])} + "
                    f"{', '.join(matched_sci_fi[:4])}); allowing {code} ({style_name}) with warning."
                )
            else:
                msg = (
                    f"Style {code} ({style_name}) clashes with sci-fi/terminal narrative markers "
                    f"({', '.join(matched_sci_fi[:6])}) in genre='{genre or ''}'."
                )
                if explicit_override:
                    warnings.append(f"{msg} Operator override / aligned style profile active.")
                else:
                    conflicts.append(msg)

    coherent = len(conflicts) == 0
    diagnostics = {
        "style_code": code,
        "genre": str(genre or ""),
        "slugline_count": len(slugline_list),
        "matched_sci_fi": matched_sci_fi,
        "matched_fantasy": matched_fantasy,
        "hybrid_detected": hybrid_detected,
        "override_applied": explicit_override,
    }
    if not coherent:
        logger.warning(
            "style_coherence_blocked style_code=%s genre=%r sci_fi=%s fantasy=%s",
            code,
            genre,
            matched_sci_fi,
            matched_fantasy,
        )
    elif warnings:
        logger.info(
            "style_coherence_warning style_code=%s genre=%r hybrid=%s override=%s",
            code,
            genre,
            hybrid_detected,
            explicit_override,
        )

    return {
        "coherent": coherent,
        "style_code": code,
        "style_name": style_name,
        "conflicts": conflicts,
        "warnings": warnings,
        "override_applied": explicit_override,
        "hybrid_detected": hybrid_detected,
        "diagnostics": diagnostics,
    }
