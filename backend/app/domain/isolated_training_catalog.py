"""Single source of truth for Universal Visual Style & Genre Isolated Training.

Every training target owns a stable ``style_key`` (namespace id) that is reused
verbatim across the FastAPI layer, the SQLite queue, on-disk dataset folders, and
the Polya AI Screenwriter / Director RAG collections.
"""

from __future__ import annotations

import re
from typing import Any

from backend.app.domain.catalog import SPECIAL_GENRE_CATALOG, STYLE_CATALOG, TECHNIQUE_CATALOG

CATEGORY_CINEMA = "Cinema & Live-Action"
CATEGORY_ANIMATION = "Animasi 2D/3D"
CATEGORY_SPECIAL = "Special Genres"
CATEGORY_TECHNIQUE = "Cinematic Techniques"

CATEGORIES: tuple[str, ...] = (
    CATEGORY_CINEMA,
    CATEGORY_ANIMATION,
    CATEGORY_SPECIAL,
    CATEGORY_TECHNIQUE,
)

_FAMILY_TO_CATEGORY: dict[str, str] = {
    "photorealistic": CATEGORY_CINEMA,
    "stylized_3d": CATEGORY_ANIMATION,
    "stop_motion": CATEGORY_ANIMATION,
    "anime_2d": CATEGORY_ANIMATION,
}

SPECIAL_GENRE_KEYS: tuple[str, ...] = tuple(
    entry["slug"] for entry in SPECIAL_GENRE_CATALOG
)

TECHNIQUE_KEYS: tuple[str, ...] = tuple(
    entry["slug"] for entry in TECHNIQUE_CATALOG
)

# Every training card (18 styles + 3 special genres + 2 techniques) ingests
# raw video (.mp4) through the Muse multimodal pipeline, isolated by style_key.
_VIDEO_EXTENSIONS: tuple[str, ...] = (".pdf", ".txt", ".md", ".docx", ".mp4")

# Additive usage map: which consumer may read each technique namespace.
# Unknown techniques default to both consumers (no restriction).
_TECHNIQUE_CONSUMERS: dict[str, list[str]] = {
    "cold_open": ["screenwriter"],
    "continuous_flow": ["chain_compiler"],
}
_DEFAULT_TECHNIQUE_CONSUMERS: tuple[str, ...] = ("screenwriter", "chain_compiler")

VISUAL_STYLE_KEYS: tuple[str, ...] = tuple(
    f"style_{idx:02d}" for idx in range(1, len(STYLE_CATALOG) + 1)
)

STYLE_KEY_TO_STYLE_CODE: dict[str, str] = {
    f"style_{idx:02d}": entry["code"]
    for idx, entry in enumerate(STYLE_CATALOG, start=1)
}

STYLE_CODE_TO_STYLE_KEY: dict[str, str] = {
    code: key for key, code in STYLE_KEY_TO_STYLE_CODE.items()
}

def slugify_style_name(value: str) -> str:
    """Stable human-readable alias, e.g. ``Epic High Fantasy`` -> ``epic_high_fantasy``."""
    cleaned = re.sub(r"[^a-z0-9]+", "_", str(value).lower()).strip("_")
    return re.sub(r"_+", "_", cleaned)


def _style_slug(entry: dict[str, Any]) -> str:
    return slugify_style_name(entry["name"])


# Aliases accepted from older clients / project rows.
_STYLE_KEY_ALIASES: dict[str, str] = {}
for _idx, _entry in enumerate(STYLE_CATALOG, start=1):
    _key = f"style_{_idx:02d}"
    _STYLE_KEY_ALIASES[_key] = _key
    _STYLE_KEY_ALIASES[_entry["code"].lower()] = _key
    _STYLE_KEY_ALIASES[f"style{_idx:02d}"] = _key
    _STYLE_KEY_ALIASES[f"style_{_idx}"] = _key
    _STYLE_KEY_ALIASES[_style_slug(_entry)] = _key
for _genre in SPECIAL_GENRE_CATALOG:
    _slug = str(_genre["slug"])
    _STYLE_KEY_ALIASES[_slug] = _slug
    _STYLE_KEY_ALIASES[_slug.replace("_movie", "")] = _slug
    _STYLE_KEY_ALIASES[str(_genre.get("name") or "").lower()] = _slug
for _tech in TECHNIQUE_CATALOG:
    _slug = str(_tech["slug"])
    _STYLE_KEY_ALIASES[_slug] = _slug
    _STYLE_KEY_ALIASES[str(_tech.get("code") or _slug).lower()] = _slug
    _STYLE_KEY_ALIASES[str(_tech.get("name") or _slug).lower()] = _slug
    _STYLE_KEY_ALIASES[slugify_style_name(str(_tech.get("name") or _slug))] = _slug


def _build_visual_style_entries() -> list[dict[str, Any]]:
    entries: list[dict[str, Any]] = []
    for idx, style in enumerate(STYLE_CATALOG, start=1):
        style_key = f"style_{idx:02d}"
        family = str(style.get("family") or "photorealistic")
        description = str(
            style.get("aesthetic_directives")
            or style.get("color_grade_emulation")
            or ""
        ).strip()
        fallback = " ".join(
            part
            for part in (
                str(style.get("aesthetic_directives") or "").strip(),
                str(style.get("color_grade_emulation") or "").strip(),
            )
            if part
        )
        entries.append(
            {
                "style_key": style_key,
                "slug": _style_slug(style),
                "code": style["code"],
                "name": style["name"],
                "category": _FAMILY_TO_CATEGORY.get(family, CATEGORY_CINEMA),
                "style_family": family,
                "description": description,
                "fallback_directives": fallback,
                "director_namespace": style["code"],
                "screenwriter_namespace": style["code"],
                "target_agents": ["screenwriter", "director"],
                "kind": "visual_style",
                "video_ingest": True,
                "accepted_extensions": list(_VIDEO_EXTENSIONS),
            }
        )
    return entries


def _build_special_genre_entries() -> list[dict[str, Any]]:
    entries: list[dict[str, Any]] = []
    for genre in SPECIAL_GENRE_CATALOG:
        slug = str(genre["slug"])
        entries.append(
            {
                "style_key": slug,
                "slug": slug,
                "code": slug,
                "name": str(genre.get("name") or slug),
                "category": CATEGORY_SPECIAL,
                "style_family": str(genre.get("family") or "stylized_3d"),
                "description": str(genre.get("description") or "").strip(),
                "fallback_directives": str(
                    genre.get("fallback_directives")
                    or genre.get("description")
                    or ""
                ).strip(),
                "director_namespace": slug,
                "screenwriter_namespace": slug,
                "target_agents": ["screenwriter", "director"],
                "kind": "special_genre",
                "video_ingest": True,
                "accepted_extensions": list(_VIDEO_EXTENSIONS),
            }
        )
    return entries


def _build_technique_entries() -> list[dict[str, Any]]:
    entries: list[dict[str, Any]] = []
    for tech in TECHNIQUE_CATALOG:
        slug = str(tech["slug"])
        entries.append(
            {
                "style_key": slug,
                "slug": slug,
                "code": str(tech.get("code") or slug.upper()),
                "name": str(tech.get("name") or slug),
                "category": CATEGORY_TECHNIQUE,
                "style_family": str(tech.get("family") or "photorealistic"),
                "description": str(tech.get("description") or "").strip(),
                "fallback_directives": str(
                    tech.get("fallback_directives")
                    or tech.get("description")
                    or ""
                ).strip(),
                "director_namespace": slug,
                "screenwriter_namespace": slug,
                "target_agents": ["screenwriter", "director"],
                "kind": "cinematic_technique",
                "consumers": list(_TECHNIQUE_CONSUMERS.get(slug, _DEFAULT_TECHNIQUE_CONSUMERS)),
                "stackable": bool(tech.get("stackable", True)),
                "video_ingest": True,
                "accepted_extensions": list(_VIDEO_EXTENSIONS),
            }
        )
    return entries


_CATALOG: list[dict[str, Any]] = (
    _build_visual_style_entries()
    + _build_special_genre_entries()
    + _build_technique_entries()
)
_CATALOG_BY_KEY: dict[str, dict[str, Any]] = {
    entry["style_key"]: entry for entry in _CATALOG
}


def get_isolated_training_catalog() -> list[dict[str, Any]]:
    """Return a defensive copy of all 18 visual styles + 3 special genres + 2 techniques."""
    return [dict(entry) for entry in _CATALOG]


def normalize_style_key(value: str | None) -> str | None:
    """Resolve any style_key / code / slug alias to a canonical style_key."""
    if not isinstance(value, str):
        return None
    cleaned = value.strip()
    if not cleaned:
        return None
    lowered = cleaned.lower()
    if lowered in _CATALOG_BY_KEY:
        return lowered
    if lowered in _STYLE_KEY_ALIASES:
        return _STYLE_KEY_ALIASES[lowered]
    compact = re.sub(r"[\s_-]+", "", lowered)
    for alias, key in _STYLE_KEY_ALIASES.items():
        if re.sub(r"[\s_-]+", "", alias) == compact:
            return key
    # Accept "#Style 7" / "style 7" / "Style_7"
    match = re.match(r"^#?\s*style[\s_-]*0?(\d{1,2})$", cleaned, re.IGNORECASE)
    if match:
        idx = int(match.group(1))
        key = f"style_{idx:02d}"
        if key in _CATALOG_BY_KEY:
            return key
    return None


def get_isolated_training_target(style_key: str | None) -> dict[str, Any] | None:
    resolved = normalize_style_key(style_key)
    if resolved is None:
        return None
    return dict(_CATALOG_BY_KEY[resolved])


def is_special_genre_key(style_key: str | None) -> bool:
    resolved = normalize_style_key(style_key)
    return bool(resolved and resolved in SPECIAL_GENRE_KEYS)


def is_cinematic_technique_key(style_key: str | None) -> bool:
    resolved = normalize_style_key(style_key)
    return bool(resolved and resolved in TECHNIQUE_KEYS)


def is_video_ingest_key(style_key: str | None) -> bool:
    """True when this training card accepts raw ``.mp4`` multimodal ingestion.

    All 23 isolated-training cards (styles, special genres, techniques) accept
    ``.mp4``; isolation is enforced by ``style_key``, not by file type.
    """
    return get_isolated_training_target(style_key) is not None


def is_technique_usable_for(style_key: str | None, consumer: str | None) -> bool:
    """True when a technique namespace may be read by the given consumer."""
    resolved = normalize_style_key(style_key)
    if resolved is None:
        return False
    if not is_cinematic_technique_key(resolved):
        return True
    if not isinstance(consumer, str) or not consumer.strip():
        return False
    allowed = _TECHNIQUE_CONSUMERS.get(resolved, list(_DEFAULT_TECHNIQUE_CONSUMERS))
    return consumer.strip().lower() in allowed


def get_cinematic_technique_targets() -> list[dict[str, Any]]:
    """Return defensive copies of all stackable cinematic technique entries."""
    return [dict(entry) for entry in _CATALOG if entry.get("kind") == "cinematic_technique"]


def normalize_cinematic_techniques(values: Any) -> list[str]:
    """Normalize and deduplicate a list/string of cinematic technique keys."""
    if values is None:
        return []
    raw_items: list[Any]
    if isinstance(values, str):
        raw_items = [part.strip() for part in values.split(",") if part.strip()]
    elif isinstance(values, (list, tuple, set)):
        raw_items = list(values)
    else:
        return []

    seen: set[str] = set()
    normalized: list[str] = []
    for item in raw_items:
        key = normalize_style_key(str(item) if item is not None else None)
        if key and is_cinematic_technique_key(key) and key not in seen:
            seen.add(key)
            normalized.append(key)
    return normalized


def effective_project_rag_techniques(project: Any, bible: Any = None) -> list[str]:
    """Resolve stackable cinematic technique keys active on a project/bible."""
    proj_settings = (
        project.settings
        if project is not None and isinstance(getattr(project, "settings", None), dict)
        else {}
    )
    mpb_styles = (
        bible.style_parameters
        if bible is not None and isinstance(getattr(bible, "style_parameters", None), dict)
        else {}
    )
    raw = proj_settings.get("cinematic_techniques")
    if raw is None:
        raw = mpb_styles.get("cinematic_techniques")
    return normalize_cinematic_techniques(raw)


def resolve_technique_namespaces(technique_slugs: Any) -> list[str]:
    """Resolve technique slugs/aliases into canonical trainer RAG namespaces."""
    namespaces: list[str] = []
    for key in normalize_cinematic_techniques(technique_slugs):
        target = get_isolated_training_target(key)
        if target and target.get("stackable", True):
            ns = str(target.get("director_namespace") or key)
            if ns not in namespaces:
                namespaces.append(ns)
    return namespaces


def effective_project_rag_style(project: Any, bible: Any = None) -> str:
    """Resolve the active RAG namespace for a project.

    Special genre projects must query their isolated namespace, otherwise the
    canonical ``#Style XX`` code is used. Falls back gracefully for stub objects.
    """
    style_mode = str(getattr(project, "visual_style_mode", "") or "").strip().lower()
    special_slug = str(getattr(project, "special_genre_slug", "") or "").strip().lower()

    if special_slug and normalize_style_key(special_slug) in SPECIAL_GENRE_KEYS:
        if style_mode in ("special_isolated_kb", "special", "special_genre", ""):
            return special_slug

    mpb_styles = (
        bible.style_parameters
        if bible is not None and isinstance(getattr(bible, "style_parameters", None), dict)
        else {}
    )
    raw_code = str(
        mpb_styles.get("master_style_code")
        or getattr(project, "target_style_code", None)
        or "#Style 01"
    )
    resolved = normalize_style_key(raw_code)
    if resolved:
        target = get_isolated_training_target(resolved)
        if target:
            return str(target["director_namespace"])
    return raw_code


def effective_rag_style_from_rows(
    special_genre_slug: str | None,
    visual_style_mode: str | None,
    master_style_code: str | None,
    target_style_code: str | None,
) -> str:
    """Row/dict-friendly variant of :func:`effective_project_rag_style`."""
    mode = str(visual_style_mode or "").strip().lower()
    slug = str(special_genre_slug or "").strip().lower()
    if slug and normalize_style_key(slug) in SPECIAL_GENRE_KEYS:
        if mode in ("special_isolated_kb", "special", "special_genre", ""):
            return slug
    raw_code = str(master_style_code or target_style_code or "#Style 01")
    resolved = normalize_style_key(raw_code)
    if resolved:
        target = get_isolated_training_target(resolved)
        if target:
            return str(target["director_namespace"])
    return raw_code
