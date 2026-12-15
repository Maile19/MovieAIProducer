"""dedupe screenwriter_blueprints slug typo from live registry pollution

Revision ID: 0020_dedupe_blueprint_slug_typo
Revises: 0019_screenwriter_blueprints
Create Date: 2026-12-15

A runtime-created row used the misspelled slug
``polya_ai_screenwritern_v_4_0`` (extra ``n``) alongside the canonical
``polya_ai_screenwriter_v_4_0`` at the same version. This migration deletes
the typo row **only** when all of the following hold:

* a canonical-slug row exists at the same version,
* the typo row is not active,
* the typo row is not a system row.

It is idempotent (re-running deletes nothing) and touches no other rows.
Downgrade is a no-op (deleted duplicate data is not restored).
"""

from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa


revision: str = "0020_dedupe_blueprint_slug_typo"
down_revision: Union[str, None] = "0019_screenwriter_blueprints"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    bind = op.get_bind()
    insp = sa.inspect(bind)
    if "screenwriter_blueprints" not in insp.get_table_names():
        return
    bind.execute(
        sa.text(
            """
            DELETE FROM screenwriter_blueprints
            WHERE slug = 'polya_ai_screenwritern_v_4_0'
              AND is_active = 0
              AND is_system = 0
              AND EXISTS (
                  SELECT 1 FROM screenwriter_blueprints AS canonical
                  WHERE canonical.slug = 'polya_ai_screenwriter_v_4_0'
                    AND canonical.version = screenwriter_blueprints.version
              )
            """
        )
    )


def downgrade() -> None:
    # Data dedupe is intentionally irreversible; the deleted row was an
    # inactive, non-system duplicate of the canonical slug+version.
    pass
