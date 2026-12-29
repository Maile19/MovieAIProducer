"""Regression tests for Imported Character Bank Lock & Cross-Universe Lore-Drift Guard."""

from __future__ import annotations

import uuid
import pytest
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine

from backend.app.domain.canon_sanitizer import (
    extract_foreign_character_references,
    sanitize_imported_character_payload,
    scrub_foreign_lore_text,
)
from backend.app.domain.screenwriter import PolyaScreenwriterEngine
from backend.app.domain.universal_blueprint_optimizer import optimize_blueprint_payload
from backend.app.infrastructure.database.base import Base
from backend.app.infrastructure.database.models.character import CharacterModel
from backend.app.infrastructure.database.models.character_bank import CharacterBankModel
from backend.app.infrastructure.database.models.project import ProjectModel
from backend.app.services.character_bank_sync import (
    clone_bank_character_to_project_async,
    resanitize_imported_characters_async,
)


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


def test_extract_and_scrub_foreign_lore_preserves_active_roster() -> None:
    borek_summary = "Sworn shield-bearer who once guarded Kaelen and Seraphine through the northern passes."
    vaelorin_summary = "Grieving mentor haunted by Kaelen's deceased master and the ash spire."

    assert extract_foreign_character_references(
        borek_summary, ACTIVE_ROSTER, active_premise=ACTIVE_PREMISE
    ) == ["Kaelen", "Seraphine"]
    assert extract_foreign_character_references(
        vaelorin_summary, ACTIVE_ROSTER, active_premise=ACTIVE_PREMISE
    ) == ["Kaelen"]

    cleaned_borek, removed_borek = scrub_foreign_lore_text(
        borek_summary, ACTIVE_ROSTER, active_premise=ACTIVE_PREMISE
    )
    assert removed_borek == ["Kaelen", "Seraphine"]
    assert "Kaelen" not in cleaned_borek
    assert "Seraphine" not in cleaned_borek
    assert "Sworn shield-bearer" in cleaned_borek

    cleaned_vaelorin, removed_vaelorin = scrub_foreign_lore_text(
        vaelorin_summary, ACTIVE_ROSTER, active_premise=ACTIVE_PREMISE
    )
    assert removed_vaelorin == ["Kaelen"]
    assert "Kaelen" not in cleaned_vaelorin
    assert "a deceased master" in cleaned_vaelorin

    # Active roster names must never be flagged as foreign
    clean_active = "Elowen Vane-Sojourner warns Kiran Vaelen about High-Inquisitor Vaelin."
    assert extract_foreign_character_references(
        clean_active, ACTIVE_ROSTER, active_premise=ACTIVE_PREMISE
    ) == []


def test_prompt_cast_context_emits_locked_imported_roster_and_scrubs_summary() -> None:
    chars = [
        {
            "character_id": "11111111-1111-1111-1111-111111111111",
            "imported_from_bank_id": "99999999-9999-9999-9999-999999999999",
            "name": "Borek the Iron-Bound",
            "role": "SUPPORTING",
            "dialogue_mode": "VERBAL_ALLOWED",
            "narrative_summary": "Sworn warrior who betrayed Kaelen and Seraphine in the old war.",
            "voice_dna_profile": "gravelly stoic baritone, clipped sentences",
            "states": [],
        },
        {
            "character_id": "22222222-2222-2222-2222-222222222222",
            "imported_from_bank_id": "88888888-8888-8888-8888-888888888888",
            "name": "Elowen Vane-Sojourner",
            "role": "PROTAGONIST",
            "dialogue_mode": "VERBAL_ALLOWED",
            "narrative_summary": "Reluctant envoy entering the Citadel.",
            "voice_dna_profile": "measured alto, precise diction",
            "states": [],
        },
    ]
    cast_str, names = PolyaScreenwriterEngine._format_cast_continuity_context(
        project_context={"synopsis": ACTIVE_PREMISE, "title": "Citadel Oath"},
        characters=chars,
        act_number=1,
        total_acts=4,
    )
    assert names == ["Borek the Iron-Bound", "Elowen Vane-Sojourner"]
    assert "LOCKED IMPORTED CHARACTER ROSTER (HARD SOURCE OF TRUTH):" in cast_str
    assert "character_id=11111111-1111-1111-1111-111111111111" in cast_str
    assert "source=CHARACTER_BANK" in cast_str
    assert "ROSTER GROUNDING RULES:" in cast_str
    assert "Kaelen" not in cast_str
    assert "Seraphine" not in cast_str
    assert "gravelly stoic baritone" in cast_str


def test_optimizer_lore_drift_guard_scrubs_and_preserves_strict_certification() -> None:
    payload = {
        "project": {
            "id": "proj-1",
            "title": "Citadel Oath",
            "premise": ACTIVE_PREMISE,
        },
        "characters": [
            {
                "character_id": "char-borek",
                "name": "Borek the Iron-Bound",
                "role": "SUPPORTING",
                "narrative_summary": "Once served Kaelen and Seraphine before the siege.",
                "voice_dna_profile": "non-verbal growls only",
                "base_visual_prompt": "armored veteran",
            },
            {
                "character_id": "char-elowen",
                "name": "Elowen Vane-Sojourner",
                "role": "PROTAGONIST",
                "narrative_summary": "Envoy of the Citadel.",
                "voice_dna_profile": "calm soprano",
                "base_visual_prompt": "cloaked envoy",
            },
        ],
        "scenes": [
            {
                "scene_number": 1,
                "act": 1,
                "title": "EXT. CITADEL GATE - NIGHT",
                "location": "EXT. CITADEL GATE - NIGHT",
                "beat_goal": "Advance the turn: Borek the Iron-Bound recalls Kaelen's oath at the gate.",
                "plot_summary": "Elowen Vane-Sojourner meets Borek the Iron-Bound while avoiding Kaelen and Seraphine.",
                "conflict": "Borek the Iron-Bound hides Kaelen's seal from Elowen Vane-Sojourner.",
                "characters_present": ["Elowen Vane-Sojourner"],
            }
        ],
    }

    optimized = optimize_blueprint_payload(
        payload, variant="canonical_root", strict_certification=True
    )

    chars_by_name = {c["name"]: c for c in optimized["characters"]}
    assert chars_by_name["Borek the Iron-Bound"]["character_id"] == "char-borek"
    assert chars_by_name["Borek the Iron-Bound"]["dialogue_mode"] == "NON_VERBAL_ONLY"
    assert "Kaelen" not in chars_by_name["Borek the Iron-Bound"]["narrative_summary"]
    assert "Seraphine" not in chars_by_name["Borek the Iron-Bound"]["narrative_summary"]

    sc1 = optimized["scenes"][0]
    for field in ("beat_goal", "plot_summary", "conflict"):
        assert "Kaelen" not in sc1[field]
        assert "Seraphine" not in sc1[field]

    assert optimized["lore_drift_audit"]["scrubbed_count"] >= 4
    # STRICT_PIPELINE_CERTIFICATION must not be fabricated as certified
    if "export_status" in optimized:
        assert optimized["export_status"]["certified"] is False


@pytest.mark.asyncio
async def test_bank_import_and_resanitize_preserve_ids_and_voice_dna() -> None:
    engine = create_async_engine("sqlite+aiosqlite:///:memory:")
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)

    SessionLocal = async_sessionmaker(engine, class_=AsyncSession, expire_on_commit=False)
    async with SessionLocal() as session:
        project_id = uuid.uuid4()
        project = ProjectModel(
            id=project_id,
            title="Citadel Oath",
            slug="citadel-oath",
            settings={"synopsis": ACTIVE_PREMISE},
        )
        session.add(project)

        existing_elowen = CharacterModel(
            id=uuid.uuid4(),
            project_id=project_id,
            name="Elowen Vane-Sojourner",
            role="PROTAGONIST",
            base_prompt="envoy portrait",
            narrative_summary="Envoy of the Citadel.",
            voice_dna_profile="calm soprano",
        )
        session.add(existing_elowen)

        bank_id = uuid.uuid4()
        bank_entry = CharacterBankModel(
            id=bank_id,
            name="Master Vaelorin",
            role="MENTOR",
            base_prompt="elder scholar",
            narrative_summary="Mentor haunted by Kaelen's deceased master.",
            voice_dna_profile="measured whisper, archaic cadence",
            sheet_metadata={},
        )
        session.add(bank_entry)
        await session.commit()

        # 1. Import from bank scrubs foreign lore at clone time
        cloned, _ = await clone_bank_character_to_project_async(
            session,
            bank_char=bank_entry,
            target_project_id=project_id,
        )
        assert cloned.imported_from_bank_id == bank_id
        assert cloned.voice_dna_profile == "measured whisper, archaic cadence"
        assert "Kaelen" not in (cloned.narrative_summary or "")
        assert "a deceased master" in (cloned.narrative_summary or "")

        # 2. Simulate a pre-existing imported character with stale cross-universe lore
        stale_id = uuid.uuid4()
        stale_char = CharacterModel(
            id=stale_id,
            project_id=project_id,
            name="Borek the Iron-Bound",
            role="SUPPORTING",
            base_prompt="armored guard",
            narrative_summary="Sworn protector of Kaelen and Seraphine.",
            voice_dna_profile="non-verbal grunts only",
            imported_from_bank_id=bank_id,
            sheet_metadata={"imported_from_bank": {"bank_id": str(bank_id)}},
        )
        session.add(stale_char)
        await session.commit()

        report = await resanitize_imported_characters_async(session, project_id)
        assert report["checked_count"] == 2
        assert report["updated_count"] == 1
        assert report["updated"][0]["character_id"] == str(stale_id)

        await session.refresh(stale_char)
        assert stale_char.id == stale_id
        assert stale_char.imported_from_bank_id == bank_id
        assert stale_char.voice_dna_profile == "non-verbal grunts only"
        assert "Kaelen" not in (stale_char.narrative_summary or "")
        assert "Seraphine" not in (stale_char.narrative_summary or "")

    await engine.dispose()


@pytest.mark.asyncio
async def test_bank_clone_preserves_structured_state_labels_and_capitalizes_summary() -> None:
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
                slug="citadel-oath-clone-states",
                settings={"synopsis": ACTIVE_PREMISE},
            )
        )
        bank_id = uuid.uuid4()
        labels = [
            "Ordinary Courier",
            "Early Fatigue & Wear",
            "Crisis / Battle Damaged",
            "Kaelen's Fall",
        ]
        bank_entry = CharacterBankModel(
            id=bank_id,
            name="Master Vaelorin",
            role="MENTOR",
            base_prompt="elder scholar",
            narrative_summary="Kaelen's deceased master.",
            voice_dna_profile="measured whisper",
            states_snapshot=[
                {
                    "state_code": f"#State {idx:02d}",
                    "state_label": label,
                    "wardrobe": "Weathered robes",
                    "injuries_and_wear": "None",
                    "expression_anchor": "Steady",
                }
                for idx, label in enumerate(labels, start=1)
            ],
            sheet_metadata={},
        )
        session.add(bank_entry)
        await session.commit()

        cloned, states = await clone_bank_character_to_project_async(
            session,
            bank_char=bank_entry,
            target_project_id=project_id,
            include_states=True,
        )
        assert cloned.narrative_summary == "A deceased master."
        by_code = {st.state_code: st.state_label for st in states}
        assert by_code["#State 01"] == "Ordinary Courier"
        assert by_code["#State 02"] == "Early Fatigue & Wear"
        assert by_code["#State 03"] == "Crisis / Battle Damaged"
        assert "Kaelen" not in by_code["#State 04"]
        assert "Kaelen" in cloned.sheet_metadata["imported_from_bank"]["lore_scrubbed"]
        assert cloned.sheet_metadata["imported_from_bank"]["original_narrative_summary"] == (
            "Kaelen's deceased master."
        )

    await engine.dispose()


@pytest.mark.asyncio
async def test_resanitize_recases_summary_and_scrubs_damage_aliases() -> None:
    """DB rows using physical_damage/emotional_anchor aliases (blueprint
    shape) must be scrubbed from summaries learned foreign names, and a
    lowercase summary start left by a prior scrub must be re-cased."""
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
                slug="citadel-oath-recase",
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
                narrative_summary=(
                    "a deceased master who sacrificed himself during the temple massacre."
                ),
                voice_dna_profile="measured whisper",
                imported_from_bank_id=bank_id,
                sheet_metadata={"imported_from_bank": {"bank_id": str(bank_id)}},
            )
        )
        await session.commit()

        report = await resanitize_imported_characters_async(session, project_id)
        assert report["updated_count"] == 1
        refreshed = (
            await session.execute(
                select(CharacterModel).where(CharacterModel.id == char_id)
            )
        ).scalar_one()
        assert refreshed.narrative_summary.startswith("A deceased master")

    await engine.dispose()


def test_world_org_unit_location_terms_not_scrubbed_and_foreign_names_still_caught() -> None:
    prose = (
        "Pilot assigned to Seraph-9 under Directorate command at Flight Academy in Shinjuku "
        "after Kaelen betrayed the squadron."
    )
    found = extract_foreign_character_references(prose, ["Akira Vance"], active_premise="")
    assert found == ["Kaelen"]

    cleaned, removed = scrub_foreign_lore_text(prose, ["Akira Vance"], active_premise="")
    assert removed == ["Kaelen"]
    assert "Seraph-9" in cleaned
    assert "Directorate" in cleaned
    assert "Flight Academy" in cleaned
    assert "Shinjuku" in cleaned
    assert "Kaelen" not in cleaned


def test_optimizer_uniform_scoping_plant_map_and_idempotency() -> None:
    payload = {
        "project": {
            "id": "p-mecha",
            "title": "Zero Hour",
            "synopsis": "A pilot defends Shinjuku in Seraph-9 for the Directorate.",
        },
        "characters": [
            {
                "character_id": "char-akira",
                "imported_from_bank_id": "bank-akira",
                "name": "Akira Vance",
                "role": "PROTAGONIST",
                "narrative_summary": "Cadet from Flight Academy piloting Seraph-9 in Shinjuku alongside Kaelen.",
                "voice_dna_profile": "calm alto",
                "base_visual_prompt": "flight suit pilot",
                "states": [
                    {
                        "state_code": "#State 01",
                        "state_label": "Normal Baseline",
                        "wardrobe": "Directorate Flight Academy jacket with Seraph-9 patch and Kaelen's dogtag.",
                    }
                ],
            }
        ],
        "scenes": [
            {
                "scene_number": 1,
                "act": 1,
                "title": "EXT. SHINJUKU SKYLINE - NIGHT",
                "location": "EXT. SHINJUKU SKYLINE - NIGHT",
                "time_of_day": "NIGHT",
                "beat_goal": "Akira Vance launches Seraph-9 from Directorate hangar while avoiding Kaelen.",
                "characters_present": ["Akira Vance"],
            }
        ],
        "director_sync": [
            {
                "scene_number": 1,
                "spatial_anchor": "EXT. SHINJUKU SKYLINE - NIGHT — 2.0x anamorphic",
                "exposition_budget": "Focus on Seraph-9 launch and Kaelen's warning.",
                "lighting_key": "HIGH_KEY_DAYLIGHT",
            }
        ],
        "plant_and_payoff_map": [
            {
                "plant": "Seraph-9 core override key handed over at Shinjuku Flight Academy by Kaelen.",
                "payoff": "Akira Vance triggers Seraph-9 override over Directorate airspace.",
                "payoff_scene": 1,
            }
        ],
    }

    first = optimize_blueprint_payload(payload, variant="canonical_root", strict_certification=True)
    ch = first["characters"][0]
    assert "Seraph-9" in ch["narrative_summary"]
    assert "Flight Academy" in ch["narrative_summary"]
    assert "Shinjuku" in ch["narrative_summary"]
    assert "Kaelen" not in ch["narrative_summary"]
    assert "Directorate" in ch["states"][0]["wardrobe"]
    assert "Seraph-9" in ch["states"][0]["wardrobe"]
    assert "Kaelen" not in ch["states"][0]["wardrobe"]
    assert "Seraph-9" in first["scenes"][0]["beat_goal"]
    assert "Kaelen" not in first["scenes"][0]["beat_goal"]
    assert "Seraph-9" in first["director_sync"][0]["exposition_budget"]
    assert "Kaelen" not in first["director_sync"][0]["exposition_budget"]
    assert "Seraph-9" in first["plant_and_payoff_map"][0]["plant"]
    assert "Shinjuku" in first["plant_and_payoff_map"][0]["plant"]
    assert "Kaelen" not in first["plant_and_payoff_map"][0]["plant"]

    assert first["director_sync"][0]["lighting_key"] == "LOW_KEY_CHIAROSCURO"

    second = optimize_blueprint_payload(first, variant="canonical_root", strict_certification=True)
    assert second["lore_drift_audit"]["findings"] == []


def test_lore_drift_audit_detects_pre_existing_leaks_across_all_surfaces() -> None:
    payload = {
        "project": {"id": "p-leak", "title": "Leak Audit", "premise": "Akira Vance defends Shinjuku."},
        "characters": [
            {
                "character_id": "char-akira",
                "name": "Akira Vance",
                "role": "PROTAGONIST",
                "narrative_summary": "Pilot of an outsider-9 stationed in Shinjuku.",
                "voice_dna_profile": "calm alto",
                "base_visual_prompt": "pilot",
                "states": [
                    {
                        "state_code": "#State 01",
                        "state_label": "Normal Baseline",
                        "wardrobe": "Jacket issued by an outsider.",
                    }
                ],
            }
        ],
        "scenes": [
            {
                "scene_number": 1,
                "act": 1,
                "title": "EXT. SHINJUKU - DAY",
                "location": "EXT. SHINJUKU - DAY",
                "time_of_day": "DAY",
                "beat_goal": "Akira Vance meets an outsider at the gate.",
                "characters_present": ["Akira Vance"],
            }
        ],
        "director_sync": [
            {
                "scene_number": 1,
                "spatial_anchor": "EXT. SHINJUKU - DAY",
                "exposition_budget": "Note an outsider-9 badge.",
                "lighting_key": "HIGH_KEY_DAYLIGHT",
            }
        ],
        "plant_and_payoff_map": [
            {
                "plant": "An outsider-9 beacon in locker.",
                "payoff": "Beacon activates.",
                "payoff_scene": 1,
            }
        ],
    }

    optimized = optimize_blueprint_payload(payload, variant="canonical_root", strict_certification=True)
    audit = optimized["lore_drift_audit"]
    leaks = {entry["location"] for entry in audit.get("pre_existing_damage") or []}
    assert "character:Akira Vance.narrative_summary" in leaks
    assert "character:Akira Vance.states[0].wardrobe" in leaks
    assert "scene:1.beat_goal" in leaks
    assert "director_sync:1.exposition_budget" in leaks
    assert "plant_and_payoff_map[0].plant" in leaks
    assert audit["scrubbed_count"] == len(audit["findings"]) + len(audit["pre_existing_damage"])
    assert optimized["director_sync"][0]["lighting_key"] == "HIGH_KEY_DAYLIGHT"


def test_contractions_never_split_into_foreign_names() -> None:
    prose = (
        'Akira says, "Don\'t launch Seraph-9, Won\'t hold, Can\'t reach Shinjuku, '
        'Didn\'t clear Directorate, It\'s too late, Let\'s move" while Kaelen watches.'
    )
    assert extract_foreign_character_references(prose, ["Akira Vance"], active_premise="Shinjuku") == ["Kaelen"]
    cleaned, removed = scrub_foreign_lore_text(prose, ["Akira Vance"], active_premise="Shinjuku")
    assert removed == ["Kaelen"]
    for contraction in ("Don't", "Won't", "Can't", "Didn't", "It's", "Let's"):
        assert contraction in cleaned
    assert "outsider't" not in cleaned


def test_lore_allowlist_parity_across_plot_summary_payoff_and_audit_leaks() -> None:
    payload = {
        "project": {"id": "p-parity", "title": "Parity"},
        "bible": {
            "world_rules": {
                "factions": {"Directorate": "Orbital command"},
                "locations": {"Shinjuku": "Neon sector"},
                "units": ["Seraph-9", "Flight Academy"],
            }
        },
        "characters": [
            {
                "character_id": "char-akira",
                "name": "Akira Vance",
                "role": "PROTAGONIST",
                "narrative_summary": "Pilot in Shinjuku.",
                "voice_dna_profile": "calm alto",
                "base_visual_prompt": "pilot",
                "states": [],
            }
        ],
        "scenes": [
            {
                "scene_number": 1,
                "act": 1,
                "title": "EXT. SHINJUKU - NIGHT",
                "location": "EXT. SHINJUKU - NIGHT",
                "time_of_day": "NIGHT",
                "beat_goal": "Akira Vance launches Seraph-9.",
                "plot_summary": (
                    "Akira Vance defends Shinjuku in Seraph-9 for Directorate Flight Academy, "
                    "not Kaelen, while an outsider-9 signal echoes."
                ),
                "characters_present": ["Akira Vance"],
            }
        ],
        "plant_and_payoff_map": [
            {
                "plant": "Seraph-9 key hidden at Flight Academy.",
                "payoff": "Akira Vance activates Seraph-9 over Shinjuku for Directorate Flight Academy against Kaelen.",
                "payoff_scene": 1,
            }
        ],
    }

    optimized = optimize_blueprint_payload(payload, variant="canonical_root", strict_certification=True)
    plot_summary = optimized["scenes"][0]["plot_summary"]
    payoff = optimized["plant_and_payoff_map"][0]["payoff"]
    for term in ("Shinjuku", "Seraph-9", "Directorate", "Flight Academy"):
        assert term in plot_summary
        assert term in payoff
    assert "Kaelen" not in plot_summary
    assert "Kaelen" not in payoff

    audit = optimized["lore_drift_audit"]
    leaks = {entry["location"] for entry in audit.get("pre_existing_damage") or []}
    assert "scene:1.plot_summary" in leaks
    assert audit["scrubbed_count"] == len(audit["findings"]) + len(audit["pre_existing_damage"])


def test_preposition_and_attributive_lore_preservation_and_audit_reconciliation() -> None:
    assert extract_foreign_character_references(
        "A botched Shinjuku vault heist left her vanished after Shinjuku with the clearest memory of Shinjuku.",
        ["Nao Shimizu"],
    ) == []
    assert extract_foreign_character_references(
        "Vanished after Kaelen betrayed the squadron and became protector of Kaelen.",
        ["Nao Shimizu"],
    ) == ["Kaelen"]

    payload = {
        "project": {"id": "p-shinjuku", "title": "Neon Rain"},
        "characters": [
            {
                "character_id": "char-nao",
                "name": "Nao Shimizu",
                "role": "PROTAGONIST",
                "narrative_summary": "Courier who survived the fall in Shinjuku.",
                "voice_dna_profile": "calm alto",
                "base_visual_prompt": "courier",
                "states": [],
            }
        ],
        "scenes": [
            {
                "scene_number": 4,
                "act": 1,
                "title": "INT. SAFEHOUSE - NIGHT",
                "location": "INT. SAFEHOUSE - NIGHT",
                "time_of_day": "NIGHT",
                "beat_goal": "Nao Shimizu reviews the blueprint.",
                "plot_summary": "After the botched Shinjuku vault heist, Nao Shimizu hides the drive.",
                "characters_present": ["Nao Shimizu"],
            },
            {
                "scene_number": 11,
                "act": 2,
                "title": "EXT. HARBOR - NIGHT",
                "location": "EXT. HARBOR - NIGHT",
                "time_of_day": "NIGHT",
                "beat_goal": "Nao Shimizu tracks the contact.",
                "plot_summary": "Her partner vanished after Shinjuku without a trace.",
                "characters_present": ["Nao Shimizu"],
            },
            {
                "scene_number": 25,
                "act": 3,
                "title": "INT. ARCHIVE - NIGHT",
                "location": "INT. ARCHIVE - NIGHT",
                "time_of_day": "NIGHT",
                "beat_goal": "Nao Shimizu recovers the log.",
                "plot_summary": "She replays her clearest memory of Shinjuku.",
                "characters_present": ["Nao Shimizu"],
            },
        ],
        "plant_and_payoff_map": [
            {
                "plant": "Encrypted keycard from Shinjuku.",
                "payoff": "Keycard unlocks the vault.",
                "payoff_scene": 25,
            }
        ],
    }

    optimized = optimize_blueprint_payload(payload, variant="canonical_root", strict_certification=True)
    for sc in optimized["scenes"]:
        assert "Shinjuku" in sc["plot_summary"]
        assert "an outsider" not in sc["plot_summary"]
    audit = optimized["lore_drift_audit"]
    assert audit["findings"] == []
    assert audit["pre_existing_damage"] == []
    assert audit["scrubbed_count"] == 0
