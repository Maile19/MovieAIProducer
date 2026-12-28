"""Storyline template export + JSON import validation/persistence tests.

Pure validation/template tests plus direct handler calls with a mocked
session (same pattern as test_generate_scene_range.py); no live network.
"""

import asyncio
import uuid
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from fastapi import HTTPException

from backend.app.api.v1 import scenes as scenes_api
from backend.app.api.v1.scenes import (
    BlueprintImportStorylineRequest,
    get_blueprint_storyline_template,
    import_blueprint_storyline,
)
from backend.app.domain.scene_beat_sheet import SceneBeat
from backend.app.domain.screenwriter import get_act_bounds
from backend.app.domain.screenwriter_v61_content import CANONICAL_QUALITY_ASPECTS
from backend.app.domain.storyline_template import (
    build_beat_sheet,
    build_slugline,
    build_storyline_template,
    characters_to_blue_screen,
    clamp_total_scenes,
    validate_storyline,
)
from backend.app.infrastructure.database.models.story import SceneModel

ROSTER = ["Aria", "Ben", "Citra"]


def _act_for(number: int, total: int = 12) -> int:
    for idx, (start, end) in enumerate(get_act_bounds(total, "4_act"), start=1):
        if start <= number <= end:
            return idx
    raise AssertionError(number)


def _scene(number: int, total: int = 12, **overrides):
    scene = {
        "scene_number": number,
        "act": _act_for(number, total),
        "title": f"Title {number}",
        "location": f"Location {number}",
        "time_of_day": "DAY" if number % 2 else "NIGHT",
        "characters_present": ["Aria", "Ben"],
        "beat_goal": f"Hero pursues objective {number} against opposition",
        "conflict": f"Conflict {number} escalates",
        "plot_summary": f"Summary of scene {number} action and turn",
        "transition_out": "Hard cut on the decision",
    }
    scene.update(overrides)
    return scene


def _storyline(total: int = 12, scenes=None, **overrides):
    payload = {
        "template_version": "1.0",
        "kind": "movieai_blue_screen_storyline",
        "project": {"id": "p-1", "title": "Film", "total_scenes": total, "structure_type": "4_act"},
        "total_scenes": total,
        "scenes": scenes if scenes is not None else [_scene(n, total) for n in range(1, total + 1)],
    }
    payload.update(overrides)
    return payload


def _bounds(total: int = 12):
    return get_act_bounds(total, "4_act")


def _cast_data():
    return [
        {
            "name": "Aria",
            "role": "PROTAGONIST",
            "base_prompt": "Portrait of Aria, Indonesian woman in her thirties",
            "narrative_summary": "A courier who never refuses a delivery.",
            "voice_dna_profile": "Low, steady, dry humor",
            "states": [
                {
                    "state_code": "#State 02",
                    "state_label": "Street Worn",
                    "wardrobe": "Dusty courier jacket",
                    "injuries_and_wear": "Scraped knuckles",
                    "expression_anchor": "Tired focus",
                }
            ],
        },
        {
            "name": "Ben",
            "role": "ANTAGONIST",
            "base_prompt": "",
            "narrative_summary": "",
            "voice_dna_profile": "",
            "states": [],
        },
    ]


# --- Pure validation: numbering ----------------------------------------------


def test_validate_ok_contiguous():
    errors, _warnings, normalized = validate_storyline(_storyline(), ROSTER, _bounds())
    assert errors == []
    assert normalized is not None
    assert normalized["total_scenes"] == 12
    assert [s["scene_number"] for s in normalized["scenes"]] == list(range(1, 13))
    assert normalized["characters_matched"] == ["Aria", "Ben"]


def test_validate_gap_fails():
    scenes = [_scene(n) for n in [1, 2, 3, 4, 6, 7, 8, 9, 10, 11, 12]]
    errors, _w, normalized = validate_storyline(_storyline(scenes=scenes, total_scenes=11), ROSTER, _bounds(11))
    assert normalized is None
    assert any("missing scene_number" in e and "5" in e for e in errors)


def test_validate_duplicate_fails():
    scenes = [_scene(n) for n in range(1, 13)]
    scenes[4] = _scene(4)
    errors, _w, normalized = validate_storyline(_storyline(scenes=scenes), ROSTER, _bounds())
    assert normalized is None
    assert any("duplicate" in e for e in errors)


@pytest.mark.parametrize("bad_number", ["1", 1.0, True, None])
def test_validate_non_int_scene_number_fails(bad_number):
    scenes = [_scene(n) for n in range(1, 13)]
    scenes[0] = _scene(1, scene_number=bad_number)
    errors, _w, normalized = validate_storyline(_storyline(scenes=scenes), ROSTER, _bounds())
    assert normalized is None
    assert any("scene_number must be an integer" in e for e in errors)


def test_validate_declared_total_mismatch_fails():
    errors, _w, normalized = validate_storyline(_storyline(total_scenes=50), ROSTER, _bounds())
    assert normalized is None
    assert any("declared total_scenes (50)" in e for e in errors)


def test_validate_project_block_total_mismatch_fails():
    payload = _storyline()
    del payload["total_scenes"]
    payload["project"] = {"total_scenes": 9}
    errors, _w, normalized = validate_storyline(payload, ROSTER, _bounds())
    assert normalized is None
    assert any("declared total_scenes (9)" in e for e in errors)


@pytest.mark.parametrize("bad", [{}, {"scenes": []}, {"scenes": "nope"}, ["x"], None])
def test_validate_missing_scenes_fails(bad):
    errors, _w, normalized = validate_storyline(bad, ROSTER, _bounds())
    assert normalized is None
    assert errors


# --- Pure validation: required fields, characters, acts -----------------------


@pytest.mark.parametrize("field", ["title", "location", "beat_goal", "plot_summary"])
def test_validate_required_field_empty_fails(field):
    scenes = [_scene(n) for n in range(1, 13)]
    scenes[2] = _scene(3, **{field: "  "})
    errors, _w, normalized = validate_storyline(_storyline(scenes=scenes), ROSTER, _bounds())
    assert normalized is None
    assert any(f"'{field}'" in e and "scene 3" in e for e in errors)


def test_validate_unknown_character_warns_and_preserves_name():
    # Roster drift is a WARNING (not a hard error): the name is preserved
    # verbatim in the scene so the user can auto-sync the roster or fix
    # the exact scenes listed in the warning.
    scenes = [_scene(n) for n in range(1, 13)]
    scenes[0] = _scene(1, characters_present=["Aria", "Ghost NPC"])
    errors, warnings, normalized = validate_storyline(_storyline(scenes=scenes), ROSTER, _bounds())
    assert errors == []
    assert normalized is not None
    assert normalized["scenes"][0]["characters_present"] == ["Aria", "Ghost NPC"]
    assert normalized["unknown_characters"] == ["Ghost NPC"]
    assert normalized["unknown_character_scenes"] == {"Ghost NPC": [1]}
    assert any("Ghost NPC" in w and "scenes [1]" in w for w in warnings)


def test_validate_character_case_normalized_with_warning():
    scenes = [_scene(n) for n in range(1, 13)]
    scenes[0] = _scene(1, characters_present=["aria", "BEN"])
    errors, warnings, normalized = validate_storyline(_storyline(scenes=scenes), ROSTER, _bounds())
    assert errors == []
    assert normalized["scenes"][0]["characters_present"] == ["Aria", "Ben"]
    assert any("normalized" in w for w in warnings)


def test_validate_act_derived_when_missing():
    scenes = [_scene(n) for n in range(1, 13)]
    del scenes[11]["act"]
    errors, warnings, normalized = validate_storyline(_storyline(scenes=scenes), ROSTER, _bounds())
    assert errors == []
    assert normalized["scenes"][11]["act"] == 4
    assert any("derived act 4" in w for w in warnings)


def test_validate_act_derived_across_boundary_when_out_of_range():
    scenes = [_scene(n) for n in range(1, 13)]
    scenes[2]["act"] = 4  # scene 3 belongs to Act 1 for 12 scenes / 4 acts
    scenes[3]["act"] = 1  # scene 4 belongs to Act 2
    errors, warnings, normalized = validate_storyline(_storyline(scenes=scenes), ROSTER, _bounds())
    assert errors == []
    by_number = {s["scene_number"]: s["act"] for s in normalized["scenes"]}
    assert by_number[3] == 1
    assert by_number[4] == 2
    assert by_number[12] == 4
    assert any("outside the act bounds" in w for w in warnings)


def test_validate_optional_fields_filled_with_warnings():
    scenes = [_scene(n) for n in range(1, 13)]
    for key in ("conflict", "time_of_day", "transition_out"):
        del scenes[0][key]
    del scenes[0]["characters_present"]
    errors, warnings, normalized = validate_storyline(_storyline(scenes=scenes), ROSTER, _bounds())
    assert errors == []
    first = normalized["scenes"][0]
    assert first["conflict"] == first["time_of_day"] == first["transition_out"] == ""
    assert first["characters_present"] == []
    assert any("missing optional field 'conflict'" in w for w in warnings)


def test_validate_alias_fields_accepted():
    scenes = [_scene(n) for n in range(1, 13)]
    first = scenes[0]
    first["narrative_goal"] = first.pop("beat_goal")
    first["summary"] = first.pop("plot_summary")
    errors, warnings, normalized = validate_storyline(_storyline(scenes=scenes), ROSTER, _bounds())
    assert errors == []
    assert normalized["scenes"][0]["beat_goal"].startswith("Hero pursues objective 1")
    assert any("alias" in w for w in warnings)


def test_validate_plant_map_invalid_entries_dropped():
    payload = _storyline(
        plant_and_payoff_map=[
            {"plant": "brass key", "payoff": "key opens the vault", "payoff_scene": 12},
            {"plant": "bad", "payoff": "nowhere", "payoff_scene": 99},
            {"plant": "", "payoff": "x", "payoff_scene": 2},
        ]
    )
    errors, warnings, normalized = validate_storyline(payload, ROSTER, _bounds())
    assert errors == []
    assert normalized["plant_and_payoff_map"] == [
        {"plant": "brass key", "payoff": "key opens the vault", "payoff_scene": 12}
    ]
    assert any("plant_and_payoff_map" in w for w in warnings)


def test_validate_roundtrip_from_template_shape():
    """A template with required fields filled validates cleanly."""
    template = build_storyline_template(
        project_id="p-1",
        title="Film",
        premise="Premise",
        total_scenes=12,
        structure_type="4_act",
        act_bounds=_bounds(),
        characters=characters_to_blue_screen(_cast_data()),
    )
    for slot in template["scenes"]:
        slot.update(
            title=f"T{slot['scene_number']}",
            location=f"L{slot['scene_number']}",
            beat_goal=f"Goal {slot['scene_number']}",
            plot_summary=f"Summary {slot['scene_number']}",
            characters_present=["Aria"],
        )
    errors, _w, normalized = validate_storyline(template, ["Aria", "Ben"], _bounds())
    assert errors == []
    assert normalized["characters_matched"] == ["Aria"]


# --- Template building ---------------------------------------------------------


def test_template_contains_roster_with_five_states_and_n_slots():
    template = build_storyline_template(
        project_id="p-1",
        title="Film",
        premise="A premise",
        total_scenes=12,
        structure_type="4_act",
        act_bounds=_bounds(),
        characters=characters_to_blue_screen(_cast_data()),
    )
    assert template["template_version"] == "1.0"
    assert template["kind"] == "movieai_blue_screen_storyline"
    assert template["project"]["total_scenes"] == 12
    assert template["project"]["act_bounds"] == [
        {"act_number": 1, "start_scene": 1, "end_scene": 3},
        {"act_number": 2, "start_scene": 4, "end_scene": 6},
        {"act_number": 3, "start_scene": 7, "end_scene": 9},
        {"act_number": 4, "start_scene": 10, "end_scene": 12},
    ]
    assert len(template["scenes"]) == 12
    assert template["scenes"][2]["act"] == 1
    assert template["scenes"][3]["act"] == 2
    assert template["scenes"][11]["act"] == 4
    assert [c["name"] for c in template["characters"]] == ["Aria", "Ben"]
    for character in template["characters"]:
        assert [s["state_number"] for s in character["states"]] == [1, 2, 3, 4, 5]
        assert "#D4D4D4" in character["base_visual_prompt"]
    assert template["master_blueprint"]["slug"] == "master_screenwriter_blueprint"
    assert template["master_blueprint"]["quality_aspects"] == list(CANONICAL_QUALITY_ASPECTS)
    assert template["instructions"]["rules"]
    assert all(1 <= p["payoff_scene"] <= 12 for p in template["plant_and_payoff_map"])
    # Canonical round-trip shape: root total mirrors project, roster and
    # preserved blocks are declared, and scene slots are minimal-valid
    # (non-empty required fields, closing transition_out) so the
    # untouched template itself imports cleanly.
    assert template["total_scenes"] == 12
    assert template["project"]["character_roster"] == ["Aria", "Ben"]
    assert isinstance(template["director_sync"], list)
    assert len(template["director_sync"]) == 12
    assert template["director_sync"][0]["recommended_character_state"] == "#State 01"
    assert template["director_sync"][0]["backdrop_policy"] == "studio_gray_D4D4D4"
    assert template["anti_loop_markers"]
    assert template["render_pipeline_policy"]["render_pipeline"]
    assert template["strict_non_verbal_lock"] == {
        "enabled": False,
        "characters": [],
        "dialogue_mode": "NON_VERBAL_ONLY",
    }
    for character in template["characters"]:
        assert character["dialogue_mode"] == "VERBAL_ALLOWED"
    for slot in template["scenes"]:
        for field in ("title", "location", "beat_goal", "plot_summary", "transition_out"):
            assert slot[field].strip(), (slot["scene_number"], field)
    errors, _w, normalized = validate_storyline(template, ["Aria", "Ben"], _bounds())
    assert errors == []
    assert normalized["total_scenes"] == 12


def test_blue_screen_partial_states_filled_and_mapped():
    blue = characters_to_blue_screen(_cast_data())
    aria = blue[0]
    assert aria["narrative_summary"].startswith("A courier")
    state2 = aria["states"][1]
    assert state2["state_label"] == "Street Worn"
    assert state2["wardrobe"] == "Dusty courier jacket"
    assert state2["physical_damage"] == "Scraped knuckles"
    assert state2["emotional_anchor"] == "Tired focus"
    assert aria["states"][0]["state_label"] == "Normal Baseline"
    assert aria["states"][4]["state_label"] == "Climax / Metamorphosis"
    # Ben has no DB states/prompt: defaults still emit 5 states + backdrop prompt.
    ben = blue[1]
    assert len(ben["states"]) == 5
    assert "Ben" in ben["base_visual_prompt"] and "#D4D4D4" in ben["base_visual_prompt"]


def test_clamp_total_scenes_bounds():
    assert clamp_total_scenes(2) == 12
    assert clamp_total_scenes(9999) == 500
    assert clamp_total_scenes(50) == 50
    assert clamp_total_scenes("bad") == 50
    assert clamp_total_scenes(None, default=20) == 20


def test_build_slugline_variants():
    assert build_slugline("Cafe", "night", "T") == "INT. Cafe - NIGHT"
    assert build_slugline("EXT. Street - DAY", "", "T") == "EXT. Street - DAY"
    assert build_slugline("", "", "Title Only") == "INT. Title Only - DAY"
    assert len(build_slugline("x" * 400, "DAY")) == 255
    assert (
        build_slugline("INT. DRILL SHAFT - WHITEOUT (COLD OPEN)", "WHITEOUT")
        == "INT. DRILL SHAFT - WHITEOUT (COLD OPEN)"
    )
    assert (
        build_slugline("EXT. RECLAIMED COAST - DAY (ACT I: ORDINARY WORLD BEGINS)", "DAY")
        == "EXT. RECLAIMED COAST - DAY (ACT I: ORDINARY WORLD BEGINS)"
    )


def test_build_beat_sheet_mapping():
    errors, _w, normalized = validate_storyline(_storyline(), ROSTER, _bounds())
    assert errors == []
    beats = build_beat_sheet(normalized["scenes"])
    assert len(beats) == 12
    first = beats[0]
    assert first["scene_number"] == 1
    assert first["narrative_goal"] == normalized["scenes"][0]["beat_goal"]
    assert first["dramatic_objective"] == first["narrative_goal"]
    assert first["information_revealed"] == normalized["scenes"][0]["plot_summary"]
    assert first["characters_present"] == ["Aria", "Ben"]
    assert first["slugline"].startswith("INT.")
    # Stored beats still parse through the SceneBeat model.
    assert SceneBeat(**{k: v for k, v in first.items() if k in SceneBeat.model_fields}).scene_number == 1


# --- Handler-level tests (mocked session) --------------------------------------


class _FakeResult:
    def __init__(self, rows):
        self._rows = rows

    def scalars(self):
        return self

    def all(self):
        return list(self._rows)


def _fake_project(settings=None):
    project = MagicMock()
    project.id = uuid.uuid4()
    project.title = "Fake Film"
    project.settings = settings if settings is not None else {}
    return project


def _fake_session(existing_scenes=()):
    session = MagicMock()
    session.execute = AsyncMock(return_value=_FakeResult(list(existing_scenes)))
    session.add = MagicMock()
    session.commit = AsyncMock()
    return session


def _patched(project, session, cast=None):
    return (
        patch.object(scenes_api, "_resolve_project", new=AsyncMock(return_value=project)),
        patch.object(
            scenes_api,
            "_load_cast_with_states",
            new=AsyncMock(return_value=(cast if cast is not None else _cast_data(), [], {})),
        ),
    )


def test_template_handler_defaults_from_treatment_and_clamps():
    project = _fake_project(
        settings={
            "treatment": {
                "total_scenes": 20,
                "structure_type": "3_act",
                "logline": "Treatment logline premise",
            }
        }
    )
    session = _fake_session()
    p_resolve, p_cast = _patched(project, session)
    with p_resolve, p_cast:
        template = asyncio.run(
            get_blueprint_storyline_template("p-1", None, current_user=MagicMock(), session=session)
        )
    assert template["project"]["total_scenes"] == 20
    assert template["project"]["structure_type"] == "3_act"
    assert template["project"]["premise"] == "Treatment logline premise"
    assert len(template["scenes"]) == 20
    assert [c["name"] for c in template["characters"]] == ["Aria", "Ben"]

    with p_resolve, p_cast:
        clamped = asyncio.run(
            get_blueprint_storyline_template("p-1", 3, current_user=MagicMock(), session=session)
        )
    assert clamped["project"]["total_scenes"] == 12
    assert len(clamped["scenes"]) == 12


def test_import_handler_persists_treatment_and_upserts_scenes():
    existing_scene = SimpleNamespace(
        scene_number=1,
        act_number=1,
        slugline="OLD SLUGLINE",
        narrative_goal="old goal",
        scene_metadata={"keep_meta": True, "title": "Stale"},
        status="QC_PASSED",
    )
    project = _fake_project(
        settings={
            "treatment": {
                "logline": "Old logline",
                "theme": "Old theme",
                "total_scenes": 50,
                "custom_key": "keep-me",
                "plant_and_payoff_map": [{"plant": "old", "payoff": "old payoff", "payoff_scene": 50}],
            }
        }
    )
    session = _fake_session(existing_scenes=[existing_scene])
    p_resolve, p_cast = _patched(project, session)
    payload_dict = _storyline(
        logline="Imported logline",
        theme="Imported theme",
        acts=[{"act_number": 1, "act_title": "Ignition", "dramatic_goal": "Spark", "key_beat": "First spark"}],
        plant_and_payoff_map=[{"plant": "brass key", "payoff": "opens vault", "payoff_scene": 12}],
    )
    payload = BlueprintImportStorylineRequest(storyline=payload_dict)
    with p_resolve, p_cast:
        result = asyncio.run(
            import_blueprint_storyline("p-1", payload, current_user=MagicMock(), session=session)
        )

    data = result["data"]
    assert data["imported"] is True
    assert data["treatment_updated"] is True
    assert data["total_scenes"] == 12
    assert data["characters_matched"] == ["Aria", "Ben"]
    assert isinstance(data["warnings"], list)
    session.commit.assert_awaited_once()

    treatment = project.settings["treatment"]
    assert treatment["custom_key"] == "keep-me"
    assert treatment["logline"] == "Imported logline"
    assert treatment["theme"] == "Imported theme"
    assert treatment["total_scenes"] == 12
    assert treatment["structure_type"] == "4_act"
    assert treatment["acts"][0]["start_scene"] == 1 and treatment["acts"][0]["end_scene"] == 3
    assert treatment["acts"][0]["act_title"] == "Ignition"
    assert treatment["acts"][0]["dramatic_goal"] == "Spark"
    assert len(treatment["scene_beat_sheet"]) == 12
    assert treatment["scene_beat_sheet"][0]["narrative_goal"].startswith("Hero pursues objective 1")
    assert treatment["beat_sheet_source"] == "json_import"
    assert treatment["plant_and_payoff_map"] == [
        {"plant": "brass key", "payoff": "opens vault", "payoff_scene": 12}
    ]
    assert treatment["imported_storyline_meta"]["source"] == "json_upload"
    assert treatment["imported_storyline_meta"]["scene_count"] == 12
    assert treatment["imported_storyline_meta"]["imported_at"]

    # Existing scene 1 updated in place, generated status preserved.
    assert existing_scene.slugline.startswith("INT.")
    assert existing_scene.narrative_goal.startswith("Hero pursues objective 1")
    assert existing_scene.status == "QC_PASSED"
    assert existing_scene.scene_metadata["keep_meta"] is True
    assert existing_scene.scene_metadata["title"] == "Title 1"

    added = [call.args[0] for call in session.add.call_args_list]
    assert len(added) == 11
    assert all(isinstance(obj, SceneModel) for obj in added)
    assert sorted(obj.scene_number for obj in added) == list(range(2, 13))
    assert all(obj.status == "PLANNED" for obj in added)
    by_number = {obj.scene_number: obj for obj in added}
    assert by_number[4].act_number == 2
    assert by_number[12].act_number == 4
    assert by_number[2].slugline == "INT. Location 2 - NIGHT"
    assert by_number[2].scene_metadata["characters_present"] == ["Aria", "Ben"]


def test_import_handler_accepts_top_level_fields():
    project = _fake_project()
    session = _fake_session()
    p_resolve, p_cast = _patched(project, session)
    payload = BlueprintImportStorylineRequest(**_storyline())
    with p_resolve, p_cast:
        result = asyncio.run(
            import_blueprint_storyline("p-1", payload, current_user=MagicMock(), session=session)
        )
    assert result["data"]["imported"] is True
    assert result["data"]["total_scenes"] == 12
    assert session.add.call_count == 12


def test_import_handler_422_on_gap_and_nothing_persisted():
    project = _fake_project()
    session = _fake_session()
    p_resolve, p_cast = _patched(project, session)
    scenes = [_scene(n) for n in [1, 2, 3, 5, 6, 7, 8, 9, 10, 11, 12]]
    payload = BlueprintImportStorylineRequest(storyline=_storyline(scenes=scenes, total_scenes=11))
    with p_resolve, p_cast, pytest.raises(HTTPException) as exc_info:
        asyncio.run(import_blueprint_storyline("p-1", payload, current_user=MagicMock(), session=session))
    assert exc_info.value.status_code == 422
    assert exc_info.value.detail["errors"]
    session.commit.assert_not_awaited()
    session.add.assert_not_called()


def test_import_handler_unknown_character_warns_and_imports():
    project = _fake_project()
    session = _fake_session()
    p_resolve, p_cast = _patched(project, session)
    scenes = [_scene(n) for n in range(1, 13)]
    scenes[0] = _scene(1, characters_present=["Mystery Guest"])
    payload = BlueprintImportStorylineRequest(storyline=_storyline(scenes=scenes))
    with p_resolve, p_cast:
        result = asyncio.run(
            import_blueprint_storyline("p-1", payload, current_user=MagicMock(), session=session)
        )
    data = result["data"]
    assert data["imported"] is True
    assert data["unknown_characters"] == ["Mystery Guest"]
    assert data["roster_synced"] == []
    assert any("Mystery Guest" in w for w in data["warnings"])
    session.commit.assert_awaited_once()
    added = [call.args[0] for call in session.add.call_args_list]
    assert added[0].scene_metadata["characters_present"] == ["Mystery Guest"]


def test_import_handler_auto_sync_roster_creates_cast_rows():
    project = _fake_project()
    session = _fake_session()
    p_resolve, p_cast = _patched(project, session)
    scenes = [_scene(n) for n in range(1, 13)]
    scenes[0] = _scene(1, characters_present=["Aria", "Mystery Guest"])
    payload = BlueprintImportStorylineRequest(storyline=_storyline(scenes=scenes), auto_sync_roster=True)
    with p_resolve, p_cast:
        result = asyncio.run(
            import_blueprint_storyline("p-1", payload, current_user=MagicMock(), session=session)
        )
    data = result["data"]
    assert data["imported"] is True
    assert data["roster_synced"] == ["Mystery Guest"]
    assert any("Auto-synced" in w and "Mystery Guest" in w for w in data["warnings"])
    added = [call.args[0] for call in session.add.call_args_list]
    cast_rows = [obj for obj in added if getattr(obj, "name", None) == "Mystery Guest"]
    assert len(cast_rows) == 1
    assert cast_rows[0].role == "SUPPORTING"
    assert cast_rows[0].sheet_metadata["source"] == "storyline_import_auto_sync"


