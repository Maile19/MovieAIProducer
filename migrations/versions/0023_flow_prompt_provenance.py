"""Persist immutable compiled prompt provenance for Flow image jobs.

Revision ID: 0023_flow_prompt_provenance
Revises: 0022_scene_project_number_unique
"""
from typing import Sequence, Union
from alembic import op
import sqlalchemy as sa

revision: str = "0023_flow_prompt_provenance"
down_revision: Union[str, None] = "0022_scene_project_number_unique"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    insp = sa.inspect(op.get_bind())
    if "flow_image_jobs" not in insp.get_table_names():
        return
    cols = {c["name"] for c in insp.get_columns("flow_image_jobs")}
    definitions = (("prompt_snapshot", sa.JSON()), ("prompt_snapshot_hash", sa.String(64)),
                   ("prompt_compiler_version", sa.String(32)), ("prompt_final_sha256", sa.String(64)),
                   ("prompt_normalization_version", sa.String(40)), ("prompt_aspect_normalization", sa.JSON()),
                   ("prompt_anchor_refs", sa.JSON()), ("prompt_trace_id", sa.String(64)),
                   ("negative_prompt_snapshot", sa.Text()),
                   ("prompt_source_map", sa.JSON()), ("prompt_seed", sa.Integer()),
                   ("prompt_aspect_ratio", sa.String(10)), ("prompt_anchor_status", sa.String(24)),
                   ("prompt_project_id", sa.String(36)), ("prompt_scene_id", sa.String(36)),
                   ("prompt_shot_id", sa.String(36)), ("prompt_normalized_text", sa.Text()),
                   ("prompt_scope_mode", sa.String(32)), ("prompt_normalization", sa.JSON()),
                   ("prompt_trace", sa.JSON()), ("final_prompt_sha256", sa.String(64)),
                   ("source_map_json", sa.JSON()), ("anchor_refs_json", sa.JSON()),
                   ("anchor_status_json", sa.JSON()), ("seed", sa.Integer()),
                   ("negative_prompt", sa.Text()), ("trace_id", sa.String(64)),
                   ("compiler_version", sa.String(32)), ("normalization", sa.JSON()))
    for name, typ in definitions:
        if name not in cols:
            op.add_column("flow_image_jobs", sa.Column(name, typ, nullable=True))


def downgrade() -> None:
    insp = sa.inspect(op.get_bind())
    if "flow_image_jobs" not in insp.get_table_names():
        return
    cols = {c["name"] for c in insp.get_columns("flow_image_jobs")}
    names = ("normalization", "compiler_version", "trace_id", "negative_prompt", "seed", "anchor_status_json", "anchor_refs_json", "source_map_json", "final_prompt_sha256", "prompt_anchor_refs", "prompt_aspect_normalization", "prompt_normalization_version", "prompt_final_sha256", "prompt_trace_id", "prompt_normalization", "prompt_trace", "prompt_scope_mode", "prompt_normalized_text", "prompt_shot_id",
             "prompt_scene_id", "prompt_project_id", "prompt_anchor_status", "prompt_aspect_ratio",
             "prompt_seed", "prompt_source_map", "negative_prompt_snapshot",
             "prompt_compiler_version", "prompt_snapshot_hash", "prompt_snapshot")
    for name in names:
        if name in cols:
            op.drop_column("flow_image_jobs", name)
