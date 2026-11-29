"""default_scene_duration_10s

Revision ID: 0013_default_scene_duration_10s
Revises: 0012_seed_master_blueprint_presets
Create Date: 2026-11-28 18:45:00.000000

"""
import json
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa

from backend.app.infrastructure.database.blueprint_preset_seeder import seed_master_blueprint_presets_sync

# revision identifiers, used by Alembic.
revision: str = "0013_default_scene_duration_10s"
down_revision: Union[str, None] = "0012_seed_master_blueprint_presets"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    bind = op.get_bind()
    insp = sa.inspect(bind)
    tables = set(insp.get_table_names())

    if "scenes" in tables:
        # On non-SQLite backends, update column server_default directly.
        # On SQLite, batch_alter_table drops & recreates `scenes`, which under PRAGMA foreign_keys=ON
        # triggers ON DELETE CASCADE on `shots`; SQLAlchemy ORM & API schemas already enforce default=10.0.
        if bind.dialect.name != "sqlite":
            with op.batch_alter_table("scenes") as batch_op:
                batch_op.alter_column(
                    "duration_target",
                    existing_type=sa.Float(),
                    nullable=False,
                    server_default="10.0",
                )

        if "shots" in tables:
            # 1. Convert 7.5s split shots (from 15.0s 2-shot scenes) and any >10.0s shots to 5.0s
            bind.execute(
                sa.text(
                    """
                    UPDATE shots
                    SET duration_seconds = 5.0
                    WHERE duration_seconds = 7.5
                       OR duration_seconds > 10.0
                    """
                )
            )

            # 2. For any >10.0s scene whose remaining shots still sum > 10.0s (e.g. 3 x 5.0s = 15.0s),
            #    rebalance shot durations evenly to sum to 10.0s (e.g. [3.3, 3.3, 3.4]) to avoid QC mismatch.
            legacy_scene_rows = bind.execute(
                sa.text("SELECT id FROM scenes WHERE duration_target > 10.0")
            ).fetchall()
            for (sc_id,) in legacy_scene_rows:
                sc_shots = bind.execute(
                    sa.text(
                        "SELECT id, duration_seconds FROM shots WHERE scene_id = :sid ORDER BY shot_number ASC"
                    ),
                    {"sid": sc_id},
                ).fetchall()
                if not sc_shots:
                    continue
                total_dur = sum(float(d or 0.0) for _, d in sc_shots)
                if abs(total_dur - 10.0) > 0.6:
                    cnt = len(sc_shots)
                    per = round(10.0 / cnt, 1)
                    durs = [per] * cnt
                    durs[-1] = round(durs[-1] + round(10.0 - sum(durs), 1), 1)
                    for (sh_id, _), new_dur in zip(sc_shots, durs):
                        bind.execute(
                            sa.text("UPDATE shots SET duration_seconds = :dur WHERE id = :id"),
                            {"dur": new_dur, "id": sh_id},
                        )

        bind.execute(
            sa.text(
                """
                UPDATE scenes
                SET duration_target = 10.0
                WHERE duration_target > 10.0
                """
            )
        )

    if "projects" in tables:
        proj_rows = bind.execute(sa.text("SELECT id, settings FROM projects")).fetchall()
        for pid, raw_settings in proj_rows:
            if not raw_settings:
                continue
            try:
                settings_obj = json.loads(raw_settings) if isinstance(raw_settings, str) else dict(raw_settings)
            except Exception:
                continue
            if not isinstance(settings_obj, dict):
                continue
            changed = False
            tr = settings_obj.get("treatment")
            if isinstance(tr, dict) and tr.get("duration_mode") in ("dynamic", "flat_15s"):
                tr["duration_mode"] = "flat_10s"
                changed = True
            bc = settings_obj.get("blueprint_contract")
            if isinstance(bc, dict):
                sw_cfg = bc.get("screenwriter_config")
                if isinstance(sw_cfg, dict):
                    acts = sw_cfg.get("freytag_act_distribution")
                    if isinstance(acts, list):
                        for act in acts:
                            if isinstance(act, dict) and float(act.get("target_scene_duration_sec") or 0) > 10.0:
                                act["target_scene_duration_sec"] = 10.0
                                changed = True
                    dlg = sw_cfg.get("dialogue_calibration")
                    if isinstance(dlg, dict) and isinstance(dlg.get("max_words_by_duration"), dict):
                        if "15s" in dlg["max_words_by_duration"]:
                            dlg["max_words_by_duration"].pop("15s", None)
                            changed = True
                dm = bc.get("director_matrix_defaults")
                if isinstance(dm, dict) and isinstance(dm.get("shot_split_policy"), dict):
                    ssp = dm["shot_split_policy"]
                    if float(ssp.get("shot_duration_max_sec") or 0) > 5.0 and ssp.get("auto_split_shots", True):
                        ssp["shot_duration_max_sec"] = 5.0
                        changed = True
            if changed:
                bind.execute(
                    sa.text("UPDATE projects SET settings = :settings WHERE id = :id"),
                    {"settings": json.dumps(settings_obj), "id": pid},
                )

    if "production_presets" in tables:
        seed_master_blueprint_presets_sync(bind)


def downgrade() -> None:
    bind = op.get_bind()
    insp = sa.inspect(bind)
    if "scenes" in insp.get_table_names() and bind.dialect.name != "sqlite":
        with op.batch_alter_table("scenes") as batch_op:
            batch_op.alter_column(
                "duration_target",
                existing_type=sa.Float(),
                nullable=False,
                server_default="5.0",
            )
