"""Phase 2 Verification Suite for Master Blueprint Presets & Dual-Agent Pipeline."""

from __future__ import annotations

import uuid
from unittest.mock import AsyncMock, patch

from fastapi.testclient import TestClient
import pytest

from backend.app.core.config import get_settings
from backend.app.domain.blueprint_presets import (
    BlueprintUserOverrides,
    CustomReferenceHook,
    list_master_blueprint_presets,
    resolve_blueprint_contract,
)
from backend.app.domain.director_blueprint import (
    ForensicBlueprintLinter,
    PolyaDirectorBlueprintEngine,
)
from backend.app.domain.director_rag import DirectorRAGClient
from backend.app.domain.qc import QCEvaluationEngine
from backend.app.main import app
from backend.app.services.screenwriter_rag import ScreenwriterRAGClient


def _create_project(client: TestClient, auth_headers: dict[str, str], style_code: str = "#Style 01") -> str:
    res = client.post(
        "/api/v1/projects",
        headers=auth_headers,
        json={
            "title": f"Phase2 Master Preset Film {uuid.uuid4().hex[:6]}",
            "genre": "Action",
            "aspect_ratio": "16:9",
            "target_style_code": style_code,
        },
    )
    assert res.status_code in (200, 201), res.text
    return res.json()["data"]["id"]


def test_list_presets_endpoint_and_contract_structure(client: TestClient, auth_headers: dict[str, str]):
    """GET /blueprint/presets returns all 5 Master Presets with validated contracts."""
    project_id = _create_project(client, auth_headers, "#Style 02")
    res = client.get(f"/api/v1/projects/{project_id}/blueprint/presets", headers=auth_headers)
    assert res.status_code == 200, res.text
    payload = res.json()["data"]
    presets = payload["presets"]
    assert len(presets) == 5
    ids = {p["preset_id"] for p in presets}
    assert ids == {
        "kinetic_retention_propulsion",
        "prestige_psychological_crucible",
        "mythic_freytag_saga",
        "non_verbal_kinetic_pantomime",
        "lyrical_tactile_contemplation",
    }
    assert payload["project_style_code"] == "#Style 02"
    for p in presets:
        c = p["contract"]
        assert len(c["screenwriter_config"]["freytag_act_distribution"]) == 5
        assert c["qc_thresholds"]["insightface_min"] >= 0.85
        assert c["qc_thresholds"]["clip_min"] >= 0.80
        assert c["qc_thresholds"]["laion_min"] >= 8.0
        assert c["qc_thresholds"]["optical_flow_jitter_max"] <= 0.10
        assert c["qc_thresholds"]["audio_snr_db_min"] >= 32.0
        assert c["qc_thresholds"]["master_dna_freeze"] is True


def test_resolve_contract_scaling_cold_open_180s_and_5act_sequencer():
    """Verify 5-Act Freytag scaling (50 & 100), extended_spectacle_180s, and full 5-Act block reorder."""
    all_presets = list_master_blueprint_presets()
    for p in all_presets:
        pid = p["preset_id"]
        for total in (50, 100):
            contract = resolve_blueprint_contract(preset_id=pid, total_scenes=total)
            acts = contract.screenwriter_config.freytag_act_distribution
            assert sum(a.scene_count for a in acts) == total
            # Verify contiguous non-overlapping coverage 1..total
            assert acts[0].start_scene == 1
            assert acts[-1].end_scene == total
            for i in range(4):
                assert acts[i].end_scene + 1 == acts[i + 1].start_scene

    # Test Refinement #1 (extended_spectacle_180s) & Refinement #2 (full 5-Act retention reorder)
    base_contract = resolve_blueprint_contract(
        preset_id="mythic_freytag_saga",
        total_scenes=50,
    )
    reversed_ids = [b.block_id for b in reversed(base_contract.retention_blocks)]
    custom_blocks = []
    for idx, b in enumerate(reversed(base_contract.retention_blocks)):
        item = b.model_copy()
        item.order_index = idx
        if item.act_number == 5:
            item.enabled = False
        custom_blocks.append(item)

    overrides = BlueprintUserOverrides(
        cold_open_mode="extended_spectacle_180s",
        cold_open_enabled=True,
        cold_open_scene_range=(1, 11),
        retention_blocks=custom_blocks,
        reordered_retention_block_ids=reversed_ids,
        custom_motif_prop="Cracked Brass Compass",
    )
    overridden = resolve_blueprint_contract(
        preset_id="mythic_freytag_saga",
        total_scenes=50,
        user_overrides=overrides,
    )
    assert overridden.screenwriter_config.cold_open.mode == "extended_spectacle_180s"
    assert overridden.screenwriter_config.cold_open.scene_range == (1, 11)
    assert overridden.screenwriter_config.cold_open.duration_seconds >= 110.0
    assert [b.block_id for b in overridden.retention_blocks] == reversed_ids
    act5_blocks = [b for b in overridden.retention_blocks if b.act_number == 5]
    assert act5_blocks and all(not b.enabled for b in act5_blocks)
    assert "Cracked Brass Compass" in overridden.transition_rules.recurring_motif_mandate


def test_rag_timeouts_8s_and_explicit_degraded_telemetry():
    """Verify 8.0s RAG timeouts and explicit degraded-mode telemetry when offline."""
    import asyncio

    settings = get_settings()
    assert settings.polia_rag_timeout_sec >= 8.0
    assert settings.screenwriter_rag_timeout >= 8.0

    # Point clients at an unused port to verify explicit non-silent failure telemetry
    bad_dir_client = DirectorRAGClient(enabled=True, base_url="http://127.0.0.1:59991", timeout_sec=1.0)
    bad_sw_client = ScreenwriterRAGClient(enabled=True, base_url="http://127.0.0.1:59992", timeout_sec=1.0)

    dir_res = asyncio.run(bad_dir_client.retrieve(scene_beat="Hero enters cavernous reactor", style_code="#Style 02"))
    sw_res = asyncio.run(bad_sw_client.retrieve_structure_rules(structure_type="5_act", style_code="#Style 02"))

    assert dir_res["telemetry"]["service"] == "director_8765"
    assert dir_res["telemetry"]["status"] != "ok"
    assert dir_res["telemetry"]["error"] is not None

    assert sw_res["telemetry"]["service"] == "screenwriter_8766"
    assert sw_res["telemetry"]["status"] != "ok"
    assert sw_res["telemetry"]["error"] is not None


def test_director_bounded_retry_repair_and_non_verbal_enforcement():
    """Director Engine retries up to max_retries=2 and repairs non-verbal + bad matrix codes."""
    import asyncio

    contract = resolve_blueprint_contract(
        preset_id="non_verbal_kinetic_pantomime",
        total_scenes=50,
    )
    assert contract.screenwriter_config.dialogue_calibration.spoken_dialogue_allowed is False
    assert contract.screenwriter_config.dialogue_calibration.wps_max == 0.0

    # Mock Director LLM emitting illegal spoken dialogue, forbidden #Cam, and wrong duration
    bad_llm_calls = 0

    async def fake_bad_llm(messages, retry_on_parse_error=True):
        nonlocal bad_llm_calls
        bad_llm_calls += 1
        return {
            "scene_plans": [
                {
                    "scene_number": 1,
                    "shots": [
                        {
                            "shot_number": 1,
                            "duration_seconds": 3.0,  # sums to 3 != 5.0
                            "camera_code": "#Cam 25",  # forbidden in non-verbal preset
                            "lens_code": "#Lens 01",
                            "comp_code": "#Comp 01",
                            "light_code": "#Light 01",
                            "act_code": "#Act 22",
                            "speed_code": "#Speed 04",
                            "dialogue": "Hey look out behind the crate!",  # illegal spoken words!
                            "transition_type": "MATCH_CUT",
                        }
                    ],
                }
            ]
        }

    engine = PolyaDirectorBlueprintEngine(llm_caller=fake_bad_llm)
    with patch.object(
        DirectorRAGClient,
        "retrieve",
        AsyncMock(return_value={
            "director_context": "",
            "shots": [],
            "grammars": [],
            "telemetry": {"service": "director_8765", "endpoint": "/api/v1/director/retrieve", "status": "ok", "hits": 0, "error": None, "latency_ms": 1.0},
        }),
    ):
        res = asyncio.run(
            engine.plan_act_shots(
                scenes=[
                    {
                        "scene_number": 1,
                        "slugline": "EXT. COBBLESTONE PLAZA - DAY",
                        "narrative_goal": "Miming chase around fruit cart",
                        "dialogue": "",
                        "duration_target": 5.0,
                        "transition_intent": "MATCH_CUT",
                    }
                ],
                act_number=1,
                contract=contract,
                auto_split_shots=False,
            )
        )

    # 1 initial + MAX_RETRIES (2) = 3 invocations before deterministic schema repair
    assert bad_llm_calls == 3
    assert 1 in res["repaired_scenes"]
    repaired_shots = res["shots_by_scene"][1]
    assert round(sum(s["duration_seconds"] for s in repaired_shots), 2) == 5.0
    assert repaired_shots[0]["camera_code"] not in contract.director_matrix_defaults.forbidden_cams
    crit, _ = ForensicBlueprintLinter.lint_director_batch(
        [{"scene_number": 1, "duration_target": 5.0}],
        {1: repaired_shots},
        contract,
        act_number=1,
    )
    assert crit == []


def test_shot_granular_reference_hooks_persist_to_shots_api(
    client: TestClient, auth_headers: dict[str, str]
):
    """Refinement #5: custom_reference_hooks bind scene_preview_bg + shot_backgrounds into SQLite & /shots."""
    contract = resolve_blueprint_contract(preset_id="kinetic_retention_propulsion", total_scenes=50)
    act1_bounds = contract.screenwriter_config.freytag_act_distribution[0]
    start_s, end_s = act1_bounds.start_scene, act1_bounds.end_scene

    mock_treatment = {
        "logline": "A courier races a kinetic city lockdown.",
        "theme": "Momentum over paralysis",
        "character_arcs": "Kael goes from runner to catalyst.",
        "acts": [
            {
                "act_number": i,
                "act_title": f"Act {i}",
                "summary": f"Act {i} summary",
                "target_scene_range": f"Scenes {b.start_scene}-{b.end_scene}",
            }
            for i, b in enumerate(contract.screenwriter_config.freytag_act_distribution, start=1)
        ],
    }

    mock_act1_scenes = {
        "act_summary": "Act I Kinetic Cold Open & Inciting Rupture",
        "scenes": [
            {
                "scene_number": sn,
                "slugline": f"EXT. NEON SKYBRIDGE {sn} - NIGHT",
                "narrative_goal": f"Beat {sn} propulsive escalation",
                "dialogue": "Move now.",
                "emotion_tone": "urgent",
                "duration_target": 10.0,
                "transition_intent": "J_CUT",
                "visual_motif_cue": "Obsidian Watch",
            }
            for sn in range(start_s, end_s + 1)
        ],
    }

    async def fake_dir_llm(messages, retry_on_parse_error=True):
        # Parse scene numbers present in prompt batch
        import re as _re
        nums = [int(n) for n in _re.findall(r"- Scene (\d+) \(", messages[-1]["content"])]
        plans = []
        for sn in nums:
            plans.append({
                "scene_number": sn,
                "shots": [
                    {
                        "shot_number": 1,
                        "duration_seconds": 5.0,
                        "camera_code": "#Cam 04",
                        "lens_code": "#Lens 01",
                        "comp_code": "#Comp 01",
                        "light_code": "#Light 01",
                        "act_code": "#Act 01",
                        "speed_code": "#Speed 04",
                        "dialogue": "Move",
                        "transition_type": "J_CUT",
                        "audio_lead_seconds": -1.2,
                    },
                    {
                        "shot_number": 2,
                        "duration_seconds": 5.0,
                        "camera_code": "#Cam 06",
                        "lens_code": "#Lens 03",
                        "comp_code": "#Comp 03",
                        "light_code": "#Light 04",
                        "act_code": "#Act 02",
                        "speed_code": "#Speed 04",
                        "dialogue": "now.",
                        "transition_type": "L_CUT",
                        "audio_lead_seconds": 1.5,
                    },
                ],
            })
        return {"scene_plans": plans}

    project_id = _create_project(client, auth_headers, "#Style 01")
    user_overrides = {
        "premise": "High-stakes neon skybridge courier run",
        "custom_reference_hooks": [
            {
                "scene_number": 1,
                "scene_preview_bg": "https://cdn.example.com/sc1_preview.png",
                "shot_backgrounds": {
                    "1": "https://cdn.example.com/sc1_shot1_bg.png",
                    "2": "https://cdn.example.com/sc1_shot2_bg.png",
                },
                "director_note": "Keep amber sodium vapor rim light.",
            }
        ],
    }

    with (
        patch(
            "backend.app.domain.screenwriter.PolyaScreenwriterEngine.generate_master_treatment",
            AsyncMock(return_value={
                **mock_treatment,
                "rag_telemetry": [
                    {"service": "screenwriter_8766", "endpoint": "structure_rules", "status": "ok", "hits": 3, "error": None, "latency_ms": 12.0}
                ],
            }),
        ),
        patch(
            "backend.app.domain.screenwriter.PolyaScreenwriterEngine.generate_act_scenes",
            AsyncMock(return_value={
                **mock_act1_scenes,
                "rag_telemetry": [
                    {"service": "screenwriter_8766", "endpoint": "scene_craft", "status": "ok", "hits": 4, "error": None, "latency_ms": 10.0}
                ],
            }),
        ),
        patch(
            "backend.app.domain.director_rag.DirectorRAGClient.retrieve",
            AsyncMock(return_value={
                "director_context": "#Cam 04 Steadicam Follow",
                "shots": [],
                "grammars": [],
                "telemetry": {"service": "director_8765", "endpoint": "/api/v1/director/retrieve", "status": "ok", "hits": 4, "error": None, "latency_ms": 9.5},
            }),
        ),
        patch(
            "backend.app.domain.director_blueprint.PolyaDirectorBlueprintEngine._invoke_llm",
            side_effect=fake_dir_llm,
        ),
    ):
        t_res = client.post(
            f"/api/v1/projects/{project_id}/blueprint/treatment",
            headers=auth_headers,
            json={
                "total_scenes": 50,
                "structure_type": "5_act",
                "preset_id": "kinetic_retention_propulsion",
                "user_overrides": user_overrides,
                "clear_existing": True,
            },
        )
        assert t_res.status_code == 200, t_res.text

        a_res = client.post(
            f"/api/v1/projects/{project_id}/blueprint/generate-act",
            headers=auth_headers,
            json={
                "act_number": 1,
                "total_scenes": 50,
                "structure_type": "5_act",
                "preset_id": "kinetic_retention_propulsion",
                "user_overrides": user_overrides,
                "auto_split_shots": True,
            },
        )
        assert a_res.status_code == 200, a_res.text
        a_data = a_res.json()["data"]
        assert a_data["generator_type"] == "polya_dual_agent_screenwriter_director"
        assert a_data["used_fallback"] is False
        assert len(a_data["rag_telemetry"]) >= 2

    scenes_res = client.get(f"/api/v1/projects/{project_id}/scenes", headers=auth_headers)
    assert scenes_res.status_code == 200
    scenes = scenes_res.json()["data"]
    assert len(scenes) == (end_s - start_s + 1)
    scene1 = next(s for s in scenes if s["scene_number"] == 1)

    shots_res = client.get(f"/api/v1/projects/{project_id}/scenes/{scene1['id']}/shots", headers=auth_headers)
    assert shots_res.status_code == 200, shots_res.text
    shots = shots_res.json()["data"]
    assert len(shots) == 2
    assert shots[0]["fg_bg_layers"]["preview_url"] == "https://cdn.example.com/sc1_preview.png"
    assert shots[0]["custom_background"] == "https://cdn.example.com/sc1_shot1_bg.png"
    assert shots[0]["effective_background_url"] == "https://cdn.example.com/sc1_shot1_bg.png"
    assert shots[1]["custom_background"] == "https://cdn.example.com/sc1_shot2_bg.png"
    assert shots[1]["effective_background_url"] == "https://cdn.example.com/sc1_shot2_bg.png"


def test_qc_gatekeeper_strict_floors():
    """Confirm upgraded QC default floors match Master Gatekeeper standard."""
    strict_pass = QCEvaluationEngine.evaluate(
        face_similarity=0.86,
        clip_score=0.82,
        aesthetic_score=8.1,
        temporal_jitter=0.08,
        audio_snr_db=33.0,
    )
    assert strict_pass["passed"] is True
    assert strict_pass["warnings"] == []
    assert strict_pass["critical_defects"] == []

    sub_floor = QCEvaluationEngine.evaluate(
        face_similarity=0.84,
        clip_score=0.79,
        aesthetic_score=7.9,
        temporal_jitter=0.11,
        audio_snr_db=31.0,
    )
    assert sub_floor["passed"] is False
    assert len(sub_floor["warnings"]) == 5
