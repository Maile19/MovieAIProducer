"""Universal Blueprint Optimizer -> Validator pipeline tests.

One passing scenario (optimizer repairs casing drift, validator
certifies at 100/100) and one failing scenario (scene gap the
optimizer must not invent-fix), plus script-main file round-trips and
the FastAPI endpoint with a mocked session. No live network.

Penyesuaian dari asumsi lama (terdokumentasi): optimizer referensi
mengunci ``export_status`` ke COMPLETE/certified/100 (bukan membiarkan
DRAFT), dan validator memakai penalti variabel per temuan
(-15/-10/-8/-7/-6/-5/-4, lihat docstring validator) — BUKAN rata
``100 - 10 per issue``. Skor di bawah dihitung dari skema itu.
"""

import asyncio
import copy
import json
import tempfile
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock, patch

from backend.app.api.v1 import export as export_api
from backend.app.api.v1.export import (
    BlueprintPipelineRequest,
    run_export_blueprint_pipeline,
)
from backend.app.domain.blueprint_pipeline import run_blueprint_pipeline
from backend.app.domain.screenwriter import get_act_bounds
from backend.app.domain.storyline_template import (
    build_canonical_storyline,
    characters_to_blue_screen,
)
from backend.app.domain.universal_blueprint_optimizer import (
    main as optimizer_main,
    optimize_blueprint_payload,
    optimize_universal_blueprint,
)
from backend.app.domain.universal_blueprint_validator import (
    main as validator_main,
    validate_blueprint_payload,
    validate_universal_blueprint,
)

ROSTER = ["Aria", "Ignis"]


def _storyline(total: int = 12, *, drift_casing: bool = True):
    cast = [
        {
            "name": "Aria",
            "role": "PROTAGONIST",
            "base_prompt": "Portrait of Aria",
            "narrative_summary": "",
            "voice_dna_profile": "",
            "states": [],
        },
        {
            "name": "Ignis",
            "role": "SUPPORTING",
            "base_prompt": "Portrait of Ignis",
            "narrative_summary": "",
            "voice_dna_profile": "",
            "states": [],
        },
    ]
    scenes = []
    for n in range(1, total + 1):
        scenes.append(
            {
                "scene_number": n,
                "act": 1,
                "title": f"Title {n}",
                "location": f"INT. Location {n} - DAY",
                "time_of_day": "DAY",
                "characters_present": ["ignis"] if drift_casing else ["Ignis"],
                "beat_goal": f"Goal {n}",
                "conflict": "",
                "plot_summary": f"Summary {n}",
                "transition_out": "FADE OUT." if n == total else "Hard cut",
                "director_note": f"note-{n}",
                "tags": [f"tag-{n}"],
            }
        )
    built = build_canonical_storyline(
        project_id="p-1",
        title="Film",
        premise="Premise",
        total_scenes=total,
        structure_type="4_act",
        act_bounds=get_act_bounds(total, "4_act"),
        characters=characters_to_blue_screen(cast),
        scenes=scenes,
    )
    if drift_casing:
        # The canonical builder already repairs casing; reintroduce the
        # lowercase drift post-build to model real-world payloads.
        for scene in built["scenes"]:
            scene["characters_present"] = ["ignis"]
    return built


def _evaluated_status():
    return {
        "status": "COMPLETE",
        "certified": True,
        "watermark": None,
        "completeness_status": "COMPLETE",
        "judge_status": "evaluated",
        "effective_score": 95,
        "calibrated": True,
        "reasons": [],
    }


def _full_package(storyline, *, evaluated: bool = False):
    exp_status = _evaluated_status() if evaluated else {"status": "DRAFT_UNVERIFIED"}
    return {
        **storyline,
        "export_status": copy.deepcopy(exp_status),
        "export_manifest": {"manifest_version": "1.0"},
        "data": {
            "storyline": storyline,
            "scenes": storyline["scenes"],
            "export_status": copy.deepcopy(exp_status),
        },
    }


def test_pipeline_passes_at_100_after_optimizer_repairs_casing():
    payload = _full_package(_storyline(), evaluated=True)
    assert payload["scenes"][0]["characters_present"] == ["ignis"]
    result = run_blueprint_pipeline(payload, variant="full_package")
    assert result["certified"] is True
    assert result["score"] == 100
    assert [s["name"] for s in result["stages"]] == ["optimizer", "validator"]
    assert result["stages"][0]["status"] == "succeeded"
    assert result["stages"][1]["status"] == "succeeded"
    optimized = result["result_payload"]
    assert optimized["scenes"][0]["characters_present"] == ["Ignis"]
    assert optimized["scenes"][0]["director_note"] == "note-1"
    assert optimized["scenes"][-1]["transition_out"] == "FADE OUT."
    assert optimized["data"]["storyline"]["scenes"][0]["characters_present"] == ["Ignis"]
    assert optimized["export_status"]["status"] == "COMPLETE"
    assert optimized["export_status"]["certified"] is True
    assert optimized["export_status"]["effective_score"] == 95
    assert optimized["export_status"]["completeness_status"] == "COMPLETE"
    assert optimized["data"]["export_status"]["status"] == "COMPLETE"
    assert optimized["characters"][1]["dialogue_mode"] == "NON_VERBAL_ONLY"
    # Input payload was not mutated.
    assert payload["scenes"][0]["characters_present"] == ["ignis"]


def test_pipeline_blocks_false_positive_certification_on_unevaluated_draft():
    payload = _full_package(_storyline(), evaluated=False)
    result = run_blueprint_pipeline(payload, variant="full_package")
    assert result["certified"] is False
    assert result["score"] < 100
    optimized = result["result_payload"]
    assert optimized["export_status"]["certified"] is False
    assert optimized["export_status"]["status"] == "DRAFT_UNVERIFIED"
    assert optimized["export_status"].get("effective_score") is None


def test_canonical_root_does_not_fabricate_data_storyline():
    root_payload = _storyline(drift_casing=True)
    assert "data" not in root_payload
    result = run_blueprint_pipeline(root_payload, variant="canonical_root")
    optimized = result["result_payload"]
    assert "data" not in optimized
    assert optimized["scenes"][0]["characters_present"] == ["Ignis"]
    # Structural validator score is 100 (not penalized for omitting data.storyline),
    # while certified stays False because canonical_root carries no evaluated export_status.
    assert result["score"] == 100
    assert result["certified"] is False
    assert any(i["code"] == "export_status_not_evaluated" for i in result["validator"]["issues"])


def test_pipeline_fails_on_scene_gap_optimizer_cannot_fix():
    payload = _full_package(_storyline(drift_casing=False))
    payload["scenes"] = [s for s in payload["scenes"] if s["scene_number"] != 5]
    payload["data"]["storyline"]["scenes"] = copy.deepcopy(payload["scenes"])
    payload["total_scenes"] = 11
    payload["project"]["total_scenes"] = 11
    result = run_blueprint_pipeline(payload, variant="canonical_root")
    assert result["certified"] is False
    assert result["score"] < 100
    codes = [i["code"] for i in result["validator"]["issues"]]
    assert "missing_scene_numbers" in codes
    assert any("[5]" in i["message"] for i in result["validator"]["issues"])


def test_validator_and_optimizer_standalone_functions():
    drifted = _storyline()
    report = validate_blueprint_payload(drifted)
    assert report["certified"] is False
    # Reference penalty scheme (documented adjustment): the casing drift
    # surfaces as unmapped cast (-7) / roster-sync findings on the raw
    # payload — there is no per-issue flat -10 and no casing-drift code.
    assert any(i["code"] == "unmapped_cast" for i in report["issues"])
    assert report["score"] < 100
    optimized = optimize_blueprint_payload(drifted, strict_certification=False)
    report2 = validate_blueprint_payload(optimized, strict_certification=False)
    assert report2["certified"] is True
    assert report2["score"] == 100
    # Input payload adapter does not mutate its argument.
    assert drifted["scenes"][0]["characters_present"] == ["ignis"]


def test_reference_file_functions_and_variable_penalties(tmp_path):
    """optimize_universal_blueprint / validate_universal_blueprint on files."""
    payload = _full_package(_storyline(), evaluated=True)
    src = tmp_path / "in.json"
    opt = tmp_path / "optimized.json"
    src.write_text(json.dumps(payload), encoding="utf-8")

    title0, score0, issues0 = validate_universal_blueprint(str(src))
    assert score0 < 100
    assert any(issue.startswith("[-") for issue in issues0)

    optimize_universal_blueprint(str(src), str(opt))
    optimized = json.loads(opt.read_text(encoding="utf-8"))
    title, score, issues = validate_universal_blueprint(str(opt))
    assert title == "Film"
    assert score == 100
    assert issues == []

    # scene_visual_prompt terisi, bersih dari latar studio, sinkron
    # antara root dan data.storyline.
    for chars in (
        optimized["characters"],
        optimized["data"]["storyline"]["characters"],
    ):
        for ch in chars:
            svp = ch["scene_visual_prompt"]
            assert svp
            assert "#D4D4D4" not in svp
            assert "studio background" not in svp.lower()
    assert [c["scene_visual_prompt"] for c in optimized["characters"]] == [
        c["scene_visual_prompt"]
        for c in optimized["data"]["storyline"]["characters"]
    ]
    assert [c["name"] for c in optimized["characters"]] == [
        c["name"] for c in optimized["data"]["storyline"]["characters"]
    ] == ROSTER

    # Exact variable penalty: a single -5 export_status finding on an
    # otherwise-clean payload scores 95, not 90 (no flat -10 scheme).
    dirty = copy.deepcopy(optimized)
    dirty["export_status"] = {"status": "DRAFT_UNVERIFIED"}
    dirty_path = tmp_path / "dirty.json"
    dirty_path.write_text(json.dumps(dirty), encoding="utf-8")
    _t, dirty_score, dirty_issues = validate_universal_blueprint(str(dirty_path))
    assert dirty_score == 95
    assert len(dirty_issues) == 1
    assert dirty_issues[0].startswith("[-5]")


def test_script_mains_round_trip_through_files():
    payload = _full_package(_storyline(), evaluated=True)
    with tempfile.TemporaryDirectory() as tmp:
        src = Path(tmp) / "in.json"
        opt = Path(tmp) / "optimized.json"
        src.write_text(json.dumps(payload), encoding="utf-8")
        assert optimizer_main([str(src), "-o", str(opt)]) == 0
        assert json.loads(opt.read_text(encoding="utf-8"))["scenes"][0][
            "characters_present"
        ] == ["Ignis"]
        assert validator_main([str(opt)]) == 0
        assert validator_main([str(src)]) == 1


def test_pipeline_endpoint_returns_certified_result():
    payload = _full_package(_storyline(), evaluated=True)
    request = BlueprintPipelineRequest(payload=payload, variant="full_package")
    with patch.object(
        export_api, "_resolve_project", new=AsyncMock(return_value=MagicMock())
    ):
        result = asyncio.run(
            run_export_blueprint_pipeline(
                "p-1", request, current_user=MagicMock(), session=MagicMock()
            )
        )
    data = result["data"]
    assert data["certified"] is True
    assert data["score"] == 100
    assert data["variant"] == "full_package"
    assert data["result_payload"]["scenes"][0]["characters_present"] == ["Ignis"]


def test_phase2_roster_id_locking_and_unmapped_filtering():
    from backend.app.domain.universal_blueprint_optimizer import deduplicate_characters

    raw_cast = [
        {
            "id": "uuid-aria-1",
            "name": "Aria",
            "role": "PROTAGONIST",
            "base_prompt": "Portrait of Aria",
            "narrative_summary": "Hero",
            "voice_dna_profile": "Warm alto",
            "states": [],
        },
        {
            "id": "uuid-ignis-2",
            "name": "ignis",
            "role": "SUPPORTING",
            "base_prompt": "Portrait of Ignis",
            "narrative_summary": "Companion",
            "voice_dna_profile": "Zero spoken words",
            "states": [],
        },
    ]
    blue = characters_to_blue_screen(raw_cast)
    assert [c["character_id"] for c in blue] == ["uuid-aria-1", "uuid-ignis-2"]
    assert blue[1]["name"] == "Ignis"
    assert blue[1]["dialogue_mode"] == "NON_VERBAL_ONLY"

    deduped = deduplicate_characters(
        [
            {"character_id": "id-1", "name": "Aria", "role": "PROTAGONIST", "base_prompt": "A"},
            {"character_id": "id-1", "name": "Aria Clone", "role": "PROTAGONIST", "base_prompt": "B"},
            {"character_id": "id-2", "name": "Kael", "role": "PROTAGONIST", "base_prompt": "C"},
            {"character_id": "id-3", "name": "Legacy Ghost", "canon_status": "unmapped", "role": "SUPPORTING", "base_prompt": "D"},
        ]
    )
    assert [c["name"] for c in deduped] == ["Aria", "Kael"]
    assert deduped[0]["character_id"] == "id-1"
    assert deduped[1]["role"] == "SUPPORTING"  # singleton PROTAGONIST guard

    # Unmapped rows excluded from canonical_root characters & character_roster,
    # while legacy data.characters in full_package remains intact.
    payload = _full_package(_storyline(drift_casing=False), evaluated=True)
    payload["characters"].append(
        {
            "character_id": "id-unmapped",
            "name": "Old Draft Char",
            "canon_status": "unmapped",
            "role": "SUPPORTING",
            "base_visual_prompt": "Portrait of Old Draft Char",
            "dialogue_mode": "VERBAL_ALLOWED",
        }
    )
    payload["data"]["characters"] = copy.deepcopy(payload["characters"])
    result = run_blueprint_pipeline(payload, variant="full_package")
    assert result["certified"] is True
    opt = result["result_payload"]
    assert [c["name"] for c in opt["characters"]] == ["Aria", "Ignis"]
    assert opt["project"]["character_roster"] == ["Aria", "Ignis"]
    assert any(c["name"] == "Old Draft Char" for c in opt["data"]["characters"])


def test_phase2_voice_dna_non_verbal_enforcement_and_p0_validator():
    from backend.app.domain.universal_blueprint_optimizer import infer_dialogue_mode

    for hint in (
        "Zero spoken words; communicates via chimes",
        "Mute sentinel",
        "Silent observer",
        "No spoken dialogue at all",
        "Vocalizations only (clicks)",
    ):
        assert infer_dialogue_mode(
            {"name": "Sentinel", "dialogue_mode": "VERBAL_ALLOWED", "voice_dna_profile": hint}
        ) == "NON_VERBAL_ONLY"

    # Safe word-boundary guard: 'silently' / 'transmute' must not false-trigger.
    assert infer_dialogue_mode(
        {
            "name": "Aria",
            "dialogue_mode": "VERBAL_ALLOWED",
            "voice_dna_profile": "Crisp",
            "narrative_summary": "Aria silently opens the door to transmute the lock.",
        }
    ) == "VERBAL_ALLOWED"

    # Validator flags P0 contradiction when VERBAL_ALLOWED + non-verbal Voice DNA.
    payload = _full_package(_storyline(drift_casing=False), evaluated=True)
    payload["characters"].append(
        {
            "name": "Whisper",
            "role": "SUPPORTING",
            "dialogue_mode": "VERBAL_ALLOWED",
            "voice_dna_profile": "Zero spoken words; mute creature",
            "base_visual_prompt": "Portrait of Whisper",
            "scene_visual_prompt": "Portrait of Whisper",
        }
    )
    payload["data"]["storyline"]["characters"] = copy.deepcopy(payload["characters"])
    report = validate_blueprint_payload(payload, variant="full_package")
    assert report["certified"] is False
    assert any(i["code"] == "voice_dna_dialogue_mode_mismatch" for i in report["issues"])

    # Optimizer auto-locks Whisper -> NON_VERBAL_ONLY and pipeline certifies at 100.
    result = run_blueprint_pipeline(payload, variant="full_package")
    assert result["certified"] is True
    assert result["score"] == 100
    whisper = next(c for c in result["result_payload"]["characters"] if c["name"] == "Whisper")
    assert whisper["dialogue_mode"] == "NON_VERBAL_ONLY"


def test_phase2_characters_present_reconciliation_and_validator():
    from backend.app.domain.storyline_template import canonicalize_export_scene

    payload = _full_package(_storyline(drift_casing=False), evaluated=True)
    # Scene 2: beat_goal mentions Aria; Scene 3: conflict mentions Aria;
    # Scene 6: plot_summary + dialogue speaker mention Aria.
    payload["scenes"][1]["beat_goal"] = "Aria confronts Ignis at the gate."
    payload["scenes"][1]["characters_present"] = ["Ignis"]
    payload["scenes"][2]["conflict"] = "Aria refuses to yield to Ignis."
    payload["scenes"][2]["characters_present"] = ["Ignis"]
    payload["scenes"][5]["plot_summary"] = "Ignis signals while Aria decodes the seal."
    payload["scenes"][5]["characters_present"] = ["Ignis"]
    payload["data"]["storyline"]["scenes"] = copy.deepcopy(payload["scenes"])

    raw_report = validate_blueprint_payload(payload, variant="full_package")
    assert raw_report["certified"] is False
    assert any(i["code"] == "characters_present_mismatch" for i in raw_report["issues"])

    result = run_blueprint_pipeline(payload, variant="full_package")
    assert result["certified"] is True
    assert result["score"] == 100
    opt_scenes = result["result_payload"]["scenes"]
    for idx in (1, 2, 5):
        assert set(opt_scenes[idx]["characters_present"]) == {"Ignis", "Aria"}

    # canonicalize_export_scene also reconciles mentions deterministically.
    reconciled = canonicalize_export_scene(
        {"scene_number": 2, "speaking_character": "Aria", "dialogue": "ARIA: Look out."},
        {"scene_number": 2, "characters_present": ["Ignis"], "beat_goal": "Ignis and Aria brace."},
        roster_names=["Aria", "Ignis"],
    )
    assert reconciled["characters_present"] == ["Ignis", "Aria"]


def test_phase3_partial_batch_scoping_and_act_bounds_clamping():
    from backend.app.domain.blueprint_presets import compute_scaled_act_bounds

    full_bounds = compute_scaled_act_bounds(50, [0.24, 0.26, 0.26, 0.24])
    assert full_bounds[-1][1] == 50

    partial_scenes = [
        {
            "scene_number": i,
            "act": 1,
            "title": f"INT. CHAMBER {i} - NIGHT",
            "location": f"INT. CHAMBER {i}",
            "time_of_day": "NIGHT",
            "beat_goal": f"Aria tests seal {i}",
            "plot_summary": f"Aria and Ignis advance in scene {i}",
            "characters_present": ["Aria", "Ignis"],
        }
        for i in range(1, 7)
    ]
    storyline = build_canonical_storyline(
        project_id="p-50",
        title="Partial 6 of 50",
        premise="Test partial batch",
        total_scenes=6,
        project_total_scenes=50,
        structure_type="4_act",
        act_bounds=full_bounds,
        characters=[
            {
                "name": "Aria",
                "role": "PROTAGONIST",
                "dialogue_mode": "VERBAL_ALLOWED",
                "base_visual_prompt": "Portrait of Aria",
                "scene_visual_prompt": "Aria in chamber",
            },
            {
                "name": "Ignis",
                "role": "SUPPORTING",
                "dialogue_mode": "VERBAL_ALLOWED",
                "base_visual_prompt": "Portrait of Ignis",
                "scene_visual_prompt": "Ignis in chamber",
            },
        ],
        scenes=partial_scenes,
    )
    assert storyline["total_scenes"] == 6
    assert storyline["project"]["total_scenes"] == 6
    assert storyline["project"]["project_total_scenes"] == 50
    assert storyline["project"]["batch_range"] == {
        "start_scene": 1,
        "end_scene": 6,
        "count": 6,
    }
    assert storyline["project"]["act_bounds"] == [
        {"act_number": 1, "start_scene": 1, "end_scene": 6}
    ]

    # Middle partial batch (scenes 7..12 of 50) also scopes act_bounds and validates cleanly.
    mid_scenes = [
        {**sc, "scene_number": sc["scene_number"] + 6}
        for sc in partial_scenes
    ]
    mid_storyline = build_canonical_storyline(
        project_id="p-50-mid",
        title="Middle 6 of 50",
        premise="Test middle batch",
        total_scenes=6,
        project_total_scenes=50,
        structure_type="4_act",
        act_bounds=full_bounds,
        characters=storyline["characters"],
        scenes=mid_scenes,
    )
    assert mid_storyline["project"]["batch_range"] == {
        "start_scene": 7,
        "end_scene": 12,
        "count": 6,
    }
    assert mid_storyline["project"]["act_bounds"] == [
        {"act_number": 1, "start_scene": 7, "end_scene": 12}
    ]
    mid_pkg = _full_package(mid_storyline, evaluated=True)
    mid_res = run_blueprint_pipeline(mid_pkg, variant="full_package")
    assert mid_res["certified"] is True
    assert mid_res["score"] == 100


def test_phase3_progress_state_machine_and_echo_cold_open_guard():
    from backend.app.domain.storyline_template import default_anti_loop_markers
    from backend.app.domain.universal_blueprint_optimizer import map_state_by_progress

    # Scene 6 of 50 is still early Act 1 (#State 01), not #State 05.
    assert map_state_by_progress(6, 6, project_total_scenes=50) == "#State 01"
    assert map_state_by_progress(6, 6) == "#State 05"

    # Partial batch omits echo_cold_open; full-arc export includes it at final scene.
    partial_markers = default_anti_loop_markers(
        6, start_scene=1, end_scene=6, project_total_scenes=50
    )
    assert partial_markers == [{"scene_number": 1, "marker": "cold_open_plant"}]

    full_markers = default_anti_loop_markers(
        6, start_scene=1, end_scene=6, project_total_scenes=6
    )
    assert full_markers == [
        {"scene_number": 1, "marker": "cold_open_plant"},
        {"scene_number": 6, "marker": "echo_cold_open"},
    ]

    # Validator flags premature echo_cold_open; optimizer strips it and certifies.
    payload = _full_package(_storyline(drift_casing=False), evaluated=True)
    payload["project"]["project_total_scenes"] = 50
    payload["project"]["batch_range"] = {"start_scene": 1, "end_scene": 6, "count": 6}
    payload["anti_loop_markers"] = [
        {"scene_number": 1, "marker": "cold_open_plant"},
        {"scene_number": 6, "marker": "echo_cold_open"},
    ]
    payload["data"]["storyline"]["project"] = copy.deepcopy(payload["project"])
    payload["data"]["storyline"]["anti_loop_markers"] = copy.deepcopy(payload["anti_loop_markers"])

    raw_report = validate_blueprint_payload(payload, variant="full_package")
    assert raw_report["certified"] is False
    assert any(i["code"] == "premature_echo_cold_open" for i in raw_report["issues"])

    res = run_blueprint_pipeline(payload, variant="full_package")
    assert res["certified"] is True
    opt = res["result_payload"]
    assert all(m.get("marker") != "echo_cold_open" for m in opt["anti_loop_markers"])
    dsync_by_scene = {d["scene_number"]: d for d in opt["director_sync"]}
    assert dsync_by_scene[6]["recommended_character_state"] == "#State 01"


def test_phase3_plant_and_payoff_enforcement_and_deferred_chunks():
    from backend.app.domain.canon_sanitizer import validate_plant_bounds

    # 1 <= payoff_scene <= project_total_scenes is valid; > project_total_scenes fails.
    assert validate_plant_bounds(
        [{"plant": "Key", "payoff": "Opens vault", "payoff_scene": 48}],
        50,
        batch_end_scene=6,
    ) == []
    violations = validate_plant_bounds(
        [{"plant": "Key", "payoff": "Opens vault", "payoff_scene": 55}],
        50,
        batch_end_scene=6,
    )
    assert len(violations) == 1

    # cold_open_plant with empty plant_and_payoff_map is flagged by validator,
    # and deterministically populated with deferred_to_next_batch=True by optimizer.
    payload = _full_package(_storyline(drift_casing=False), evaluated=True)
    payload["project"]["project_total_scenes"] = 50
    payload["project"]["batch_range"] = {"start_scene": 1, "end_scene": 6, "count": 6}
    payload["anti_loop_markers"] = [{"scene_number": 1, "marker": "cold_open_plant"}]
    payload["plant_and_payoff_map"] = []
    payload["data"]["storyline"]["project"] = copy.deepcopy(payload["project"])
    payload["data"]["storyline"]["anti_loop_markers"] = copy.deepcopy(payload["anti_loop_markers"])
    payload["data"]["storyline"]["plant_and_payoff_map"] = []

    raw_report = validate_blueprint_payload(payload, variant="full_package")
    assert raw_report["certified"] is False
    assert any(i["code"] == "cold_open_plant_missing_payoff" for i in raw_report["issues"])

    res = run_blueprint_pipeline(payload, variant="full_package")
    assert res["certified"] is True
    opt = res["result_payload"]
    assert len(opt["plant_and_payoff_map"]) == 1
    assert opt["plant_and_payoff_map"][0]["payoff_scene"] == 50
    assert opt["plant_and_payoff_map"][0]["deferred_to_next_batch"] is True


def test_phase3_director_sync_camera_and_lighting_slots():
    from backend.app.domain.storyline_template import default_director_sync

    defaults = default_director_sync(
        [(1, 2)],
        [
            {"scene_number": 1, "location": "EXT. DESERT RIDGE", "time_of_day": "DAWN"},
            {"scene_number": 2, "location": "INT. BUNKER", "time_of_day": "NIGHT"},
        ],
    )
    assert defaults[0]["shot_size"] == "WS"
    assert defaults[0]["camera_move"] == "STEADICAM_FOLLOW"
    assert defaults[0]["focal_length"] == "24mm"
    assert defaults[0]["lighting_key"] == "NATURAL_GOLDEN_HOUR"
    assert defaults[1]["shot_size"] == "MS"
    assert defaults[1]["lighting_key"] == "LOW_KEY_CHIAROSCURO"

    # Optimizer preserves explicit camera/lighting slots and fills missing ones.
    payload = _full_package(_storyline(drift_casing=False), evaluated=True)
    payload["director_sync"][0]["shot_size"] = "ECU"
    payload["director_sync"][0]["focal_length"] = "85mm"
    res = run_blueprint_pipeline(payload, variant="full_package")
    assert res["certified"] is True
    dsync = {d["scene_number"]: d for d in res["result_payload"]["director_sync"]}
    assert dsync[1]["shot_size"] == "ECU"
    assert dsync[1]["focal_length"] == "85mm"
    assert dsync[1]["camera_move"]
    assert dsync[1]["lighting_key"]
    for entry in dsync.values():
        for key in ("shot_size", "camera_move", "focal_length", "lighting_key"):
            assert isinstance(entry.get(key), str) and entry[key].strip()


def test_canonical_root_sidecar_certification_and_draft_gate_separation():
    root_payload = _storyline(drift_casing=True)
    # 1. Without sidecar: structural validation succeeds (100/100), certification stays draft_unverified.
    no_sidecar = run_blueprint_pipeline(root_payload, variant="canonical_root")
    assert no_sidecar["score"] == 100
    assert no_sidecar["certified"] is False
    assert no_sidecar["certification_status"] == "draft_unverified"
    assert no_sidecar["stages"][1]["status"] == "succeeded"
    assert no_sidecar["validator"]["issues"][0]["code"] == "export_status_not_evaluated"
    assert no_sidecar["validator"]["issues"][0]["severity"] == "warning"

    # 2. With partial/unevaluated sidecar: surfaces exact reason in warning, stays draft_unverified.
    partial_req = BlueprintPipelineRequest(
        payload=root_payload,
        variant="canonical_root",
        export_status={
            "status": "DRAFT",
            "certified": False,
            "judge_status": "evaluated",
            "effective_score": 92,
            "reasons": ["incomplete screenplay: 45 of 50 scenes missing"],
        },
    )
    with patch.object(export_api, "_resolve_project", new=AsyncMock(return_value=MagicMock())):
        partial_res = asyncio.run(
            run_export_blueprint_pipeline(
                "p-1", partial_req, current_user=MagicMock(), session=MagicMock()
            )
        )["data"]
    assert partial_res["certified"] is False
    assert partial_res["certification_status"] == "draft_unverified"
    assert partial_res["stages"][1]["status"] == "succeeded"
    assert "45 of 50 scenes missing" in partial_res["validator"]["issues"][0]["message"]

    # 3. With complete + evaluated sidecar: certifies at 100/100 while keeping canonical_root pure.
    eval_req = BlueprintPipelineRequest(
        payload=root_payload,
        variant="canonical_root",
        export_status=_evaluated_status(),
    )
    with patch.object(export_api, "_resolve_project", new=AsyncMock(return_value=MagicMock())):
        eval_res = asyncio.run(
            run_export_blueprint_pipeline(
                "p-1", eval_req, current_user=MagicMock(), session=MagicMock()
            )
        )["data"]
    assert eval_res["certified"] is True
    assert eval_res["certification_status"] == "certified"
    assert eval_res["score"] == 100
    assert "export_status" not in eval_res["result_payload"]
