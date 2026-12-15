"""Static blueprint seeding removed (2026-12-15).

The source of truth is the user-selected dynamic blueprint in
``screenwriter_blueprints`` (currently Screenwriter V.6.1). Startup no
longer seeds any static blueprint or preset row, and existing rows are
never touched. Function signatures are preserved for main.py and
migration callers.
"""

from __future__ import annotations

from typing import Any


def seed_master_blueprint_presets_sync(connection: Any) -> int:
    """No-op: static preset seeding removed. Always returns 0."""
    return 0


def seed_screenwriter_blueprints_sync(connection: Any) -> int:
    """No-op: static blueprint seeding removed. Always returns 0."""
    return 0
