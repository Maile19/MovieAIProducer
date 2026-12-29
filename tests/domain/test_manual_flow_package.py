from __future__ import annotations

from backend.app.domain.manual_flow_package import (
    build_manual_flow_package,
    resolve_local_media_path,
)


def test_manual_flow_package_strips_tags_splits_audio_and_flags_missing_refs() -> None:
    project = {
        "id": "p1",
        "title": "Titan",
        "aspect_ratio": "16:9",
        "target_style_code": "#Style 05",
        "settings": {"treatment": {"acts": [1, 2, 3, 4]}},
    }
    bible = {
        "style_parameters": {
            "master_style_code": "#Style 05",
            "aesthetic_directives": "Crisp cyberpunk cel-shading",
            "color_grade_emulation": "Teal and amber neon",
        },
        "world_rules": {
            "units": ["Seraph-9", "Aegis-0"],
            "negative_prompts": "chibi proportions",
        },
    }
    scene = {
        "id": "s2",
        "act_number": 1,
        "scene_number": 2,
        "slugline": "EXT. NEO-TOKYO SKYBRIDGE - NIGHT",
        "narrative_goal": "Kaito pins Aegis-0 with Seraph-9 while Ren burns the blade.",
        "duration_target": 8.4,
        "scene_metadata": {"speaking_character": "Kaito Ashida"},
    }
    shots = [
        {
            "id": "sh1",
            "shot_number": 1,
            "duration_seconds": 4.2,
            "camera_code": "#Cam 01",
            "lens_code": "#Lens 01",
            "comp_code": "#Comp 01",
            "light_code": "#Light 01",
            "speed_code": "#Speed 04",
            "transition_type": "HARD_CUT",
            "fg_bg_layers": {
                "cast_bindings": [
                    {"character_id": "c-kaito", "name": "Kaito Ashida", "state_code": "#State 01"},
                    {"character_id": "c-ren", "name": "Ren", "state_code": "#State 01"},
                ],
                "time_segments": [
                    {
                        "start_sec": 0.0,
                        "end_sec": 2.1,
                        "action": "Seraph-9 pins Aegis-0 across the bridge.",
                        "speed_code": "#Speed 03",
                        "ambience": "High wind",
                        "foley": "Rain tick on armor",
                        "sfx": "[SFX: clean thruster whistle]",
                        "dialogue": "",
                    },
                    {
                        "start_sec": 2.1,
                        "end_sec": 4.2,
                        "action": "Kaito holds the pin.",
                        "speed_code": "#Speed 04",
                        "ambience": "Calm comm bed",
                        "foley": "Armor kiss",
                        "sfx": "[SFX: soft magnetic clamp]",
                        "dialogue": "Hold still for me.",
                        "dialogue_start_sec": 0.3,
                        "dialogue_end_sec": 1.9,
                        "transition_type": "L_CUT",
                    },
                ],
            },
        }
    ]
    characters = [
        {"id": "c-kaito", "name": "Kaito Ashida", "role": "FOIL", "base_prompt": "Silver pilot suit"},
        {"id": "c-ren", "name": "Ren", "role": "PROTAGONIST", "base_prompt": "Scarred flight jacket"},
    ]
    states_by_char = {
        "c-kaito": [{"state_code": "#State 01", "wardrobe": "White flight armor", "image_url": None}],
        "c-ren": [{"state_code": "#State 01", "wardrobe": "Dark pilot suit", "image_url": None}],
    }

    pkg = build_manual_flow_package(
        project=project,
        bible=bible,
        scene=scene,
        shots=shots,
        characters=characters,
        states_by_char=states_by_char,
    )

    vp = pkg["visual_prompt"]
    for forbidden in ("#Cam", "#Lens", "#Comp", "#Light", "#Speed", "#Style", "#State", "[SFX:", "foley:", "VISUAL:", "AUDIO:", "Pacing:"):
        assert forbidden not in vp
    assert "high-speed kinetic camera tracking" in vp
    assert "Kaito Ashida" in vp
    assert "Ren" in vp
    assert "Seraph-9" in vp
    assert "Aegis-0" in vp
    assert "Crisp cyberpunk cel-shading" in vp

    cue_text = pkg["audio_cue_sheet"]["formatted_text"]
    assert "[SFX: clean thruster whistle]" in cue_text
    assert "Hold still for me." in cue_text
    assert "L_CUT" in cue_text

    names = {e["name"] for e in pkg["detected_entities"]}
    assert {"Kaito Ashida", "Ren", "Seraph-9", "Aegis-0"} <= names
    for ent in pkg["detected_entities"]:
        assert ent["missing_assets"]

    audit = pkg["duration_audit"]
    assert audit["short_shots"] == []
    assert len(audit["intra_shot_beats"]) == 2


def test_resolve_local_media_path_rejects_traversal() -> None:
    assert resolve_local_media_path("/media/images/../../etc/passwd") is None
    assert resolve_local_media_path("https://example.com/foo.png") is None
