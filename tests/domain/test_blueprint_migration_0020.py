"""Phase 6: migration 0020 dedupes the typo-slug registry row safely."""

from __future__ import annotations

import importlib

import pytest
from sqlalchemy import create_engine, text


def _seed(conn) -> None:
    conn.execute(
        text(
            """
            CREATE TABLE screenwriter_blueprints (
                slug VARCHAR(128) NOT NULL,
                version VARCHAR(32) NOT NULL,
                is_active BOOLEAN NOT NULL DEFAULT 0,
                is_system BOOLEAN NOT NULL DEFAULT 0
            )
            """
        )
    )
    rows = [
        ("polya_ai_screenwritern_v_4_0", "4.0.0", 0, 0),  # typo duplicate -> deleted
        ("polya_ai_screenwriter_v_4_0", "4.0.0", 0, 0),  # canonical -> kept
        ("polya_ai_screenwritern_v_4_0", "9.9.9", 0, 0),  # no canonical twin -> kept
        ("polya_ai_screenwritern_v_4_0", "8.8.8", 1, 0),  # active -> kept
        ("master_screenwriter_blueprint", "2.0.0", 1, 1),  # unrelated -> kept
    ]
    stmt = text(
        "INSERT INTO screenwriter_blueprints (slug, version, is_active, is_system) "
        "VALUES (:s, :v, :a, :sys)"
    )
    for slug, version, active, system in rows:
        conn.execute(stmt, {"s": slug, "v": version, "a": active, "sys": system})


def test_migration_0020_deletes_only_guarded_typo_duplicate():
    pytest.importorskip("alembic")
    from alembic.migration import MigrationContext
    from alembic.operations import Operations

    mod = importlib.import_module("migrations.versions.0020_dedupe_blueprint_slug_typo")
    engine = create_engine("sqlite://")
    with engine.begin() as conn:
        _seed(conn)
        ctx = MigrationContext.configure(conn)
        with Operations.context(ctx) as op:
            mod.op = op  # alembic proxy binds to this context
            mod.upgrade()
            mod.upgrade()  # idempotent rerun
        remaining = conn.execute(
            text("SELECT slug, version FROM screenwriter_blueprints ORDER BY slug, version")
        ).fetchall()
    assert ("polya_ai_screenwritern_v_4_0", "4.0.0") not in remaining
    assert ("polya_ai_screenwriter_v_4_0", "4.0.0") in remaining
    assert ("polya_ai_screenwritern_v_4_0", "9.9.9") in remaining
    assert ("polya_ai_screenwritern_v_4_0", "8.8.8") in remaining
    assert ("master_screenwriter_blueprint", "2.0.0") in remaining
    assert len(remaining) == 4
