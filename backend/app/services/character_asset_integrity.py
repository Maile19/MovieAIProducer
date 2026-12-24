"""Character State Asset Integrity audit service (Phase 6.3).

Verifies physical files on disk for CharacterStateModel rows rather than
trusting database row existence or non-empty image_url strings.
"""

from __future__ import annotations

import os
from pathlib import Path
from typing import Any

from PIL import Image, UnidentifiedImageError

from backend.app.domain.catalog import CHARACTER_STATE_CODES

VALID_IMAGE_FORMATS = frozenset({"PNG", "JPEG", "WEBP"})
PROJECT_ROOT = Path(__file__).resolve().parents[3]
ASSETS_ROOT = PROJECT_ROOT / "data" / "assets"
FLOW_MEDIA_DIR = Path(os.environ.get("FLOW_MEDIA_DIR", "/var/www/producer-media/images"))


def resolve_character_image_path(image_url: str | None) -> tuple[Path | None, str | None]:
    """Map an image_url to a safe local filesystem Path without path traversal.

    Returns (resolved_path, error_reason).
    """
    if not image_url or not str(image_url).strip():
        return None, "missing_image_url"

    raw = str(image_url).strip()
    if raw.startswith(("http://", "https://")):
        return None, "external_unverified_url"

    if raw.startswith("/api/v1/assets/"):
        rel = raw[len("/api/v1/assets/") :].lstrip("/")
        base = ASSETS_ROOT.resolve()
        candidate = (base / rel).resolve()
    elif raw.startswith("/assets/"):
        rel = raw[len("/assets/") :].lstrip("/")
        base = ASSETS_ROOT.resolve()
        candidate = (base / rel).resolve()
    elif raw.startswith("/media/images/"):
        rel = raw[len("/media/images/") :].lstrip("/")
        base = FLOW_MEDIA_DIR.resolve()
        candidate = (base / rel).resolve()
    else:
        p = Path(raw)
        if not p.is_absolute():
            candidate = (PROJECT_ROOT / p).resolve()
            base = PROJECT_ROOT.resolve()
        else:
            candidate = p.resolve()
            # Allow only within ASSETS_ROOT or FLOW_MEDIA_DIR
            if candidate.is_relative_to(ASSETS_ROOT.resolve()):
                base = ASSETS_ROOT.resolve()
            elif candidate.is_relative_to(FLOW_MEDIA_DIR.resolve()):
                base = FLOW_MEDIA_DIR.resolve()
            else:
                return None, "disallowed_path_root"

    if not candidate.is_relative_to(base):
        return None, "path_traversal_rejected"
    return candidate, None


def verify_image_file(path: Path) -> tuple[bool, str | None, dict[str, Any]]:
    """Verify physical image file exists, is non-empty, and is a valid PNG/JPEG/WEBP."""
    if not path.is_file():
        return False, "missing_file", {}
    size = path.stat().st_size
    if size <= 0:
        return False, "empty_file", {"file_size_bytes": 0}
    try:
        with Image.open(path) as img:
            fmt = (img.format or "").upper()
            width, height = img.size
            img.verify()
    except (UnidentifiedImageError, OSError, ValueError) as exc:
        return False, f"corrupt_image:{type(exc).__name__}", {"file_size_bytes": size}

    if fmt not in VALID_IMAGE_FORMATS:
        return False, f"invalid_mime_format:{fmt or 'UNKNOWN'}", {"file_size_bytes": size, "format": fmt}
    if width <= 0 or height <= 0:
        return False, "invalid_dimensions", {"file_size_bytes": size, "format": fmt}

    return True, None, {
        "file_size_bytes": size,
        "format": fmt,
        "width": width,
        "height": height,
    }


def audit_character_state_assets(
    project_id: str,
    characters: list[Any],
    states_by_char: dict[Any, list[Any]],
) -> dict[str, Any]:
    """Audit per-project, per-character, and per-state physical visual-state coverage."""
    char_reports: list[dict[str, Any]] = []
    total_expected = 0
    verified_count = 0
    pending_count = 0
    missing_count = 0
    corrupt_count = 0

    for char in characters:
        cid = getattr(char, "id", None)
        cname = getattr(char, "name", "") or ""
        crole = getattr(char, "role", "") or ""
        char_proj = str(getattr(char, "project_id", project_id))
        if char_proj != str(project_id):
            continue

        raw_states = states_by_char.get(cid, [])
        by_code = {str(getattr(st, "state_code", "")): st for st in raw_states}

        state_reports: list[dict[str, Any]] = []
        char_verified = 0
        for code in CHARACTER_STATE_CODES:
            total_expected += 1
            st = by_code.get(code)
            if st is None:
                missing_count += 1
                state_reports.append({
                    "state_code": code,
                    "status": "missing",
                    "reason": "missing_db_row",
                    "image_url": None,
                })
                continue

            img_url = getattr(st, "image_url", None)
            if not img_url or not str(img_url).strip():
                pending_count += 1
                state_reports.append({
                    "state_code": code,
                    "status": "pending",
                    "reason": "image_not_generated",
                    "image_url": None,
                })
                continue

            resolved, path_err = resolve_character_image_path(img_url)
            if path_err or resolved is None:
                missing_count += 1
                state_reports.append({
                    "state_code": code,
                    "status": "missing",
                    "reason": path_err or "invalid_path",
                    "image_url": img_url,
                })
                continue

            ok, file_err, meta = verify_image_file(resolved)
            if ok:
                verified_count += 1
                char_verified += 1
                state_reports.append({
                    "state_code": code,
                    "status": "verified",
                    "reason": None,
                    "image_url": img_url,
                    **meta,
                })
            else:
                if file_err == "missing_file":
                    missing_count += 1
                    st_status = "missing"
                else:
                    corrupt_count += 1
                    st_status = "corrupt"
                state_reports.append({
                    "state_code": code,
                    "status": st_status,
                    "reason": file_err,
                    "image_url": img_url,
                    **meta,
                })

        char_reports.append({
            "character_id": str(cid),
            "name": cname,
            "role": crole,
            "expected_states": len(CHARACTER_STATE_CODES),
            "verified_states": char_verified,
            "coverage_ratio": round(char_verified / len(CHARACTER_STATE_CODES), 4),
            "states": state_reports,
        })

    coverage_ratio = round(verified_count / total_expected, 4) if total_expected > 0 else 0.0
    return {
        "project_id": str(project_id),
        "characters_count": len(char_reports),
        "total_expected_states": total_expected,
        "verified_count": verified_count,
        "pending_count": pending_count,
        "missing_count": missing_count,
        "corrupt_count": corrupt_count,
        "coverage_ratio": coverage_ratio,
        "all_verified": total_expected > 0 and verified_count == total_expected,
        "characters": char_reports,
    }


def build_character_state_generation_plan(
    project_id: str,
    characters: list[Any],
    states_by_char: dict[Any, list[Any]],
) -> dict[str, Any]:
    """Build a read-only dry-run plan for generating missing/pending/corrupt character states.

    Never mutates the database or triggers provider calls. Existing verified
    assets are preserved (not queued for overwrite).
    """
    audit = audit_character_state_assets(project_id, characters, states_by_char)
    actions: list[dict[str, Any]] = []
    skipped_verified = 0
    missing_db_rows = 0
    for char in audit["characters"]:
        for st in char["states"]:
            if st["status"] == "verified":
                skipped_verified += 1
                continue
            requires_db_row = st["reason"] == "missing_db_row"
            if requires_db_row:
                missing_db_rows += 1
            actions.append(
                {
                    "character_id": char["character_id"],
                    "character_name": char["name"],
                    "role": char["role"],
                    "state_code": st["state_code"],
                    "current_status": st["status"],
                    "reason": st["reason"],
                    "requires_db_row_creation": requires_db_row,
                    "action": "create_row_and_generate" if requires_db_row else "generate_state_image",
                }
            )
    return {
        "project_id": str(project_id),
        "dry_run": True,
        "expected_state_codes": list(CHARACTER_STATE_CODES),
        "characters_count": audit["characters_count"],
        "total_expected_states": audit["total_expected_states"],
        "verified_count": audit["verified_count"],
        "skipped_verified_count": skipped_verified,
        "missing_db_rows_count": missing_db_rows,
        "estimated_image_requests": len(actions),
        "all_verified": audit["all_verified"],
        "actions": actions,
    }
