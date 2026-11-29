"""add_character_bank

Revision ID: 0014_add_character_bank
Revises: 0013_default_scene_duration_10s
Create Date: 2026-11-28 22:10:00.000000

"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa

from backend.app.infrastructure.database.types import GUID, UTCDateTime

# revision identifiers, used by Alembic.
revision: str = "0014_add_character_bank"
down_revision: Union[str, None] = "0013_default_scene_duration_10s"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    bind = op.get_bind()
    insp = sa.inspect(bind)
    tables = set(insp.get_table_names())

    if "character_bank" not in tables:
        op.create_table(
            "character_bank",
            sa.Column("id", GUID(), nullable=False),
            sa.Column("source_project_id", GUID(), nullable=True),
            sa.Column("source_character_id", GUID(), nullable=True),
            sa.Column("source_project_title", sa.String(length=255), nullable=True),
            sa.Column("created_by_user_id", GUID(), nullable=True),
            sa.Column("style_code", sa.String(length=16), nullable=False, server_default="#Style 01"),
            sa.Column("genre", sa.String(length=64), nullable=False, server_default="Uncategorized"),
            sa.Column("role", sa.String(length=64), nullable=False, server_default="PROTAGONIST"),
            sa.Column("tags", sa.JSON(), nullable=False, server_default="[]"),
            sa.Column("name", sa.String(length=128), nullable=False),
            sa.Column("base_prompt", sa.Text(), nullable=False),
            sa.Column("narrative_summary", sa.Text(), nullable=True),
            sa.Column("voice_dna_profile", sa.Text(), nullable=True),
            sa.Column("dna_seed", sa.Integer(), nullable=True),
            sa.Column("primary_preview_url", sa.String(length=512), nullable=True),
            sa.Column("closeup_image_url", sa.String(length=512), nullable=True),
            sa.Column("front_image_url", sa.String(length=512), nullable=True),
            sa.Column("side_image_url", sa.String(length=512), nullable=True),
            sa.Column("three_quarter_image_url", sa.String(length=512), nullable=True),
            sa.Column("back_image_url", sa.String(length=512), nullable=True),
            sa.Column("tpose_image_url", sa.String(length=512), nullable=True),
            sa.Column("action_image_url", sa.String(length=512), nullable=True),
            sa.Column("expression_image_url", sa.String(length=512), nullable=True),
            sa.Column("sheet_metadata", sa.JSON(), nullable=False, server_default="{}"),
            sa.Column("sheet_overrides", sa.JSON(), nullable=False, server_default="{}"),
            sa.Column("states_snapshot", sa.JSON(), nullable=False, server_default="[]"),
            sa.Column("visual_card_count", sa.Integer(), nullable=False, server_default="0"),
            sa.Column("state_count", sa.Integer(), nullable=False, server_default="0"),
            sa.Column("state_visual_count", sa.Integer(), nullable=False, server_default="0"),
            sa.Column("created_at", UTCDateTime(), nullable=False),
            sa.Column("updated_at", UTCDateTime(), nullable=False),
            sa.PrimaryKeyConstraint("id", name="pk_character_bank"),
            sa.ForeignKeyConstraint(
                ["source_project_id"],
                ["projects.id"],
                name="fk_character_bank_source_project_id_projects",
                ondelete="SET NULL",
            ),
            sa.ForeignKeyConstraint(
                ["source_character_id"],
                ["characters.id"],
                name="fk_character_bank_source_character_id_characters",
                ondelete="SET NULL",
            ),
            sa.ForeignKeyConstraint(
                ["created_by_user_id"],
                ["users.id"],
                name="fk_character_bank_created_by_user_id_users",
                ondelete="SET NULL",
            ),
        )
        op.create_index("ix_character_bank_source_project_id", "character_bank", ["source_project_id"])
        op.create_index("ix_character_bank_source_character_id", "character_bank", ["source_character_id"], unique=True)
        op.create_index("ix_character_bank_style_code", "character_bank", ["style_code"])
        op.create_index("ix_character_bank_genre", "character_bank", ["genre"])
        op.create_index("ix_character_bank_role", "character_bank", ["role"])
        op.create_index("ix_character_bank_name", "character_bank", ["name"])

    if "characters" in tables:
        char_cols = {col["name"] for col in insp.get_columns("characters")}
        if "imported_from_bank_id" not in char_cols:
            # Direct ADD COLUMN avoids SQLite batch_alter_table table-drop cascade on character_states
            bind.execute(
                sa.text(
                    "ALTER TABLE characters "
                    "ADD COLUMN imported_from_bank_id CHAR(36) REFERENCES character_bank(id) ON DELETE SET NULL"
                )
            )


def downgrade() -> None:
    bind = op.get_bind()
    insp = sa.inspect(bind)
    tables = set(insp.get_table_names())

    if "characters" in tables:
        char_cols = {col["name"] for col in insp.get_columns("characters")}
        if "imported_from_bank_id" in char_cols:
            with op.batch_alter_table("characters") as batch_op:
                batch_op.drop_column("imported_from_bank_id")

    if "character_bank" in tables:
        bank_indexes = {idx["name"] for idx in insp.get_indexes("character_bank")}
        for idx_name in (
            "ix_character_bank_name",
            "ix_character_bank_role",
            "ix_character_bank_genre",
            "ix_character_bank_style_code",
            "ix_character_bank_source_character_id",
            "ix_character_bank_source_project_id",
        ):
            if idx_name in bank_indexes:
                op.drop_index(idx_name, table_name="character_bank")
        op.drop_table("character_bank")
