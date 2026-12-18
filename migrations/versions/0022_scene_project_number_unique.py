"""unique (project_id, scene_number) for scenes with deterministic dedupe

Revision ID: 0022_scene_project_number_unique
Revises: 0021_repair_screenwriter_v61
Create Date: 2026-12-18

Scale runs (100/200+ scenes) previously relied only on the per-project
application lock for scene-number integrity. This migration adds the DB
constraint ``uq_scenes_project_scene_number``.

Before creating it, later duplicates of the same
``(project_id, scene_number)`` are deleted deterministically: the row
with the smallest ``rowid`` (earliest inserted in SQLite) survives.
Duplicate scenes and their shots are therefore removed only where the
old lock failed to prevent a duplicate; no unique row is touched.
Downgrade drops the constraint (deleted duplicates are not restored).
"""

from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa

revision: str = "0022_scene_project_number_unique"
down_revision: Union[str, None] = "0021_repair_screenwriter_v61"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None

_CONSTRAINT = "uq_scenes_project_scene_number"


def upgrade() -> None:
    bind = op.get_bind()
    insp = sa.inspect(bind)
    if "scenes" not in insp.get_table_names():
        return
    existing = {c["name"] for c in insp.get_unique_constraints("scenes")}
    if _CONSTRAINT in existing:
        return
    # Keep the earliest-inserted row per (project_id, scene_number).
    bind.execute(
        sa.text(
            """
            DELETE FROM scenes
            WHERE rowid NOT IN (
                SELECT MIN(rowid) FROM scenes
                GROUP BY project_id, scene_number
            )
            """
        )
    )
    # SQLite batch recreate copies rows into a temp table; FK enforcement
    # during the copy can fail for legacy rows whose parent project is
    # missing, so disable it for the duration of the recreate only.
    bind.execute(sa.text("PRAGMA foreign_keys=OFF"))
    try:
        with op.batch_alter_table("scenes") as batch_op:
            batch_op.create_unique_constraint(
                _CONSTRAINT, ["project_id", "scene_number"]
            )
    finally:
        bind.execute(sa.text("PRAGMA foreign_keys=ON"))


def downgrade() -> None:
    bind = op.get_bind()
    insp = sa.inspect(bind)
    if "scenes" not in insp.get_table_names():
        return
    existing = {c["name"] for c in insp.get_unique_constraints("scenes")}
    if _CONSTRAINT not in existing:
        return
    bind.execute(sa.text("PRAGMA foreign_keys=OFF"))
    try:
        with op.batch_alter_table("scenes") as batch_op:
            batch_op.drop_constraint(_CONSTRAINT, type_="unique")
    finally:
        bind.execute(sa.text("PRAGMA foreign_keys=ON"))
