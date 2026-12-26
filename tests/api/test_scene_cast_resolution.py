"""Scene cast resolution: locked DNA/seed/anchors must drive every scene/shot generation.

Covers resolve_scene_cast signal priority, state selection, establishing guard,
fallback_first_char explicit flag, cast reference ordering under the 4-upload cap,
sanitized DNA descriptions, transpiler multi-cast/subjectless rendering, and
previews integration (character_match payload + seed propagation).
"""

import uuid
from pathlib import Path
from unittest.mock import AsyncMock, patch

from fastapi.testclient import TestClient

from backend.app.domain.character_prompt_compiler import (
    build_scene_character_description,
    resolve_scene_cast,
)
from backend.app.domain.transpiler import LivePromptTranspiler
from backend.app.infrastructure.reference_paths import build_cast_reference_paths
from backend.app.infrastructure.sd35_client import ImageGenerationResult


def _char(cid: str, name: str, seed: int | None = None) -> dict:
    return {
        "id": cid,
        "name": name,
        "base_prompt": f"{name} DNA description",
        "closeup_image_url": f"/previews/{cid}_closeup.png",
        "front_image_url": f"/previews/{cid}_front.png",
        "dna_seed": seed,
    }


def _state(code: str, scene_id: str | None = None, wardrobe: str = "") -> dict:
    return {
        "id": f"st-{code}",
        "scene_id": scene_id,
        "state_code": code,
        "wardrobe": wardrobe,
        "injuries_and_wear": "",
        "expression_anchor": "",
    }


# ---------------------------------------------------------------------------
# Resolver: signal priority & multi-cast
# ---------------------------------------------------------------------------

def test_resolver_goal_match_selects_named_character_over_first():
    chars = [_char("1", "Captain Aria"), _char("2", "Dr. Bima")]
    res = resolve_scene_cast(
        characters=chars,
        narrative_goal="Dr. Bima menemukan peta kuno di laboratorium",
        slugline="INT. LAB - NIGHT",
        scene_id="scene-1",
    )
    assert [e["character"]["name"] for e in res["cast"]] == ["Dr. Bima"]
    assert res["cast"][0]["match_source"] == "narrative_goal"
    assert res["fallback_first_char"] is False


def test_resolver_multi_cast_ordered_by_signal_priority():
    chars = [_char("1", "Captain Aria"), _char("2", "Dr. Bima"), _char("3", "Sinta")]
    states = {"3": [_state("#State 02", scene_id="scene-9")]}
    res = resolve_scene_cast(
        characters=chars,
        states_by_char=states,
        narrative_goal="Bima berdebat dengan Aria soal peta",
        slugline="INT. LAB - NIGHT",
        scene_id="scene-9",
    )
    names = [e["character"]["name"] for e in res["cast"]]
    sources = {e["character"]["name"]: e["match_source"] for e in res["cast"]}
    assert set(names) == {"Captain Aria", "Dr. Bima", "Sinta"}
    assert sources["Sinta"] == "scene_state"
    assert sources["Captain Aria"] == "narrative_goal"
    assert names[0] == "Sinta"  # scene_state outranks narrative_goal


def test_resolver_shot_hint_wins_over_all_signals():
    chars = [_char("1", "Captain Aria"), _char("2", "Dr. Bima")]
    res = resolve_scene_cast(
        characters=chars,
        narrative_goal="Aria memimpin rapat darurat",
        shot_layers={"cast_bindings": [{"character_id": "2"}]},
        scene_id="scene-1",
    )
    assert res["cast"][0]["character"]["name"] == "Dr. Bima"
    assert res["cast"][0]["match_source"] == "shot_cast_hint"


def test_resolver_dialogue_speaker_and_slugline():
    chars = [_char("1", "Captain Aria"), _char("2", "Dr. Bima")]
    res = resolve_scene_cast(
        characters=chars,
        narrative_goal="Terjadi kekacauan di markas",
        slugline="INT. MARKAS - DAY",
        dialogues=["BIMA: Kita harus pergi sekarang."],
        scene_id="scene-1",
    )
    assert res["cast"][0]["character"]["name"] == "Dr. Bima"
    assert res["cast"][0]["match_source"] == "dialogue_speaker"

    res2 = resolve_scene_cast(
        characters=chars,
        narrative_goal="Terjadi kekacauan di markas",
        slugline="INT. RUANG KERJA BIMA - DAY",
        scene_id="scene-1",
    )
    assert res2["cast"][0]["match_source"] == "slugline"


def test_resolver_state_priority_scene_bound_shot_hint_act_first():
    chars = [_char("1", "Captain Aria")]
    states = {
        "1": [
            _state("#State 01"),
            _state("#State 02", scene_id="scene-7"),
            _state("#State 03"),
        ]
    }
    r = resolve_scene_cast(
        characters=chars, states_by_char=states,
        narrative_goal="Aria berlari", scene_id="scene-7",
        preferred_state_code="#State 01",
    )
    assert r["cast"][0]["state"]["state_code"] == "#State 02"
    assert r["cast"][0]["state_source"] == "scene_bound"

    r2 = resolve_scene_cast(
        characters=chars, states_by_char=states,
        narrative_goal="Aria berlari", scene_id="scene-8",
        shot_layers={"state_code": "#State 03"},
        preferred_state_code="#State 01",
    )
    assert r2["cast"][0]["state"]["state_code"] == "#State 03"
    assert r2["cast"][0]["state_source"] == "shot_hint"

    r3 = resolve_scene_cast(
        characters=chars, states_by_char=states,
        narrative_goal="Aria berlari", scene_id="scene-8",
        preferred_state_code="#State 01",
    )
    assert r3["cast"][0]["state"]["state_code"] == "#State 01"
    assert r3["cast"][0]["state_source"] == "act_mapping"


def test_resolver_establishing_scene_injects_no_character():
    chars = [_char("1", "Captain Aria")]
    res = resolve_scene_cast(
        characters=chars,
        narrative_goal="Establishing exterior panorama of the empty city at dawn",
        slugline="EXT. CITY SKYLINE - DAWN",
        dialogues=[],
        scene_id="scene-1",
    )
    assert res["cast"] == []
    assert res["establishing"] is True
    assert res["fallback_first_char"] is False


def test_resolver_unmatched_scene_flags_fallback_first_char():
    chars = [_char("1", "Captain Aria"), _char("2", "Dr. Bima")]
    # Phase 14 default: never silently inject chars[0] when scene character is unidentified.
    res_default = resolve_scene_cast(
        characters=chars,
        narrative_goal="Sebuah benda misterius berkilau di antara reruntuhan",
        slugline="INT. RERUNTUHAN - NIGHT",
        scene_id="scene-1",
    )
    assert res_default["cast"] == []
    assert res_default["unmatched"] is True
    assert res_default["fallback_first_char"] is False

    # Explicit legacy opt-in still preserves backwards-compatible flagging.
    res = resolve_scene_cast(
        characters=chars,
        narrative_goal="Sebuah benda misterius berkilau di antara reruntuhan",
        slugline="INT. RERUNTUHAN - NIGHT",
        scene_id="scene-1",
        allow_first_char_fallback=True,
    )
    assert res["fallback_first_char"] is True
    assert res["cast"][0]["character"]["name"] == "Captain Aria"
    assert res["cast"][0]["match_source"] == "fallback_first_char"


def test_resolver_no_characters_returns_empty_cast():
    res = resolve_scene_cast(characters=[], narrative_goal="Aria berlari", scene_id="s")
    assert res["cast"] == []
    assert res["fallback_first_char"] is False


# ---------------------------------------------------------------------------
# Reference ordering under provider upload cap
# ---------------------------------------------------------------------------

def test_cast_reference_paths_prioritize_face_anchor_per_character(tmp_path: Path):
    from PIL import Image

    def _f(name: str) -> str:
        fp = tmp_path / name
        Image.new("RGB", (16, 16), (10, 20, 30)).save(fp, format="PNG")
        return str(fp)

    bg = _f("bg.png")
    a_c, a_f = _f("a_closeup.png"), _f("a_front.png")
    b_c, b_f = _f("b_closeup.png"), _f("b_front.png")
    c_c, c_f = _f("c_closeup.png"), _f("c_front.png")
    refs = build_cast_reference_paths(
        bg,
        [
            {"closeup": a_c, "front": a_f},
            {"closeup": b_c, "front": b_f},
            {"closeup": c_c, "front": c_f},
        ],
    )
    assert refs[0] == bg
    # Worker uploads at most 4: bg + one face anchor per cast member must survive.
    assert refs[:4] == [bg, a_c, b_c, c_c]
    assert refs[4:] == [a_f, b_f, c_f]


def test_cast_reference_paths_empty_cast_background_only(tmp_path: Path):
    from PIL import Image

    bg = tmp_path / "bg.png"
    Image.new("RGB", (16, 16), (10, 20, 30)).save(bg, format="PNG")
    assert build_cast_reference_paths(str(bg), []) == [str(bg)]


# ---------------------------------------------------------------------------
# Sanitized DNA description + transpiler rendering
# ---------------------------------------------------------------------------

def test_build_scene_character_description_strips_studio_boilerplate():
    raw = "Woman, 30yo [DNA] #A1B2C3 isolated on a flat seamless background, softbox lighting"
    desc = build_scene_character_description(raw)
    assert "Woman, 30yo" in desc
    assert "[DNA]" not in desc
    assert "softbox" not in desc.lower()


def test_transpiler_renders_all_cast_members():
    res = LivePromptTranspiler.transpile(
        provider_target="google_flow",
        character_name="Captain Aria",
        character_dna="woman captain, short black hair",
        wardrobe="flight jacket",
        cast_members=[
            {"name": "Dr. Bima", "character_dna": "man scientist, round glasses", "state_code": "#State 01"}
        ],
    )
    prompt = res["positive_prompt"]
    assert "Captain Aria: woman captain, short black hair" in prompt
    assert "Dr. Bima: man scientist, round glasses" in prompt


def test_transpiler_subjectless_has_no_lead_subject():
    res = LivePromptTranspiler.transpile(
        provider_target="google_flow",
        character_name="Captain Aria",
        character_dna="woman captain",
        subjectless=True,
    )
    prompt = res["positive_prompt"]
    assert "no people" in prompt
    assert "Lead subject" not in prompt
    assert "Captain Aria" not in prompt


# ---------------------------------------------------------------------------
# Integration: previews endpoints propagate cast DNA, seed, character_match
# ---------------------------------------------------------------------------

def _mock_result(tmp_path: Path) -> ImageGenerationResult:
    return ImageGenerationResult(
        local_path=str(tmp_path / "cast_mock.webp"),
        local_url="/api/v1/assets/previews/cast_mock.webp",
        remote_url="https://mock.space/img.webp",
        seed=999,
        width=1024,
        height=576,
        steps=28,
        file_size_bytes=1024,
        mime_type="image/webp",
        sha256_checksum=f"abcdef{uuid.uuid4().hex[:10]}",
        provider="mock",
    )


def _setup_project_scene_chars(client: TestClient, auth_headers: dict[str, str], tmp_path: Path):
    proj = client.post("/api/v1/projects", json={"title": "Cast Resolution Film"}, headers=auth_headers)
    assert proj.status_code == 201
    project_id = proj.json()["data"]["id"]

    scene = client.post(
        f"/api/v1/projects/{project_id}/scenes",
        json={
            "act_number": 1,
            "scene_number": 1,
            "slugline": "INT. LABORATORIUM - NIGHT",
            "narrative_goal": "Dr. Bima menemukan peta kuno di laboratorium",
            "duration_target": 10.0,
        },
        headers=auth_headers,
    )
    assert scene.status_code == 201
    scene_id = scene.json()["data"]["id"]

    def _mk_char(name: str, seed: int, dna: str) -> str:
        resp = client.post(
            f"/api/v1/projects/{project_id}/characters",
            json={"name": name, "role": "PROTAGONIST", "base_prompt": dna, "dna_seed": seed},
            headers=auth_headers,
        )
        assert resp.status_code == 201, resp.text
        data = resp.json().get("data", resp.json())
        return data["id"]

    aria_id = _mk_char("Captain Aria", 111222, "woman captain, short black hair, scar on cheek")
    bima_id = _mk_char("Dr. Bima", 222333, "man scientist, round glasses, lab researcher")

    st = client.post(
        f"/api/v1/characters/{bima_id}/states",
        json={
            "state_code": "#State 01",
            "state_label": "Baseline",
            "wardrobe": "lab coat putih",
            "injuries_and_wear": "clean",
            "expression_anchor": "analytical focus",
        },
        headers=auth_headers,
    )
    assert st.status_code == 201, st.text
    return project_id, scene_id, aria_id, bima_id


def test_scene_preview_uses_goal_named_character_dna_seed_and_match(
    client: TestClient, auth_headers: dict[str, str], tmp_path: Path
):
    _pid, scene_id, _aria, _bima = _setup_project_scene_chars(client, auth_headers, tmp_path)
    mock_provider = AsyncMock()
    mock_provider.generate.return_value = _mock_result(tmp_path)

    with patch("backend.app.api.v1.previews.get_image_provider", return_value=mock_provider):
        resp = client.post(
            f"/api/v1/scenes/{scene_id}/generate-preview",
            json={"aspect_ratio": "16:9", "provider": "mock", "respect_provider_override": True},
            headers=auth_headers,
        )
    assert resp.status_code == 200, resp.text
    data = resp.json()["data"]

    sent_req = mock_provider.generate.await_args.args[0]
    assert "Dr. Bima" in sent_req.prompt
    assert "round glasses" in sent_req.prompt
    assert "lab coat putih" in sent_req.prompt
    assert "Captain Aria" not in sent_req.prompt
    assert "short black hair" not in sent_req.prompt
    assert sent_req.seed == 222333  # locked DNA seed of resolved lead

    match = data["character_match"]
    assert match["fallback_first_char"] is False
    assert match["cast"][0]["name"] == "Dr. Bima"
    # State-create sync auto-bound #State 01 to this scene, so scene_state signal wins.
    assert match["cast"][0]["match_source"] == "scene_state"
    assert match["cast"][0]["state_code"] == "#State 01"


def test_scene_preview_establishing_injects_no_character(
    client: TestClient, auth_headers: dict[str, str], tmp_path: Path
):
    proj = client.post("/api/v1/projects", json={"title": "Establishing Film"}, headers=auth_headers)
    assert proj.status_code == 201
    project_id = proj.json()["data"]["id"]
    char_resp = client.post(
        f"/api/v1/projects/{project_id}/characters",
        json={
            "name": "Captain Aria",
            "role": "PROTAGONIST",
            "base_prompt": "woman captain, short black hair",
            "dna_seed": 111222,
        },
        headers=auth_headers,
    )
    assert char_resp.status_code == 201
    scene = client.post(
        f"/api/v1/projects/{project_id}/scenes",
        json={
            "act_number": 1,
            "scene_number": 1,
            "slugline": "EXT. CITY SKYLINE - DAWN",
            "narrative_goal": "Establishing exterior panorama of the empty city at dawn",
            "duration_target": 10.0,
        },
        headers=auth_headers,
    )
    assert scene.status_code == 201
    scene_id = scene.json()["data"]["id"]

    mock_provider = AsyncMock()
    mock_provider.generate.return_value = _mock_result(tmp_path)
    with patch("backend.app.api.v1.previews.get_image_provider", return_value=mock_provider):
        resp = client.post(
            f"/api/v1/scenes/{scene_id}/generate-preview",
            json={"aspect_ratio": "16:9", "provider": "mock", "respect_provider_override": True},
            headers=auth_headers,
        )
    assert resp.status_code == 200, resp.text
    sent_req = mock_provider.generate.await_args.args[0]
    assert "no people" in sent_req.prompt
    assert "Captain Aria" not in sent_req.prompt
    match = resp.json()["data"]["character_match"]
    assert match["establishing"] is True
    assert match["cast"] == []
    assert match["fallback_first_char"] is False


def test_scene_preview_unmatched_flags_fallback_first_char(
    client: TestClient, auth_headers: dict[str, str], tmp_path: Path
):
    proj = client.post("/api/v1/projects", json={"title": "Fallback Film"}, headers=auth_headers)
    assert proj.status_code == 201
    project_id = proj.json()["data"]["id"]
    for name, seed in [("Captain Aria", 111222), ("Dr. Bima", 222333)]:
        r = client.post(
            f"/api/v1/projects/{project_id}/characters",
            json={"name": name, "role": "PROTAGONIST", "base_prompt": f"{name} DNA", "dna_seed": seed},
            headers=auth_headers,
        )
        assert r.status_code == 201
    scene = client.post(
        f"/api/v1/projects/{project_id}/scenes",
        json={
            "act_number": 1,
            "scene_number": 1,
            "slugline": "INT. RERUNTUHAN - NIGHT",
            "narrative_goal": "Sebuah benda misterius berkilau di antara reruntuhan",
            "duration_target": 10.0,
        },
        headers=auth_headers,
    )
    assert scene.status_code == 201
    scene_id = scene.json()["data"]["id"]

    mock_provider = AsyncMock()
    mock_provider.generate.return_value = _mock_result(tmp_path)
    with patch("backend.app.api.v1.previews.get_image_provider", return_value=mock_provider):
        resp = client.post(
            f"/api/v1/scenes/{scene_id}/generate-preview",
            json={"aspect_ratio": "16:9", "provider": "mock", "respect_provider_override": True},
            headers=auth_headers,
        )
    assert resp.status_code == 200, resp.text
    match = resp.json()["data"]["character_match"]
    assert match["fallback_first_char"] is False
    assert match["unmatched"] is True
    assert match["cast"] == []
    assert match["resolved_character_ids"] == []


def test_google_queued_scene_prompt_carries_seed_token_and_match(
    client: TestClient, auth_headers: dict[str, str], tmp_path: Path
):
    _pid, scene_id, _aria, _bima = _setup_project_scene_chars(client, auth_headers, tmp_path)
    with patch(
        "backend.app.api.v1.previews._assert_socks5_healthy_for_flow",
        new=AsyncMock(return_value=None),
    ):
        resp = client.post(
            f"/api/v1/scenes/{scene_id}/generate-preview",
            json={
                "aspect_ratio": "9:16",
                "provider": "google_flow",
                "respect_provider_override": True,
                "enable_fallback": False,
            },
            headers=auth_headers,
        )
    assert resp.status_code == 200, resp.text
    body = resp.json()
    assert body["status"] == "queued"
    assert "--seed: 222333" in body["data"]["prompt"]
    assert body["character_match"]["cast"][0]["name"] == "Dr. Bima"
    assert body["data"]["character_match"]["fallback_first_char"] is False


def test_shot_preview_dialogue_speaker_and_cast_bindings_stamped(
    client: TestClient, auth_headers: dict[str, str], tmp_path: Path
):
    _pid, scene_id, _aria, bima_id = _setup_project_scene_chars(client, auth_headers, tmp_path)
    shot_resp = client.post(
        f"/api/v1/scenes/{scene_id}/shots",
        json={
            "shot_number": 1,
            "duration_seconds": 5.0,
            "dialogue": "BIMA: Kita harus pergi sekarang, sebelum semuanya terlambat.",
        },
        headers=auth_headers,
    )
    assert shot_resp.status_code == 201, shot_resp.text
    shot_id = shot_resp.json()["data"]["id"]

    # Shot creation must have stamped cast_bindings into fg_bg_layers.
    get_shot = client.get(f"/api/v1/shots/{shot_id}", headers=auth_headers)
    assert get_shot.status_code == 200
    layers = get_shot.json()["data"]["fg_bg_layers"] or {}
    bindings = layers.get("cast_bindings") or []
    assert bindings and bindings[0]["character_id"] == bima_id

    mock_provider = AsyncMock()
    mock_provider.generate.return_value = _mock_result(tmp_path)
    with patch("backend.app.api.v1.previews.get_image_provider", return_value=mock_provider):
        resp = client.post(
            f"/api/v1/shots/{shot_id}/generate-preview",
            json={"aspect_ratio": "16:9", "provider": "mock", "respect_provider_override": True},
            headers=auth_headers,
        )
    assert resp.status_code == 200, resp.text
    match = resp.json()["data"]["character_match"]
    assert match["cast"][0]["name"] == "Dr. Bima"
    assert match["cast"][0]["match_source"] in ("shot_cast_hint", "dialogue_speaker")


def _shot_binding_names(client: TestClient, auth_headers: dict[str, str], shot_id: str) -> list[dict]:
    resp = client.get(f"/api/v1/shots/{shot_id}", headers=auth_headers)
    assert resp.status_code == 200
    layers = resp.json()["data"]["fg_bg_layers"] or {}
    return layers.get("cast_bindings") or []


def test_update_scene_restamps_cast_bindings_on_goal_change(
    client: TestClient, auth_headers: dict[str, str], tmp_path: Path
):
    _pid, scene_id, aria_id, _bima = _setup_project_scene_chars(client, auth_headers, tmp_path)
    shot_resp = client.post(
        f"/api/v1/scenes/{scene_id}/shots",
        json={"shot_number": 1, "duration_seconds": 5.0},
        headers=auth_headers,
    )
    assert shot_resp.status_code == 201, shot_resp.text
    shot_id = shot_resp.json()["data"]["id"]
    before = _shot_binding_names(client, auth_headers, shot_id)
    assert {b["name"] for b in before} == {"Dr. Bima"}

    upd = client.put(
        f"/api/v1/scenes/{scene_id}",
        json={"narrative_goal": "Captain Aria memimpin evakuasi dari laboratorium"},
        headers=auth_headers,
    )
    assert upd.status_code == 200, upd.text

    after = _shot_binding_names(client, auth_headers, shot_id)
    by_id = {b["character_id"]: b for b in after}
    assert aria_id in by_id
    assert by_id[aria_id]["match_source"] == "narrative_goal"


def test_update_shot_restamps_cast_bindings_on_dialogue_change(
    client: TestClient, auth_headers: dict[str, str], tmp_path: Path
):
    _pid, scene_id, aria_id, _bima = _setup_project_scene_chars(client, auth_headers, tmp_path)
    shot_resp = client.post(
        f"/api/v1/scenes/{scene_id}/shots",
        json={
            "shot_number": 1,
            "duration_seconds": 5.0,
            "dialogue": "BIMA: Kita harus pergi sekarang.",
        },
        headers=auth_headers,
    )
    assert shot_resp.status_code == 201, shot_resp.text
    shot_id = shot_resp.json()["data"]["id"]
    before = _shot_binding_names(client, auth_headers, shot_id)
    assert {b["name"] for b in before} == {"Dr. Bima"}

    upd = client.put(
        f"/api/v1/shots/{shot_id}",
        json={"dialogue": "CAPTAIN ARIA: Evakuasi dimulai sekarang."},
        headers=auth_headers,
    )
    assert upd.status_code == 200, upd.text

    after = _shot_binding_names(client, auth_headers, shot_id)
    by_id = {b["character_id"]: b for b in after}
    assert aria_id in by_id
    assert by_id[aria_id]["match_source"] == "dialogue_speaker"


def test_auto_split_stamps_cast_bindings_on_created_shots(
    client: TestClient, auth_headers: dict[str, str], tmp_path: Path
):
    from datetime import datetime, timezone

    from backend.app.infrastructure.database.models.story import ShotModel

    _pid, scene_id, _aria, bima_id = _setup_project_scene_chars(client, auth_headers, tmp_path)

    async def _fake_auto_split(scene, target_duration, session, coverage_style="classic_coverage"):
        shot = ShotModel(
            id=uuid.uuid4(),
            scene_id=scene.id,
            shot_number=1,
            duration_seconds=5.0,
            camera_code="#Cam 01",
            lens_code="#Lens 01",
            comp_code="#Comp 01",
            light_code="#Light 01",
            act_code="#Act 01",
            speed_code="#Speed 01",
            fg_bg_layers={},
            dialogue=None,
            transition_type="NONE",
            status="PLANNED",
            created_at=datetime.now(timezone.utc),
        )
        session.add(shot)
        await session.commit()
        await session.refresh(shot)
        return [shot]

    with patch(
        "backend.app.api.v1.scenes._perform_auto_split",
        new=AsyncMock(side_effect=_fake_auto_split),
    ):
        resp = client.post(
            f"/api/v1/scenes/{scene_id}/auto-split",
            json={},
            headers=auth_headers,
        )
    assert resp.status_code == 200, resp.text
    created = resp.json()["data"]["shots"]
    assert len(created) == 1
    bindings = (created[0]["fg_bg_layers"] or {}).get("cast_bindings") or []
    assert bindings and bindings[0]["character_id"] == bima_id
