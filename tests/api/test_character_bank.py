from __future__ import annotations

import io
from pathlib import Path
import sqlite3
import uuid

from fastapi.testclient import TestClient
from PIL import Image

from backend.app.core.media_cleanup import (
    is_media_file_referenced_sqlite,
    safe_delete_old_media_file_sqlite,
)
from backend.app.infrastructure.reference_paths import resolve_url_to_local_path
from backend.app.services.character_bank_sync import sync_character_to_bank_sqlite


def _make_png_bytes(color: tuple[int, int, int] = (180, 90, 40), size: tuple[int, int] = (512, 512)) -> bytes:
    buf = io.BytesIO()
    img = Image.new("RGB", size, color=color)
    img.save(buf, format="PNG")
    return buf.getvalue()


def test_character_bank_autosync_filters_clone_and_isolation(
    client: TestClient,
    auth_headers: dict[str, str],
    secondary_auth_headers: dict[str, str],
    settings,
):
    # 1. Create Source Project A (#Style 07, Epic Fantasy) and Project B (#Style 15, Sci-Fi / Cyberpunk)
    p_a = client.post(
        "/api/v1/projects",
        json={
            "title": "Chronicles of Ember",
            "target_style_code": "#Style 07",
            "settings": {"genre": "Epic Fantasy", "logline": "A knight seeks the ember crown."},
        },
        headers=auth_headers,
    )
    assert p_a.status_code == 201
    proj_a_id = p_a.json()["data"]["id"]

    p_b = client.post(
        "/api/v1/projects",
        json={
            "title": "Neon Horizon",
            "target_style_code": "#Style 15",
            "settings": {"genre": "Sci-Fi / Cyberpunk", "logline": "Mecha courier under neon rain."},
        },
        headers=auth_headers,
    )
    assert p_b.status_code == 201
    proj_b_id = p_b.json()["data"]["id"]

    # 2. Create Character A1 (without image yet -> NOT in bank) & Character B1 (with uploaded image -> auto-synced)
    c_a1_resp = client.post(
        f"/api/v1/projects/{proj_a_id}/characters",
        json={
            "name": "Seraphina Ash",
            "role": "PROTAGONIST",
            "base_prompt": "Female knight, scarred brow, weathered wool cloak",
            "narrative_summary": "Sworn guardian of the northern pass.",
            "voice_dna_profile": "Low, steady cadence.",
        },
        headers=auth_headers,
    )
    assert c_a1_resp.status_code == 201
    c_a1_id = c_a1_resp.json()["data"]["id"]

    # Add two states to A1
    st1_resp = client.post(
        f"/api/v1/characters/{c_a1_id}/states",
        json={
            "state_code": "#State 01",
            "state_label": "Baseline Knight",
            "wardrobe": "Steel breastplate and grey cloak",
            "injuries_and_wear": "None",
            "expression_anchor": "Calm resolve",
        },
        headers=auth_headers,
    )
    assert st1_resp.status_code == 201
    st1_id = st1_resp.json()["data"]["id"]

    # Not yet in bank because no image generated/uploaded
    list_before = client.get("/api/v1/character-bank", headers=auth_headers)
    assert list_before.status_code == 200
    assert not any(x["source_character_id"] == c_a1_id for x in list_before.json()["data"])

    # 3. Upload closeup image to A1 and state image to st1 -> triggers auto-sync
    png1 = _make_png_bytes((120, 40, 40))
    up_card = client.post(
        f"/api/v1/characters/{c_a1_id}/upload-sheet",
        data={"slot": "closeup"},
        files={"file": ("closeup.png", png1, "image/png")},
        headers=auth_headers,
    )
    assert up_card.status_code == 200

    png_st = _make_png_bytes((40, 120, 40))
    up_state = client.post(
        f"/api/v1/characters/{c_a1_id}/states/{st1_id}/upload-image",
        files={"file": ("state1.png", png_st, "image/png")},
        headers=auth_headers,
    )
    assert up_state.status_code == 200

    # 4. Create Character B1 in Project B and generate closeup via mock provider -> auto-synced
    c_b1_resp = client.post(
        f"/api/v1/projects/{proj_b_id}/characters",
        json={
            "name": "Kira Zero",
            "role": "ANTAGONIST",
            "base_prompt": "Cybernetic operative with silver bob hair and neon visor",
        },
        headers=auth_headers,
    )
    assert c_b1_resp.status_code == 201
    c_b1_id = c_b1_resp.json()["data"]["id"]

    gen_b1 = client.post(
        f"/api/v1/characters/{c_b1_id}/generate-asset",
        json={"target_type": "turnaround", "angle": "closeup", "provider": "mock"},
        headers=auth_headers,
    )
    assert gen_b1.status_code == 200
    assert gen_b1.json()["status"] == "completed"

    # 5. Verify Shared Studio Library access (secondary_auth_headers can read & filter)
    bank_all = client.get("/api/v1/character-bank", headers=secondary_auth_headers)
    assert bank_all.status_code == 200
    items = bank_all.json()["data"]
    a1_bank = next((x for x in items if x["source_character_id"] == c_a1_id), None)
    b1_bank = next((x for x in items if x["source_character_id"] == c_b1_id), None)
    assert a1_bank is not None
    assert b1_bank is not None
    assert a1_bank["style_code"] == "#Style 07"
    assert a1_bank["genre"] == "Epic Fantasy"
    assert a1_bank["visual_card_count"] == 1
    assert a1_bank["state_count"] == 1
    assert a1_bank["state_visual_count"] == 1
    assert "/api/v1/assets/previews/bank_" in (a1_bank["closeup_image_url"] or "")

    # Filter checks: style_code, genre, role, search, preferred_style_code
    by_style = client.get("/api/v1/character-bank?style_code=%23Style%2007", headers=auth_headers).json()["data"]
    assert all(x["style_code"] == "#Style 07" for x in by_style)
    assert any(x["id"] == a1_bank["id"] for x in by_style)

    by_genre = client.get("/api/v1/character-bank?genre=Sci-Fi%20/%20Cyberpunk", headers=auth_headers).json()["data"]
    assert any(x["id"] == b1_bank["id"] for x in by_genre)
    assert not any(x["id"] == a1_bank["id"] for x in by_genre)

    by_role = client.get("/api/v1/character-bank?role=ANTAGONIST", headers=auth_headers).json()["data"]
    assert any(x["id"] == b1_bank["id"] for x in by_role)
    assert not any(x["id"] == a1_bank["id"] for x in by_role)

    by_search = client.get("/api/v1/character-bank?search=Seraphina", headers=auth_headers).json()["data"]
    assert len(by_search) == 1 and by_search[0]["id"] == a1_bank["id"]

    prioritized = client.get(
        "/api/v1/character-bank?preferred_style_code=%23Style%2015",
        headers=auth_headers,
    ).json()["data"]
    assert prioritized[0]["style_code"] == "#Style 15"

    # 6. Idempotent backfill check
    sync_again = client.post("/api/v1/character-bank/sync", json={}, headers=auth_headers)
    assert sync_again.status_code == 200
    count_after = client.get("/api/v1/character-bank", headers=auth_headers).json()["pagination"]["total"]
    assert count_after == len(items)

    # 7. Patch metadata (edit genre)
    patch_resp = client.patch(
        f"/api/v1/character-bank/{a1_bank['id']}",
        json={"genre": "Dark Medieval"},
        headers=secondary_auth_headers,
    )
    assert patch_resp.status_code == 200
    assert patch_resp.json()["data"]["genre"] == "Dark Medieval"

    # 8. Clone/Import A1 into Project B:
    # 8a. Default import (include_states=False)
    imp_default = client.post(
        f"/api/v1/projects/{proj_b_id}/characters/import-from-bank",
        json={
            "bank_character_id": a1_bank["id"],
            "include_states": False,
            "copy_state_images": False,
        },
        headers=auth_headers,
    )
    assert imp_default.status_code == 201
    cloned_a1 = imp_default.json()["data"]
    assert cloned_a1["imported_from_bank_id"] == a1_bank["id"]
    assert cloned_a1["states"] == []
    assert cloned_a1["closeup_image_url"] != a1_bank["closeup_image_url"]

    cloned_local_path = resolve_url_to_local_path(cloned_a1["closeup_image_url"])
    bank_local_path = resolve_url_to_local_path(a1_bank["closeup_image_url"])
    assert cloned_local_path and Path(cloned_local_path).exists()
    assert bank_local_path and Path(bank_local_path).exists()
    assert cloned_local_path != bank_local_path

    # 8b. Text-only state import (include_states=True, copy_state_images=False)
    imp_text_only = client.post(
        f"/api/v1/projects/{proj_b_id}/characters/import-from-bank",
        json={
            "bank_character_id": a1_bank["id"],
            "include_states": True,
            "copy_state_images": False,
            "override_name": "Seraphina Text States",
            "confirm_near_duplicate": True,
        },
        headers=auth_headers,
    )
    assert imp_text_only.status_code == 201
    cloned_text_only = imp_text_only.json()["data"]
    assert len(cloned_text_only["states"]) == 1
    assert cloned_text_only["states"][0]["state_code"] == "#State 01"
    assert cloned_text_only["states"][0]["image_url"] is None

    # 8c. Full state import (include_states=True, copy_state_images=True)
    imp_full = client.post(
        f"/api/v1/projects/{proj_b_id}/characters/import-from-bank",
        json={
            "bank_character_id": a1_bank["id"],
            "include_states": True,
            "copy_state_images": True,
            "override_name": "Seraphina Clone Full",
            "confirm_near_duplicate": True,
        },
        headers=auth_headers,
    )
    assert imp_full.status_code == 201
    cloned_full = imp_full.json()["data"]
    assert len(cloned_full["states"]) == 1
    assert cloned_full["states"][0]["image_url"] is not None
    assert cloned_full["states"][0]["image_url"] != a1_bank["closeup_image_url"]
    assert resolve_url_to_local_path(cloned_full["states"][0]["image_url"]) is not None

    # 9. Modifying/uploading on imported character MUST NOT overwrite original bank entry
    png_mod = _make_png_bytes((20, 20, 220))
    up_cloned = client.post(
        f"/api/v1/characters/{cloned_a1['id']}/upload-sheet",
        data={"slot": "front"},
        files={"file": ("front_mod.png", png_mod, "image/png")},
        headers=auth_headers,
    )
    assert up_cloned.status_code == 200
    bank_a1_refetched = client.get(f"/api/v1/character-bank/{a1_bank['id']}", headers=auth_headers).json()["data"]
    assert bank_a1_refetched["front_image_url"] is None  # untouched!

    # Explicit "Save as Variant to Bank" DOES publish a separate variant entry
    pub_variant = client.post(
        "/api/v1/character-bank/sync",
        json={"character_id": cloned_a1["id"], "force_publish_variant": True},
        headers=auth_headers,
    )
    assert pub_variant.status_code == 200
    variant_item = pub_variant.json()["data"]
    assert variant_item["id"] != a1_bank["id"]
    assert variant_item["front_image_url"] is not None

    # 10. Delete Source Project A -> Bank entry & cloned character assets MUST remain intact!
    del_proj_a = client.delete(f"/api/v1/projects/{proj_a_id}", headers=auth_headers)
    assert del_proj_a.status_code == 200

    bank_after_del = client.get(f"/api/v1/character-bank/{a1_bank['id']}", headers=auth_headers)
    assert bank_after_del.status_code == 200
    assert Path(bank_local_path).exists()
    assert Path(cloned_local_path).exists()
    preview_fetch = client.get(cloned_a1["closeup_image_url"], headers=auth_headers)
    assert preview_fetch.status_code == 200


def test_sqlite_worker_sync_and_media_cleanup_guard(
    client: TestClient,
    auth_headers: dict[str, str],
    settings,
    tmp_path: Path,
    monkeypatch,
):
    # Prepare isolated media dir for FLOW_MEDIA_DIR
    media_dir = tmp_path / "flow_media"
    media_dir.mkdir(parents=True, exist_ok=True)
    monkeypatch.setenv("FLOW_MEDIA_DIR", str(media_dir))

    # Create project & character
    p_resp = client.post(
        "/api/v1/projects",
        json={"title": "Worker Sync Project", "target_style_code": "#Style 08", "settings": {"genre": "Historical / Nusantara"}},
        headers=auth_headers,
    )
    proj_id = p_resp.json()["data"]["id"]
    c_resp = client.post(
        f"/api/v1/projects/{proj_id}/characters",
        json={"name": "Aryo", "role": "PROTAGONIST", "base_prompt": "Javanese warrior"},
        headers=auth_headers,
    )
    char_id = c_resp.json()["data"]["id"]

    # Simulate flow_image_worker writing /media/images/<uuid>.jpg
    fake_job_file = media_dir / f"{uuid.uuid4()}.jpg"
    fake_job_file.write_bytes(_make_png_bytes((200, 160, 90)))
    media_url = f"/media/images/{fake_job_file.name}"

    conn = sqlite3.connect(str(settings.database_path))
    try:
        conn.execute(
            "UPDATE characters SET closeup_image_url = ? WHERE id = ?",
            (media_url, char_id),
        )
        conn.commit()

        bank_id = sync_character_to_bank_sqlite(conn, char_id)
        conn.commit()
        assert bank_id is not None

        # Now clear character's closeup_image_url so only character_bank (in sheet_metadata.source_origin_url) references it,
        # AND verify media_cleanup protects files referenced by character_bank
        conn.execute("UPDATE characters SET closeup_image_url = NULL WHERE id = ?", (char_id,))
        conn.commit()
        assert is_media_file_referenced_sqlite(conn, fake_job_file) is True
        deleted = safe_delete_old_media_file_sqlite(
            conn, media_url, "/media/images/other.jpg", delete_old_file=True
        )
        assert deleted is False
        assert fake_job_file.exists()
    finally:
        conn.close()

    # Verify entry appears in API and can be deleted cleanly
    get_bank = client.get(f"/api/v1/character-bank/{bank_id}", headers=auth_headers)
    assert get_bank.status_code == 200
    assert get_bank.json()["data"]["genre"] == "Historical / Nusantara"

    del_bank = client.delete(f"/api/v1/character-bank/{bank_id}", headers=auth_headers)
    assert del_bank.status_code == 200
    assert del_bank.json()["removed_files"] >= 1


def test_legacy_projects_backfill_default_genres(
    client: TestClient,
    auth_headers: dict[str, str],
):
    w_resp = client.post(
        "/api/v1/projects",
        json={"title": "Wandering: The Last Awakening", "target_style_code": "#Style 07", "settings": {}},
        headers=auth_headers,
    )
    r_resp = client.post(
        "/api/v1/projects",
        json={"title": "Rain Protocol: Zero Hour", "target_style_code": "#Style 15", "settings": {}},
        headers=auth_headers,
    )
    assert w_resp.status_code == 201 and r_resp.status_code == 201
    w_id = w_resp.json()["data"]["id"]
    r_id = r_resp.json()["data"]["id"]

    sync_resp = client.post("/api/v1/character-bank/sync", json={}, headers=auth_headers)
    assert sync_resp.status_code == 200

    w_proj = client.get(f"/api/v1/projects/{w_id}", headers=auth_headers).json()["data"]
    r_proj = client.get(f"/api/v1/projects/{r_id}", headers=auth_headers).json()["data"]
    assert w_proj["settings"].get("genre") == "Epic Fantasy"
    assert r_proj["settings"].get("genre") == "Sci-Fi / Cyberpunk"
