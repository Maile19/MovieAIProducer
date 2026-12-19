"""Export JSON <-> Import Preview round-trip symmetry tests.

Covers the canonical movieai_blue_screen_storyline v1.0 contract:
template download imports unchanged, a downloaded Export JSON package
(unwrapped or legacy-shaped) re-imports cleanly, 200-scene round-trips
preserve core scene fields and preserved blocks deep-equal, and
empty/corrupt payloads produce path-level diagnostics. Handler-level
tests use mocked sessions (same pattern as
test_storyline_template_import.py); no live network.
"""

import asyncio
import copy
import uuid
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from fastapi import HTTPException

from backend.app.api.v1 import export as export_api
from backend.app.api.v1 import scenes as scenes_api
from backend.app.api.v1.export import export_project_package
from backend.app.api.v1.scenes import (
    BlueprintImportStorylineRequest,
    import_blueprint_storyline,
)
from backend.app.domain.screenwriter import get_act_bounds
from backend.app.domain.storyline_template import (
    CANONICAL_SCENE_FIELDS,
    PRESERVED_BLOCK_KEYS,
    build_beat_sheet,
    build_canonical_storyline,
    build_storyline_template,
    canonical_character_spelling,
    canonical_storyline_json_schema,
    canonicalize_export_scene,
    characters_to_blue_screen,
    normalize_storyline_payload,
    strict_non_verbal_lock_for_roster,
    validate_storyline,
)

ROSTER = ["Aria", "Mother", "Ignis"]


def _bounds(total: int):
    return get_act_bounds(total, "4_act")


def _act_for(number: int, total: int) -> int:
    for idx, (start, end) in enumerate(_bounds(total), start=1):
        if start <= number <= end:
            return idx
    raise AssertionError(number)


def _canonical_scene(number: int, total: int, **overrides):
    scene = {
        "scene_number": number,
        "act": _act_for(number, total),
        "title": f"Title {number}",
        "location": f"INT. Location {number} - DAY",
        "time_of_day": "DAY" if number % 2 else "NIGHT",
        "characters_present": ["Aria", "Mother"] if number % 2 else ["Ignis"],
        "beat_goal": f"Hero pursues objective {number} against opposition",
        "conflict": f"Conflict {number} escalates",
        "plot_summary": f"Summary of scene {number} action and turn",
        "transition_out": "Hard cut on the decision",
    }
    scene.update(overrides)
    return scene


def _cast_data():
    return [
        {
            "name": "Aria",
            "role": "PROTAGONIST",
            "base_prompt": "Portrait of Aria",
            "narrative_summary": "A courier.",
            "voice_dna_profile": "Low, steady",
            "states": [],
        },
        {
            "name": "Mother",
            "role": "SUPPORTING",
            "base_prompt": "Portrait of Mother",
            "narrative_summary": "Silent guardian.",
            "voice_dna_profile": "",
            "states": [],
        },
        {
            "name": "Ignis",
            "role": "SUPPORTING",
            "base_prompt": "Portrait of Ignis",
            "narrative_summary": "Silent spark.",
            "voice_dna_profile": "",
            "states": [],
        },
    ]


def _preserved_blocks(total: int):
    return {
        "master_blueprint": {
            "slug": "custom_blueprint",
            "version": "9.0",
            "name": "Custom",
            "quality_aspects": ["x"],
            "guidance": "custom guidance",
        },
        "plant_and_payoff_map": [
            {"plant": "brass key", "payoff": "opens the vault", "payoff_scene": total}
        ],
        "director_sync": {"sync_mode": "act_aligned", "custom": "keep-me"},
        "anti_loop_markers": [{"scene_number": total, "marker": "echo_cold_open"}],
        "strict_non_verbal_lock": {
            "enabled": True,
            "characters": ["Mother", "Ignis"],
            "dialogue_mode": "NON_VERBAL_ONLY",
        },
        "render_pipeline_policy": {
            "render_pipeline": "Custom 70mm",
            "certification": "draft",
        },
    }


def _canonical_storyline(total: int = 12):
    return build_canonical_storyline(
        project_id="p-1",
        title="Film",
        premise="Premise",
        total_scenes=total,
        structure_type="4_act",
        act_bounds=_bounds(total),
        characters=characters_to_blue_screen(_cast_data()),
        scenes=[_canonical_scene(n, total) for n in range(1, total + 1)],
        **_preserved_blocks(total),
    )


def _core_scenes(scenes):
    return [
        {field: copy.deepcopy(scene.get(field)) for field in CANONICAL_SCENE_FIELDS}
        for scene in scenes
    ]


# --- Normalizer envelopes ----------------------------------------------------


@pytest.mark.parametrize(
    "make_payload,expected_from",
    [
        (lambda s: s, "scenes"),
        (lambda s: {"storyline": s}, "storyline.scenes"),
        (lambda s: {"data": s}, "data.scenes"),
        (lambda s: {"ok": True, "data": s}, "data.scenes"),
        (lambda s: {"data": {"storyline": s}}, "data.storyline.scenes"),
        (
            lambda s: {"project": {**s["project"], "scenes": s["scenes"]}},
            "project.scenes",
        ),
        (
            lambda s: {
                "project": s["project"],
                "acts": [
                    {"act_number": 1, "scenes": s["scenes"][:2]},
                    {"act_number": 2, "scenes": s["scenes"][2:]},
                ],
            },
            "acts[].scenes",
        ),
    ],
)
def test_normalize_envelopes_unwrap_to_root_scenes(make_payload, expected_from):
    canonical = _canonical_storyline()
    result = normalize_storyline_payload(make_payload(copy.deepcopy(canonical)))
    assert result["unwrapped_from"] == expected_from
    assert result["scene_count"] == 12
    assert result["inspected_paths"][0] == "scenes"
    assert _core_scenes(result["storyline"]["scenes"]) == _core_scenes(canonical["scenes"])
    if expected_from != "scenes":
        assert any("Unwrapped storyline" in w for w in result["warnings"])


def test_normalize_export_package_prefers_canonical_storyline_block():
    canonical = _canonical_storyline()
    legacy_scene = {
        "scene_number": 1,
        "act_number": 1,
        "slugline": "INT. Old Place - DAY",
        "narrative_goal": "Legacy goal",
        "speaking_character": "Aria",
        "dialogue": None,
        "transition_type": "NONE",
    }
    payload = {"data": {"storyline": canonical, "scenes": [legacy_scene]}}
    result = normalize_storyline_payload(payload)
    assert result["unwrapped_from"] == "data.storyline.scenes"
    assert result["storyline"]["scenes"][0]["plot_summary"] == "Summary of scene 1 action and turn"


def test_legacy_export_scene_shape_validates_with_derived_fields():
    """A previously-downloaded Export JSON scene (slugline/narrative_goal/
    speaking_character/transition_type only) re-imports cleanly."""
    scenes = []
    for n in range(1, 13):
        scenes.append(
            {
                "id": f"scene-{n}",
                "act_number": _act_for(n, 12),
                "scene_number": n,
                "slugline": f"INT. Location {n} - DAY",
                "narrative_goal": f"Hero pursues objective {n} against opposition",
                "duration_target": 9.0,
                "status": "PLANNED",
                "speaking_character": "Aria",
                "dialogue": f"Line of dialogue {n}",
                "transition_type": "NONE",
                "audio_lead_seconds": None,
                "shots": [],
            }
        )
    payload = {"data": {"project": {"id": "p-1", "total_scenes": 12}, "scenes": scenes}}
    errors, warnings, normalized = validate_storyline(payload, ROSTER, _bounds(12))
    assert errors == []
    assert normalized is not None
    first = normalized["scenes"][0]
    assert first["beat_goal"] == "Hero pursues objective 1 against opposition"
    assert first["plot_summary"] == "Line of dialogue 1"
    assert first["title"] == "INT. Location 1 - DAY"
    assert first["location"] == "INT. Location 1 - DAY"
    assert first["characters_present"] == ["Aria"]
    assert first["transition_out"] == ""
    assert any("alias" in w for w in warnings)
    assert normalized["unwrapped_from"] == "data.scenes"


def test_corrupt_and_empty_payloads_report_inspected_paths():
    for bad in ({}, {"scenes": []}, {"data": {"scenes": []}}, {"storyline": {}}):
        errors, _w, normalized = validate_storyline(bad, ROSTER, _bounds(12))
        assert normalized is None
        assert errors
        joined = " ".join(errors)
        assert "No scenes found" in joined
        assert "scene_count=0" in joined
        assert "inspected_paths=" in joined
        assert "data.scenes" in joined
        assert "acts[].scenes" in joined


def test_non_contiguous_scenes_report_exact_missing_numbers():
    canonical = _canonical_storyline()
    canonical["scenes"] = [s for s in canonical["scenes"] if s["scene_number"] != 5]
    canonical["total_scenes"] = 11
    canonical["project"]["total_scenes"] = 11
    errors, _w, normalized = validate_storyline(canonical, ROSTER, _bounds(11))
    assert normalized is None
    assert any("missing scene_number(s) [5]" in e for e in errors)


# --- Template + canonical builders -------------------------------------------


def test_template_download_imports_unchanged_at_200_scenes():
    template = build_storyline_template(
        project_id="p-1",
        title="Film",
        premise="Premise",
        total_scenes=200,
        structure_type="4_act",
        act_bounds=_bounds(200),
        characters=characters_to_blue_screen(_cast_data()),
        **_preserved_blocks(200),
    )
    assert template["kind"] == "movieai_blue_screen_storyline"
    assert template["template_version"] == "1.0"
    assert template["total_scenes"] == 200
    assert template["project"]["character_roster"] == ROSTER
    by_name = {c["name"]: c for c in template["characters"]}
    assert by_name["Mother"]["dialogue_mode"] == "NON_VERBAL_ONLY"
    assert by_name["Ignis"]["dialogue_mode"] == "NON_VERBAL_ONLY"
    assert by_name["Aria"]["dialogue_mode"] == "VERBAL_ALLOWED"
    assert template["strict_non_verbal_lock"]["characters"] == ["Mother", "Ignis"]
    assert template["scenes"][-1]["transition_out"].strip()
    errors, _w, normalized = validate_storyline(template, ROSTER, _bounds(200))
    assert errors == []
    assert normalized["total_scenes"] == 200
    for key in PRESERVED_BLOCK_KEYS:
        assert normalized[key] == template[key], key
    assert normalized["character_roster"] == ROSTER


def test_canonical_200_scene_round_trip_deep_equality():
    canonical = _canonical_storyline(total=200)
    errors, _w, normalized = validate_storyline(canonical, ROSTER, _bounds(200))
    assert errors == []
    assert _core_scenes(normalized["scenes"]) == _core_scenes(canonical["scenes"])
    for key in PRESERVED_BLOCK_KEYS:
        assert normalized[key] == canonical[key], key
    assert normalized["characters"] == canonical["characters"]
    # Rebuild a canonical storyline from the normalized output (the
    # re-export shape) and validate again: second cycle is lossless too.
    rebuilt = build_canonical_storyline(
        project_id="p-1",
        title="Film",
        premise="Premise",
        total_scenes=normalized["total_scenes"],
        structure_type=normalized["structure_type"],
        act_bounds=_bounds(200),
        characters=normalized["characters"],
        scenes=normalized["scenes"],
        **{key: normalized[key] for key in PRESERVED_BLOCK_KEYS},
    )
    errors2, _w2, normalized2 = validate_storyline(rebuilt, ROSTER, _bounds(200))
    assert errors2 == []
    assert _core_scenes(normalized2["scenes"]) == _core_scenes(normalized["scenes"])
    for key in PRESERVED_BLOCK_KEYS:
        assert normalized2[key] == normalized[key], key


def test_canonical_json_schema_declares_round_trip_contract():
    schema = canonical_storyline_json_schema()
    assert schema["required"] == ["template_version", "kind", "project", "characters", "scenes"]
    assert schema["properties"]["scenes"]["minItems"] == 1
    scene_required = schema["properties"]["scenes"]["items"]["required"]
    for field in ("scene_number", "beat_goal", "plot_summary", "characters_present"):
        assert field in scene_required
    modes = schema["properties"]["characters"]["items"]["properties"]["dialogue_mode"]["enum"]
    assert modes == ["VERBAL_ALLOWED", "NON_VERBAL_ONLY"]
    for key in PRESERVED_BLOCK_KEYS:
        assert key in schema["properties"]


# --- Export -> Import -> Re-export (handler level, mocked sessions) ----------


class _OneResult:
    def __init__(self, one):
        self._one = one

    def scalar_one_or_none(self):
        return self._one


class _ManyResult:
    def __init__(self, rows):
        self._rows = rows

    def scalars(self):
        return self

    def all(self):
        return list(self._rows)


def _character_fakes():
    characters = []
    for index, row in enumerate(_cast_data()):
        characters.append(
            SimpleNamespace(
                id=uuid.UUID(int=index + 1),
                name=row["name"],
                role=row["role"],
                canon_status="active",
                narrative_summary=row["narrative_summary"],
                voice_dna_profile=row["voice_dna_profile"],
                dna_seed=42,
                base_prompt=row["base_prompt"],
                sheet_metadata={},
                created_at=None,
            )
        )
    return characters


def _export_session(project, scenes, characters):
    session = MagicMock()
    session.execute = AsyncMock(
        side_effect=[
            _OneResult(None),  # bible
            _ManyResult(scenes),  # scenes
            _ManyResult([]),  # shots
            _ManyResult(characters),  # characters
            _ManyResult([]),  # states
        ]
    )
    session.add = MagicMock()
    session.commit = AsyncMock()
    return session


def _export_project(settings):
    project = SimpleNamespace(
        id=uuid.uuid4(),
        slug="film",
        title="Film",
        status="ACTIVE",
        aspect_ratio="16:9",
        target_style_code="style-1",
        operational_stage=3,
        settings=settings,
        updated_at=None,
    )
    return project


def _run_export(project, scenes, characters):
    session = _export_session(project, scenes, characters)
    status_stub = {
        "status": "DRAFT_UNVERIFIED",
        "certified": False,
        "watermark": "DRAFT / UNVERIFIED",
        "reasons": [],
        "completeness_status": "PARTIAL",
        "unknown_speakers": [],
        "unmapped_cast_scenes": [],
        "judge_status": "not_evaluated",
        "effective_score": None,
        "calibrated": False,
        "warning": "draft",
        "scale_contract": None,
    }
    with (
        patch.object(export_api, "_resolve_project", new=AsyncMock(return_value=project)),
        patch.object(export_api, "_export_status", return_value=dict(status_stub)),
    ):
        return asyncio.run(
            export_project_package(
                str(project.id),
                export_format="json",
                certification="draft",
                current_user=MagicMock(),
                session=session,
            )
        )


def _fake_import_session():
    session = MagicMock()
    session.execute = AsyncMock(return_value=_ManyResult([]))
    session.add = MagicMock()
    session.commit = AsyncMock()
    return session


def test_export_import_reexport_round_trip_200_scenes():
    total = 200
    canonical = _canonical_storyline(total=total)
    errors, _w, normalized = validate_storyline(canonical, ROSTER, _bounds(total))
    assert errors == []
    beats = build_beat_sheet(normalized["scenes"])
    treatment_in = {
        "total_scenes": total,
        "structure_type": "4_act",
        "logline": "Imported logline",
        "theme": "Theme",
        "acts": [
            {"act_number": idx, "start_scene": s, "end_scene": e, "act_title": f"Act {idx}"}
            for idx, (s, e) in enumerate(_bounds(total), start=1)
        ],
        "scene_beat_sheet": beats,
        **_preserved_blocks(total),
    }
    project_in = _export_project({"treatment": copy.deepcopy(treatment_in)})
    db_scenes = [
        SimpleNamespace(
            id=uuid.UUID(int=10000 + n),
            act_number=scene["act"],
            scene_number=n,
            slugline=f"INT. Location {n} - DAY",
            narrative_goal=scene["beat_goal"],
            duration_target=9.0,
            status="PLANNED",
            scene_metadata={},
        )
        for n, scene in enumerate(normalized["scenes"], start=1)
    ]
    characters = _character_fakes()

    exported = _run_export(project_in, db_scenes, characters)
    data = exported["data"]
    assert data["kind"] == "movieai_blue_screen_storyline"
    assert data["template_version"] == "1.0"
    assert data["storyline"]["scenes"] == canonical["scenes"]
    assert data["project"]["character_roster"] == ROSTER
    assert data["characters"][1]["dialogue_mode"] == "NON_VERBAL_ONLY"
    for key in PRESERVED_BLOCK_KEYS:
        assert data[key] == treatment_in[key], key

    # The downloaded file (verbatim package dict) imports through the
    # same validator Import Preview/the handler use.
    errors1, _w1, normalized1 = validate_storyline(exported, ROSTER, _bounds(total))
    assert errors1 == []
    assert _core_scenes(normalized1["scenes"]) == _core_scenes(canonical["scenes"])

    # Handler import of the downloaded package persists preserved blocks.
    import_project = MagicMock()
    import_project.id = project_in.id
    import_project.title = "Film"
    import_project.settings = {"treatment": {}}
    import_session = _fake_import_session()
    payload = BlueprintImportStorylineRequest(storyline=copy.deepcopy(exported))
    with (
        patch.object(scenes_api, "_resolve_project", new=AsyncMock(return_value=import_project)),
        patch.object(
            scenes_api,
            "_load_cast_with_states",
            new=AsyncMock(return_value=(_cast_data(), [], {})),
        ),
    ):
        result = asyncio.run(
            import_blueprint_storyline(
                "p-1", payload, current_user=MagicMock(), session=import_session
            )
        )
    assert result["data"]["imported"] is True
    assert result["data"]["total_scenes"] == total
    # Final-sync: Export JSON now emits the canonical storyline at the
    # document root, so immediate re-import unwraps nothing.
    assert result["data"]["unwrapped_from"] == "scenes"
    assert not any("Unwrapped storyline" in w for w in result["data"]["warnings"])
    treatment_out = import_project.settings["treatment"]
    for key in PRESERVED_BLOCK_KEYS:
        assert treatment_out[key] == treatment_in[key], key
    added = [call.args[0] for call in import_session.add.call_args_list]
    assert len(added) == total
    assert added[4].scene_metadata["plot_summary"] == "Summary of scene 5 action and turn"
    assert added[4].scene_metadata["beat_goal"] == "Hero pursues objective 5 against opposition"

    # Re-export from the imported treatment + scene rows: deep-equal core.
    reexport_project = _export_project(import_project.settings)
    reexport_project.id = import_project.id
    exported2 = _run_export(reexport_project, added, characters)
    errors2, _w2, normalized2 = validate_storyline(exported2, ROSTER, _bounds(total))
    assert errors2 == []
    assert _core_scenes(normalized2["scenes"]) == _core_scenes(normalized1["scenes"])
    for key in PRESERVED_BLOCK_KEYS:
        assert exported2["data"][key] == treatment_in[key], key


def test_import_handler_422_detail_carries_diagnostics():
    project = MagicMock()
    project.id = uuid.uuid4()
    project.title = "Film"
    project.settings = {}
    session = _fake_import_session()
    payload = BlueprintImportStorylineRequest(storyline={"scenes": []})
    with (
        patch.object(scenes_api, "_resolve_project", new=AsyncMock(return_value=project)),
        patch.object(
            scenes_api,
            "_load_cast_with_states",
            new=AsyncMock(return_value=(_cast_data(), [], {})),
        ),
        pytest.raises(HTTPException) as exc_info,
    ):
        asyncio.run(
            import_blueprint_storyline(
                "p-1", payload, current_user=MagicMock(), session=session
            )
        )
    assert exc_info.value.status_code == 422
    detail = exc_info.value.detail
    assert detail["code"] == "STORYLINE_IMPORT_INVALID"
    assert detail["scene_count"] == 0
    assert "data.scenes" in detail["inspected_paths"]
    assert any("No scenes found" in e for e in detail["errors"])
    session.commit.assert_not_awaited()


# --- Final-sync audit: envelope drift + character casing ---------------------


def _small_exported_package(total: int = 12):
    canonical = _canonical_storyline(total=total)
    errors, _w, normalized = validate_storyline(canonical, ROSTER, _bounds(total))
    assert errors == []
    treatment_in = {
        "total_scenes": total,
        "structure_type": "4_act",
        "scene_beat_sheet": build_beat_sheet(normalized["scenes"]),
        **_preserved_blocks(total),
    }
    db_scenes = [
        SimpleNamespace(
            id=uuid.UUID(int=20000 + n),
            act_number=scene["act"],
            scene_number=n,
            slugline=f"INT. Location {n} - DAY",
            narrative_goal=scene["beat_goal"],
            duration_target=9.0,
            status="PLANNED",
            scene_metadata={},
        )
        for n, scene in enumerate(normalized["scenes"], start=1)
    ]
    project_in = _export_project({"treatment": copy.deepcopy(treatment_in)})
    return _run_export(project_in, db_scenes, _character_fakes()), canonical


def test_export_package_reimports_via_root_scenes_without_unwrap_warning():
    """A fresh Export JSON download carries the canonical storyline at the
    document root, so immediate re-import needs no legacy unwrapping;
    a genuinely legacy file (data.scenes only) still unwraps + warns."""
    exported, canonical = _small_exported_package()
    assert exported["kind"] == "movieai_blue_screen_storyline"
    assert exported["template_version"] == "1.0"
    assert exported["scenes"] == canonical["scenes"]
    assert exported["scenes"] == exported["data"]["storyline"]["scenes"]
    assert exported["project"]["character_roster"] == ROSTER

    result = normalize_storyline_payload(exported)
    assert result["unwrapped_from"] == "scenes"
    assert not any("Unwrapped storyline" in w for w in result["warnings"])

    errors, warnings, normalized = validate_storyline(exported, ROSTER, _bounds(12))
    assert errors == []
    assert normalized["unwrapped_from"] == "scenes"
    assert not any("Unwrapped storyline" in w for w in warnings)
    assert _core_scenes(normalized["scenes"]) == _core_scenes(canonical["scenes"])

    legacy_only = {"data": {"scenes": copy.deepcopy(exported["data"]["scenes"])}}
    legacy_result = normalize_storyline_payload(legacy_only)
    assert legacy_result["unwrapped_from"] == "data.scenes"
    assert any("Unwrapped storyline" in w for w in legacy_result["warnings"])


def test_character_casing_canonicalization_across_layers():
    """Lowercase 'ignis' drift normalizes to canonical 'Ignis' in scenes,
    matched lists, characters, roster, and the strict lock — with the
    verbatim entry preserved in warnings for audit traceability."""
    assert canonical_character_spelling("ignis", ["Ignis"]) == "Ignis"
    assert canonical_character_spelling("ignis", []) == "Ignis"
    assert canonical_character_spelling("aria", ["Aria"]) == "Aria"
    assert canonical_character_spelling("Ghost NPC", ["Aria"]) == "Ghost NPC"
    assert strict_non_verbal_lock_for_roster(["ignis", "Mother"])["characters"] == [
        "Ignis",
        "Mother",
    ]

    storyline = _canonical_storyline(total=12)
    storyline["scenes"][0]["characters_present"] = ["ignis"]
    storyline["scenes"][1]["characters_present"] = ["IGNIS", "aria"]
    for character in storyline["characters"]:
        if character["name"] == "Ignis":
            character["name"] = "ignis"
    storyline["project"]["character_roster"] = ["Aria", "Mother", "ignis"]
    storyline["strict_non_verbal_lock"]["characters"] = ["Mother", "ignis"]

    errors, warnings, normalized = validate_storyline(storyline, ROSTER, _bounds(12))
    assert errors == []
    assert normalized["scenes"][0]["characters_present"] == ["Ignis"]
    assert normalized["scenes"][1]["characters_present"] == ["Ignis", "Aria"]
    assert "Ignis" in normalized["characters_matched"]
    assert "ignis" not in normalized["characters_matched"]
    assert normalized["unknown_characters"] == []
    assert any("'ignis'" in w and "canonical lock spelling 'Ignis'" in w for w in warnings)
    assert any("'aria'" in w and "roster spelling 'Aria'" in w for w in warnings)
    assert {c["name"] for c in normalized["characters"]} == set(ROSTER)
    assert normalized["character_roster"] == ROSTER
    assert normalized["strict_non_verbal_lock"]["characters"] == ["Mother", "Ignis"]
    assert any("'ignis' -> 'Ignis'" in w for w in warnings)

    # Unknown locked variant (roster has no Ignis): canonical spelling is
    # preserved as the unknown name so roster auto-sync creates 'Ignis'.
    errors2, warnings2, normalized2 = validate_storyline(
        storyline, ["Aria", "Mother"], _bounds(12)
    )
    assert errors2 == []
    assert normalized2["unknown_characters"] == ["Ignis"]
    # Scenes 1-2 carry the drifted variants; every even scene carries Ignis.
    assert normalized2["unknown_character_scenes"] == {
        "Ignis": [1, 2, 4, 6, 8, 10, 12]
    }
    assert any("'ignis'" in w for w in warnings2)

    # Lowercase roster row itself: matched display still canonical.
    _e3, _w3, normalized3 = validate_storyline(
        storyline, ["Aria", "Mother", "ignis"], _bounds(12)
    )
    assert "Ignis" in normalized3["characters_matched"]
    assert "ignis" not in normalized3["characters_matched"]

    # Export canonicalizer never re-emits casing drift.
    beat = {"scene_number": 1, "characters_present": ["ignis"]}
    canonical_scene = canonicalize_export_scene(
        {"scene_number": 1, "slugline": "INT. X - DAY"}, beat, roster_names=ROSTER
    )
    assert canonical_scene["characters_present"] == ["Ignis"]
    speaker_scene = canonicalize_export_scene(
        {"scene_number": 1, "slugline": "INT. X - DAY", "speaking_character": "ignis"},
        None,
        roster_names=["ignis"],
    )
    assert speaker_scene["characters_present"] == ["Ignis"]

    # Builder invariant: drifted inputs build canonical outputs.
    built = build_canonical_storyline(
        project_id="p-1",
        title="Film",
        premise="Premise",
        total_scenes=1,
        structure_type="4_act",
        act_bounds=[(1, 1)],
        characters=[{"name": "ignis", "dialogue_mode": "NON_VERBAL_ONLY"}],
        scenes=[{"scene_number": 1, "characters_present": ["ignis"]}],
    )
    assert built["characters"][0]["name"] == "Ignis"
    assert built["project"]["character_roster"] == ["Ignis"]
    assert built["scenes"][0]["characters_present"] == ["Ignis"]


# --- Full-export upgrade: root completeness, director extras, closing ----


def test_full_export_root_manifest_and_legacy_parity():
    exported, _canonical = _small_exported_package(total=12)
    # Root mirrors legacy data for the promoted project-level blocks.
    assert exported["export_status"] == exported["data"]["export_status"]
    assert exported["bible"] == exported["data"]["bible"]
    assert exported["scenes"] == exported["data"]["storyline"]["scenes"]
    assert [c["name"] for c in exported["characters"]] == [
        c["name"] for c in exported["data"]["characters"]
    ] == ROSTER
    manifest = exported["export_manifest"]
    assert manifest["manifest_version"] == "1.0"
    assert manifest["kind"] == "movieai_blue_screen_storyline"
    assert manifest["template_version"] == "1.0"
    assert isinstance(manifest["exported_at"], str) and manifest["exported_at"]
    assert manifest["source_project_id"] == exported["data"]["project"]["id"]
    assert manifest["source_project_slug"] == exported["data"]["project"]["slug"]
    assert manifest["certification"] == "draft"
    assert manifest["total_scenes"] == 12
    assert manifest["character_roster"] == ROSTER
    refs = manifest["references"]
    assert refs["scene_count"] == 12
    assert refs["shot_count"] == 0
    assert refs["character_count"] == len(ROSTER)
    assert refs["bible_version"] is None
    assert refs["generation_run_ref"] is None
    assert refs["binaries_included"] is False
    assert refs["render_logs_included"] is False
    # Manifest/root extras do not disturb the import normalizer.
    errors, _w, normalized = validate_storyline(exported, ROSTER, _bounds(12))
    assert errors == []
    assert normalized["unwrapped_from"] == "scenes"


def test_director_extras_and_fade_out_200_round_trip():
    total = 200
    canonical = _canonical_storyline(total=total)
    for scene in canonical["scenes"]:
        n = scene["scene_number"]
        scene["director_note"] = f"note-{n}"
        scene["camera_blocking"] = f"blocking-{n}"
        scene["mood"] = "tense"
        scene["tags"] = [f"tag-{n}"]
    canonical["scenes"][-1]["transition_out"] = "FADE OUT."
    markers = [{"scene_number": n, "marker": "escalation"} for n in (55, 65, 113, 158)]
    canonical["anti_loop_markers"] = markers

    errors, _w, normalized = validate_storyline(canonical, ROSTER, _bounds(total))
    assert errors == []
    assert normalized["scenes"][54]["director_note"] == "note-55"
    assert normalized["scenes"][54]["tags"] == ["tag-55"]
    assert normalized["anti_loop_markers"] == markers
    beats = build_beat_sheet(normalized["scenes"])
    assert beats[54]["camera_blocking"] == "blocking-55"
    assert beats[54]["mood"] == "tense"

    treatment_in = {
        "total_scenes": total,
        "structure_type": "4_act",
        "scene_beat_sheet": beats,
        **_preserved_blocks(total),
        "anti_loop_markers": markers,
    }
    db_scenes = [
        SimpleNamespace(
            id=uuid.UUID(int=30000 + n),
            act_number=scene["act"],
            scene_number=n,
            slugline=f"INT. Location {n} - DAY",
            narrative_goal=scene["beat_goal"],
            duration_target=9.0,
            status="PLANNED",
            scene_metadata={},
        )
        for n, scene in enumerate(normalized["scenes"], start=1)
    ]
    exported = _run_export(
        _export_project({"treatment": copy.deepcopy(treatment_in)}),
        db_scenes,
        _character_fakes(),
    )
    assert exported["scenes"][54]["director_note"] == "note-55"
    assert exported["scenes"][54]["camera_blocking"] == "blocking-55"
    assert exported["scenes"][54]["mood"] == "tense"
    assert exported["scenes"][54]["tags"] == ["tag-55"]
    assert exported["scenes"][-1]["transition_out"] == "FADE OUT."
    assert exported["anti_loop_markers"] == markers
    assert exported["data"]["anti_loop_markers"] == markers

    errors2, _w2, normalized2 = validate_storyline(exported, ROSTER, _bounds(total))
    assert errors2 == []
    assert normalized2["scenes"][112]["director_note"] == "note-113"
    assert normalized2["scenes"][-1]["transition_out"] == "FADE OUT."
    assert normalized2["anti_loop_markers"] == markers


def test_builder_fade_out_and_antiloop_hardening():
    def _scene(number, transition="__missing__"):
        scene = {
            "scene_number": number,
            "act": 1,
            "title": f"T{number}",
            "location": "INT. X - DAY",
            "characters_present": [],
            "beat_goal": f"Goal {number}",
            "plot_summary": f"Summary {number}",
        }
        if transition != "__missing__":
            scene["transition_out"] = transition
        return scene

    markers = [{"scene_number": n, "marker": "escalation"} for n in (55, 65, 113, 158)]
    built = build_canonical_storyline(
        project_id="p-1", title="Film", premise="P", total_scenes=2,
        structure_type="4_act", act_bounds=[(1, 2)], characters=[],
        scenes=[_scene(1, ""), _scene(2)], anti_loop_markers=markers,
    )
    assert built["scenes"][0]["transition_out"] == ""
    assert built["scenes"][1]["transition_out"] == "FADE OUT."
    assert built["anti_loop_markers"] == markers

    wrapped = build_canonical_storyline(
        project_id="p-1", title="Film", premise="P", total_scenes=1,
        structure_type="4_act", act_bounds=[(1, 1)], characters=[],
        scenes=[_scene(1, "CUT TO BLACK.")],
        anti_loop_markers={"markers": markers},
    )
    assert wrapped["scenes"][0]["transition_out"] == "CUT TO BLACK."
    assert wrapped["anti_loop_markers"] == markers

    defaulted = build_canonical_storyline(
        project_id="p-1", title="Film", premise="P", total_scenes=1,
        structure_type="4_act", act_bounds=[(1, 1)], characters=[],
        scenes=[_scene(1, "")],
    )
    assert [m["scene_number"] for m in defaulted["anti_loop_markers"]] == [1]
    assert defaulted["scenes"][0]["transition_out"] == "FADE OUT."


def test_validate_warns_on_missing_closing_transition():
    storyline = _canonical_storyline(total=12)
    storyline["scenes"][-1]["transition_out"] = ""
    errors, warnings, normalized = validate_storyline(storyline, ROSTER, _bounds(12))
    assert errors == []
    assert normalized["scenes"][-1]["transition_out"] == ""
    assert any(
        "closing scene has no transition_out" in w and "FADE OUT." in w for w in warnings
    )
