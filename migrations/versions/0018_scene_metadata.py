"""add scenes.scene_metadata JSON column

Revision ID: 0018_scene_metadata
Revises: 0017_mpb_revision_status
Create Date: 2026-12-13

Non-destructive: adds scene_metadata (JSON, default {}) to scenes so structured
retention-mechanic / plant-phrase / payoff metadata can persist without
polluting narrative_goal text. Existing rows backfill to {}.
"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa


revision: str = "0018_scene_metadata"
down_revision: Union[str, None] = "0017_mpb_revision_status"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    bind = op.get_bind()
    insp = sa.inspect(bind)
    if "scenes" not in insp.get_table_names():
        return
    cols = {col["name"] for col in insp.get_columns("scenes")}
    if "scene_metadata" not in cols:
        with op.batch_alter_table("scenes") as batch_op:
            batch_op.add_column(
                sa.Column(
                    "scene_metadata",
                    sa.JSON(),
                    nullable=False,
                    server_default="{}",
                )
            )


def downgrade() -> None:
    bind = op.get_bind()
    insp = sa.inspect(bind)
    if "scenes" not in insp.get_table_names():
        return
    cols = {col["name"] for col in insp.get_columns("scenes")}
    if "scene_metadata" in cols:
        with op.batch_alter_table("scenes") as batch_op:
            batch_op.drop_column("scene_metadata")
