"""Post-fix regression lock for the storyline JSON round-trip fix.

Hard guards (see docs/AUDIT/storyline-roundtrip-regression-lock.md):
200-scene fidelity for director_sync / anti_loop_markers /
strict_non_verbal_lock / closing "FADE OUT.", exact envelope
precedence, roster-mismatch warning semantics with the named fixture
characters, corrupt/gap 422 diagnostics, schema authority
(master_blueprint 6.1.0), and generation-run coexistence in scenes.py
(import must not mutate generation-run state). Mocked sessions only.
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
    PRESERVED_SCENE_EXTRA_KEYS,
    build_beat_sheet,
    build_canonical_storyline,
    build_storyline_template,
    characters_to_blue_screen,
    normalize_storyline_payload,
    validate_storyline,
)
from backend.app.infrastructure.database.models.character import CharacterModel

LOCKED = ["Mother", "Ignis", "Umbra", "Cinder"]
ROSTER_DB = ["Elowen Vane-Sojourn", *LOCKED]


def _bounds(total: int):
    return get_act_bounds(total, "4_act")


def _act_for(number: int, total: int) -> int:
    for idx, (start, end) in enumerate(_bounds(total), start=1):
        if start <= number <= end:
            return idx
    raise AssertionError(number)


def _director_entry(number: int) -> dict:
    return {
        "scene_number": number,
        "recommended_character_state": f"#State 0{(number % 5) + 1}",
        "backdrop_policy": "studio_gray_D4D4D4",
        "pacing_weight": round(0.5 + number / 200, 3),
        "estimated_duration_sec": 9.0,
        "spatial_anchor": f"anchor-{number}",
        "exposition_budget": f"budget-{number}",
        "director_note": f"director-note-{number}",
        "camera_blocking": f"blocking-{number}",
        "mood": f"mood-{number}",
        "tags": [f"tag-{number}"],
    }


def _exact_blocks(total: int = 200) -> dict:
    return {
        "master_blueprint": {
            "slug": "master_screenwriter_blueprint",
            "version": "6.1.0",
            "name": "Screenwriter V.6.1",
            "quality_aspects": ["aspect-a"],
            "guidance": "guidance",
        },
        "director_sync": [_director_entry(n) for n in range(1, total + 1)],
        "anti_loop_markers": [
            {"scene_number": 55, "marker": "escalation", "escalation_level": 1,
             "escalation_note": "first loop break"},
            {"scene_number": 65, "marker": "escalation", "escalation_level": 2,
             "escalation_note": "pressure doubles"},
            {"scene_number": 113, "marker": "escalation", "escalation_level": 3,
             "escalation_note": "mask slips"},
            {"scene_number": 158, "marker": "escalation", "escalation_level": 4,
             "escalation_note": "final escalation"},
        ],
        "strict_non_verbal_lock": {
            "enabled": True,
            "characters": list(LOCKED),
            "dialogue_mode": "NON_VERBAL_ONLY",
        },
        "render_pipeline_policy": {
            "render_pipeline": "Photorealistic 35mm Film Grain",
            "certification": "draft",
            "aspect_ratio": "16:9",
        },
        "plant_and_payoff_map": [
            {"plant": "brass key", "payoff": "opens the vault", "payoff_scene": total}
        ],
    }


def _exact_scene(number: int, total: int = 200) -> dict:
    entry = _director_entry(number)
    scene = {
        "scene_number": number,
        "act": _act_for(number, total),
        "title": f"Title {number}",
        "location": f"INT. Location {number} - DAY",
        "time_of_day": "DAY" if number % 2 else "NIGHT",
        "characters_present": ["Elowen Vane-Sojourn", "Mother"]
        if number % 2
        else ["Ignis"],
        "beat_goal": f"Hero pursues objective {number} against opposition",
        "conflict": f"Conflict {number} escalates",
        "plot_summary": f"Summary of scene {number} action and turn",
        "transition_out": "Hard cut on the decision",
    }
    for key in PRESERVED_SCENE_EXTRA_KEYS:
        if key != "director_sync":
            scene[key] = entry[key]
    if number == total:
        scene["transition_out"] = "FADE OUT."
    return scene


def _cast_data(names=None):
    return [
        {
            "name": name,
            "role": "PROTAGONIST" if index == 0 else "SUPPORTING",
            "base_prompt": f"Portrait of {name}",
            "narrative_summary": f"{name} summary",
            "voice_dna_profile": "",
            "states": [],
        }
        for index, name in enumerate(names or ROSTER_DB)
    ]


def _exact_storyline(total: int = 200) -> dict:
    return build_canonical_storyline(
        project_id="p-200",
        title="Epic Fantasy",
        premise="Premise",
        total_scenes=total,
        structure_type="4_act",
        act_bounds=_bounds(total),
        characters=characters_to_blue_screen(_cast_data()),
        scenes=[_exact_scene(n, total) for n in range(1, total + 1)],
        **_exact_blocks(total),
    )


def _core_and_extras(scenes):
    keys = list(CANONICAL_SCENE_FIELDS) + list(PRESERVED_SCENE_EXTRA_KEYS)
    return [{k: copy.deepcopy(s.get(k)) for k in keys if k in s} for s in scenes]


# --- 1. Exact 200-scene round-trip (pure builder/validator) ------------------


def test_exact_200_round_trip_preserves_blocks_extras_and_fade_out():
    exact = _exact_storyline()
    assert exact["master_blueprint"]["version"] == "6.1.0"
    assert exact["master_blueprint"]["slug"] == "master_screenwriter_blueprint"
    assert exact["scenes"][-1]["transition_out"] == "FADE OUT."
    errors, _w, normalized = validate_storyline(exact, ROSTER_DB, _bounds(200))
    assert errors == []
    assert _core_and_extras(normalized["scenes"]) == _core_and_extras(exact["scenes"])
    for key, value in _exact_blocks().items():
        assert normalized[key] == value, key
    assert [m["scene_number"] for m in normalized["anti_loop_markers"]] == [55, 65, 113, 158]
    assert normalized["scenes"][54]["spatial_anchor"] == "anchor-55"
    assert normalized["strict_non_verbal_lock"]["characters"] == LOCKED
    # Second cycle through the builder (re-export shape) is lossless too.
    rebuilt = build_canonical_storyline(
        project_id="p-200",
        title="Epic Fantasy",
        premise="Premise",
        total_scenes=200,
        structure_type="4_act",
        act_bounds=_bounds(200),
        characters=normalized["characters"],
        scenes=normalized["scenes"],
        **{k: normalized[k] for k in _exact_blocks()},
    )
    errors2, _w2, normalized2 = validate_storyline(rebuilt, ROSTER_DB, _bounds(200))
    assert errors2 == []
    assert _core_and_extras(normalized2["scenes"]) == _core_and_extras(normalized["scenes"])
    assert normalized2["director_sync"] == _exact_blocks()["director_sync"]
    assert normalized2["scenes"][-1]["transition_out"] == "FADE OUT."


def test_template_defaults_match_exact_conventions():
    template = build_storyline_template(
        project_id="p-200",
        title="Epic Fantasy",
        premise="Premise",
        total_scenes=200,
        structure_type="4_act",
        act_bounds=_bounds(200),
        characters=characters_to_blue_screen(_cast_data()),
    )
    assert template["master_blueprint"]["slug"] == "master_screenwriter_blueprint"
    assert template["master_blueprint"]["version"] == "6.1.0"
    assert template["scenes"][-1]["transition_out"] == "FADE OUT."
    assert isinstance(template["director_sync"], list)
    assert len(template["director_sync"]) == 200
    assert template["director_sync"][0]["scene_number"] == 1
    for field in (
        "recommended_character_state",
        "backdrop_policy",
        "pacing_weight",
        "estimated_duration_sec",
        "spatial_anchor",
        "exposition_budget",
    ):
        assert field in template["director_sync"][0]
    by_name = {c["name"]: c for c in template["characters"]}
    for locked_name in LOCKED:
        assert by_name[locked_name]["dialogue_mode"] == "NON_VERBAL_ONLY"
    assert template["strict_non_verbal_lock"]["characters"] == LOCKED
    errors, _w, _n = validate_storyline(template, ROSTER_DB, _bounds(200))
    assert errors == []


# --- 2/3. Envelope precedence + legacy derivation ----------------------------


def _legacy_scene(number: int, total: int = 12) -> dict:
    return {
        "scene_number": number,
        "act_number": _act_for(number, total),
        "slugline": f"INT. Location {number} - DAY",
        "narrative_goal": f"Legacy goal {number}",
        "speaking_character": "Elowen Vane-Sojourn",
        "dialogue": f"Legacy line {number}",
        "transition_type": "NONE",
    }


def test_envelope_precedence_data_storyline_beats_all_legacy_paths():
    exact = _exact_storyline()
    payload = {
        "storyline": {"scenes": [_legacy_scene(1), _legacy_scene(2)]},
        "data": {
            "storyline": exact,
            "scenes": [_legacy_scene(1)],
            "acts": [{"act_number": 1, "scenes": [_legacy_scene(1)]}],
        },
        "project": {"scenes": [_legacy_scene(1)]},
    }
    result = normalize_storyline_payload(payload)
    assert result["unwrapped_from"] == "data.storyline.scenes"
    assert result["scene_count"] == 200
    assert result["storyline"]["scenes"][-1]["transition_out"] == "FADE OUT."


def test_envelope_precedence_data_beats_storyline_and_project():
    payload = {
        "storyline": {"scenes": [_legacy_scene(1), _legacy_scene(2)]},
        "data": {"scenes": [_legacy_scene(n) for n in range(1, 4)]},
        "project": {"scenes": [_legacy_scene(1)]},
    }
    result = normalize_storyline_payload(payload)
    assert result["unwrapped_from"] == "data.scenes"
    assert result["scene_count"] == 3


def test_envelope_precedence_storyline_beats_project_and_root_beats_all():
    payload = {
        "storyline": {"scenes": [_legacy_scene(1), _legacy_scene(2)]},
        "project": {"scenes": [_legacy_scene(1)]},
    }
    result = normalize_storyline_payload(payload)
    assert result["unwrapped_from"] == "storyline.scenes"
    assert result["scene_count"] == 2

    exact = _exact_storyline(total=12)
    payload_root = {
        "scenes": exact["scenes"],
        "data": {"storyline": {"scenes": [_legacy_scene(1)]}},
    }
    result_root = normalize_storyline_payload(payload_root)
    assert result_root["unwrapped_from"] == "scenes"
    assert result_root["scene_count"] == 12


def test_derivation_never_overwrites_richer_canonical_fields():
    scene = _exact_scene(7, total=12)
    scene["narrative_goal"] = "SHOULD NOT WIN"
    scene["slugline"] = "INT. Elsewhere - NIGHT"
    scene["speaking_character"] = "Nobody"
    scene["dialogue"] = "SHOULD NOT WIN"
    scene["transition_type"] = "CUT"
    payload = {"scenes": [scene]}
    result = normalize_storyline_payload(payload)
    out = result["storyline"]["scenes"][0]
    assert out["beat_goal"] == scene["beat_goal"]
    assert out["plot_summary"] == scene["plot_summary"]
    assert out["conflict"] == scene["conflict"]
    assert out["characters_present"] == scene["characters_present"]
    assert out["title"] == scene["title"]
    assert out["location"] == scene["location"]
    assert out["transition_out"] == scene["transition_out"]


# --- 4. Roster mismatch fixture ----------------------------------------------


def _roster_mismatch_storyline():
    total = 12
    storyline = build_canonical_storyline(
        project_id="p-1",
        title="Film",
        premise="Premise",
        total_scenes=total,
        structure_type="4_act",
        act_bounds=_bounds(total),
        characters=characters_to_blue_screen(_cast_data(["Elowen Vane-Sojourn"])),
        scenes=[_exact_scene(n, total) for n in range(1, total + 1)],
    )
    by_scene = {3: "Dr Aris Thorne", 7: "Inquisitor Vaelin", 9: "Lord Aldrich", 11: "Mother"}
    for scene in storyline["scenes"]:
        scene["characters_present"] = ["Elowen Vane-Sojourn"]
        extra = by_scene.get(scene["scene_number"])
        if extra:
            scene["characters_present"].append(extra)
    storyline["scenes"][-1]["transition_out"] = "FADE OUT."
    return storyline, by_scene


def test_roster_mismatch_warns_with_exact_scenes_and_preserves_text():
    storyline, by_scene = _roster_mismatch_storyline()
    errors, warnings, normalized = validate_storyline(
        storyline, ["Elowen Vane-Sojourn"], _bounds(12)
    )
    assert errors == []
    assert normalized["unknown_character_scenes"] == {
        "Dr Aris Thorne": [3],
        "Inquisitor Vaelin": [7],
        "Lord Aldrich": [9],
        "Mother": [11],
    }
    for number, name in by_scene.items():
        assert any(f"{name} (scenes [{number}])" in w for w in warnings), name
    for scene in normalized["scenes"]:
        original = storyline["scenes"][scene["scene_number"] - 1]
        assert scene["plot_summary"] == original["plot_summary"]
        assert scene["beat_goal"] == original["beat_goal"]
        assert scene["conflict"] == original["conflict"]
        assert scene["characters_present"] == original["characters_present"]
    assert normalized["scenes"][-1]["transition_out"] == "FADE OUT."


# --- Corrupt / gap diagnostics ------------------------------------------------


def test_gap_and_corrupt_payloads_are_hard_422_diagnostics():
    storyline, _by_scene = _roster_mismatch_storyline()
    gapped = copy.deepcopy(storyline)
    gapped["scenes"] = [s for s in gapped["scenes"] if s["scene_number"] not in (5, 9)]
    gapped["total_scenes"] = 10
    gapped["project"]["total_scenes"] = 10
    errors, _w, normalized = validate_storyline(gapped, ROSTER_DB, _bounds(10))
    assert normalized is None
    assert any("missing scene_number(s) [5, 9]" in e for e in errors)
    for bad in ({}, {"scenes": []}, {"data": {"scenes": "nope"}}, [], None, "x"):
        errors, _w, normalized = validate_storyline(bad, ROSTER_DB, _bounds(12))
        assert normalized is None and errors
        assert "inspected_paths=" in " ".join(errors) or "JSON object" in " ".join(errors)


# --- Handler-level mocks ------------------------------------------------------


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


def _character_fakes(names=None):
    return [
        SimpleNamespace(
            id=uuid.UUID(int=index + 1),
            name=name,
            role="PROTAGONIST" if index == 0 else "SUPPORTING",
            narrative_summary=f"{name} summary",
            voice_dna_profile="",
            dna_seed=7,
            base_prompt=f"Portrait of {name}",
            sheet_metadata={},
        )
        for index, name in enumerate(names or ROSTER_DB)
    ]


def _export_project(settings):
    return SimpleNamespace(
        id=uuid.uuid4(),
        slug="film",
        title="Epic Fantasy",
        status="ACTIVE",
        aspect_ratio="16:9",
        target_style_code="style-1",
        operational_stage=3,
        settings=settings,
        updated_at=None,
    )


def _run_export(project, scenes, characters):
    session = MagicMock()
    session.execute = AsyncMock(
        side_effect=[
            _OneResult(None),
            _ManyResult(scenes),
            _ManyResult([]),
            _ManyResult(characters),
            _ManyResult([]),
        ]
    )
    session.add = MagicMock()
    session.commit = AsyncMock()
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


def _import_project(settings=None):
    project = MagicMock()
    project.id = uuid.uuid4()
    project.title = "Epic Fantasy"
    project.settings = settings if settings is not None else {"treatment": {}}
    return project


def _fake_import_session():
    session = MagicMock()
    session.execute = AsyncMock(return_value=_ManyResult([]))
    session.add = MagicMock()
    session.commit = AsyncMock()
    return session


def _run_import(project, session, payload_dict, cast_names, auto_sync=False):
    payload = BlueprintImportStorylineRequest(
        storyline=payload_dict, auto_sync_roster=auto_sync
    )
    with (
        patch.object(scenes_api, "_resolve_project", new=AsyncMock(return_value=project)),
        patch.object(
            scenes_api,
            "_load_cast_with_states",
            new=AsyncMock(return_value=(_cast_data(cast_names), [], {})),
        ),
    ):
        return asyncio.run(
            import_blueprint_storyline(
                "p-1", payload, current_user=MagicMock(), session=session
            )
        )


# --- 1. Exact 200 export -> import -> re-export (handlers) --------------------


def test_exact_200_export_import_reexport_handler_round_trip():
    exact = _exact_storyline()
    errors, _w, normalized = validate_storyline(exact, ROSTER_DB, _bounds(200))
    assert errors == []
    beats = build_beat_sheet(normalized["scenes"])
    treatment_in = {
        "total_scenes": 200,
        "structure_type": "4_act",
        "logline": "Logline",
        "theme": "Theme",
        "acts": [
            {"act_number": idx, "start_scene": s, "end_scene": e, "act_title": f"Act {idx}"}
            for idx, (s, e) in enumerate(_bounds(200), start=1)
        ],
        "scene_beat_sheet": beats,
        **copy.deepcopy(_exact_blocks()),
    }
    # plant_and_payoff_map lives inside _exact_blocks; treatment key kept.
    project_in = _export_project({"treatment": copy.deepcopy(treatment_in)})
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
    characters = _character_fakes()

    exported = _run_export(project_in, db_scenes, characters)
    data = exported["data"]
    assert data["master_blueprint"]["version"] == "6.1.0"
    assert data["master_blueprint"]["slug"] == "master_screenwriter_blueprint"
    assert data["director_sync"] == _exact_blocks()["director_sync"]
    assert [m["scene_number"] for m in data["anti_loop_markers"]] == [55, 65, 113, 158]
    assert data["strict_non_verbal_lock"] == _exact_blocks()["strict_non_verbal_lock"]
    assert data["render_pipeline_policy"] == _exact_blocks()["render_pipeline_policy"]
    assert data["storyline"]["scenes"][-1]["transition_out"] == "FADE OUT."
    assert data["storyline"]["scenes"][54]["spatial_anchor"] == "anchor-55"
    assert data["storyline"]["scenes"][54]["recommended_character_state"].startswith("#State")

    import_project = _import_project()
    import_project.id = project_in.id
    import_session = _fake_import_session()
    result = _run_import(
        import_project, import_session, copy.deepcopy(exported), ROSTER_DB
    )
    assert result["data"]["imported"] is True
    assert result["data"]["total_scenes"] == 200
    # Final-sync: Export JSON now emits the canonical storyline at the
    # document root, so immediate re-import unwraps nothing.
    assert result["data"]["unwrapped_from"] == "scenes"
    assert not any("Unwrapped storyline" in w for w in result["data"]["warnings"])
    treatment_out = import_project.settings["treatment"]
    for key, value in _exact_blocks().items():
        assert treatment_out[key] == value, key
    added = [call.args[0] for call in import_session.add.call_args_list]
    assert len(added) == 200
    assert added[54].scene_metadata["spatial_anchor"] == "anchor-55"
    assert added[54].scene_metadata["backdrop_policy"] == "studio_gray_D4D4D4"
    assert added[-1].scene_metadata["transition_out"] == "FADE OUT."

    reexport_project = _export_project(import_project.settings)
    reexport_project.id = project_in.id
    exported2 = _run_export(reexport_project, added, characters)
    errors2, _w2, normalized2 = validate_storyline(exported2, ROSTER_DB, _bounds(200))
    assert errors2 == []
    assert _core_and_extras(normalized2["scenes"]) == _core_and_extras(exact["scenes"])
    assert exported2["data"]["director_sync"] == _exact_blocks()["director_sync"]
    assert [m["scene_number"] for m in exported2["data"]["anti_loop_markers"]] == [55, 65, 113, 158]
    assert exported2["data"]["storyline"]["scenes"][-1]["transition_out"] == "FADE OUT."


# --- 4. Roster toggle behavior at handler level -------------------------------


def test_roster_mismatch_handler_default_no_sync_then_opt_in_sync():
    storyline, by_scene = _roster_mismatch_storyline()
    roster = ["Elowen Vane-Sojourn"]

    project = _import_project()
    session = _fake_import_session()
    result = _run_import(project, session, copy.deepcopy(storyline), roster)
    assert result["data"]["imported"] is True
    assert result["data"]["roster_synced"] == []
    assert sorted(result["data"]["unknown_characters"]) == sorted(by_scene.values())
    added = [call.args[0] for call in session.add.call_args_list]
    assert not any(isinstance(obj, CharacterModel) for obj in added)
    assert added[2].scene_metadata["characters_present"] == [
        "Elowen Vane-Sojourn",
        "Dr Aris Thorne",
    ]
    assert added[2].scene_metadata["plot_summary"].startswith("Summary of scene 3")

    project2 = _import_project()
    session2 = _fake_import_session()
    result2 = _run_import(
        project2, session2, copy.deepcopy(storyline), roster, auto_sync=True
    )
    assert result2["data"]["roster_synced"] == sorted(by_scene.values())
    added2 = [call.args[0] for call in session2.add.call_args_list]
    cast_rows = [obj for obj in added2 if isinstance(obj, CharacterModel)]
    assert sorted(row.name for row in cast_rows) == sorted(by_scene.values())
    assert all(row.role == "SUPPORTING" for row in cast_rows)
    mother = next(row for row in cast_rows if row.name == "Mother")
    assert mother.sheet_metadata["dialogue_mode"] == "NON_VERBAL_ONLY"


# --- 5. Handler 422 diagnostics ------------------------------------------------


def test_handler_gap_import_422_with_inspected_paths():
    storyline, _by_scene = _roster_mismatch_storyline()
    gapped = copy.deepcopy(storyline)
    gapped["scenes"] = [s for s in gapped["scenes"] if s["scene_number"] != 5]
    gapped["total_scenes"] = 11
    gapped["project"]["total_scenes"] = 11
    project = _import_project()
    session = _fake_import_session()
    payload = BlueprintImportStorylineRequest(storyline=gapped)
    with (
        patch.object(scenes_api, "_resolve_project", new=AsyncMock(return_value=project)),
        patch.object(
            scenes_api,
            "_load_cast_with_states",
            new=AsyncMock(return_value=(_cast_data(ROSTER_DB), [], {})),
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
    assert detail["scene_count"] == 11
    # Root scenes were found at the first candidate, so inspection stops there.
    assert detail["inspected_paths"] == ["scenes"]
    assert detail["unwrapped_from"] == "scenes"
    assert any("missing scene_number(s) [5]" in e for e in detail["errors"])
    session.commit.assert_not_awaited()
    session.add.assert_not_called()


# --- 6. Generation-run coexistence ---------------------------------------------


def test_import_does_not_mutate_generation_run_state():
    storyline, _by_scene = _roster_mismatch_storyline()
    scenes_api._claim_generation_run("lock-proj", "run-lock-1")
    try:
        runs_before = copy.deepcopy(dict(scenes_api._generation_runs))
        # Registry entries hold live asyncio objects; snapshot identity
        # fields instead of deep-copying them.
        registry_before = {
            key: (entry.get("task"), entry.get("kind"), entry.get("status"))
            for key, entry in dict(scenes_api._generation_registry).items()
        }
        assert "lock-proj" in runs_before

        project = _import_project()
        session = _fake_import_session()
        result = _run_import(project, session, copy.deepcopy(storyline), ROSTER_DB)
        assert result["data"]["imported"] is True

        assert dict(scenes_api._generation_runs) == runs_before
        assert {
            key: (entry.get("task"), entry.get("kind"), entry.get("status"))
            for key, entry in dict(scenes_api._generation_registry).items()
        } == registry_before
    finally:
        scenes_api._release_generation_run("lock-proj", "run-lock-1")
    assert "lock-proj" not in scenes_api._generation_runs
