"""Infrastructure seeder for Master Blueprint Presets + dynamic blueprints.

STEP 2: legacy five presets stay removed. This seeder upserts
the single Master Screenwriter Blueprint payload (no-op over legacy rows is left to STEP 2
migration). Function name/signature preserved for main.py + conftest callers.

Dynamic-blueprint seeding (2026-12-14): the static "Polya AI Screenwriter"
master blueprint is also seeded into ``screenwriter_blueprints`` as version
2.0.0 (readiness ``siap_pakai``, active). Seeding is INSERT-IF-ABSENT on
(slug, version) only — it never updates or overwrites an existing row, so
user edits made at runtime survive every later startup.
"""

from __future__ import annotations

from datetime import datetime, timezone
import json
from typing import Any
import uuid

from sqlalchemy import text

from backend.app.domain.blueprint_presets import build_preset_db_payload


def seed_master_blueprint_presets_sync(connection: Any) -> int:
    """Insert-if-absent the Master Screenwriter Blueprint preset; never overwrite user edits.

    Previously this function UPDATEd the row on every startup, which would
    silently clobber runtime edits. It now only inserts when the slug is
    missing (``INSERT OR IGNORE`` semantics via an existence check), leaving
    any existing row — including user-modified ``preset_data`` — untouched.
    Returns 1 when the canonical slug exists after the call, else 0.
    """
    from backend.app.domain.master_screenwriter_blueprint import MASTER_BLUEPRINT_ID

    payload = build_preset_db_payload(MASTER_BLUEPRINT_ID)
    now = datetime.now(timezone.utc)
    existing = connection.execute(
        text("SELECT id FROM production_presets WHERE slug = :slug"),
        {"slug": payload["slug"]},
    ).fetchone()
    if existing:
        return 1
    connection.execute(
        text("""
                INSERT INTO production_presets (
                    id, name, slug, description, category, is_system,
                    created_by_user_id, preset_data, created_at, updated_at
                ) VALUES (
                    :id, :name, :slug, :description, :category, :is_system,
                    :created_by_user_id, :preset_data, :created_at, :updated_at
                )
                """),
        {
            "id": str(uuid.uuid4()),
            "name": payload["name"],
            "slug": payload["slug"],
            "description": payload["description"],
            "category": payload["category"],
            "is_system": True,
            "created_by_user_id": None,
            "preset_data": json.dumps(payload["preset_data"]),
            "created_at": now,
            "updated_at": now,
        },
    )
    return 1


def build_static_blueprint_content() -> dict[str, Any]:
    """Snapshot the current static master blueprint as seedable dynamic content.

    Mirrors ``master_screenwriter_blueprint.blueprint_manifest()`` plus the
    per-act mandates, so a DB row seeded from this is a faithful, editable
    copy of the hardcoded blueprint.
    """
    from backend.app.domain.master_screenwriter_blueprint import (
        ACT_MANDATES,
        blueprint_manifest,
    )

    manifest = blueprint_manifest()
    return {
        "prompt_block": manifest.get("prompt_block", ""),
        "pillars": manifest.get("pillars", {}),
        "quality_aspects": manifest.get("quality_aspects", []),
        "quality_rubric": manifest.get("quality_rubric", {}),
        "act_mandates": {str(k): v for k, v in ACT_MANDATES.items()},
    }


def seed_screenwriter_blueprints_sync(connection: Any) -> int:
    """Seed the static Polya AI Screenwriter blueprint into screenwriter_blueprints.

    Insert-if-absent on (slug, version): an existing row (user-edited or
    not) is left completely untouched. The seeded v2.0.0 row starts active
    only when no active blueprint exists yet, with readiness ``siap_pakai``.
    Returns the number of rows inserted (0 or 1).
    """
    from backend.app.domain.master_screenwriter_blueprint import (
        MASTER_BLUEPRINT_ID,
        MASTER_BLUEPRINT_NAME,
        MASTER_BLUEPRINT_TAGLINE,
        MASTER_BLUEPRINT_VERSION,
    )
    from backend.app.infrastructure.database.models.screenwriter_blueprint import (
        BLUEPRINT_READINESS_SIAP_PAKAI,
    )

    inspector_tables = {
        row[0]
        for row in connection.execute(
            text("SELECT name FROM sqlite_master WHERE type='table'")
        ).fetchall()
    } if hasattr(connection, "execute") else set()
    # Fall back to SQLAlchemy inspection when raw sqlite_master is unavailable
    # (e.g. non-SQLite dialects): the caller (migration 0019 / main.py) only
    # invokes this after confirming the table exists.
    if "screenwriter_blueprints" not in inspector_tables and inspector_tables:
        return 0

    existing = connection.execute(
        text(
            "SELECT id FROM screenwriter_blueprints "
            "WHERE slug = :slug AND version = :version"
        ),
        {"slug": MASTER_BLUEPRINT_ID, "version": MASTER_BLUEPRINT_VERSION},
    ).fetchone()
    if existing:
        return 0

    active = connection.execute(
        text("SELECT id FROM screenwriter_blueprints WHERE is_active = 1 LIMIT 1")
    ).fetchone()
    now = datetime.now(timezone.utc)
    connection.execute(
        text("""
                INSERT INTO screenwriter_blueprints (
                    id, slug, name, version, tagline, description, content,
                    evaluation_srt_refs, readiness_status, quality_evaluation,
                    is_active, is_system, supersedes_id, sequence,
                    created_by_user_id, created_at, updated_at
                ) VALUES (
                    :id, :slug, :name, :version, :tagline, :description, :content,
                    :evaluation_srt_refs, :readiness_status, :quality_evaluation,
                    :is_active, :is_system, :supersedes_id, :sequence,
                    :created_by_user_id, :created_at, :updated_at
                )
                """),
        {
            "id": str(uuid.uuid4()),
            "slug": MASTER_BLUEPRINT_ID,
            "name": MASTER_BLUEPRINT_NAME,
            "version": MASTER_BLUEPRINT_VERSION,
            "tagline": MASTER_BLUEPRINT_TAGLINE,
            "description": (
                "Canonical Master Screenwriter Blueprint (STEP 2): cold open, "
                "plant-and-payoff, fair-play twist, micro-fluctuation, "
                "convergent climax. Seeded from static code; safe to edit — "
                "startup seeding never overwrites this row."
            ),
            "content": json.dumps(build_static_blueprint_content()),
            "evaluation_srt_refs": json.dumps([]),
            "readiness_status": BLUEPRINT_READINESS_SIAP_PAKAI,
            "quality_evaluation": json.dumps({}),
            "is_active": False if active else True,
            "is_system": True,
            "supersedes_id": None,
            "sequence": 1,
            "created_by_user_id": None,
            "created_at": now,
            "updated_at": now,
        },
    )
    return 1
