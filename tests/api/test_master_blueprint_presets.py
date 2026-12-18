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



def _db_blueprint(*, prompt_block: str = "TEST SELECTED BLUEPRINT BLOCK", version: str = "6.1.0"):
    """Minimal selected-blueprint payload (dynamic source of truth for tests)."""
    aspects = [
        "cold_open_impact", "plant_and_payoff_integrity", "theme_duality_subtext",
        "fair_play_twist", "micro_fluctuation", "climax_convergence",
    ]
    return {
        "id": "test-selected-blueprint-id",
        "slug": "master_screenwriter_blueprint",
        "name": "Test Selected Blueprint V6.1",
        "version": version,
        "tagline": "selected by user",
        "content": {
            "pillars": {
                "cold_open_escalation": {"directives": ["open at peak stakes"]},
                "theme_subtext_duality_payoff": {"directives": ["want vs need"]},
                "layered_structure_fairplay_fastdialogue": {"directives": ["fair play"]},
                "comic_relief_micro_fluctuation": {"directives": ["micro rhythm"]},
                "climax_convergence_echo_resolution": {"directives": ["converge"]},
                "quality_evaluation_6_aspects": {"aspects": aspects},
            },
            "quality_aspects": aspects,
            "quality_rubric": {a: f"rubric:{a}" for a in aspects},
            "prompt_block": prompt_block,
            "act_mandates": {str(i): f"mandate {i}" for i in range(1, 6)},
        },
        "evaluation_srt_refs": [],
        "readiness_status": "siap_pakai",
        "is_active": True,
    }


def test_list_presets_endpoint_and_contract_structure(client: TestClient, auth_headers: dict[str, str]):
    """GET /blueprint/presets returns no static presets; contracts come from the selected dynamic blueprint."""
    project_id = _create_project(client, auth_headers, "#Style 02")
    res = client.get(f"/api/v1/projects/{project_id}/blueprint/presets", headers=auth_headers)
    assert res.status_code == 200, res.text
    payload = res.json()["data"]
    presets = payload["presets"]
    assert presets == []
    assert payload["project_style_code"] == "#Style 02"
    c = resolve_blueprint_contract(total_scenes=50, db_blueprint=_db_blueprint()).model_dump(mode="json")
    acts = c["screenwriter_config"]["freytag_act_distribution"]
    assert 3 <= len(acts) <= 5
    assert sum(a["scene_count"] for a in acts) == 50
    # STEP 2 blueprint fields present in serialized contract
    assert c["screenwriter_config"]["blueprint_id"] == "master_screenwriter_blueprint"
    assert c["screenwriter_config"]["blueprint_version"] == "6.1.0"
    assert c["screenwriter_config"]["quality_aspects"] == [
        "cold_open_impact", "plant_and_payoff_integrity", "theme_duality_subtext",
        "fair_play_twist", "micro_fluctuation", "climax_convergence",
    ]
    assert set(c["blueprint_manifest"]["pillars"].keys()) == {
        "cold_open_escalation", "theme_subtext_duality_payoff",
        "layered_structure_fairplay_fastdialogue", "comic_relief_micro_fluctuation",
        "climax_convergence_echo_resolution", "quality_evaluation_6_aspects",
    }
    assert len(c["retention_blocks"]) >= 6
    assert c["screenwriter_config"]["cold_open"]["enabled"] is True
    assert c["screenwriter_config"]["dialogue_calibration"]["wps_min"] == 1.8
    assert c["screenwriter_config"]["dialogue_calibration"]["wps_max"] == 2.8




def test_resolve_contract_scaling_cold_open_180s_and_5act_sequencer():
    """STEP 2: master contract scales 50/100 contiguously; legacy ids map to master; overrides honored."""
    from backend.app.domain.blueprint_presets import RetentionBlock

    assert list_master_blueprint_presets() == []
    for pid in ("master_screenwriter_blueprint", "mythic_freytag_saga", None):
        for total in (50, 100):
            contract = resolve_blueprint_contract(preset_id=pid, total_scenes=total, db_blueprint=_db_blueprint())
            acts = contract.screenwriter_config.freytag_act_distribution
            assert contract.preset_id == "master_screenwriter_blueprint"
            assert contract.preset_version == "6.1.0"
            assert sum(a.scene_count for a in acts) == total
            assert acts[0].start_scene == 1
            assert acts[-1].end_scene == total
            for i in range(len(acts) - 1):
                assert acts[i].end_scene + 1 == acts[i + 1].start_scene
            assert contract.screenwriter_config.cold_open.enabled is True

    custom_blocks = [
        RetentionBlock(block_id="blk-a", order_index=0, act_number=1, scene_anchor=1, mechanic="test", hook_type="zeigarnik_loop"),
        RetentionBlock(block_id="blk-b", order_index=1, act_number=1, scene_anchor=5, mechanic="test", hook_type="pattern_interrupt"),
    ]
    overrides = BlueprintUserOverrides(
        cold_open_mode="extended_spectacle_180s",
        cold_open_enabled=True,
        cold_open_scene_range=(1, 11),
        retention_blocks=custom_blocks,
        reordered_retention_block_ids=["blk-b", "blk-a"],
        custom_motif_prop="Cracked Brass Compass",
    )
    overridden = resolve_blueprint_contract(preset_id="mythic_freytag_saga", total_scenes=50, user_overrides=overrides, db_blueprint=_db_blueprint())
    assert overridden.screenwriter_config.cold_open.mode == "extended_spectacle_180s"
    assert overridden.screenwriter_config.cold_open.scene_range == (1, 11)
    assert [b.block_id for b in overridden.retention_blocks] == ["blk-b", "blk-a"]
    assert "Cracked Brass Compass" in overridden.transition_rules.recurring_motif_mandate


def test_master_blueprint_scale_modes_and_quality_gate():
    """STEP 2: epic/intimate scale follows premise; 6-aspect quality gate evaluates treatments."""
    from backend.app.domain.master_screenwriter_blueprint import default_scale_mode, scale_directive
    from backend.app.domain.screenwriter import evaluate_master_blueprint_quality

    assert default_scale_mode("Epic war saga", "Dragon kingdoms battle monster armies") == "epic"
    assert default_scale_mode("Intimate family drama", "A quiet portrait of grief") == "intimate"
    assert default_scale_mode("Mystery thriller", "A detective investigates a locked room") == "standard"
    assert "EPIC SCALE" in scale_directive("epic")
    assert "INTIMATE SCALE" in scale_directive("intimate")

    contract = resolve_blueprint_contract(total_scenes=50, db_blueprint=_db_blueprint())
    rich = {"acts": [{"dramatic_goal": "Cold open plant anchor motif; want vs need subtext theme", "key_beat": "fair play twist clue; comic irony release; intimacy complication; payoff echo; active choice sacrifice converges"}]}
    q = evaluate_master_blueprint_quality(rich, contract)
    assert q["score"] == 100
    assert all(v == "pass" for v in q["aspects"].values())
    poor = evaluate_master_blueprint_quality({"acts": [{"dramatic_goal": "People walk around town", "key_beat": "Nothing much happens"}]}, contract)
    assert poor["score"] < 100
    assert poor["warnings"]


def test_master_blueprint_prompt_and_shot_split_dynamic_default():
    """System prompt carries no static blueprint; shot-split default camera is dynamic tracking."""
    import asyncio
    from backend.app.domain.screenwriter import POLYA_SCREENWRITER_SYSTEM_PROMPT, PolyaScreenwriterEngine

    # Static blueprint removed from the system prompt: identity only.
    assert "MASTER SCREENWRITER BLUEPRINT" not in POLYA_SCREENWRITER_SYSTEM_PROMPT
    assert "CORE DRAMATURGY (STEP 2)" not in POLYA_SCREENWRITER_SYSTEM_PROMPT

    async def _run():
        eng = PolyaScreenwriterEngine()
        async def _no_llm(messages, retry_on_parse_error=True):
            raise RuntimeError("no llm in unit test")
        eng._call_llm = _no_llm  # fallback path exercised
        planned = await eng.plan_scene_shot_split(
            scene_number=1, slugline="EXT. SKYBRIDGE - NIGHT",
            narrative_goal="Hero argues with rival while running",
            dialogue="Move now. We cannot wait.", target_duration=10.0,
        )
        return planned
    planned = asyncio.run(_run())
    assert len(planned) == 2
    assert planned[0]["camera_code"] == "#Cam 18"
    assert planned[0].get("duration", planned[0].get("duration_seconds", 0)) > 0
    assert "transition_type" in planned[0]
    assert "time_segments" in planned[0]



def test_director_rag_timeout_and_explicit_degraded_telemetry():
    """Verify director RAG timeout and explicit degraded-mode telemetry when offline (screenwriter RAG removed)."""
    import asyncio

    settings = get_settings()
    assert settings.polia_rag_timeout_sec >= 8.0

    bad_dir_client = DirectorRAGClient(enabled=True, base_url="http://127.0.0.1:59991", timeout_sec=1.0)
    dir_res = asyncio.run(bad_dir_client.retrieve(scene_beat="Hero enters cavernous reactor", style_code="#Style 02"))

    assert dir_res["telemetry"]["service"] == "director_8765"
    assert dir_res["telemetry"]["status"] != "ok"
    assert dir_res["telemetry"]["error"] is not None


def test_director_bounded_retry_repair_and_non_verbal_enforcement():
    """Director Engine retries up to max_retries=2 and repairs bad matrix codes / durations."""
    import asyncio

    contract = resolve_blueprint_contract(preset_id=None, total_scenes=50, db_blueprint=_db_blueprint())
    # STEP 1 neutral: dialogue allowed, no non-verbal lock, no forbidden cams
    assert contract.screenwriter_config.dialogue_calibration.spoken_dialogue_allowed is True
    assert contract.director_matrix_defaults.forbidden_cams == []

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
                            "duration_seconds": 3.0,
                            "camera_code": "#Cam 25",
                            "lens_code": "#Lens 01",
                            "comp_code": "#Comp 01",
                            "light_code": "#Light 01",
                            "act_code": "#Act 22",
                            "speed_code": "#Speed 04",
                            "dialogue": "Hey look out behind the crate!",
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
                scenes=[{
                    "scene_number": 1,
                    "slugline": "EXT. COBBLESTONE PLAZA - DAY",
                    "narrative_goal": "Miming chase around fruit cart",
                    "dialogue": "",
                    "duration_target": 5.0,
                    "transition_intent": "MATCH_CUT",
                }],
                act_number=1,
                contract=contract,
                auto_split_shots=False,
            )
        )

    assert bad_llm_calls == 3
    assert 1 in res["repaired_scenes"]
    repaired_shots = res["shots_by_scene"][1]
    assert round(sum(s["duration_seconds"] for s in repaired_shots), 2) == 5.0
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
    contract = resolve_blueprint_contract(preset_id="kinetic_retention_propulsion", total_scenes=50, db_blueprint=_db_blueprint())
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
                "allow_cast_generation": True,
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
                "allow_cast_generation": True,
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
