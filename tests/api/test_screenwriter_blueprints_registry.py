"""Dynamic screenwriter_blueprints registry: schema, seeding, resolver.

Covers the 2026-12-14 dynamic-blueprint groundwork:
- table shape supports multi-blueprint/versions, editable text content,
  exactly-one-active flag, readiness ("siap_pakai"/"sempurna"), .srt refs;
- startup seeding is removed (no static rows are ever inserted) and
  existing user rows are never touched;
- resolve_blueprint_contract requires the selected db_blueprint payload
  and refuses without it (no static fallback).
"""

from __future__ import annotations

import json
import uuid
from datetime import datetime, timezone

import pytest

from sqlalchemy import create_engine, select, text
from sqlalchemy.orm import Session

from backend.app.domain.blueprint_presets import resolve_blueprint_contract
from backend.app.infrastructure.database import models as _models  # noqa: F401  (register metadata)
from backend.app.infrastructure.database.base import Base
from backend.app.infrastructure.database.blueprint_preset_seeder import (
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


def test_seed_screenwriter_blueprints_is_removed_noop_and_preserves_rows():
    engine = _fresh_engine()
    now = datetime.now(timezone.utc)
    with Session(engine) as session:
        session.add(
            ScreenwriterBlueprintModel(
                id=uuid.uuid4(), slug="master_screenwriter_blueprint", name="User V6.1",
                version="6.1.0", content={"prompt_block": "USER PROMPT"},
                evaluation_srt_refs=[], readiness_status=BLUEPRINT_READINESS_SEMPURNA,
                quality_evaluation={}, is_active=True, is_system=False,
                sequence=1, created_at=now, updated_at=now,
            )
        )
        session.commit()

    with engine.connect() as conn:
        assert seed_screenwriter_blueprints_sync(conn) == 0
        conn.commit()
        assert seed_screenwriter_blueprints_sync(conn) == 0
        conn.commit()

    with Session(engine) as session:
        rows = session.scalars(select(ScreenwriterBlueprintModel)).all()
        assert len(rows) == 1
        assert rows[0].name == "User V6.1"
        assert (rows[0].content or {}).get("prompt_block") == "USER PROMPT"
    engine.dispose()


def test_seed_master_preset_is_removed_noop():
    engine = _fresh_engine()
    # production_presets table comes from Base.metadata via models import.
    with engine.connect() as conn:
        assert seed_master_blueprint_presets_sync(conn) == 0
        conn.commit()
        row = conn.execute(
            text("SELECT slug FROM production_presets WHERE slug = 'master-screenwriter-blueprint'")
        ).fetchone()
        assert row is None
    engine.dispose()


def test_resolve_contract_from_db_blueprint_and_refuses_without_selection():
    db_blueprint = {
        "id": str(uuid.uuid4()),
        "slug": "master_screenwriter_blueprint",
        "name": "Polya AI Screenwriter (DB)",
        "version": "2.0.0",
        "tagline": "DB tagline",
        "content": {
            "pillars": {},
            "quality_aspects": ["cold_open_impact"],
            "quality_rubric": {"cold_open_impact": "RB1"},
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

    # No-DB path: static blueprint removed — resolver refuses.
    with pytest.raises(ValueError, match="requires a selected blueprint"):
        resolve_blueprint_contract(total_scenes=50)


def test_resolve_contract_selected_blueprint_has_no_static_backfill():
    db_blueprint = {
        "id": str(uuid.uuid4()),
        "slug": "master_screenwriter_blueprint",
        "name": "Only DB Blueprint",
        "version": "6.1.0",
        "tagline": "DB only",
        "content": {"prompt_block": "ONLY DB BLOCK"},
        "evaluation_srt_refs": [],
        "readiness_status": BLUEPRINT_READINESS_SIAP_PAKAI,
        "is_active": True,
    }
    contract = resolve_blueprint_contract(total_scenes=50, db_blueprint=db_blueprint)
    assert contract.blueprint_manifest["prompt_block"] == "ONLY DB BLOCK"
    assert contract.blueprint_manifest["pillars"] == {}
    assert contract.blueprint_manifest["quality_aspects"] == []
    assert contract.blueprint_manifest["quality_rubric"] == {}
    assert contract.screenwriter_config.quality_aspects == []
    acts = contract.screenwriter_config.freytag_act_distribution
    assert acts[0].dramatic_mandate == ""
