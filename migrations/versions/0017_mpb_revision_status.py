"""add MPB revision lifecycle columns

Revision ID: 0017_mpb_revision_status
Revises: 0016_add_special_genre_fields
Create Date: 2026-12-13 12:00:00.000000

Non-destructive: adds revision_status (draft|pending_review|approved|superseded)
and supersedes_version to master_production_bibles, backfilling existing rows
from is_locked (locked -> approved, otherwise draft). Existing version=1 and
historical snapshot rows are preserved untouched. No table/row is dropped or
rewritten in place (ADR-0004 / CDA-0003).
"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa


revision: str = "0017_mpb_revision_status"
down_revision: Union[str, None] = "0016_add_special_genre_fields"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    bind = op.get_bind()
    insp = sa.inspect(bind)

    if "master_production_bibles" not in insp.get_table_names():
        return

    cols = {col["name"] for col in insp.get_columns("master_production_bibles")}
    with op.batch_alter_table("master_production_bibles") as batch_op:
        if "revision_status" not in cols:
            batch_op.add_column(
                sa.Column(
                    "revision_status",
                    sa.String(length=32),
                    nullable=False,
                    server_default="draft",
                )
            )
        if "supersedes_version" not in cols:
            batch_op.add_column(
                sa.Column("supersedes_version", sa.Integer(), nullable=True)
            )

    # Backfill lifecycle status from the legacy is_locked flag without
    # mutating style_parameters / world_rules snapshots.
    op.execute(
        sa.text(
            "UPDATE master_production_bibles "
            "SET revision_status = CASE WHEN is_locked = 1 THEN 'approved' ELSE 'draft' END"
        )
    )


def downgrade() -> None:
    bind = op.get_bind()
    insp = sa.inspect(bind)

    if "master_production_bibles" not in insp.get_table_names():
        return

    cols = {col["name"] for col in insp.get_columns("master_production_bibles")}
    with op.batch_alter_table("master_production_bibles") as batch_op:
        if "supersedes_version" in cols:
            batch_op.drop_column("supersedes_version")
        if "revision_status" in cols:
            batch_op.drop_column("revision_status")
