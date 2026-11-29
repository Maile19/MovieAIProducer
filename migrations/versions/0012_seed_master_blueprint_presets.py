"""seed_master_blueprint_presets

Revision ID: 0012_seed_master_blueprint_presets
Revises: 0011_add_character_sheet_overrides
Create Date: 2026-11-28 09:00:00.000000

"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa

from backend.app.domain.blueprint_presets import _RAW_MASTER_PRESETS
from backend.app.infrastructure.database.blueprint_preset_seeder import seed_master_blueprint_presets_sync

# revision identifiers, used by Alembic.
revision: str = "0012_seed_master_blueprint_presets"
down_revision: Union[str, None] = "0011_add_character_sheet_overrides"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    bind = op.get_bind()
    insp = sa.inspect(bind)
    if "production_presets" not in insp.get_table_names():
        return
    seed_master_blueprint_presets_sync(bind)


def downgrade() -> None:
    bind = op.get_bind()
    insp = sa.inspect(bind)
    if "production_presets" not in insp.get_table_names():
        return
    slugs = [p["slug"] for p in _RAW_MASTER_PRESETS]
    for slug in slugs:
        bind.execute(
            sa.text("DELETE FROM production_presets WHERE slug = :slug AND is_system = 1"),
            {"slug": slug},
        )
