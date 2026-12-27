"""Phase 4 golden-fixture, cross-chunk ledger, and speaker-guard tests."""

from __future__ import annotations

import asyncio
import copy
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from backend.app.api.v1 import export as export_api
from backend.app.api.v1.export import (
    BlueprintPipelineRequest,
    _resolve_scene_speaker,
    run_export_blueprint_pipeline,
)
from backend.app.domain.blueprint_presets import compute_scaled_act_bounds
from backend.app.domain.storyline_template import (
    build_canonical_storyline,
    extract_cross_chunk_ledger,
    format_ledger_seam_context,
    normalize_storyline_payload,
    update_cross_chunk_ledger,
)


def _golden_characters() -> list[dict]:
    return [
        {
            "character_id": "char-aria-001",
            "name": "Aria",
            "role": "PROTAGONIST",
            "dialogue_mode": "VERBAL_ALLOWED",
            "voice_dna_profile": "Crisp contralto",
            "base_visual_prompt": "Portrait of Aria in obsidian coat",
            "scene_visual_prompt": "Aria standing in rain-slicked alley",
        },
        {
            "character_id": "char-ignis-002",
            "name": "Ignis",
            "role": "SUPPORTING",
            "dialogue_mode": "VERBAL_ALLOWED",
            "voice_dna_profile": "Measured baritone",
            "base_visual_prompt": "Portrait of Ignis with brass lantern",
            "scene_visual_prompt": "Ignis holding brass lantern at threshold",
        },
        {
            "character_id": "char-wisp-003",
            "name": "Wisp",
            "role": "SUPPORTING",
            "dialogue_mode": "NON_VERBAL_ONLY",
            "voice_dna_profile": "Zero spoken words; communicates via chime",
            "base_visual_prompt": "Portrait of Wisp mechanical drone",
            "scene_visual_prompt": "Wisp hovering beside Aria",
        },
        {
            "character_id": "char-unmapped-999",
            "name": "Deleted Draft",
            "canon_status": "unmapped",
            "role": "SUPPORTING",
            "dialogue_mode": "VERBAL_ALLOWED",
            "base_visual_prompt": "Portrait of Deleted Draft",
        },
    ]


def _golden_scenes(start: int, end: int, bounds: list[tuple[int, int]]) -> list[dict]:
    scenes: list[dict] = []
    for snum in range(start, end + 1):
        act_num = next(
            (idx for idx, (a_s, a_e) in enumerate(bounds, start=1) if a_s <= snum <= a_e),
            len(bounds),
        )
        is_ext = snum % 2 == 1
        loc = f"EXT. SECTOR {snum}" if is_ext else f"INT. VAULT {snum}"
        tod = "NIGHT" if snum % 3 == 0 else "DAY"
        scenes.append(
            {
                "scene_number": snum,
                "act": act_num,
                "title": f"{loc} - {tod}",
                "location": loc,
                "time_of_day": tod,
                "beat_goal": f"Aria and Ignis advance objective {snum}",
                "plot_summary": f"Aria decodes marker {snum} while Ignis guards the perimeter.",
                "characters_present": ["Aria", "Ignis"],
                "conflict": f"Pursuit closes in during scene {snum}",
                "transition_out": "CUT TO:" if snum < end else "FADE OUT.",
            }
        )
    return scenes


def test_phase4_cross_chunk_ledger_progression_and_retry_safety() -> None:
    settings: dict = {}
    chars = _golden_characters()[:3]
    treatment = {
        "total_scenes": 50,
        "plant_and_payoff_map": [
            {"plant": "Cracked cipher key", "payoff": "Unlocks inner sanctum", "payoff_scene": 46},
            {"plant": "Warning flare", "payoff": "Signals extraction", "payoff_scene": 5},
        ],
    }

    bounds = compute_scaled_act_bounds(50, [0.24, 0.26, 0.26, 0.24])
    chunk1 = _golden_scenes(1, 6, bounds)
    ledger1 = update_cross_chunk_ledger(
        extract_cross_chunk_ledger(settings),
        scenes=chunk1,
        treatment=treatment,
        characters=chars,
        project_total_scenes=50,
    )
    settings["cross_chunk_ledger"] = ledger1

    assert ledger1["timeline_cursor"]["end_scene"] == 6
    assert ledger1["timeline_cursor"]["project_total_scenes"] == 50
    assert ledger1["last_character_states"]["Aria"]["state"] == "#State 01"
    assert [p["payoff_scene"] for p in ledger1["open_plants"]] == [46]
    assert ledger1["open_plants"][0]["deferred_to_next_batch"] is True

    # Chunk 2 (scenes 7..20 of 50) advances states monotonically and formats seam context.
    seam = format_ledger_seam_context(extract_cross_chunk_ledger(settings), 7)
    assert "[CROSS-CHUNK STATE LEDGER]" in seam
    assert "Aria=#State 01" in seam
    assert "payoff Sc 46" in seam

    chunk2 = _golden_scenes(7, 20, bounds)
    ledger2 = update_cross_chunk_ledger(
        extract_cross_chunk_ledger(settings),
        scenes=chunk2,
        treatment=treatment,
        characters=chars,
        project_total_scenes=50,
    )
    assert ledger2["timeline_cursor"]["end_scene"] == 20
    assert ledger2["last_character_states"]["Aria"]["state_index"] >= ledger1["last_character_states"]["Aria"]["state_index"]
    assert ledger2["last_character_states"]["Aria"]["state"] == "#State 03"

    # Safe retry of chunk 2 (scenes 7..20) does not inflate past #State 03.
    retry_ledger = update_cross_chunk_ledger(
        ledger2,
        scenes=chunk2,
        treatment=treatment,
        characters=chars,
        project_total_scenes=50,
    )
    assert retry_ledger["last_character_states"]["Aria"]["state"] == "#State 03"
    assert retry_ledger["timeline_cursor"]["end_scene"] == 20


def test_phase4_resolve_scene_speaker_skips_non_verbal_characters() -> None:
    scene = SimpleNamespace(narrative_goal="Silent reconnaissance across the courtyard")
    shots = [SimpleNamespace(dialogue="")]

    mute_first = SimpleNamespace(
        name="Wisp",
        sheet_metadata={"dialogue_mode": "NON_VERBAL_ONLY"},
        voice_dna_profile="Zero spoken words",
        narrative_summary="Mute drone",
    )
    mute_by_dna = SimpleNamespace(
        name="Golem",
        sheet_metadata={},
        voice_dna_profile="Mute sentinel; vocalizations only",
        narrative_summary="Silent guardian",
    )
    verbal = SimpleNamespace(
        name="Aria",
        sheet_metadata={"dialogue_mode": "VERBAL_ALLOWED"},
        voice_dna_profile="Crisp contralto",
        narrative_summary="Protagonist",
    )

    assert _resolve_scene_speaker(scene, shots, [mute_first, mute_by_dna, verbal]) == "Aria"
    assert _resolve_scene_speaker(scene, shots, [mute_first, mute_by_dna]) is None


@pytest.mark.parametrize(
    ("batch_end", "project_total"),
    [
        (6, 50),
        (8, 50),
        (50, 50),
        (200, 200),
    ],
)
def test_phase4_golden_round_trip_scales(batch_end: int, project_total: int) -> None:
    bounds = compute_scaled_act_bounds(project_total, [0.24, 0.26, 0.26, 0.24])
    scenes = _golden_scenes(1, batch_end, bounds)
    plants = [{"plant": "Obsidian key", "payoff": "Opens core gate", "payoff_scene": project_total}]

    storyline = build_canonical_storyline(
        project_id=f"golden-{batch_end}-of-{project_total}",
        title=f"Golden {batch_end}/{project_total}",
        premise="Deterministic multi-scale verification",
        total_scenes=batch_end,
        project_total_scenes=project_total,
        structure_type="4_act",
        act_bounds=bounds,
        characters=_golden_characters(),
        scenes=scenes,
        plant_and_payoff_map=plants,
    )

    # Full package with evaluated judge certifies at 100/100; unevaluated draft is blocked under STRICT_PIPELINE_CERTIFICATION.
    unevaluated_pkg = {
        **copy.deepcopy(storyline),
        "export_status": {
            "status": "COMPLETE",
            "certified": True,
            "effective_score": 100,
            "judge_status": "unevaluated",
        },
        "data": {
            "storyline": copy.deepcopy(storyline),
            "characters": copy.deepcopy(storyline["characters"]),
            "scenes": copy.deepcopy(storyline["scenes"]),
        },
    }
    with patch.object(export_api, "_resolve_project", new=AsyncMock(return_value=MagicMock())):
        blocked = asyncio.run(
            run_export_blueprint_pipeline(
                "p-golden",
                BlueprintPipelineRequest(payload=unevaluated_pkg, variant="full_package"),
                current_user=MagicMock(),
                session=MagicMock(),
            )
        )["data"]
    assert blocked["certified"] is False

    evaluated_pkg = copy.deepcopy(unevaluated_pkg)
    evaluated_pkg["export_status"]["judge_status"] = "evaluated"
    with patch.object(export_api, "_resolve_project", new=AsyncMock(return_value=MagicMock())):
        passed = asyncio.run(
            run_export_blueprint_pipeline(
                "p-golden",
                BlueprintPipelineRequest(payload=evaluated_pkg, variant="full_package"),
                current_user=MagicMock(),
                session=MagicMock(),
            )
        )["data"]
    assert passed["certified"] is True
    assert passed["score"] == 100

    opt = passed["result_payload"]
    # Contiguous scene numbers & batch_range accuracy
    assert [s["scene_number"] for s in opt["scenes"]] == list(range(1, batch_end + 1))
    assert opt["project"]["batch_range"] == {
        "start_scene": 1,
        "end_scene": batch_end,
        "count": batch_end,
    }
    assert opt["project"]["project_total_scenes"] == project_total

    # Zero duplicate active roster entries and zero unmapped leakage in canonical root
    roster_names = opt["project"]["character_roster"]
    assert len(roster_names) == len(set(roster_names))
    assert "Deleted Draft" not in roster_names
    assert [c["name"] for c in opt["characters"]] == roster_names

    # Monotonic character state progression & no premature #State 05 on early partial chunks
    states = [s["recommended_character_state"] for s in opt["director_sync"]]
    state_nums = [int(st.split()[-1]) for st in states]
    assert state_nums == sorted(state_nums)
    if batch_end < project_total:
        assert max(state_nums) < 5
        assert opt["plant_and_payoff_map"][0].get("deferred_to_next_batch") is True
    else:
        assert state_nums[-1] == 5
        assert opt["plant_and_payoff_map"][0].get("deferred_to_next_batch") is not True

    # Round-trip through normalize_storyline_payload
    normalized = normalize_storyline_payload(opt)
    assert normalized["scene_count"] == batch_end
    assert normalized["unwrapped_from"] == "scenes"
