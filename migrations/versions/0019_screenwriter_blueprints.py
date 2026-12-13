"""create screenwriter_blueprints (dynamic, versioned master blueprint)

Revision ID: 0019_screenwriter_blueprints
Revises: 0018_scene_metadata
Create Date: 2026-12-14

Non-destructive: creates the versioned screenwriter_blueprints registry
(multi-blueprint, exactly-one-active) and seeds the current static
"Polya AI Screenwriter" master blueprint (v2.0.0) as the first active row
with readiness "siap_pakai". Seeding is insert-if-absent on (slug, version):
re-running this migration or startup afterwards never overwrites rows that
a user has since edited. No existing table/row is altered or dropped.
"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa


revision: str = "0019_screenwriter_blueprints"
down_revision: Union[str, None] = "0018_scene_metadata"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    bind = op.get_bind()
    insp = sa.inspect(bind)
    if "screenwriter_blueprints" not in insp.get_table_names():
        op.create_table(
            "screenwriter_blueprints",
            sa.Column("id", sa.CHAR(length=36), nullable=False),
            sa.Column("slug", sa.String(length=128), nullable=False),
            sa.Column("name", sa.String(length=255), nullable=False, server_default=""),
            sa.Column("version", sa.String(length=32), nullable=False, server_default="1.0.0"),
            sa.Column("tagline", sa.Text(), nullable=False, server_default=""),
            sa.Column("description", sa.Text(), nullable=False, server_default=""),
            sa.Column("content", sa.JSON(), nullable=False, server_default="{}"),
            sa.Column("evaluation_srt_refs", sa.JSON(), nullable=False, server_default="[]"),
            sa.Column("readiness_status", sa.String(length=32), nullable=False, server_default="draft"),
            sa.Column("quality_evaluation", sa.JSON(), nullable=False, server_default="{}"),
            sa.Column("is_active", sa.Boolean(), nullable=False, server_default=sa.false()),
            sa.Column("is_system", sa.Boolean(), nullable=False, server_default=sa.false()),
            sa.Column("supersedes_id", sa.CHAR(length=36), nullable=True),
            sa.Column("sequence", sa.Integer(), nullable=False, server_default="1"),
            sa.Column("created_by_user_id", sa.CHAR(length=36), nullable=True),
            sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
            sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False),
            sa.ForeignKeyConstraint(["supersedes_id"], ["screenwriter_blueprints.id"], ondelete="SET NULL"),
            sa.ForeignKeyConstraint(["created_by_user_id"], ["users.id"], ondelete="SET NULL"),
            sa.PrimaryKeyConstraint("id"),
            sa.UniqueConstraint("slug", "version", name="uq_screenwriter_blueprints_slug_version"),
        )
        op.create_index(
            "ix_screenwriter_blueprints_slug", "screenwriter_blueprints", ["slug"]
        )
        op.create_index(
            "ix_screenwriter_blueprints_readiness_status",
            "screenwriter_blueprints",
            ["readiness_status"],
        )
        op.create_index(
            "ix_screenwriter_blueprints_is_active",
            "screenwriter_blueprints",
            ["is_active"],
        )
    # Exactly one active blueprint (SQLite & PostgreSQL partial index).
    # Runs even when the table already existed (e.g. created by startup
    # create_all) so re-running upgrade head is a safe, idempotent repair.
    op.execute(
        sa.text(
            "CREATE UNIQUE INDEX IF NOT EXISTS uq_screenwriter_blueprints_one_active "
            "ON screenwriter_blueprints (is_active) WHERE is_active = 1"
        )
    )

    # Seed the current static master blueprint as v1 (insert-if-absent only).
    if "screenwriter_blueprints" in sa.inspect(bind).get_table_names():
        from backend.app.infrastructure.database.blueprint_preset_seeder import (
            seed_screenwriter_blueprints_sync,
        )

        seed_screenwriter_blueprints_sync(bind)


def downgrade() -> None:
    bind = op.get_bind()
    insp = sa.inspect(bind)
    if "screenwriter_blueprints" in insp.get_table_names():
        op.drop_table("screenwriter_blueprints")
