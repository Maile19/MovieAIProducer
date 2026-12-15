"""Recovery Phase 1 tests: V6.1 canonical content, completeness gate repair,
blueprint domain separation, and version-aware idempotent seeding."""

import uuid
from datetime import datetime, timezone

import pytest
from sqlalchemy import create_engine, select
from sqlalchemy.orm import Session

from backend.app.domain.blueprint_domains import (
    BlueprintDomain,
    PHASE_BUDGETS,
    domain_context_block,
    domain_parts,
    parse_blueprint_parts,
)
from backend.app.domain.screenwriter_v61_content import (
    CANONICAL_PILLARS,
    build_v61_content,
    repair_v61_content,
    validate_blueprint_completeness,
)
from backend.app.infrastructure.database.models.screenwriter_blueprint import (
    ScreenwriterBlueprintModel,
)

LEGACY_BLOCK = """MASTER BLUEPRINT v6.1
PART I — CORE IDENTITY
Identity sentence one. Identity sentence two.
PART III — DRAMATURGICAL ARCHITECTURE
Structure sentence one. Structure sentence two.
PART XI — v6.1 VALIDATION SYSTEM
Validator sentence one. Validator sentence two.
PART XII — SRT PRODUCTION ARCHITECTURE
1. Sequential number. 2. Start and end timestamps. SRT OUTPUT STANDARD here.
PART XIII — QUALITY SCORING
Score sentence one. Score sentence two.
"""


def _defective_prod_like_content() -> dict:
    return {
        "prompt_block": LEGACY_BLOCK * 4,
        "pillars": {
            "cold_open_escalation": {"directives": ["Scene 1 hook."]},
            "quality_evaluation_6_aspects": {"directives": []},
        },
        "quality_aspects": ["cold_open_impact"],
        "quality_rubric": {},
        "act_mandates": {"1": "Cold open stuff."},
        # contract_raw absent: the audited production defect.
    }


def test_canonical_v61_content_is_complete():
    assert validate_blueprint_completeness(build_v61_content()) == []


def test_defective_content_fails_completeness_then_repair_fixes_and_preserves_prompt():
    defective = _defective_prod_like_content()
    errors = validate_blueprint_completeness(defective)
    assert errors, "defective V6.1-like content must fail the completeness gate"
    assert any("contract_raw" in e for e in errors)
    assert any("quality_evaluation_6_aspects" in e for e in errors)

    repaired = repair_v61_content(defective)
    assert validate_blueprint_completeness(repaired) == []
    # Non-empty user/system prompt_block is preserved verbatim.
    assert repaired["prompt_block"] == defective["prompt_block"]
    # The empty sixth pillar is filled with operational directives.
    assert len(repaired["pillars"]["quality_evaluation_6_aspects"]["directives"]) >= 3
    # Repair is idempotent.
    assert repair_v61_content(repaired) == repaired


def test_repair_preserves_substantive_custom_pillar():
    content = build_v61_content()
    custom = [
        "Custom operational directive one: the opening beat must stage a concrete irreversible problem in the first minute with named stakes, opposition, and a visible cost for inaction today."
    ] * 4
    content["pillars"]["cold_open_escalation"] = {"directives": custom}
    repaired = repair_v61_content(content)
    assert repaired["pillars"]["cold_open_escalation"]["directives"] == custom


def test_domain_separation_srt_excluded_from_production():
    production = domain_parts(LEGACY_BLOCK, BlueprintDomain.SCREENPLAY_PRODUCTION)
    numerals = [n for n, _ in production]
    assert "XII" not in numerals
    assert "XI" not in numerals
    assert "XIII" not in numerals
    assert "I" in numerals and "III" in numerals

    evaluation = domain_parts(LEGACY_BLOCK, BlueprintDomain.SCREENPLAY_EVALUATION)
    eval_numerals = [n for n, _ in evaluation]
    assert eval_numerals == ["I", "XI", "XIII"]
    assert "III" not in eval_numerals

    srt = domain_parts(LEGACY_BLOCK, BlueprintDomain.SRT_ANALYSIS)
    assert [n for n, _ in srt] == ["I", "III", "XI", "XII", "XIII"]
    assert parse_blueprint_parts(LEGACY_BLOCK)[3][0] == "XII"


def test_phase_context_block_respects_budget_and_domain():
    manifest = {"prompt_block": LEGACY_BLOCK * 30, "pillars": CANONICAL_PILLARS}
    for phase, budget in PHASE_BUDGETS.items():
        block = domain_context_block(
            manifest,
            domain=BlueprintDomain.SCREENPLAY_PRODUCTION
            if phase in ("treatment", "act", "scene", "director")
            else BlueprintDomain.SCREENPLAY_EVALUATION,
            phase=phase,
        )
        assert len(block) <= budget + 200, phase
        assert "SRT OUTPUT STANDARD" not in block, phase


def test_domain_context_block_fails_closed_without_manifest():
    with pytest.raises(ValueError):
        domain_context_block(None)
    with pytest.raises(ValueError):
        domain_context_block({"prompt_block": "  "})


def _engine():
    engine = create_engine("sqlite+pysqlite://")
    ScreenwriterBlueprintModel.__table__.create(engine)
    return engine


def test_seeder_inserts_canonical_once_and_preserves_user_row():
    from backend.app.infrastructure.database.blueprint_preset_seeder import (
        seed_screenwriter_blueprints_sync,
    )

    engine = _engine()
    now = datetime.now(timezone.utc)
    with Session(engine) as session:
        session.add(
            ScreenwriterBlueprintModel(
                id=uuid.uuid4(),
                slug="master_screenwriter_blueprint",
                name="User V6.1",
                version="6.1.0",
                content={"prompt_block": "USER PROMPT"},
                evaluation_srt_refs=[],
                readiness_status="sempurna",
                quality_evaluation={},
                is_active=True,
                is_system=False,
                sequence=1,
                created_at=now,
                updated_at=now,
            )
        )
        session.commit()
    with engine.connect() as conn:
        assert seed_screenwriter_blueprints_sync(conn) == 0
        conn.commit()
    with Session(engine) as session:
        rows = session.scalars(select(ScreenwriterBlueprintModel)).all()
        assert len(rows) == 1
        assert rows[0].name == "User V6.1"
    engine.dispose()


def test_seeder_inserts_canonical_when_absent_then_idempotent():
    from backend.app.infrastructure.database.blueprint_preset_seeder import (
        seed_screenwriter_blueprints_sync,
    )

    engine = _engine()
    with engine.connect() as conn:
        assert seed_screenwriter_blueprints_sync(conn) == 1
        conn.commit()
        assert seed_screenwriter_blueprints_sync(conn) == 0
        conn.commit()
    with Session(engine) as session:
        rows = session.scalars(select(ScreenwriterBlueprintModel)).all()
        assert len(rows) == 1
        row = rows[0]
        assert row.is_system is True
        assert row.is_active is False
        assert row.readiness_status == "siap_pakai"
        assert validate_blueprint_completeness(row.content) == []
    engine.dispose()
