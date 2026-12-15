"""repair screenwriter V6.1 canonical content (fill-empty, idempotent)

Revision ID: 0021_repair_screenwriter_v61
Revises: 0020_dedupe_blueprint_slug_typo
Create Date: 2026-12-16

The production V6.1.0 system row was audited incomplete: the six-aspect
quality pillar had zero directives, contract_raw was absent (separation
rule / match-cut policy / motif / dialogue directives all resolved empty),
and act mandates were ~150-character generic lines, while readiness claimed
``sempurna`` with no evaluation evidence.

This migration applies ``repair_v61_content`` (fill-empty semantics from
backend.app.domain.screenwriter_v61_content) to system rows only
(``is_system = 1``) matching the canonical slug+version. Non-empty user
text — notably a custom prompt_block — is preserved verbatim. Re-running
is a no-op once the row is complete. User-created blueprints are untouched.

Downgrade is a no-op: repaired fields only filled previously empty slots,
and restoring the defective empty configuration has no value.
"""

import json
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa

revision: str = "0021_repair_screenwriter_v61"
down_revision: Union[str, None] = "0020_dedupe_blueprint_slug_typo"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    bind = op.get_bind()
    insp = sa.inspect(bind)
    if "screenwriter_blueprints" not in insp.get_table_names():
        return
    from backend.app.domain.screenwriter_v61_content import (
        V61_SLUG,
        V61_VERSION,
        repair_v61_content,
        validate_blueprint_completeness,
    )

    rows = bind.execute(
        sa.text(
            "SELECT id, content FROM screenwriter_blueprints "
            "WHERE slug = :slug AND version = :version AND is_system = 1"
        ),
        {"slug": V61_SLUG, "version": V61_VERSION},
    ).fetchall()
    for row_id, raw_content in rows:
        try:
            content = json.loads(raw_content) if isinstance(raw_content, str) else dict(raw_content or {})
        except (TypeError, ValueError):
            content = {}
        if not validate_blueprint_completeness(content):
            continue
        repaired = repair_v61_content(content)
        bind.execute(
            sa.text("UPDATE screenwriter_blueprints SET content = :content WHERE id = :id"),
            {"content": json.dumps(repaired), "id": row_id},
        )


def downgrade() -> None:
    # Fill-empty repair is intentionally irreversible (see module docstring).
    pass
