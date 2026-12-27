import os
from pathlib import Path
from typing import Any, List, Optional
import structlog

from backend.app.core.config import get_settings

logger = structlog.get_logger(__name__)


def resolve_url_to_local_path(url: Optional[str]) -> Optional[str]:
    """Resolve an API/web preview URL or relative storage path to an absolute filesystem path.
    Returns the path if and only if it exists on the local filesystem and is a file.
    """
    if not url or not isinstance(url, str):
        return None
    clean = url.split("?")[0].strip()
    if not clean:
        return None

    settings = get_settings()
    is_staging = (
        (os.environ.get("FLOW_ENV") or "").strip().lower() == "staging"
        or (os.environ.get("APP_ENV") or "").strip().lower() == "staging"
        or str(getattr(settings, "app_env", "") or "").strip().lower() == "staging"
    )

    # 1. Previews storage
    for prefix in ("/api/v1/assets/previews/", "/assets/previews/"):
        if clean.startswith(prefix):
            fn = clean[len(prefix):]
            p = settings.effective_preview_storage_path / fn
            if p.exists() and p.is_file():
                return str(p.resolve())
            if not is_staging:
                rel_p = Path("./data/assets/previews") / fn
                if rel_p.exists() and rel_p.is_file():
                    return str(rel_p.resolve())

    # 2. Temporary previews storage
    for prefix in (
        "/api/v1/assets/temp-previews/",
        "/api/v1/assets/temp_previews/",
        "/assets/temp-previews/",
        "/assets/temp_previews/",
    ):
        if clean.startswith(prefix):
            fn = clean[len(prefix):]
            p = settings.effective_preview_storage_path.parent / "temp_previews" / fn
            if p.exists() and p.is_file():
                return str(p.resolve())
            if not is_staging:
                rel_p = Path("./data/assets/temp_previews") / fn
                if rel_p.exists() and rel_p.is_file():
                    return str(rel_p.resolve())

    # 3. Google Flow worker media images storage (/media/images/<filename>)
    if clean.startswith("/media/images/"):
        fn = Path(clean[len("/media/images/"):]).name
        if fn:
            raw_media_dir = (os.environ.get("FLOW_MEDIA_DIR") or "").strip()
            if is_staging and not raw_media_dir:
                logger.warning("staging_missing_flow_media_dir", url=clean)
                return None
            media_dir = Path(raw_media_dir or "/var/www/producer-media/images")
            p = media_dir / fn
            if p.exists() and p.is_file():
                return str(p.resolve())

    # 4. Direct filesystem path
    try:
        direct_p = Path(clean)
        if direct_p.exists() and direct_p.is_file():
            return str(direct_p.resolve())
    except Exception:
        pass

    return None


from PIL import Image, UnidentifiedImageError


def _is_readable_image(path: str) -> tuple[bool, str | None]:
    """Check that a local file is a valid, readable image format."""
    try:
        if not os.path.exists(path) or not os.path.isfile(path):
            return False, "missing"
        if os.path.getsize(path) <= 0:
            return False, "size_filtered"
        with Image.open(path) as img:
            img.verify()
        return True, None
    except (UnidentifiedImageError, OSError, SyntaxError, ValueError):
        return False, "corrupt"


def validate_reference_image_paths_with_diagnostics(
    background_path: Optional[str] = None,
    char_face_path: Optional[str] = None,
    char_front_path: Optional[str] = None,
    additional_paths: Optional[List[str]] = None,
    *,
    verify_readable: bool = True,
) -> tuple[List[str], List[dict[str, str]]]:
    """Validate reference images in strict canonical order, returning (valid_paths, diagnostics)."""
    candidates: list[Optional[str]] = [background_path, char_face_path, char_front_path]
    if additional_paths:
        candidates.extend(additional_paths)

    validated: List[str] = []
    diagnostics: List[dict[str, str]] = []
    seen_paths: set[str] = set()
    for cand in candidates:
        if not cand or not isinstance(cand, str):
            continue
        cand_str = cand.strip()
        if not cand_str:
            continue

        local_path = resolve_url_to_local_path(cand_str)
        if not local_path or not os.path.exists(local_path) or not os.path.isfile(local_path):
            diagnostics.append({"ref": cand_str, "reason": "missing"})
            logger.debug("omitted_invalid_or_missing_reference_image", candidate=cand_str)
            continue
        if os.path.getsize(local_path) <= 0:
            diagnostics.append({"ref": local_path, "reason": "size_filtered"})
            logger.debug("omitted_invalid_or_missing_reference_image", candidate=cand_str)
            continue
        if verify_readable:
            ok, reason = _is_readable_image(local_path)
            if not ok:
                diagnostics.append({"ref": local_path, "reason": reason or "corrupt"})
                logger.warning("omitted_corrupt_reference_image", candidate=local_path, reason=reason)
                continue
        if local_path in seen_paths:
            continue
        seen_paths.add(local_path)
        validated.append(local_path)
        diagnostics.append({"ref": local_path})

    return validated, diagnostics


def validate_reference_image_paths(
    background_path: Optional[str] = None,
    char_face_path: Optional[str] = None,
    char_front_path: Optional[str] = None,
    additional_paths: Optional[List[str]] = None,
) -> List[str]:
    """Validates existence and image readability in strict canonical order:
    [background_path, char_face_path, char_front_path, ...additional_paths].

    Any file that does not exist, has 0 bytes, or is corrupt is omitted cleanly.
    """
    validated, _ = validate_reference_image_paths_with_diagnostics(
        background_path=background_path,
        char_face_path=char_face_path,
        char_front_path=char_front_path,
        additional_paths=additional_paths,
        verify_readable=True,
    )
    return validated


def build_cast_reference_paths(
    background_path: str | None,
    cast_refs: list[dict[str, Any]] | None,
    extra_anchor_paths: list[str] | None = None,
) -> list[str]:
    """Build canonical reference list prioritizing one face anchor per cast member.

    Order: [background, closeup(char1..charN), front(char1..charN), ...extra_anchors]
    so a provider-side upload cap truncates extra angles/props before dropping
    any cast member's primary face anchor.
    """
    cast_refs = cast_refs or []
    faces = [(c.get("closeup") or c.get("char_face_path")) for c in cast_refs]
    fronts = [(c.get("front") or c.get("char_front_path")) for c in cast_refs]
    extras = [p for p in (extra_anchor_paths or []) if p]
    additional = [p for p in faces[1:] if p] + [p for p in fronts if p] + extras
    first_face = faces[0] if faces else None
    return validate_reference_image_paths(
        background_path=background_path,
        char_face_path=first_face,
        char_front_path=None,
        additional_paths=additional,
    )


def build_cast_reference_paths_with_diagnostics(
    background_path: str | None,
    cast_refs: list[dict[str, Any]] | None,
) -> tuple[list[str], list[dict[str, str]]]:
    """Same canonical ordering as build_cast_reference_paths, plus per-ref diagnostics."""
    cast_refs = cast_refs or []
    faces = [(c.get("closeup") or c.get("char_face_path")) for c in cast_refs]
    fronts = [(c.get("front") or c.get("char_front_path")) for c in cast_refs]
    additional = [p for p in faces[1:] if p] + [p for p in fronts if p]
    first_face = faces[0] if faces else None
    return validate_reference_image_paths_with_diagnostics(
        background_path=background_path,
        char_face_path=first_face,
        char_front_path=None,
        additional_paths=additional,
        verify_readable=True,
    )
