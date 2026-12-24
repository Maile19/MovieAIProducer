"""Phase 3 regression tests: Master Blueprint v6.1 alignment, 50-scene standard,
6 principal characters, 5 visual states, Step 5 Extras 01-08, pipeline status
consistency, JSON export/import round-trip, and legacy cleanup.
"""

from __future__ import annotations

from datetime import datetime, timezone
from pathlib import Path
import uuid

from fastapi.testclient import TestClient
from sqlalchemy import create_engine
from sqlalchemy.orm import Session

from backend.app.core.config import Settings
from backend.app.domain.blueprint_presets import compute_scaled_act_bounds
from backend.app.domain.catalog import CHARACTER_STATE_CODES, EXTRAS_CODES
from backend.app.domain.screenwriter import get_act_bounds
from backend.app.domain.screenwriter_v61_content import (
    V61_SLUG,
    V61_VERSION,
    build_v61_content,
    validate_blueprint_completeness,
)
from backend.app.infrastructure.database.models.character import CharacterModel, CharacterStateModel
from backend.app.infrastructure.database.models.story import SceneModel


def test_v61_blueprint_registry_and_completeness(client: TestClient, auth_headers: dict[str, str]):
    assert V61_SLUG == "master_screenwriter_blueprint"
    assert V61_VERSION == "6.1.0"
    assert validate_blueprint_completeness(build_v61_content()) == []

    resp = client.get("/api/v1/screenwriter-blueprints", headers=auth_headers)
    assert resp.status_code == 200
    items = resp.json()["data"]
    assert isinstance(items, list)
    assert any(b["slug"] == V61_SLUG and b["is_active"] for b in items)


def test_50_scene_act_partitioning_and_larger_scale_compatibility():
    bounds_50 = compute_scaled_act_bounds(50, [0.25, 0.25, 0.25, 0.25])
    assert bounds_50 == [(1, 12), (13, 25), (26, 38), (39, 50)]
    assert get_act_bounds(50, "4_act") == bounds_50
    counts_50 = [end - start + 1 for start, end in bounds_50]
    assert counts_50 == [12, 13, 13, 12]
    assert sum(counts_50) == 50

    # Larger production scales (50-500 scenes) remain supported
    for total in (100, 200, 450, 500):
        bounds = compute_scaled_act_bounds(total, [0.25, 0.25, 0.25, 0.25])
        assert bounds[0][0] == 1
        assert bounds[-1][1] == total
        assert sum(end - start + 1 for start, end in bounds) == total


def test_six_principal_characters_five_states_extras_pipeline_and_roundtrip(
    client: TestClient,
    auth_headers: dict[str, str],
    settings: Settings,
):
    proj_resp = client.post(
        "/api/v1/projects",
        json={
            "title": f"Blueprint v6.1 50-Scene Prod {uuid.uuid4().hex[:6]}",
            "aspect_ratio": "16:9",
            "target_style_code": "#Style 01",
        },
        headers=auth_headers,
    )
    assert proj_resp.status_code == 201
    project_id = proj_resp.json()["data"]["id"]
    p_uuid = uuid.UUID(project_id)

    # Empty project -> S03, S05, STEP_05 must be not_started (Artifact-First Guard)
    ps_empty = client.get(f"/api/v1/projects/{project_id}/pipeline-status", headers=auth_headers)
    assert ps_empty.status_code == 200
    stages_empty = ps_empty.json()["data"]["stages"]
    steps_empty = ps_empty.json()["data"]["steps"]
    assert stages_empty["S03"]["status"] == "not_started"
    assert stages_empty["S05"]["status"] == "not_started"
    assert steps_empty["STEP_05"]["status"] == "not_started"
    assert steps_empty["STEP_05"]["metrics"]["extras_count"] == 0

    # Seed 50 scenes (12/13/13/12) + 6 principal characters + 1 supporting + 5 visual states each
    bounds_50 = compute_scaled_act_bounds(50, [0.25, 0.25, 0.25, 0.25])
    engine = create_engine(f"sqlite:///{settings.database_path}")
    now = datetime.now(timezone.utc)
    with Session(engine) as session:
        for act_idx, (start_s, end_s) in enumerate(bounds_50, start=1):
            for s_num in range(start_s, end_s + 1):
                session.add(
                    SceneModel(
                        id=uuid.uuid4(),
                        project_id=p_uuid,
                        act_number=act_idx,
                        scene_number=s_num,
                        slugline=f"INT. STAGE {s_num} - NIGHT",
                        narrative_goal=f"Dramatic turn {s_num}",
                        duration_target=5.0,
                        scene_metadata={},
                        created_at=now,
                    )
                )

        roles = [
            "PROTAGONIST",
            "ANTAGONIST",
            "DEUTERAGONIST",
            "MENTOR",
            "ALLY",
            "FOIL",
            "SUPPORTING",
        ]
        for idx, role in enumerate(roles, start=1):
            cid = uuid.uuid4()
            session.add(
                CharacterModel(
                    id=cid,
                    project_id=p_uuid,
                    name=f"Character {idx}",
                    role=role,
                    base_prompt=f"Visual DNA for Character {idx}",
                    dna_seed=1000 + idx,
                    sheet_metadata={},
                    sheet_overrides={},
                    created_at=now,
                )
            )
            for st_num, st_code in enumerate(CHARACTER_STATE_CODES, start=1):
                session.add(
                    CharacterStateModel(
                        id=uuid.uuid4(),
                        character_id=cid,
                        state_code=st_code,
                        state_label=f"State {st_num}",
                        wardrobe=f"Wardrobe state {st_num}",
                        injuries_and_wear=f"Condition state {st_num}",
                        expression_anchor=f"Emotion state {st_num}",
                        image_url=f"/api/v1/assets/previews/char_{idx}_state_{st_num}.png",
                    )
                )
        session.commit()
    engine.dispose()

    # Even with S05 gate approved, STEP_05 cannot be completed without Extras 01-08
    gate_s05 = client.post(
        f"/api/v1/projects/{project_id}/gate-signoff",
        json={"stage": 5, "action": "APPROVE", "notes": "States approved"},
        headers=auth_headers,
    )
    assert gate_s05.status_code == 200
    g_data = gate_s05.json()["data"]
    assert g_data["stages"]["S05"]["status"] == "completed"
    assert g_data["steps"]["STEP_05"]["status"] == "in_progress"
    assert g_data["steps"]["STEP_05"]["metrics"]["extras_count"] == 0

    # Persist Extras 01-08 via API
    extras_payload = [
        {
            "code": code,
            "label": f"Ensemble {i}",
            "crowd_size": f"{5 + i} background performers",
            "cultural_context": "Period-matched attire",
            "spatial_placement": "Secondary background layer",
            "linked_scenes": f"Scenes {i}-{i + 2}",
            "notes": f"Notes for {code}",
        }
        for i, code in enumerate(EXTRAS_CODES, start=1)
    ]
    put_extras = client.put(
        f"/api/v1/projects/{project_id}/bible/extras",
        json={"extras": extras_payload},
        headers=auth_headers,
    )
    assert put_extras.status_code == 200
    assert len(put_extras.json()["data"]["extras"]) == 8

    # Reject invalid extras identifier (e.g., #Extras 09)
    bad_extras = client.put(
        f"/api/v1/projects/{project_id}/bible/extras",
        json={"extras": [{"code": "#Extras 09", "label": "Invalid"}]},
        headers=auth_headers,
    )
    assert bad_extras.status_code == 400

    # Pipeline status now reflects 50 scenes, 7 characters, 35 states, and 8 Extras
    ps_populated = client.get(f"/api/v1/projects/{project_id}/pipeline-status", headers=auth_headers)
    assert ps_populated.status_code == 200
    stages = ps_populated.json()["data"]["stages"]
    steps = ps_populated.json()["data"]["steps"]
    assert stages["S03"]["metrics"]["scenes_count"] == 50
    assert stages["S03"]["status"] == "awaiting_gate"
    assert stages["S04"]["metrics"]["characters_count"] == 7
    assert stages["S05"]["metrics"]["character_states_count"] == 35
    assert stages["S05"]["metrics"]["extras_count"] == 8
    assert steps["STEP_05"]["status"] == "completed"
    assert steps["STEP_05"]["metrics"]["extras_count"] == 8

    # JSON export preserves all 50 scenes, 7 characters, 5 states per character (with image_url), and Extras 01-08
    exp = client.get(f"/api/v1/projects/{project_id}/export", headers=auth_headers)
    assert exp.status_code == 200
    pkg = exp.json()
    assert len(pkg["data"]["scenes"]) == 50
    assert len(pkg["data"]["characters"]) == 7
    for ch in pkg["data"]["characters"]:
        codes = [st["state_code"] for st in ch["states"]]
        assert codes == CHARACTER_STATE_CODES
        assert all(st.get("image_url") for st in ch["states"])
    exported_extras = pkg["bible"]["world_rules"]["extras"]
    assert [e["code"] for e in exported_extras] == EXTRAS_CODES

    # JSON import round-trip into a fresh project preserves scenes, characters, 5 states, and Extras 01-08
    target_proj = client.post(
        "/api/v1/projects",
        json={
            "title": f"Roundtrip Target {uuid.uuid4().hex[:6]}",
            "aspect_ratio": "16:9",
            "target_style_code": "#Style 01",
        },
        headers=auth_headers,
    )
    assert target_proj.status_code == 201
    target_id = target_proj.json()["data"]["id"]

    imp = client.post(
        f"/api/v1/projects/{target_id}/blueprint/import-storyline",
        json={**pkg, "auto_sync_roster": True},
        headers=auth_headers,
    )
    assert imp.status_code == 200
    imp_data = imp.json()["data"]
    assert imp_data["total_scenes"] == 50
    assert imp_data["states_imported"] == 35
    assert imp_data["extras_imported"] == 8

    target_extras = client.get(f"/api/v1/projects/{target_id}/bible/extras", headers=auth_headers)
    assert target_extras.status_code == 200
    assert [e["code"] for e in target_extras.json()["data"]["extras"]] == EXTRAS_CODES

    target_chars = client.get(f"/api/v1/projects/{target_id}/characters", headers=auth_headers)
    assert target_chars.status_code == 200
    assert len(target_chars.json()["data"]) == 7
    for ch in target_chars.json()["data"]:
        assert [st["state_code"] for st in ch["states"]] == CHARACTER_STATE_CODES


def test_legacy_titan_core_stone_removed_from_screenwriter():
    sw_path = Path("/home/ubuntu/MovieAIProducer/backend/app/domain/screenwriter.py")
    assert "titan_core_stone" not in sw_path.read_text(encoding="utf-8")
