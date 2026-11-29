"""parallel_flow_scene_batches

Revision ID: 0015_parallel_flow_scene_batches
Revises: 0014_add_character_bank
Create Date: 2026-11-29 10:45:00.000000

"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa

from backend.app.infrastructure.database.types import GUID, UTCDateTime

# revision identifiers, used by Alembic.
revision: str = "0015_parallel_flow_scene_batches"
down_revision: Union[str, None] = "0014_add_character_bank"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    bind = op.get_bind()
    insp = sa.inspect(bind)
    tables = set(insp.get_table_names())

    if "flow_image_jobs" in tables:
        job_cols = {col["name"] for col in insp.get_columns("flow_image_jobs")}
        if "depends_on_job_id" not in job_cols:
            op.add_column("flow_image_jobs", sa.Column("depends_on_job_id", GUID(), nullable=True))
        job_indexes = {idx["name"] for idx in insp.get_indexes("flow_image_jobs")}
        if "ix_flow_image_jobs_depends_on_job_id" not in job_indexes:
            op.create_index(
                "ix_flow_image_jobs_depends_on_job_id",
                "flow_image_jobs",
                ["depends_on_job_id"],
            )

    if "scene_render_batches" not in tables:
        op.create_table(
            "scene_render_batches",
            sa.Column("id", GUID(), nullable=False),
            sa.Column("project_id", GUID(), nullable=False),
            sa.Column("status", sa.String(length=20), nullable=False, server_default="running"),
            sa.Column("provider", sa.String(length=32), nullable=False, server_default="google_flow"),
            sa.Column("overwrite", sa.Boolean(), nullable=False, server_default=sa.text("1")),
            sa.Column("delete_old_files", sa.Boolean(), nullable=False, server_default=sa.text("1")),
            sa.Column("total_scenes", sa.Integer(), nullable=False, server_default="0"),
            sa.Column("completed_scenes", sa.Integer(), nullable=False, server_default="0"),
            sa.Column("total_shots", sa.Integer(), nullable=False, server_default="0"),
            sa.Column("completed_shots", sa.Integer(), nullable=False, server_default="0"),
            sa.Column("failed_shots", sa.Integer(), nullable=False, server_default="0"),
            sa.Column("current_scene_index", sa.Integer(), nullable=False, server_default="0"),
            sa.Column("current_scene_id", GUID(), nullable=True),
            sa.Column("current_scene_number", sa.Integer(), nullable=True),
            sa.Column("current_shot_index", sa.Integer(), nullable=False, server_default="0"),
            sa.Column("current_shot_id", GUID(), nullable=True),
            sa.Column("current_shot_number", sa.Integer(), nullable=True),
            sa.Column("active_flow_job_id", GUID(), nullable=True),
            sa.Column("last_error", sa.Text(), nullable=True),
            sa.Column("created_at", UTCDateTime(), nullable=False),
            sa.Column("updated_at", UTCDateTime(), nullable=False),
            sa.Column("completed_at", UTCDateTime(), nullable=True),
            sa.PrimaryKeyConstraint("id", name="pk_scene_render_batches"),
            sa.ForeignKeyConstraint(
                ["project_id"],
                ["projects.id"],
                name="fk_scene_render_batches_project_id_projects",
                ondelete="CASCADE",
            ),
        )
        op.create_index("ix_scene_render_batches_project_id", "scene_render_batches", ["project_id"])
    else:
        batch_cols = {col["name"] for col in insp.get_columns("scene_render_batches")}
        if "failed_shots" not in batch_cols:
            op.add_column(
                "scene_render_batches",
                sa.Column("failed_shots", sa.Integer(), nullable=False, server_default="0"),
            )


def downgrade() -> None:
    bind = op.get_bind()
    insp = sa.inspect(bind)
    tables = set(insp.get_table_names())

    if "scene_render_batches" in tables:
        batch_cols = {col["name"] for col in insp.get_columns("scene_render_batches")}
        if "failed_shots" in batch_cols:
            with op.batch_alter_table("scene_render_batches") as batch_op:
                batch_op.drop_column("failed_shots")

    if "flow_image_jobs" in tables:
        job_cols = {col["name"] for col in insp.get_columns("flow_image_jobs")}
        job_indexes = {idx["name"] for idx in insp.get_indexes("flow_image_jobs")}
        if "depends_on_job_id" in job_cols or "ix_flow_image_jobs_depends_on_job_id" in job_indexes:
            with op.batch_alter_table("flow_image_jobs") as batch_op:
                if "ix_flow_image_jobs_depends_on_job_id" in job_indexes:
                    batch_op.drop_index("ix_flow_image_jobs_depends_on_job_id")
                if "depends_on_job_id" in job_cols:
                    batch_op.drop_column("depends_on_job_id")
