"""Infrastructure seeder for Master Blueprint Presets."""

from __future__ import annotations

from datetime import datetime, timezone
import json
from typing import Any
import uuid

from sqlalchemy import text

from backend.app.domain.blueprint_presets import (
    _RAW_MASTER_PRESETS,
    build_preset_db_payload,
)


def seed_master_blueprint_presets_sync(connection: Any) -> int:
    """Idempotently upsert the 5 Master Blueprint Presets into `production_presets` without touching user data."""
    now = datetime.now(timezone.utc)
    upserted = 0
    for raw in _RAW_MASTER_PRESETS:
        payload = build_preset_db_payload(raw["preset_id"])
        existing = connection.execute(
            text("SELECT id FROM production_presets WHERE slug = :slug"),
            {"slug": payload["slug"]},
        ).fetchone()
        if existing:
            connection.execute(
                text(
                    """
                    UPDATE production_presets
                    SET name = :name,
                        description = :description,
                        category = :category,
                        is_system = :is_system,
                        preset_data = :preset_data,
                        updated_at = :updated_at
                    WHERE slug = :slug
                    """
                ),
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
                text(
                    """
                    INSERT INTO production_presets (
                        id, name, slug, description, category, is_system,
                        created_by_user_id, preset_data, created_at, updated_at
                    ) VALUES (
                        :id, :name, :slug, :description, :category, :is_system,
                        :created_by_user_id, :preset_data, :created_at, :updated_at
                    )
                    """
                ),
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
        upserted += 1
    return upserted
