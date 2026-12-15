"""Version-aware canonical blueprint seeding (restored 2026-12-16).

History: commit 3391078 (2026-12-15) disabled static seeding entirely and
deleted the code-level blueprint source, leaving production dependent on a
single manually edited database row. The production audit found that row
incomplete (empty quality pillar, no contract_raw, generic act mandates).

Restored mechanism, deliberately conservative:

- ``seed_screenwriter_blueprints_sync`` inserts the canonical V6.1 system
  row ONLY when no row with the same (slug, version) exists. Existing rows
  are never overwritten, repaired, or deactivated by seeding; field repair
  of the canonical row is migration 0021's job, and activation is always
  an explicit user action through the blueprint service.
- The inserted row starts inactive with readiness ``siap_pakai``: seeding
  never grants PERFECT status and never selects the active blueprint.
- Idempotent: a second run inserts nothing and returns 0.
- Rollback: the seeded row is a normal registry row; deleting or
  superseding it through the service restores the prior state.
"""

from __future__ import annotations

import json
import uuid
from datetime import datetime, timezone
from typing import Any

from sqlalchemy import text


def seed_master_blueprint_presets_sync(connection: Any) -> int:
    """Legacy production_presets seeding stays removed (returns 0).

    The dynamic screenwriter_blueprints registry replaced static preset
    rows; this signature is preserved for main.py/conftest callers.
    """
    return 0


def _now_iso() -> str:
    return datetime.now(timezone.utc).isoformat(sep=" ")


def seed_screenwriter_blueprints_sync(connection: Any) -> int:
    """Insert the canonical V6.1 system row iff (slug, version) is absent.

    Returns the number of rows inserted (0 or 1). Never touches existing
    rows, including a user-created row reusing the canonical slug+version.
    """
    from backend.app.domain.screenwriter_v61_content import (
        V61_NAME,
        V61_SLUG,
        V61_TAGLINE,
        V61_VERSION,
        build_v61_content,
    )

    existing = connection.execute(
        text(
            "SELECT COUNT(*) FROM screenwriter_blueprints "
            "WHERE slug = :slug AND version = :version"
        ),
        {"slug": V61_SLUG, "version": V61_VERSION},
    ).scalar_one()
    if int(existing or 0) > 0:
        return 0

    now = _now_iso()
    max_sequence = connection.execute(
        text(
            "SELECT COALESCE(MAX(sequence), 0) FROM screenwriter_blueprints "
            "WHERE slug = :slug"
        ),
        {"slug": V61_SLUG},
    ).scalar_one()
    connection.execute(
        text(
            """
            INSERT INTO screenwriter_blueprints (
                id, slug, name, version, tagline, description, content,
                evaluation_srt_refs, readiness_status, quality_evaluation,
                is_active, is_system, supersedes_id, sequence,
                created_by_user_id, created_at, updated_at
            ) VALUES (
                :id, :slug, :name, :version, :tagline, :description, :content,
                :evaluation_srt_refs, :readiness_status, :quality_evaluation,
                0, 1, NULL, :sequence, NULL, :created_at, :updated_at
            )
            """
        ),
        {
            "id": str(uuid.uuid4()),
            "slug": V61_SLUG,
            "name": V61_NAME,
            "version": V61_VERSION,
            "tagline": V61_TAGLINE,
            "description": (
                "Canonical Master Screenwriter Blueprint V6.1 (version-controlled "
                "seed, screenwriter_v61_content). Seeded inactive with readiness "
                "siap_pakai; activation is an explicit user choice. Startup seeding "
                "never overwrites this row."
            ),
            "content": json.dumps(build_v61_content()),
            "evaluation_srt_refs": json.dumps([]),
            "readiness_status": "siap_pakai",
            "quality_evaluation": json.dumps({}),
            "sequence": int(max_sequence or 0) + 1,
            "created_at": now,
            "updated_at": now,
        },
    )
    return 1
