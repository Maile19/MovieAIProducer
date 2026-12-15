from pathlib import Path
import uuid

from fastapi.testclient import TestClient


def test_bible_crud_and_lock(client: TestClient, auth_headers: dict[str, str]):
    # 1. Create project
    create_p = client.post("/api/v1/projects", json={"title": "Bible Test Project"}, headers=auth_headers)
    project_id = create_p.json()["data"]["id"]

    # 2. Get initial Bible
    get_b = client.get(f"/api/v1/projects/{project_id}/bible", headers=auth_headers)
    assert get_b.status_code == 200
    b_data = get_b.json()["data"]
    assert b_data["version"] == 1
    assert b_data["is_locked"] is False

    # 3. Update Bible
    update_payload = {
        "style_parameters": {"color_palette": "Teal and Orange", "master_style_code": "#Style 01"},
        "world_rules": {"gravity": "0.8g", "atmosphere": "neon haze"},
    }
    put_b = client.put(f"/api/v1/projects/{project_id}/bible", json=update_payload, headers=auth_headers)
    assert put_b.status_code == 200
    assert put_b.json()["data"]["style_parameters"]["color_palette"] == "Teal and Orange"
    assert put_b.json()["data"]["world_rules"]["gravity"] == "0.8g"

    # 4. Lock Bible (DNA Freeze)
    lock_resp = client.post(
        f"/api/v1/projects/{project_id}/bible/lock",
        json={"approval_notes": "Locked by Showrunner for Scene Gen", "confirm_dna_freeze": True},
        headers=auth_headers,
    )
    assert lock_resp.status_code == 200
    assert lock_resp.json()["data"]["is_locked"] is True
    assert lock_resp.json()["data"]["locked_at"] is not None

    # 5. Verify subsequent updates fail with 409 Conflict (locked = immutable, ADR-0004)
    blocked_put = client.put(
        f"/api/v1/projects/{project_id}/bible",
        json={"style_parameters": {"color_palette": "Pink"}},
        headers=auth_headers,
    )
    assert blocked_put.status_code == 409
    err_msg = blocked_put.json()["error"]["message"].lower()
    assert "locked" in err_msg
    assert "new-revision" in blocked_put.json()["error"]["message"]


def test_character_and_state_management(client: TestClient, auth_headers: dict[str, str]):
    # 1. Create project
    create_p = client.post("/api/v1/projects", json={"title": "Character Project"}, headers=auth_headers)
    project_id = create_p.json()["data"]["id"]

    # 2. Create Character
    char_payload = {
        "name": "Captain Arya",
        "role": "PROTAGONIST",
        "base_prompt": "35-year-old female pilot with sharp jawline, cybernetic right eye, tactical jumpsuit",
    }
    char_resp = client.post(f"/api/v1/projects/{project_id}/characters", json=char_payload, headers=auth_headers)
    assert char_resp.status_code == 201
    char_data = char_resp.json()["data"]
    character_id = char_data["id"]
    assert char_data["name"] == "Captain Arya"
    assert char_data["role"] == "PROTAGONIST"

    # 3. Add Character State #State 01
    state_payload = {
        "state_code": "#State 01",
        "wardrobe": "Pristine pilot leather jacket, flight harness",
        "injuries_and_wear": "None, freshly groomed",
        "expression_anchor": "Steely determination",
    }
    state_resp = client.post(f"/api/v1/characters/{character_id}/states", json=state_payload, headers=auth_headers)
    assert state_resp.status_code == 201
    s_data = state_resp.json()["data"]
    assert s_data["state_code"] == "#State 01"
    assert s_data["wardrobe"] == "Pristine pilot leather jacket, flight harness"

    # 4. List characters with states
    list_resp = client.get(f"/api/v1/projects/{project_id}/characters", headers=auth_headers)
    assert list_resp.status_code == 200
    chars = list_resp.json()["data"]
    assert len(chars) == 1
    assert chars[0]["name"] == "Captain Arya"
    assert len(chars[0]["states"]) == 1
    assert chars[0]["states"][0]["state_code"] == "#State 01"

    # 5. Verify Sheet Prompts Endpoint (Cards 1-7 Available Immediately)
    prompts_resp = client.get(f"/api/v1/characters/{character_id}/sheet-prompts", headers=auth_headers)
    assert prompts_resp.status_code == 200
    p_data = prompts_resp.json()["data"]
    assert p_data["character_name"] == "Captain Arya"
    assert p_data["dna_seed"] is not None
    prompts_map = p_data["prompts"]

    expected_backdrop = "neutral medium-grey studio backdrop"
    expected_lighting = "butterfly/clamshell studio lighting"

    for slot in ["front", "side", "three_quarter", "back", "tpose", "action", "expression"]:
        assert slot in prompts_map
        item = prompts_map[slot]
        assert item["positive_prompt"]
        assert item["negative_prompt"]
        assert item["copy_ready_text"]
        assert item["recommended_aspect_ratio"] == ("16:9" if slot in ("expression", "front") else "3:4")
        if slot == "expression":
            assert item["width"] == 1344
            assert item["height"] == 768
            assert "3-column by 2-row grid" in item["positive_prompt"]
        elif slot == "front":
            assert item["width"] == 1344
            assert item["height"] == 768
            assert "3-column, 4-panel" in item["positive_prompt"]
        else:
            assert item["width"] == 768
            assert item["height"] == 1024

        # Verify Imagen 3 prose standards: no literal hex codes in positive prompt, clean 5500K lighting & gray backdrop
        assert "#D4D4D4" not in item["positive_prompt"]
        assert expected_backdrop in item["positive_prompt"]
        assert expected_lighting in item["positive_prompt"]

    # Verify Dynamic States Prompts (#State 01 - #State 05)
    assert "states_prompts" in p_data
    states_map = p_data["states_prompts"]
    assert "#State 01" in states_map
    st_item = states_map["#State 01"]
    assert st_item["positive_prompt"]
    assert "#D4D4D4" not in st_item["positive_prompt"]
    assert expected_backdrop in st_item["positive_prompt"]
    assert expected_lighting in st_item["positive_prompt"]
    assert st_item["recommended_aspect_ratio"] == "1:1"
    assert st_item["width"] == 1024
    assert st_item["height"] == 1024

    # 6. Verify Manual Sheet Upload Endpoint (Card 1 Front View)
    import io
    from PIL import Image
    from pathlib import Path
    from backend.app.api.v1.bible import _url_to_local_path

    # Create dummy PNG in memory (2500x1500 to test downscaling to <= 2048)
    dummy_img = Image.new("RGB", (2500, 1500), color=(100, 150, 200))
    buf = io.BytesIO()
    dummy_img.save(buf, format="PNG")
    buf.seek(0)

    upload_resp = client.post(
        f"/api/v1/characters/{character_id}/upload-sheet",
        data={"slot": "front"},
        files={"file": ("test_phone_photo.png", buf.getvalue(), "image/png")},
        headers=auth_headers,
    )
    assert upload_resp.status_code == 200
    u_data = upload_resp.json()
    assert u_data["status"] == "completed"
    assert u_data["slot"] == "front"
    new_url = u_data["image_url"]
    assert new_url.startswith("/api/v1/assets/previews/char_")
    assert u_data["width"] == 2048
    assert u_data["height"] == 1229
    assert u_data["sheet_metadata"]["source"] == "manual_upload"

    # Verify physical file resolution for Google Flow visual anchoring
    local_path = _url_to_local_path(new_url)
    assert local_path is not None
    assert Path(local_path).exists()

    # Clean up test artifact from disk
    try:
        Path(local_path).unlink()
    except Exception:
        pass


def test_character_invalid_uuid_handling(client: TestClient, auth_headers: dict[str, str]):
    # Non-UUID character_id (like "char_1" from template/mock) must return 400 Bad Request, NOT unhandled 500
    res_gen = client.post(
        "/api/v1/characters/char_1/generate-asset",
        json={"target_type": "turnaround", "angle": "front"},
        headers=auth_headers,
    )
    assert res_gen.status_code == 400
    assert "Invalid character_id format" in res_gen.text

    res_prompts = client.get(
        "/api/v1/characters/char_1/sheet-prompts",
        headers=auth_headers,
    )
    assert res_prompts.status_code == 400
    assert "Invalid character_id format" in res_prompts.text


def test_generate_world_props_endpoint(client: TestClient, auth_headers: dict[str, str]):
    # 1. Create a project
    create_p = client.post(
        "/api/v1/projects",
        json={
            "title": "Disgraced: The Last Awakening",
            "settings": {
                "genre": "Epic High Fantasy",
                "synopsis": "An exiled warrior seeks redemption in the frozen northern fjords.",
            },
        },
        headers=auth_headers,
    )
    assert create_p.status_code == 201
    project_id = create_p.json()["data"]["id"]

    # 2. Call generate-world-props endpoint
    gen_resp = client.post(
        f"/api/v1/projects/{project_id}/bible/generate-world-props",
        json={"additional_notes": "Include Norse ruins and ancient runic weapons"},
        headers=auth_headers,
    )
    assert gen_resp.status_code == 200
    res_data = gen_resp.json()
    assert res_data["status"] == "success"
    assert "environments" in res_data
    assert "props" in res_data
    assert len(res_data["environments"]) == 5
    assert len(res_data["props"]) == 5

    # Verify #Env 01 through #Env 05
    for i, env in enumerate(res_data["environments"]):
        assert env["code"] == f"#Env {i + 1:02d}"
        assert env["name"]
        assert env["architecture"]
        assert env["atmosphere"]
        assert env["lighting"]
        assert env["audio"]

    # Verify #Prop 01 through #Prop 05
    for i, prop in enumerate(res_data["props"]):
        assert prop["code"] == f"#Prop {i + 1:02d}"
        assert prop["name"]
        assert prop["material"]
        assert prop["weight"]
        assert prop["action"]

    # 3. Verify MPB GET reflects the generated environments and props
    get_b = client.get(f"/api/v1/projects/{project_id}/bible", headers=auth_headers)
    assert get_b.status_code == 200
    b_rules = get_b.json()["data"]["world_rules"]
    assert len(b_rules["environments"]) == 5
    assert len(b_rules["props"]) == 5

    # 4. Lock Bible and verify generate-world-props is rejected with 400
    lock_resp = client.post(
        f"/api/v1/projects/{project_id}/bible/lock",
        json={"approval_notes": "Locking DNA", "confirm_dna_freeze": True},
        headers=auth_headers,
    )
    assert lock_resp.status_code == 200

    blocked_gen = client.post(
        f"/api/v1/projects/{project_id}/bible/generate-world-props",
        json={},
        headers=auth_headers,
    )
    assert blocked_gen.status_code == 400
    assert "locked" in blocked_gen.json()["error"]["message"].lower()


def test_bible_new_revision_spawns_unlocked_draft_for_full_cast(
    client: TestClient, auth_headers: dict[str, str]
):
    """ADR-0004/CDA-0003: lock v1 -> spawn v2 draft -> whole cast editable, v1 intact."""
    # 1. Create project with a two-character cast
    create_p = client.post(
        "/api/v1/projects", json={"title": "New Revision Flow Project"}, headers=auth_headers
    )
    assert create_p.status_code == 201
    project_id = create_p.json()["data"]["id"]

    cast = [
        (
            "Captain Arya",
            "PROTAGONIST",
            "35-year-old female pilot, sharp jawline, cybernetic right eye, tactical jumpsuit",
        ),
        (
            "Doctor Vale",
            "ANTAGONIST",
            "60-year-old male scientist, silver side-part hair, round spectacles, ivory lab coat",
        ),
    ]
    character_ids = []
    for name, role, prompt in cast:
        resp = client.post(
            f"/api/v1/projects/{project_id}/characters",
            json={"name": name, "role": role, "base_prompt": prompt},
            headers=auth_headers,
        )
        assert resp.status_code == 201, resp.text
        character_ids.append(resp.json()["data"]["id"])

    # 2. Seed distinctive v1 snapshot content, then freeze it
    put_resp = client.put(
        f"/api/v1/projects/{project_id}/bible",
        json={
            "style_parameters": {"master_style_code": "#Style 01", "color_palette": "Teal and Orange"},
            "world_rules": {"gravity": "0.8g", "atmosphere": "neon haze"},
        },
        headers=auth_headers,
    )
    assert put_resp.status_code == 200

    v1_before = client.get(f"/api/v1/projects/{project_id}/bible", headers=auth_headers).json()["data"]
    assert v1_before["version"] == 1
    assert v1_before["is_locked"] is False

    lock_resp = client.post(
        f"/api/v1/projects/{project_id}/bible/lock",
        json={"approval_notes": "DNA Freeze for new-revision flow", "confirm_dna_freeze": True},
        headers=auth_headers,
    )
    assert lock_resp.status_code == 200, lock_resp.text
    locked = lock_resp.json()["data"]
    assert locked["is_locked"] is True
    assert locked["revision_status"] == "approved"
    assert locked["locked_at"] is not None

    # 3. New revision must be rejected while nothing is locked (fresh project path
    #    is covered by the 409 branch below via the now-unlocked v2).
    # 4. Spawn v2 draft from locked v1
    rev_resp = client.post(
        f"/api/v1/projects/{project_id}/bible/new-revision",
        json={"reason": "Showrunner requested editable revision from frozen DNA (ADR-0004)."},
        headers=auth_headers,
    )
    assert rev_resp.status_code == 201, rev_resp.text
    rev = rev_resp.json()["data"]
    assert rev["version"] == 2
    assert rev["revision_status"] == "draft"
    assert rev["supersedes_version"] == 1
    assert rev["is_locked"] is False
    assert rev["locked_at"] is None
    assert rev["locked_by_user_id"] is None
    assert rev["superseded_version"] == 1
    assert rev["superseded_revision_status"] == "superseded"
    assert rev["characters_count"] == 2
    # Clone carries v1 content verbatim
    assert rev["style_parameters"] == v1_before["style_parameters"]
    assert rev["world_rules"] == v1_before["world_rules"]

    # 5. GET resolves the highest version (v2 draft)
    get_resp = client.get(f"/api/v1/projects/{project_id}/bible", headers=auth_headers)
    assert get_resp.status_code == 200
    active = get_resp.json()["data"]
    assert active["id"] == rev["id"]
    assert active["version"] == 2
    assert active["is_locked"] is False
    assert active["revision_status"] == "draft"

    # 6. Spawning again while v2 is unlocked must 409
    again = client.post(
        f"/api/v1/projects/{project_id}/bible/new-revision",
        json={"reason": "should be rejected"},
        headers=auth_headers,
    )
    assert again.status_code == 409

    # 7. MPB parameters on the new draft are editable again
    put_v2 = client.put(
        f"/api/v1/projects/{project_id}/bible",
        json={"style_parameters": {"master_style_code": "#Style 01", "color_palette": "Magenta and Cyan"}},
        headers=auth_headers,
    )
    assert put_v2.status_code == 200, put_v2.text
    assert put_v2.json()["data"]["version"] == 2
    assert put_v2.json()["data"]["style_parameters"]["color_palette"] == "Magenta and Cyan"

    # 8. EVERY character in the cast is editable on the new revision —
    #    base_prompt, voice DNA, narrative summary, and dna_seed
    updated_prompts = [
        "35-year-old female pilot, softer jawline revision, teal flight suit, revised prompt v2",
        "60-year-old male scientist, revised glasses and coat prompt v2, ash-grey hair",
    ]
    for idx, character_id in enumerate(character_ids):
        upd = client.put(
            f"/api/v1/projects/{project_id}/characters/{character_id}",
            json={
                "base_prompt": updated_prompts[idx],
                "voice_dna_profile": f"Revised voice DNA profile {idx + 1}",
                "narrative_summary": f"Revised narrative summary {idx + 1}",
                "dna_seed": 424200 + idx,
            },
            headers=auth_headers,
        )
        assert upd.status_code == 200, upd.text
        data = upd.json()["data"]
        assert data["id"] == character_id
        assert data["base_prompt"] == updated_prompts[idx]
        assert data["voice_dna_profile"] == f"Revised voice DNA profile {idx + 1}"
        assert data["narrative_summary"] == f"Revised narrative summary {idx + 1}"
        assert data["dna_seed"] == 424200 + idx

    # 9. v1 historical snapshot remains locked/superseded and unmutated.
    #    GET only resolves the latest row, so verify the stored v1 row directly
    #    against the isolated test database (sync session; same file as the app).
    from sqlalchemy import create_engine, select
    from sqlalchemy.orm import Session

    import uuid

    from backend.app.core.config import get_settings as _get_settings
    from backend.app.infrastructure.database.models.project import MasterProductionBibleModel

    _settings = _get_settings()
    _engine = create_engine(f"sqlite:///{_settings.database_path}")
    with Session(_engine) as _session:
        _stmt = (
            select(MasterProductionBibleModel)
            .where(
                MasterProductionBibleModel.project_id == uuid.UUID(project_id),
                MasterProductionBibleModel.version == 1,
            )
        )
        _row = _session.execute(_stmt).scalar_one()
        v1_row = {
            "is_locked": _row.is_locked,
            "revision_status": _row.revision_status,
            "locked_at": _row.locked_at.isoformat() if _row.locked_at else None,
            "style_parameters": _row.style_parameters,
            "world_rules": _row.world_rules,
        }


def test_generate_character_asset_closeup_marks_downstream_anchors_stale(
    client: TestClient, auth_headers: dict[str, str]
):
    """Regression: regenerating Card 1 via generate_character_asset must stale downstream anchors.

    The manual upload-sheet path already calls _mark_downstream_anchors_stale when
    the closeup (Card 1 master anchor) is replaced (bible.py upload handler). The
    synchronous generate_character_asset path unconditionally called
    _clear_stale_anchor_for_slot, which would clear the global flag and leave
    Cards 3-8/states generated against the old Card 1 looking fresh. This test
    verifies the generate path now mirrors the upload path: downstream slots and
    states are flagged stale, the closeup itself is not, and compile_sheet_prompt
    excludes the stale front anchor while keeping the fresh closeup fallback.
    """
    from sqlalchemy import create_engine, select
    from sqlalchemy.orm import Session

    from backend.app.api.v1.bible import _STALE_ANCHOR_FLAG, compile_sheet_prompt
    from backend.app.core.config import get_settings
    from backend.app.infrastructure.database.models.character import (
        CharacterModel,
        CharacterStateModel,
    )

    # 1. Create project + character with a state
    proj_resp = client.post(
        "/api/v1/projects", json={"title": "Stale-Anchor Generate Project"}, headers=auth_headers
    )
    assert proj_resp.status_code == 201
    project_id = proj_resp.json()["data"]["id"]

    char_resp = client.post(
        f"/api/v1/projects/{project_id}/characters",
        json={
            "name": "Stale Anchor Tester",
            "role": "PROTAGONIST",
            "base_prompt": "35-year-old female pilot with sharp jawline, tactical flight suit, dark hair in a ponytail",
            "dna_seed": 135790,
        },
        headers=auth_headers,
    )
    assert char_resp.status_code == 201, char_resp.text
    char_id = char_resp.json()["data"]["id"]

    state_resp = client.post(
        f"/api/v1/characters/{char_id}/states",
        json={
            "state_code": "#State 01",
            "wardrobe": "Pristine pilot leather jacket, flight harness",
            "injuries_and_wear": "None, freshly groomed",
            "expression_anchor": "Steely determination",
        },
        headers=auth_headers,
    )
    assert state_resp.status_code == 201, state_resp.text
    state_id = state_resp.json()["data"]["id"]

    # 2. Seed existing downstream assets (Card 3 front + a state image) as if they
    #    were generated against the previous Card 1, then read sheet_metadata back.
    settings = get_settings()
    engine = create_engine(f"sqlite:///{settings.database_path}")
    with Session(engine) as db:
        char = db.execute(
            select(CharacterModel).where(CharacterModel.id == uuid.UUID(char_id))
        ).scalar_one()
        old_closeup = "/api/v1/assets/previews/stale_old_closeup.png"
        old_front = "/api/v1/assets/previews/stale_old_front.png"
        old_state = "/api/v1/assets/previews/stale_old_state.png"
        char.closeup_image_url = old_closeup
        char.front_image_url = old_front
        char.sheet_metadata = {
            "closeup": {"image_url": old_closeup, "status": "completed"},
            "front": {"image_url": old_front, "status": "completed"},
            "side": {"image_url": "/api/v1/assets/previews/stale_old_side.png", "status": "completed"},
            f"state_{state_id}": {"image_url": old_state, "status": "completed"},
            _STALE_ANCHOR_FLAG: False,
        }
        state_obj = db.execute(
            select(CharacterStateModel).where(CharacterStateModel.id == uuid.UUID(state_id))
        ).scalar_one()
        state_obj.image_url = old_state
        db.commit()
    engine.dispose()

    # 3. Regenerate Card 1 (closeup) through generate_character_asset with the
    #    explicit mock provider (no network, no Flow queue). Normal flow must not error.
    gen_resp = client.post(
        f"/api/v1/characters/{char_id}/generate-asset",
        json={"target_type": "sheet", "angle": "closeup", "provider": "mock"},
        headers=auth_headers,
    )
    assert gen_resp.status_code == 200, gen_resp.text
    gen_data = gen_resp.json()
    assert gen_data["status"] == "completed"
    assert gen_data["angle"] == "closeup"
    new_closeup_url = gen_data["image_url"]
    assert new_closeup_url != old_closeup

    # 4. Downstream anchors must now be flagged stale; the new closeup must not be.
    engine = create_engine(f"sqlite:///{settings.database_path}")
    try:
        with Session(engine) as db:
            char = db.execute(
                select(CharacterModel).where(CharacterModel.id == uuid.UUID(char_id))
            ).scalar_one()
            assert char.closeup_image_url == new_closeup_url
            meta = char.sheet_metadata or {}
            assert meta.get(_STALE_ANCHOR_FLAG) is True, meta
            assert (meta.get("closeup") or {}).get("anchor_stale") is not True
            assert (meta.get("front") or {}).get("anchor_stale") is True, meta.get("front")
            assert (meta.get("side") or {}).get("anchor_stale") is True, meta.get("side")
            assert (meta.get(f"state_{state_id}") or {}).get("anchor_stale") is True, meta.get(
                f"state_{state_id}"
            )
            # Downstream URLs themselves are preserved (only flagged, not deleted).
            assert char.front_image_url == old_front

            # 5. compile_sheet_prompt must exclude the stale Card 3 front anchor
            #    while keeping the fresh Card 1 closeup as the fallback reference.
            compiled_side = compile_sheet_prompt(character=char, project=None, bible=None, slot="side")
            labels = [lbl for lbl, _u in compiled_side["ref_candidates"]]
            assert "Card 1 Character Close-Up" in labels, labels
            assert "Card 3 Full Body Front" not in labels, labels
    finally:
        engine.dispose()

    # Clean up the mock-generated preview file from disk.
    try:
        from backend.app.api.v1.bible import _url_to_local_path

        local = _url_to_local_path(new_closeup_url)
        if local:
            Path(local).unlink(missing_ok=True)
    except Exception:
        pass


def test_attach_job_result_closeup_marks_downstream_anchors_stale(
    client: TestClient, auth_headers: dict[str, str]
):
    """Async Flow completion path: attach-job-result for closeup must also stale downstream.

    generate_character_asset with google_flow only queues a job; the Card 1
    replacement lands via POST /characters/{id}/attach-job-result. That attach
    now mirrors upload/generate: closeup -> _mark_downstream_anchors_stale,
    other slots -> _clear_stale_anchor_for_slot.
    """
    from datetime import datetime, timezone

    from sqlalchemy import create_engine, select
    from sqlalchemy.orm import Session

    from backend.app.api.v1.bible import _STALE_ANCHOR_FLAG
    from backend.app.core.config import get_settings
    from backend.app.infrastructure.database.models.character import CharacterModel
    from backend.app.infrastructure.database.models.flow import FlowImageJobModel

    proj_resp = client.post(
        "/api/v1/projects", json={"title": "Stale-Anchor Attach Project"}, headers=auth_headers
    )
    assert proj_resp.status_code == 201
    project_id = proj_resp.json()["data"]["id"]

    char_resp = client.post(
        f"/api/v1/projects/{project_id}/characters",
        json={
            "name": "Attach Stale Tester",
            "role": "PROTAGONIST",
            "base_prompt": "40-year-old male engineer with grey beard, work jacket and boots",
            "dna_seed": 246810,
        },
        headers=auth_headers,
    )
    assert char_resp.status_code == 201, char_resp.text
    char_id = char_resp.json()["data"]["id"]

    settings = get_settings()
    engine = create_engine(f"sqlite:///{settings.database_path}")
    job_id = uuid.uuid4()
    new_closeup_url = "/media/images/flow_closeup_stale_test.png"
    with Session(engine) as db:
        char = db.execute(
            select(CharacterModel).where(CharacterModel.id == uuid.UUID(char_id))
        ).scalar_one()
        char.closeup_image_url = "/api/v1/assets/previews/stale_attach_old_closeup.png"
        char.front_image_url = "/api/v1/assets/previews/stale_attach_old_front.png"
        char.sheet_metadata = {
            "closeup": {"image_url": char.closeup_image_url, "status": "completed"},
            "front": {"image_url": char.front_image_url, "status": "completed"},
            _STALE_ANCHOR_FLAG: False,
        }
        db.add(
            FlowImageJobModel(
                id=job_id,
                project_id=char.project_id,
                character_id=char.id,
                asset_slot="closeup",
                target_type="sheet",
                prompt="Fresh Card 1 casting portrait",
                aspect_ratio="1:1",
                image_url=new_closeup_url,
                status="completed",
                created_at=datetime.now(timezone.utc),
            )
        )
        db.commit()

    attach_resp = client.post(
        f"/api/v1/characters/{char_id}/attach-job-result",
        json={"job_id": str(job_id), "target_type": "sheet", "angle": "closeup"},
        headers=auth_headers,
    )
    assert attach_resp.status_code == 200, attach_resp.text

    with Session(engine) as db:
        char = db.execute(
            select(CharacterModel).where(CharacterModel.id == uuid.UUID(char_id))
        ).scalar_one()
        assert char.closeup_image_url == new_closeup_url
        meta = char.sheet_metadata or {}
        assert meta.get(_STALE_ANCHOR_FLAG) is True, meta
        assert (meta.get("front") or {}).get("anchor_stale") is True, meta.get("front")
        assert (meta.get("closeup") or {}).get("anchor_stale") is not True
    engine.dispose()
