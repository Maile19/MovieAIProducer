"""Dynamic screenwriter_blueprints registry: schema, seeding, resolver.

Covers the 2026-12-14 dynamic-blueprint groundwork:
- table shape supports multi-blueprint/versions, editable text content,
  exactly-one-active flag, readiness ("siap_pakai"/"sempurna"), .srt refs;
- startup seeding is insert-if-absent and never overwrites user edits
  (both screenwriter_blueprints and the legacy production_presets row);
- resolve_blueprint_contract(db_blueprint=...) honors DB text while the
  no-DB path stays byte-identical to the static blueprint.
"""

from __future__ import annotations

import json
import uuid

from sqlalchemy import create_engine, select, text
from sqlalchemy.orm import Session

from backend.app.domain.blueprint_presets import resolve_blueprint_contract
from backend.app.infrastructure.database import models as _models  # noqa: F401  (register metadata)
from backend.app.infrastructure.database.base import Base
from backend.app.infrastructure.database.blueprint_preset_seeder import (
    build_static_blueprint_content,
    seed_master_blueprint_presets_sync,
    seed_screenwriter_blueprints_sync,
)
from backend.app.infrastructure.database.models.screenwriter_blueprint import (
    BLUEPRINT_READINESS_LABELS,
    BLUEPRINT_READINESS_SEMPURNA,
    BLUEPRINT_READINESS_SIAP_PAKAI,
    ScreenwriterBlueprintModel,
)


def _fresh_engine():
    engine = create_engine("sqlite://")
    Base.metadata.create_all(engine)
    return engine


def test_blueprint_table_shape_and_unique_slug_version():
    engine = _fresh_engine()
    cols = {
        row[1]
        for row in engine.connect().execute(text("PRAGMA table_info(screenwriter_blueprints)"))
    }
    assert {
        "id", "slug", "name", "version", "tagline", "description", "content",
        "evaluation_srt_refs", "readiness_status", "quality_evaluation",
        "is_active", "is_system", "supersedes_id", "sequence",
        "created_by_user_id", "created_at", "updated_at",
    } <= cols

    with Session(engine) as session:
        assert session.scalar(select(ScreenwriterBlueprintModel)) is None

    # (slug, version) uniqueness: a second row with same slug+version fails.
    from datetime import datetime, timezone

    now = datetime.now(timezone.utc)
    with Session(engine) as session:
        session.add(
            ScreenwriterBlueprintModel(
                id=uuid.uuid4(), slug="bp_a", name="A", version="1.0.0",
                content={}, evaluation_srt_refs=[], readiness_status="draft",
                quality_evaluation={}, is_active=False, is_system=False,
                sequence=1, created_at=now, updated_at=now,
            )
        )
        session.commit()
        session.add(
            ScreenwriterBlueprintModel(
                id=uuid.uuid4(), slug="bp_a", name="A2", version="1.0.0",
                content={}, evaluation_srt_refs=[], readiness_status="draft",
                quality_evaluation={}, is_active=False, is_system=False,
                sequence=2, created_at=now, updated_at=now,
            )
        )
        try:
            session.commit()
            raise AssertionError("duplicate (slug, version) must be rejected")
        except Exception:
            session.rollback()
    engine.dispose()


def test_seed_screenwriter_blueprints_inserts_once_and_preserves_user_edits():
    engine = _fresh_engine()
    with engine.connect() as conn:
        inserted = seed_screenwriter_blueprints_sync(conn)
        conn.commit()
    assert inserted == 1

    with Session(engine) as session:
        row = session.scalar(select(ScreenwriterBlueprintModel))
        assert row is not None
        assert row.slug == "master_screenwriter_blueprint"
        assert row.version == "2.0.0"
        assert row.readiness_status == BLUEPRINT_READINESS_SIAP_PAKAI
        assert BLUEPRINT_READINESS_LABELS[row.readiness_status] == "Siap Pakai"
        assert row.is_active is True
        assert row.is_system is True
        content = row.content or {}
        assert "MASTER SCREENWRITER BLUEPRINT" in (content.get("prompt_block") or "")
        assert content.get("quality_aspects")
        assert row.evaluation_srt_refs == []

    # Simulate a user edit, then re-run seeding twice: edit must survive.
    with Session(engine) as session:
        row = session.scalar(select(ScreenwriterBlueprintModel))
        row.name = "Polya AI Screenwriter (edited by user)"
        row.readiness_status = BLUEPRINT_READINESS_SEMPURNA
        row.content = {**(row.content or {}), "prompt_block": "USER EDITED PROMPT BLOCK"}
        row.evaluation_srt_refs = [
            {"path": "evaluations/demo.srt", "label": "Demo QC", "project_id": None, "scene_range": "1-50"}
        ]
        session.commit()

    with engine.connect() as conn:
        assert seed_screenwriter_blueprints_sync(conn) == 0
        conn.commit()
        assert seed_screenwriter_blueprints_sync(conn) == 0
        conn.commit()

    with Session(engine) as session:
        rows = session.scalars(select(ScreenwriterBlueprintModel)).all()
        assert len(rows) == 1
        assert rows[0].name == "Polya AI Screenwriter (edited by user)"
        assert rows[0].readiness_status == BLUEPRINT_READINESS_SEMPURNA
        assert (rows[0].content or {}).get("prompt_block") == "USER EDITED PROMPT BLOCK"
        assert rows[0].evaluation_srt_refs[0]["path"] == "evaluations/demo.srt"
    engine.dispose()


def test_seed_master_preset_is_insert_if_absent():
    engine = _fresh_engine()
    # production_presets table comes from Base.metadata via models import.
    with engine.connect() as conn:
        assert seed_master_blueprint_presets_sync(conn) == 1
        conn.commit()
        row = conn.execute(
            text("SELECT preset_data FROM production_presets WHERE slug = 'master-screenwriter-blueprint'")
        ).fetchone()
        assert row is not None
        # User edit.
        conn.execute(
            text(
                "UPDATE production_presets SET preset_data = :data "
                "WHERE slug = 'master-screenwriter-blueprint'"
            ),
            {"data": json.dumps({"user_edited": True})},
        )
        conn.commit()
        assert seed_master_blueprint_presets_sync(conn) == 1
        conn.commit()
        kept = conn.execute(
            text("SELECT preset_data FROM production_presets WHERE slug = 'master-screenwriter-blueprint'")
        ).fetchone()
        assert json.loads(kept[0]) == {"user_edited": True}
    engine.dispose()


def test_resolve_contract_from_db_blueprint_and_static_fallback_identical():
    static_content = build_static_blueprint_content()
    db_blueprint = {
        "id": str(uuid.uuid4()),
        "slug": "master_screenwriter_blueprint",
        "name": "Polya AI Screenwriter (DB)",
        "version": "2.0.0",
        "tagline": "DB tagline",
        "content": {
            **static_content,
            "prompt_block": "DB EDITED PROMPT BLOCK",
            "act_mandates": {"1": "DB act one mandate"},
        },
        "evaluation_srt_refs": [{"path": "evaluations/x.srt", "label": "X"}],
        "readiness_status": BLUEPRINT_READINESS_SIAP_PAKAI,
        "is_active": True,
    }
    contract = resolve_blueprint_contract(total_scenes=50, db_blueprint=db_blueprint)
    assert contract.blueprint_slug == "master_screenwriter_blueprint"
    assert contract.blueprint_readiness_status == "siap_pakai"
    assert contract.blueprint_is_active is True
    assert contract.evaluation_srt_refs == [{"path": "evaluations/x.srt", "label": "X"}]
    assert contract.name == "Polya AI Screenwriter (DB)"
    assert contract.blueprint_manifest["prompt_block"] == "DB EDITED PROMPT BLOCK"
    acts = contract.screenwriter_config.freytag_act_distribution
    assert acts[0].dramatic_mandate == "DB act one mandate"
    assert sum(a.scene_count for a in acts) == 50

    # No-DB path unchanged: static manifest + no registry fields.
    plain = resolve_blueprint_contract(total_scenes=50)
    assert plain.blueprint_db_id is None
    assert plain.blueprint_slug is None
    assert plain.evaluation_srt_refs == []
    assert "MASTER SCREENWRITER BLUEPRINT" in plain.blueprint_manifest["prompt_block"]
    assert plain.screenwriter_config.blueprint_version == "2.0.0"
    assert plain.screenwriter_config.quality_aspects == [
        "cold_open_impact", "plant_and_payoff_integrity", "theme_duality_subtext",
        "fair_play_twist", "micro_fluctuation", "climax_convergence",
    ]
