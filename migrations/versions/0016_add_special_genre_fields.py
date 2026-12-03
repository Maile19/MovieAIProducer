"""add_special_genre_fields

Revision ID: 0016_add_special_genre_fields
Revises: 0015_parallel_flow_scene_batches
Create Date: 2026-11-29 12:00:00.000000

"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa


# revision identifiers, used by Alembic.
revision: str = "0016_add_special_genre_fields"
down_revision: Union[str, None] = "0015_parallel_flow_scene_batches"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    bind = op.get_bind()
    insp = sa.inspect(bind)

    if "projects" in insp.get_table_names():
        cols = {col["name"] for col in insp.get_columns("projects")}
        with op.batch_alter_table("projects") as batch_op:
            if "special_genre_slug" not in cols:
                batch_op.add_column(sa.Column("special_genre_slug", sa.String(length=32), nullable=True))
            if "visual_style_mode" not in cols:
                batch_op.add_column(sa.Column("visual_style_mode", sa.String(length=32), nullable=False, server_default="hollywood_style"))

def downgrade() -> None:
    bind = op.get_bind()
    insp = sa.inspect(bind)

    if "projects" in insp.get_table_names():
        cols = {col["name"] for col in insp.get_columns("projects")}
        with op.batch_alter_table("projects") as batch_op:
            if "special_genre_slug" in cols:
                batch_op.drop_column("special_genre_slug")
            if "visual_style_mode" in cols:
                batch_op.drop_column("visual_style_mode")
