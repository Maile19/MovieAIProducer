"""Regression tests for Replace-Existing cleanup, states lore-scrubbing, and characters_present parity."""

from __future__ import annotations

import uuid
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from sqlalchemy import delete, select, text
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine

from backend.app.api.v1 import scenes as scenes_api
from backend.app.api.v1.scenes import (
    BlueprintTreatmentRequest,
    generate_blueprint_treatment,
)
from backend.app.domain.canon_sanitizer import sanitize_imported_character_payload
from backend.app.domain.dramatic_integrity import (
    find_mentioned_roster_characters,
    reconcile_characters_present,
)
from backend.app.domain.screenwriter import parse_structured_slugline
from backend.app.domain.storyline_template import CROSS_CHUNK_LEDGER_KEY, build_slugline
from backend.app.domain.universal_blueprint_optimizer import (
    extract_time_of_day,
    optimize_blueprint_payload,
)
from backend.app.infrastructure.database.base import Base
from backend.app.infrastructure.database.models.character import (
    CharacterModel,
    CharacterStateModel,
)
from backend.app.infrastructure.database.models.character_bank import CharacterBankModel
from backend.app.infrastructure.database.models.flow import (
    FlowImageJobModel,
    SceneRenderBatchModel,
)
from backend.app.infrastructure.database.models.project import ProjectModel
from backend.app.infrastructure.database.models.story import (
    DialogueCalibrationCacheModel,
    SceneModel,
    ShotModel,
)
from backend.app.services.character_bank_sync import resanitize_imported_characters_async


ACTIVE_ROSTER = [
    "Elowen Vane-Sojourner",
    "High-Inquisitor Vaelin",
    "Kiran Vaelen",
    "Borek the Iron-Bound",
    "Master Vaelorin",
]
ACTIVE_PREMISE = (
    "Elowen Vane-Sojourner confronts High-Inquisitor Vaelin inside the Citadel "
    "to protect Kiran Vaelen while Borek the Iron-Bound and Master Vaelorin hold the gate."
)


def test_states_lore_scrubbing_and_eclipse_time_of_day() -> None:
    char_dict = {
        "character_id": "char-vaelorin",
        "imported_from_bank_id": "bank-vaelorin",
        "name": "Master Vaelorin",
        "role": "MENTOR",
        "narrative_summary": "Elder mentor.",
        "voice_dna_profile": "measured whisper",
        "states": [
            {
                "state_code": "#State 04",
                "state_label": "Mourning Kaelen",
                "wardrobe": "Scorched robes from Kaelen's last stand",
                "injuries_and_wear": "Ash burns",
                "expression_anchor": "Haunted gaze",
            }
        ],
    }
    cleaned, removed = sanitize_imported_character_payload(
        char_dict, ACTIVE_ROSTER, active_premise=ACTIVE_PREMISE
    )
    assert "Kaelen" in removed
    st4 = cleaned["states"][0]
    assert "Kaelen" not in st4["state_label"]
    assert "Kaelen" not in st4["wardrobe"]

    # Optimizer also scrubs states and zeroes stale lore_drift_audit on clean payloads
    assert extract_time_of_day("ECLIPSE OF THE CITADEL", "EXT. CITADEL - ECLIPSE") == "ECLIPSE"
    assert build_slugline("EXT. CITADEL - ECLIPSE", "ECLIPSE") == "EXT. CITADEL - ECLIPSE"
    parsed = parse_structured_slugline("EXT. CITADEL - ECLIPSE")
    assert parsed["time_of_day"] == "ECLIPSE"
    assert parsed["location"] == "CITADEL"

    dirty_payload = {
        "project": {"id": "p1", "title": "Citadel", "premise": ACTIVE_PREMISE},
        "lore_drift_audit": {"scrubbed_count": 99, "findings": [{"location": "stale"}]},
        "characters": [
            {
                "character_id": "char-elowen",
                "name": "Elowen Vane-Sojourner",
                "role": "PROTAGONIST",
                "narrative_summary": "Envoy of the Citadel.",
                "voice_dna_profile": "calm soprano",
                "base_visual_prompt": "cloaked envoy",
                "states": [
                    {
                        "state_code": "#State 01",
                        "state_label": "Arrival",
                        "wardrobe": "Travel cloak",
                    }
                ],
            }
        ],
        "scenes": [
            {
                "scene_number": 1,
                "act": 1,
                "title": "EXT. CITADEL - ECLIPSE",
                "location": "EXT. CITADEL - ECLIPSE",
                "beat_goal": "Elowen Vane-Sojourner approaches the gate.",
                "characters_present": ["Elowen Vane-Sojourner"],
            }
        ],
    }
    optimized = optimize_blueprint_payload(
        dirty_payload, variant="canonical_root", strict_certification=True
    )
    assert optimized["scenes"][0]["time_of_day"] == "ECLIPSE"
    assert optimized["lore_drift_audit"] == {
        "scrubbed_count": 0,
        "findings": [],
        "pre_existing_damage": [],
    }


def test_characters_present_reconciles_unambiguous_first_names() -> None:
    scene = {
        "scene_number": 2,
        "beat_goal": "Kiran warns Elowen Vane-Sojourner while Borek bars the iron door.",
        "conflict": "Borek refuses to yield the key to Kiran.",
        "plot_summary": "Kiran and Borek clash at the threshold.",
        "characters_present": ["Elowen Vane-Sojourner"],
    }
    mentioned = find_mentioned_roster_characters(scene, ACTIVE_ROSTER)
    assert "Kiran Vaelen" in mentioned
    assert "Borek the Iron-Bound" in mentioned

    reconciled, missing = reconcile_characters_present(scene, ACTIVE_ROSTER)
    assert reconciled == [
        "Elowen Vane-Sojourner",
        "Kiran Vaelen",
        "Borek the Iron-Bound",
    ]
    assert set(missing) == {"Kiran Vaelen", "Borek the Iron-Bound"}


@pytest.mark.asyncio
async def test_resanitize_scrubs_character_states_in_db() -> None:
    engine = create_async_engine("sqlite+aiosqlite:///:memory:")
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)

    SessionLocal = async_sessionmaker(engine, class_=AsyncSession, expire_on_commit=False)
    async with SessionLocal() as session:
        project_id = uuid.uuid4()
        session.add(
            ProjectModel(
                id=project_id,
                title="Citadel Oath",
                slug="citadel-oath-states",
                settings={"synopsis": ACTIVE_PREMISE},
            )
        )
        bank_id = uuid.uuid4()
        session.add(
            CharacterBankModel(
                id=bank_id,
                name="Master Vaelorin",
                role="MENTOR",
                base_prompt="elder scholar",
                narrative_summary="Elder mentor.",
                voice_dna_profile="measured whisper",
                sheet_metadata={},
            )
        )
        char_id = uuid.uuid4()
        session.add(
            CharacterModel(
                id=char_id,
                project_id=project_id,
                name="Master Vaelorin",
                role="MENTOR",
                base_prompt="elder scholar",
                narrative_summary="Elder mentor.",
                voice_dna_profile="measured whisper",
                imported_from_bank_id=bank_id,
                sheet_metadata={"imported_from_bank": {"bank_id": str(bank_id)}},
            )
        )
        st_id = uuid.uuid4()
        session.add(
            CharacterStateModel(
                id=st_id,
                character_id=char_id,
                state_code="#State 04",
                state_label="Kaelen's Fall",
                wardrobe="Cloak stained during Kaelen's trial",
                injuries_and_wear="Burned wrist",
                expression_anchor="Grim resolve",
            )
        )
        await session.commit()

        report = await resanitize_imported_characters_async(session, project_id)
        assert report["updated_count"] == 1
        assert "Kaelen" in report["updated"][0]["removed_foreign_names"]

        st = (
            await session.execute(select(CharacterStateModel).where(CharacterStateModel.id == st_id))
        ).scalar_one()
        assert "Kaelen" not in st.state_label
        assert "Kaelen" not in st.wardrobe

    await engine.dispose()


@pytest.mark.asyncio
async def test_clear_existing_cascades_shots_and_resets_ledger_atomically() -> None:
    engine = create_async_engine("sqlite+aiosqlite:///:memory:")
    async with engine.begin() as conn:
        await conn.execute(text("PRAGMA foreign_keys=ON;"))
        await conn.run_sync(Base.metadata.create_all)

    SessionLocal = async_sessionmaker(engine, class_=AsyncSession, expire_on_commit=False)
    async with SessionLocal() as session:
        await session.execute(text("PRAGMA foreign_keys=ON;"))
        project_id = uuid.uuid4()
        session.add(
            ProjectModel(
                id=project_id,
                title="Replace Test",
                slug="replace-test",
                settings={
                    CROSS_CHUNK_LEDGER_KEY: {"last_character_states": {"Elowen": {"scene_number": 5, "state": "#State 05"}}},
                    "treatment": {"act_summaries": {"1": "Old act summary"}},
                },
            )
        )
        scene_id = uuid.uuid4()
        session.add(
            SceneModel(
                id=scene_id,
                project_id=project_id,
                act_number=1,
                scene_number=1,
                slugline="EXT. GATE - DAY",
                narrative_goal="Old scene",
            )
        )
        session.add(
            ShotModel(
                id=uuid.uuid4(),
                scene_id=scene_id,
                shot_number=1,
                duration_seconds=4.0,
                camera_code="CAM_01",
                lens_code="LENS_35",
                comp_code="COMP_MS",
                light_code="LIGHT_NAT",
                act_code="ACT_01",
                speed_code="SPD_NORM",
            )
        )
        await session.commit()

        # Simulate atomic clear_existing reset + delete
        proj = (await session.execute(select(ProjectModel).where(ProjectModel.id == project_id))).scalar_one()
        proj.settings.pop(CROSS_CHUNK_LEDGER_KEY, None)
        proj.settings["treatment"]["act_summaries"] = {}
        await session.execute(delete(SceneModel).where(SceneModel.project_id == project_id))
        await session.commit()

        remaining_scenes = (await session.execute(select(SceneModel).where(SceneModel.project_id == project_id))).scalars().all()
        remaining_shots = (await session.execute(select(ShotModel))).scalars().all()
        assert remaining_scenes == []
        assert remaining_shots == []
        assert CROSS_CHUNK_LEDGER_KEY not in proj.settings
        assert proj.settings["treatment"]["act_summaries"] == {}

    await engine.dispose()


@pytest.mark.asyncio
async def test_clear_existing_endpoint_clears_all_scene_dependents_and_resanitizes() -> None:
    engine = create_async_engine("sqlite+aiosqlite:///:memory:")
    async with engine.begin() as conn:
        await conn.execute(text("PRAGMA foreign_keys=ON;"))
        await conn.run_sync(Base.metadata.create_all)

    SessionLocal = async_sessionmaker(engine, class_=AsyncSession, expire_on_commit=False)
    async with SessionLocal() as session:
        await session.execute(text("PRAGMA foreign_keys=ON;"))
        project_id = uuid.uuid4()
        other_project_id = uuid.uuid4()
        session.add_all(
            [
                ProjectModel(
                    id=project_id,
                    title="Replace Test",
                    slug="replace-endpoint-test",
                    settings={
                        CROSS_CHUNK_LEDGER_KEY: {
                            "last_character_states": {
                                "Elowen Vane-Sojourner": {"scene_number": 2, "state": "#State 02"}
                            }
                        },
                        "treatment": {
                            "act_summaries": {"1": "Old act summary"},
                            "plant_and_payoff_map": [{"plant": "old"}],
                            "director_sync": {"old": True},
                            "anti_loop_markers": [1],
                        },
                    },
                ),
                ProjectModel(
                    id=other_project_id,
                    title="Other Project",
                    slug="replace-other-test",
                    settings={},
                ),
            ]
        )
        await session.commit()

        scene_ids = [uuid.uuid4(), uuid.uuid4()]
        for idx, scene_id in enumerate(scene_ids, start=1):
            session.add(
                SceneModel(
                    id=scene_id,
                    project_id=project_id,
                    act_number=1,
                    scene_number=idx,
                    slugline=f"EXT. GATE - DAY",
                    narrative_goal=f"Old scene {idx}",
                )
            )
        other_scene_id = uuid.uuid4()
        session.add(
            SceneModel(
                id=other_scene_id,
                project_id=other_project_id,
                act_number=1,
                scene_number=1,
                slugline="INT. OTHER - NIGHT",
                narrative_goal="Keep me",
            )
        )

        shot_id = uuid.uuid4()
        session.add(
            ShotModel(
                id=shot_id,
                scene_id=scene_ids[0],
                shot_number=1,
                duration_seconds=4.0,
                camera_code="CAM_01",
                lens_code="LENS_35",
                comp_code="COMP_MS",
                light_code="LIGHT_NAT",
                act_code="ACT_01",
                speed_code="SPD_NORM",
            )
        )
        bank_id = uuid.uuid4()
        char_id = uuid.uuid4()
        session.add(
            CharacterBankModel(
                id=bank_id,
                name="Master Vaelorin",
                role="MENTOR",
                base_prompt="elder scholar",
                narrative_summary="Elder mentor.",
                voice_dna_profile="measured whisper",
                sheet_metadata={},
            )
        )
        await session.commit()
        session.add(
            CharacterModel(
                id=char_id,
                project_id=project_id,
                name="Master Vaelorin",
                role="MENTOR",
                base_prompt="elder scholar",
                narrative_summary="Kaelen's deceased master; aids Kaelen and Seraphine.",
                voice_dna_profile="measured whisper",
                imported_from_bank_id=bank_id,
                sheet_metadata={"imported_from_bank": {"bank_id": str(bank_id)}},
            )
        )
        await session.commit()
        state_id = uuid.uuid4()
        session.add(
            CharacterStateModel(
                id=state_id,
                character_id=char_id,
                scene_id=scene_ids[0],
                state_code="#State 04",
                state_label="Mourning Kaelen",
                wardrobe="Ash-stained robes",
                injuries_and_wear="Shield for Kaelen.",
                expression_anchor="Grim resolve",
            )
        )
        flow_job_id = uuid.uuid4()
        other_flow_job_id = uuid.uuid4()
        batch_id = uuid.uuid4()
        session.add_all(
            [
                DialogueCalibrationCacheModel(
                    cache_key="a" * 64,
                    scene_id=scene_ids[0],
                    raw_text_hash="h1",
                    max_seconds=10.0,
                    result_json="{}",
                ),
                DialogueCalibrationCacheModel(
                    cache_key="b" * 64,
                    scene_id=other_scene_id,
                    raw_text_hash="h2",
                    max_seconds=10.0,
                    result_json="{}",
                ),
                FlowImageJobModel(
                    id=flow_job_id,
                    project_id=project_id,
                    scene_id=scene_ids[0],
                    shot_id=shot_id,
                    prompt_scene_id=str(scene_ids[0]),
                    prompt_shot_id=str(shot_id),
                    prompt="old prompt",
                    status="processing",
                ),
                FlowImageJobModel(
                    id=other_flow_job_id,
                    project_id=other_project_id,
                    scene_id=other_scene_id,
                    prompt="other prompt",
                    status="processing",
                ),
                SceneRenderBatchModel(
                    id=batch_id,
                    project_id=project_id,
                    status="running",
                    current_scene_id=scene_ids[0],
                    current_scene_number=1,
                    current_shot_id=shot_id,
                    current_shot_number=1,
                    active_flow_job_id=flow_job_id,
                ),
            ]
        )
        await session.commit()

        project = (
            await session.execute(select(ProjectModel).where(ProjectModel.id == project_id))
        ).scalar_one()
        payload = BlueprintTreatmentRequest(
            total_scenes=12,
            clear_existing=True,
            premise=ACTIVE_PREMISE,
            selected_treatment={
                "title": "Fresh Replace",
                "premise": ACTIVE_PREMISE,
                "acts": [{"act_number": 1, "start_scene": 1, "end_scene": 12}],
            },
            allow_cast_generation=True,
        )
        with (
            patch.object(scenes_api, "_resolve_project", new=AsyncMock(return_value=project)),
            patch.object(
                scenes_api,
                "_resolve_project_context_resilient",
                return_value=(MagicMock(), None),
            ),
            patch.object(
                scenes_api,
                "_resolve_active_blueprint_contract",
                new=AsyncMock(return_value=None),
            ),
        ):
            result = await generate_blueprint_treatment(
                str(project_id), payload, current_user=MagicMock(), session=session
            )
        assert result["data"]["title"] == "Fresh Replace"

        remaining_scenes = (
            await session.execute(
                select(SceneModel).where(SceneModel.project_id == project_id)
            )
        ).scalars().all()
        assert remaining_scenes == []
        remaining_shots = (
            await session.execute(select(ShotModel).where(ShotModel.scene_id.in_(scene_ids)))
        ).scalars().all()
        assert remaining_shots == []
        # Other project's scene + cache + job are untouched (project-scoped clear).
        assert (
            await session.execute(select(SceneModel).where(SceneModel.id == other_scene_id))
        ).scalar_one_or_none() is not None
        assert (
            await session.execute(
                select(DialogueCalibrationCacheModel).where(
                    DialogueCalibrationCacheModel.cache_key == "b" * 64
                )
            )
        ).scalar_one_or_none() is not None

        assert (
            await session.execute(
                select(DialogueCalibrationCacheModel).where(
                    DialogueCalibrationCacheModel.cache_key == "a" * 64
                )
            )
        ).scalar_one_or_none() is None

        flow_job = (
            await session.execute(select(FlowImageJobModel).where(FlowImageJobModel.id == flow_job_id))
        ).scalar_one()
        assert flow_job.scene_id is None
        assert flow_job.shot_id is None
        assert flow_job.prompt_scene_id is None
        assert flow_job.prompt_shot_id is None
        assert flow_job.status == "cancelled"
        other_job = (
            await session.execute(
                select(FlowImageJobModel).where(FlowImageJobModel.id == other_flow_job_id)
            )
        ).scalar_one()
        assert other_job.scene_id == other_scene_id
        assert other_job.status == "processing"

        batch = (
            await session.execute(
                select(SceneRenderBatchModel).where(SceneRenderBatchModel.id == batch_id)
            )
        ).scalar_one()
        assert batch.status == "cancelled"
        assert batch.current_scene_id is None
        assert batch.current_shot_id is None
        assert batch.active_flow_job_id is None

        char = (
            await session.execute(select(CharacterModel).where(CharacterModel.id == char_id))
        ).scalar_one()
        assert "Kaelen" not in char.narrative_summary
        assert "Seraphine" not in char.narrative_summary
        assert "Kaelen" in char.sheet_metadata["imported_from_bank"]["lore_scrubbed"]
        state = (
            await session.execute(select(CharacterStateModel).where(CharacterStateModel.id == state_id))
        ).scalar_one()
        assert state.scene_id is None
        assert "Kaelen" not in state.state_label
        assert "Kaelen" not in state.injuries_and_wear

        await session.refresh(project)
        assert CROSS_CHUNK_LEDGER_KEY not in project.settings
        assert project.settings["treatment"]["act_summaries"] == {}
        assert "plant_and_payoff_map" not in project.settings["treatment"]
        assert "director_sync" not in project.settings["treatment"]
        assert "anti_loop_markers" not in project.settings["treatment"]

    await engine.dispose()


@pytest.mark.asyncio
async def test_clear_existing_failure_mid_transaction_rolls_back_all_clears() -> None:
    engine = create_async_engine("sqlite+aiosqlite:///:memory:")
    async with engine.begin() as conn:
        await conn.execute(text("PRAGMA foreign_keys=ON;"))
        await conn.run_sync(Base.metadata.create_all)

    SessionLocal = async_sessionmaker(engine, class_=AsyncSession, expire_on_commit=False)
    async with SessionLocal() as session:
        await session.execute(text("PRAGMA foreign_keys=ON;"))
        project_id = uuid.uuid4()
        session.add(
            ProjectModel(
                id=project_id,
                title="Rollback Test",
                slug="replace-rollback-test",
                settings={
                    CROSS_CHUNK_LEDGER_KEY: {"last_character_states": {"Elowen": {"scene_number": 1}}},
                    "treatment": {"act_summaries": {"1": "Keep act summary"}},
                },
            )
        )
        scene_id = uuid.uuid4()
        shot_id = uuid.uuid4()
        session.add(
            SceneModel(
                id=scene_id,
                project_id=project_id,
                act_number=1,
                scene_number=1,
                slugline="EXT. GATE - DAY",
                narrative_goal="Keep scene",
            )
        )
        await session.commit()
        session.add(
            ShotModel(
                id=shot_id,
                scene_id=scene_id,
                shot_number=1,
                duration_seconds=4.0,
                camera_code="CAM_01",
                lens_code="LENS_35",
                comp_code="COMP_MS",
                light_code="LIGHT_NAT",
                act_code="ACT_01",
                speed_code="SPD_NORM",
            )
        )
        session.add(
            DialogueCalibrationCacheModel(
                cache_key="c" * 64,
                scene_id=scene_id,
                raw_text_hash="h3",
                max_seconds=10.0,
                result_json="{}",
            )
        )
        await session.commit()

        project = (
            await session.execute(select(ProjectModel).where(ProjectModel.id == project_id))
        ).scalar_one()
        payload = BlueprintTreatmentRequest(
            total_scenes=12,
            clear_existing=True,
            premise=ACTIVE_PREMISE,
            selected_treatment={
                "title": "Should Not Commit",
                "acts": [{"act_number": 1, "start_scene": 1, "end_scene": 12}],
            },
            allow_cast_generation=True,
        )
        with (
            patch.object(scenes_api, "_resolve_project", new=AsyncMock(return_value=project)),
            patch.object(
                scenes_api,
                "_resolve_project_context_resilient",
                return_value=(MagicMock(), None),
            ),
            patch.object(
                scenes_api,
                "_resolve_active_blueprint_contract",
                new=AsyncMock(return_value=None),
            ),
            patch(
                "backend.app.services.character_bank_sync.resanitize_imported_characters_async",
                new=AsyncMock(side_effect=RuntimeError("mid-clear failure")),
            ),
        ):
            with pytest.raises(RuntimeError, match="mid-clear failure"):
                await generate_blueprint_treatment(
                    str(project_id), payload, current_user=MagicMock(), session=session
                )
        await session.rollback()

        assert (
            await session.execute(select(SceneModel).where(SceneModel.id == scene_id))
        ).scalar_one_or_none() is not None
        assert (
            await session.execute(select(ShotModel).where(ShotModel.id == shot_id))
        ).scalar_one_or_none() is not None
        assert (
            await session.execute(
                select(DialogueCalibrationCacheModel).where(
                    DialogueCalibrationCacheModel.cache_key == "c" * 64
                )
            )
        ).scalar_one_or_none() is not None
        reloaded = (
            await session.execute(select(ProjectModel).where(ProjectModel.id == project_id))
        ).scalar_one()
        assert CROSS_CHUNK_LEDGER_KEY in reloaded.settings
        assert reloaded.settings["treatment"]["act_summaries"] == {"1": "Keep act summary"}
        assert "title" not in reloaded.settings["treatment"]

    await engine.dispose()


def test_state_labels_survive_scrubbing_and_audit_reports_foreign_and_damage() -> None:
    labels = [
        "Ordinary Courier",
        "Exhausted Refugee",
        "Midpoint Survivor",
        "Fractured Fugitive",
        "Awakened Vessel",
        "Diplomatic Heir",
        "Calculating Usurper",
        "Ruthless Tyrant",
        "Paranoid Monument",
        "Fallen Baseline",
        "Normal Baseline",
        "Early Fatigue & Wear",
        "Crisis / Battle Damaged",
        "Severe Psychological Fracture",
        "Climax / Metamorphosis",
    ]
    char_dict = {
        "character_id": "char-kiran",
        "imported_from_bank_id": "bank-kiran",
        "name": "Kiran Vaelen",
        "role": "SUPPORTING",
        "narrative_summary": "Kaelen's deceased master and shield-bearer.",
        "voice_dna_profile": "measured baritone",
        "states": [
            {
                "state_code": f"#State {idx:02d}",
                "state_label": label,
                "wardrobe": "Travel cloak",
                "injuries_and_wear": "None",
                "expression_anchor": "Stoic",
            }
            for idx, label in enumerate(labels, start=1)
        ],
    }
    cleaned, removed = sanitize_imported_character_payload(
        char_dict, ACTIVE_ROSTER, active_premise=ACTIVE_PREMISE
    )
    assert "Kaelen" in removed
    assert cleaned["narrative_summary"].startswith("A deceased master")
    assert [st["state_label"] for st in cleaned["states"]] == labels

    assert extract_time_of_day(
        "INT. DRILL SHAFT - WHITEOUT (COLD OPEN)",
        "INT. DRILL SHAFT - WHITEOUT (COLD OPEN)",
    ) == "WHITEOUT"
    assert build_slugline(
        "INT. DRILL SHAFT - WHITEOUT (COLD OPEN)", "WHITEOUT"
    ) == "INT. DRILL SHAFT - WHITEOUT (COLD OPEN)"
    assert parse_structured_slugline("INT. DRILL SHAFT - WHITEOUT")["time_of_day"] == "WHITEOUT"

    optimizer_payload = {
        "project": {"id": "p1", "title": "Citadel", "premise": ACTIVE_PREMISE},
        "characters": [
            {
                "character_id": "char-vaelorin",
                "name": "Master Vaelorin",
                "role": "MENTOR",
                "narrative_summary": "Kaelen's deceased master.",
                "voice_dna_profile": "measured whisper",
                "base_visual_prompt": "elder scholar",
                "states": [
                    {
                        "state_code": "#State 01",
                        "state_label": "Ordinary an outsider",
                        "wardrobe": "Coat",
                    },
                    {
                        "state_code": "#State 02",
                        "state_label": "Mourning Kaelen",
                        "wardrobe": "Scorched robes from Kaelen's last stand",
                    },
                ],
            }
        ],
        "scenes": [
            {
                "scene_number": 1,
                "act": 1,
                "title": "INT. DRILL SHAFT - WHITEOUT (COLD OPEN)",
                "location": "INT. DRILL SHAFT - WHITEOUT (COLD OPEN)",
                "beat_goal": "Master Vaelorin holds the gate.",
                "characters_present": ["Master Vaelorin"],
            }
        ],
    }
    optimized = optimize_blueprint_payload(
        optimizer_payload, variant="canonical_root", strict_certification=True
    )
    assert optimized["scenes"][0]["time_of_day"] == "WHITEOUT"
    opt_states = optimized["characters"][0]["states"]
    assert "Kaelen" not in opt_states[1]["state_label"]
    assert "Kaelen" not in opt_states[1]["wardrobe"]
    audit = optimized["lore_drift_audit"]
    assert any(
        f.get("location", "").endswith(".states[1].state_label")
        for f in audit["findings"]
    )
    assert any(
        d.get("location", "").endswith(".states[0].state_label")
        and d.get("issue") == "scrub_placeholder_in_state_label"
        for d in audit["pre_existing_damage"]
    )
    # Audit must never read false-clean while pre-existing placeholder
    # damage is present anywhere in states (observed: scrubbed_count 0
    # with 25 corrupted labels across 5 characters).
    assert audit["scrubbed_count"] >= 1
    assert audit["scrubbed_count"] == len(audit["findings"]) + len(
        audit.get("pre_existing_damage") or []
    )


def test_optimizer_audit_counts_damage_casing_and_preset_time_correction() -> None:
    """Corrupted 25-state roster: audit non-zero, summary re-cased,
    preset DAY corrected from WHITEOUT/ECLIPSE slug + director_sync."""
    damaged_labels = [
        "Normal an outsider",
        "Early an outsider & an outsider",
        "Crisis / an outsider an outsider",
        "Severe an outsider an outsider",
        "Climax / an outsider",
    ]
    character = {
        "character_id": "char-vaelorin",
        "name": "Master Vaelorin",
        "role": "MENTOR",
        "narrative_summary": (
            "a deceased master who sacrificed himself during the temple massacre."
        ),
        "voice_dna_profile": "measured whisper",
        "base_visual_prompt": "elder scholar",
        "states": [
            {
                "state_code": f"#State 0{idx + 1}",
                "state_label": label,
                "wardrobe": "Coat",
                "physical_damage": (
                    "Lifeless form acting as a shield for Kaelen."
                    if idx == 3
                    else "None"
                ),
                "emotional_anchor": "Grim",
                "injuries_and_wear": "Burns",
                "expression_anchor": "Steady",
            }
            for idx, label in enumerate(damaged_labels)
        ],
    }
    payload = {
        "project": {"id": "p1", "title": "Citadel", "premise": ACTIVE_PREMISE},
        "characters": [character],
        "scenes": [
            {
                "scene_number": 3,
                "act": 1,
                "title": "INT. DRILL SHAFT - WHITEOUT (COLD OPEN)",
                "location": "INT. DRILL SHAFT - WHITEOUT (COLD OPEN)",
                "time_of_day": "DAY",
                "beat_goal": "Master Vaelorin holds the gate.",
                "characters_present": ["Master Vaelorin"],
            },
            {
                "scene_number": 1,
                "act": 1,
                "title": "INT. FLOODED DRILL SHAFT",
                "location": "INT. FLOODED DRILL SHAFT",
                "time_of_day": "DAY",
                "beat_goal": "Cold open under eclipse.",
                "characters_present": ["Master Vaelorin"],
            },
            {
                "scene_number": 4,
                "act": 1,
                "title": "EXT. RECLAIMED COAST - DAY (ACT I: ORDINARY WORLD BEGINS)",
                "location": "EXT. RECLAIMED COAST - DAY (ACT I: ORDINARY WORLD BEGINS)",
                "time_of_day": "DAY",
                "beat_goal": "Arrival.",
                "characters_present": ["Master Vaelorin"],
            },
        ],
        "director_sync": [
            {
                "scene_number": 1,
                "spatial_anchor": "INT. FLOODED DRILL SHAFT - ECLIPSE (COLD OPEN)",
            },
            {
                "scene_number": 3,
                "spatial_anchor": "INT. DRILL SHAFT - WHITEOUT (COLD OPEN)",
            },
        ],
    }
    optimized = optimize_blueprint_payload(
        payload, variant="canonical_root", strict_certification=True
    )
    audit = optimized["lore_drift_audit"]
    assert audit["scrubbed_count"] > 0
    assert audit["scrubbed_count"] == len(audit["findings"]) + len(
        audit.get("pre_existing_damage") or []
    )
    assert len(audit["pre_existing_damage"]) >= 5
    # Foreign name in the physical_damage alias is scrubbed + reported.
    assert "Kaelen" not in optimized["characters"][0]["states"][3]["physical_damage"]
    assert any(
        f.get("location", "").endswith(".states[3].physical_damage")
        for f in audit["findings"]
    )
    # Lowercase summary start is re-cased even without a foreign name.
    assert optimized["characters"][0]["narrative_summary"].startswith("A deceased")
    # Preset DAY must yield to an explicit slug/director_sync token, but a
    # genuine DAY slug stays DAY.
    tod_by_scene = {s["scene_number"]: s["time_of_day"] for s in optimized["scenes"]}
    assert tod_by_scene[3] == "WHITEOUT"
    assert tod_by_scene[1] == "ECLIPSE"
    assert tod_by_scene[4] == "DAY"
