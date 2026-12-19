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


def _full_package(storyline):
    return {
        **storyline,
        "export_status": {"status": "DRAFT_UNVERIFIED"},
        "export_manifest": {"manifest_version": "1.0"},
        "data": {"storyline": storyline, "scenes": storyline["scenes"]},
    }


def test_pipeline_passes_at_100_after_optimizer_repairs_casing():
    payload = _full_package(_storyline())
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
    # Structure compatibility: root + data.storyline + export_status.
    # The reference optimizer LOCKS export_status to the COMPLETE schema
    # (status/certified/effective_score 100) that the validator checks.
    assert optimized["data"]["storyline"]["scenes"][0]["characters_present"] == ["Ignis"]
    assert optimized["export_status"]["status"] == "COMPLETE"
    assert optimized["export_status"]["certified"] is True
    assert optimized["export_status"]["effective_score"] == 100
    assert optimized["export_status"]["completeness_status"] == "COMPLETE"
    assert optimized["data"]["export_status"]["status"] == "COMPLETE"
    assert optimized["characters"][1]["dialogue_mode"] == "NON_VERBAL_ONLY"
    # Input payload was not mutated.
    assert payload["scenes"][0]["characters_present"] == ["ignis"]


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
    optimized = optimize_blueprint_payload(drifted)
    report2 = validate_blueprint_payload(optimized)
    assert report2["certified"] is True
    assert report2["score"] == 100
    # Input payload adapter does not mutate its argument.
    assert drifted["scenes"][0]["characters_present"] == ["ignis"]


def test_reference_file_functions_and_variable_penalties(tmp_path):
    """optimize_universal_blueprint / validate_universal_blueprint on files."""
    payload = _full_package(_storyline())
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
    payload = _full_package(_storyline())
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
    payload = _full_package(_storyline())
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
