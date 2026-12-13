"""Infrastructure seeder for Master Blueprint Presets.

STEP 2: legacy five presets stay removed. This seeder upserts
the single Master Screenwriter Blueprint payload (no-op over legacy rows is left to STEP 2
migration). Function name/signature preserved for main.py + conftest callers.
"""

from __future__ import annotations

from datetime import datetime, timezone
import json
from typing import Any
import uuid

from sqlalchemy import text

from backend.app.domain.blueprint_presets import build_preset_db_payload


def seed_master_blueprint_presets_sync(connection: Any) -> int:
    """Upsert Master Screenwriter Blueprint payload only. Returns 1."""
    payload = build_preset_db_payload("master_screenwriter_blueprint")
    now = datetime.now(timezone.utc)
    existing = connection.execute(
        text("SELECT id FROM production_presets WHERE slug = :slug"),
        {"slug": payload["slug"]},
    ).fetchone()
    if existing:
        connection.execute(
            text("""
                    UPDATE production_presets
                    SET name = :name,
                        description = :description,
                        category = :category,
                        is_system = :is_system,
                        preset_data = :preset_data,
                        updated_at = :updated_at
                    WHERE slug = :slug
                    """),
            {
                "name": payload["name"],
                "description": payload["description"],
                "category": payload["category"],
                "is_system": True,
                "preset_data": json.dumps(payload["preset_data"]),
                "updated_at": now,
                "slug": payload["slug"],
            },
        )
    else:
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
