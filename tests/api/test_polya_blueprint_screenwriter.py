import asyncio
import json
import uuid
from unittest.mock import AsyncMock, MagicMock, patch
import pytest
from fastapi.testclient import TestClient

from backend.app.domain.screenwriter import (
    PolyaScreenwriterEngine,
    SceneBlueprintItem,
    ActBlueprintData,
    MasterTreatmentData,
    ActTreatmentItem,
    get_act_bounds,
    _determine_scene_duration,
)
from backend.app.domain.blueprint_presets import resolve_blueprint_contract


def _contract():
    return resolve_blueprint_contract(
        total_scenes=50,
        db_blueprint={
            "id": "test-bp",
            "slug": "master_screenwriter_blueprint",
            "name": "Test Selected Blueprint",
            "version": "6.1.0",
            "tagline": "test",
            "content": {
                "pillars": {},
                "quality_aspects": [],
                "quality_rubric": {},
                "prompt_block": "TEST SELECTED BLUEPRINT BLOCK",
                "act_mandates": {"1": "m1", "2": "m2", "3": "m3", "4": "m4"},
            },
            "evaluation_srt_refs": [],
            "readiness_status": "siap_pakai",
            "is_active": True,
        },
    )


def test_get_act_bounds_scaling():
    """STEP 1: equal-partition bounds — zero gap/overlap, exact sum at all scales."""
    for total in (50, 100, 200, 420, 450):
        bounds = get_act_bounds(total)
        assert len(bounds) == 4
        assert bounds[0][0] == 1
        assert bounds[-1][1] == total
        assert sum(end - start + 1 for start, end in bounds) == total
        for i in range(1, len(bounds)):
            assert bounds[i][0] == bounds[i - 1][1] + 1
    # 50-scene equal split anchors (coincidentally equal to legacy quartile anchors)
    b50 = get_act_bounds(50)
    assert b50 == [(1, 12), (13, 25), (26, 38), (39, 50)]



def test_determine_scene_duration_pacing():
    """Dynamic-only pacing: every mode normalizes to dynamic, always <10s.

    Flat 5s/10s/15s presets are removed; per-act dynamic bases rise
    7.0s -> 9.0s with act tension so the dialogue word cap scales with
    duration (WPS) while every scene stays strictly under 10 seconds.
    """
    assert _determine_scene_duration(1, "dynamic") == 7.0
    assert _determine_scene_duration(2, "dynamic") == 8.0
    assert _determine_scene_duration(3, "dynamic") == 8.5
    assert _determine_scene_duration(4, "dynamic") == 9.0
    assert _determine_scene_duration(5, "dynamic") == 9.0
    for mode in ("flat_5s", "flat_10s", "flat_15s", "unknown-mode", None):
        for act in range(1, 6):
            assert _determine_scene_duration(act, mode) < 10.0


def test_generate_master_treatment_with_cast_and_bible():
    """Verify treatment generation correctly constructs prompt with Cast & Bible context."""
    engine = PolyaScreenwriterEngine()

    characters = [
        {"name": "Arya Vance", "role": "Protagonist", "narrative_summary": "Rogue neural runner seeking redemption."},
        {"name": "Kaelen Voss", "role": "Antagonist", "narrative_summary": "Syndicate enforcer obsessed with order."},
    ]
    project_ctx = {
        "title": "Neon Syndicate",
        "logline": "A rogue runner uncovers a neural conspiracy.",
        "genre": "Cyberpunk Thriller",
        "visual_tone": "High contrast neon and perpetual rain",
    }

    mock_treatment_data = {
        "title": "Neon Syndicate",
        "logline": "A rogue runner uncovers a neural conspiracy in Neo Jakarta.",
        "theme": "Free will vs artificial destiny",
        "dramatic_premise": "Arya struggles between her syndicate programming and human empathy.",
        "total_scenes": 50,
        "acts": [
            {"act_number": 1, "act_title": "Ordinary Reality", "start_scene": 1, "end_scene": 12, "dramatic_goal": "Arya uncovers anomaly", "key_beat": "Threshold crossing"},
            {"act_number": 2, "act_title": "Rising Syndicate", "start_scene": 13, "end_scene": 25, "dramatic_goal": "Kaelen pursues Arya", "key_beat": "Midpoint betrayal"},
            {"act_number": 3, "act_title": "The Abyss", "start_scene": 26, "end_scene": 38, "dramatic_goal": "All seems lost", "key_beat": "Breakthrough revelation"},
            {"act_number": 4, "act_title": "Final Convergence", "start_scene": 39, "end_scene": 50, "dramatic_goal": "Climactic duel with Kaelen", "key_beat": "Master resolution"},
        ],
    }

    captured_messages = None

    async def fake_call_llm(messages: list[dict[str, str]], retry_on_parse_error: bool = True, **kwargs) -> dict:
        nonlocal captured_messages
        captured_messages = messages
        return dict(mock_treatment_data)

    async def run():
        with patch.object(engine, "_call_llm", side_effect=fake_call_llm):
            return await engine.generate_master_treatment(
                project_title="Neon Syndicate",
                premise="Arya fights the Syndicate",
                total_scenes=50,
                characters=characters,
                project_context=project_ctx,
                blueprint_contract=_contract(),
            )

    result = asyncio.run(run())

    assert not result.get("used_fallback")
    assert result["logline"] == mock_treatment_data["logline"]
    assert len(result["acts"]) == 4
    assert result["acts"][0]["act_number"] == 1
    # Verify cast & bible appeared in prompt
    assert captured_messages is not None
    user_prompt = captured_messages[1]["content"]
    assert "Arya Vance" in user_prompt
    assert "Kaelen Voss" in user_prompt
    assert "High contrast neon" in user_prompt


def test_generate_act_scenes_chunking_and_intra_act_handover():
    """Verify intra-act sub-chunking (3 scenes via shared setting) passes last 3 scenes to next chunk."""
    engine = PolyaScreenwriterEngine()

    characters = [{"name": "Arya Vance", "role": "Protagonist"}]
    messages_received = []

    # Phase routing: beat_sheet calls are diverted before scene chunking.
    # At total=100 (>60) the engine now requires a valid LLM beat sheet
    # (never the scaffold), so this fake answers beat-sheet windows with
    # full SceneBeat payloads and scene chunks with scene payloads.
    beat_messages_received = []

    def _fake_beat(start, end):
        return {
            "scene_number": 0,
            "act_number": 1,
            "slugline": "EXT. PLACE - DAY",
            "narrative_goal": "Advance the act goal",
            "dramatic_objective": "Push toward the goal",
            "character_objective": "Pursue the objective",
            "conflict": "Opposition blocks progress",
            "obstacle": "A locked gate",
            "emotional_state_before": "Hopeful",
            "emotional_state_after": "Determined",
            "information_revealed": "A clue surfaces",
            "decision_or_reversal": "Press on despite risk",
            "setup_references": [],
            "payoff_references": [],
            "continuity_requirements": "Match prior state",
            "transition_to_next_scene": "Hard cut to next beat",
            "estimated_duration_seconds": 9.0,
            "previous_condition": "Starting out",
            "new_condition": "Closer to goal",
            "causal_parent_scene": 0,
            "status_change": "Progress",
            "misbelief_challenged": "None",
            "fear_triggered": "None",
            "price_paid": "Effort",
            "relationship_before": "Neutral",
            "relationship_after": "Allied",
            "emotion_subject": "Arya Vance",
            "tension_level": 5,
            "is_turning_point": False,
            "micro_beat": "Beat advances",
        }

    def _beat_payload_for(start, end):
        beats = []
        for n in range(start, end + 1):
            beat = dict(_fake_beat(start, end))
            beat["scene_number"] = n
            beat["causal_parent_scene"] = n - 1
            beat["slugline"] = f"INT. SECTOR {n} - DAY"
            beat["narrative_goal"] = f"Beat {n} goal"
            beat["dramatic_objective"] = f"Objective {n}"
            beat["conflict"] = f"Conflict {n}"
            beat["obstacle"] = f"Obstacle {n}"
            beat["information_revealed"] = f"Reveal {n}"
            beat["decision_or_reversal"] = f"Decision {n}"
            beats.append(beat)
        return {"scene_beat_sheet": beats}

    async def fake_call_llm(messages: list[dict[str, str]], retry_on_parse_error: bool = True, **kwargs) -> dict:
        if kwargs.get("phase") == "beat_sheet" or "scene_beat_sheet" in messages[1]["content"]:
            beat_messages_received.append(messages)
            import re as _re
            m = _re.search(r"Scenes (\d+)-(\d+)", messages[1]["content"])
            bs, be = (int(m.group(1)), int(m.group(2))) if m else (1, 25)
            return _beat_payload_for(bs, be)
        messages_received.append(messages)
        call_idx = len(messages_received) - 1
        start = call_idx * 3 + 1
        end = min(start + 2, 25)
        scenes = [
            {
                "scene_number": i,
                "slugline": f"EXT. SECTOR {i} - NIGHT",
                "narrative_goal": f"Beat {i} progression",
                "primary_character": "Arya Vance",
                "dialogue": f"Lines for scene {i}.",
                "duration_seconds": 15.0,
            }
            for i in range(start, end + 1)
        ]
        return {
            "act_number": 1,
            "act_title": "Setup",
            "act_summary": "Arya journeys into the deep network.",
            "scenes": scenes,
        }

    async def run():
        with patch.object(engine, "_call_llm", side_effect=fake_call_llm):
            return await engine.generate_act_scenes(
                act_number=1,
                total_scenes=100,
                duration_mode="dynamic",
                premise="Arya's ascent",
                characters=characters,
            )

    result = asyncio.run(run())

    assert not result.get("used_fallback")
    assert len(result["scenes"]) == 25
    assert result["scenes"][0]["scene_number"] == 1
    assert result["scenes"][-1]["scene_number"] == 25
    # Nine LLM calls were made due to shared 3-scene chunking (25 scenes)
    assert len(messages_received) == 9
    # Verify second chunk received intra-act handover of the preceding scenes
    second_prompt = messages_received[1][1]["content"]
    assert "Direct Narrative Handover from previous scenes" in second_prompt
    assert "Scene 3" in second_prompt


def test_json_clean_and_repair():
    """Verify dirty Markdown fences and 1x auto-repair for broken JSON."""
    engine = PolyaScreenwriterEngine()

    # 1. Dirty markdown JSON with trailing comma
    dirty_text = """```json
    {
      "logline": "Repaired logline",
      "theme": "Honor",
      "acts": [
        {"act_number": 1, "title": "Act 1", "dramatic_arc": "Start", "key_turning_point": "Break"},
      ]
    }
    ```"""
    parsed = engine._clean_and_parse_json(dirty_text)
    assert parsed is not None
    assert parsed["logline"] == "Repaired logline"

    # 2. Repair via LLM on broken JSON
    call_count = 0

    mock_resp1 = MagicMock()
    mock_resp1.status_code = 200
    mock_resp1.json.return_value = {
        "choices": [{"message": {"content": "This is completely broken {not json"}}]
    }

    mock_resp2 = MagicMock()
    mock_resp2.status_code = 200
    mock_resp2.json.return_value = {
        "choices": [{"message": {"content": json.dumps({"repaired": True, "value": 42})}}]
    }

    async def fake_post(*args, **kwargs):
        nonlocal call_count
        call_count += 1
        if call_count == 1:
            return mock_resp1
        return mock_resp2

    async def run():
        with patch("httpx.AsyncClient.post", side_effect=fake_post):
            return await engine._call_llm([{"role": "user", "content": "Hello"}], retry_on_parse_error=True)

    repaired_res = asyncio.run(run())
    assert repaired_res.get("repaired") is True
    assert call_count == 2


def test_blueprint_api_treatment_and_generate_act(client: TestClient, auth_headers: dict[str, str]):
    """Verify backend endpoints /blueprint/treatment and /blueprint/generate-act end-to-end."""
    # 1. Create project
    create_p = client.post("/api/v1/projects", json={"title": "Polya Screenplay Feature"}, headers=auth_headers)
    assert create_p.status_code == 201
    project_id = create_p.json()["data"]["id"]

    # 2. Seed a character
    char_resp = client.post(
        f"/api/v1/projects/{project_id}/characters",
        json={
            "name": "Detective Vane",
            "role": "PROTAGONIST",
            "base_prompt": "Cybernetic detective in worn trenchcoat with neon ocular implant.",
            "narrative_summary": "Cynical detective on cybernetic investigation.",
        },
        headers=auth_headers,
    )
    assert char_resp.status_code == 201

    mock_treatment = {
        "title": "Polya Screenplay Feature",
        "logline": "Detective Vane investigates a rogue intelligence.",
        "theme": "Free will in the machine age",
        "dramatic_premise": "Vane uncovers a shadow AI network. Cold open plants a brass anchor motif; want vs need subtext theme; fair-play twist clue revelation; comic irony intimacy complication release; active choice sacrifice payoff echo converges.",
        "total_scenes": 50,
        "acts": [
            {"act_number": 1, "act_title": "Setup", "start_scene": 1, "end_scene": 12, "dramatic_goal": "Discovery", "key_beat": "Inciting Incident"},
            {"act_number": 2, "act_title": "Trials", "start_scene": 13, "end_scene": 25, "dramatic_goal": "Escalation", "key_beat": "Midpoint"},
            {"act_number": 3, "act_title": "Crisis", "start_scene": 26, "end_scene": 38, "dramatic_goal": "Dark Night", "key_beat": "Climax Turn"},
            {"act_number": 4, "act_title": "Resolution", "start_scene": 39, "end_scene": 50, "dramatic_goal": "Final Duel", "key_beat": "Denouement"},
        ],
    }

    mock_act_scenes = {
        "act_number": 1,
        "act_title": "Setup",
        "act_summary": "Detective Vane enters the neural core.",
        "scenes": [
            {
                "scene_number": i,
                "slugline": f"INT. NEON HUB {i} - NIGHT",
                "narrative_goal": f"Investigate node {i}; cold open plant anchor motif payoff echo, want need subtext theme, fair twist clue revelation, comic irony intimacy complication release, active choice sacrifice converges",
                "primary_character": "Detective Vane",
                "dialogue": f"Tracing signal {i} to the core.",
                "duration_seconds": 15.0,
            }
            for i in range(1, 13)
        ],
    }

    async def fake_call_llm(messages: list[dict[str, str]], retry_on_parse_error: bool = True, **kwargs) -> dict:
        user_content = messages[-1]["content"] if messages else ""
        if "Treatment" in user_content or "Story Treatment" in user_content:
            return dict(mock_treatment)
        return dict(mock_act_scenes)

    with patch.object(PolyaScreenwriterEngine, "_call_llm", side_effect=fake_call_llm):
        # 3. Call generate blueprint treatment
        treat_resp = client.post(
            f"/api/v1/projects/{project_id}/blueprint/treatment",
            json={
                "total_scenes": 50,
                "duration_mode": "dynamic",
                "premise": "Detective Vane investigates a rogue intelligence.",
                "clear_existing": True,
            },
            headers=auth_headers,
        )
        assert treat_resp.status_code == 200
        treat_data = treat_resp.json()["data"]
        assert "logline" in treat_data
        assert len(treat_data.get("acts", [])) == 4

        # 4. Generate Act 1
        act1_resp = client.post(
            f"/api/v1/projects/{project_id}/blueprint/generate-act",
            json={
                "act_number": 1,
                "total_scenes": 50,
                "duration_mode": "dynamic",
                "auto_split_shots": True,
            },
            headers=auth_headers,
        )
        assert act1_resp.status_code == 200
        act1_data = act1_resp.json()["data"]
        assert act1_data["act_number"] == 1
        assert act1_data["scenes_generated"] == 12  # Act 1 of 50 scenes is 12 scenes
        assert act1_data["shots_generated"] >= 12

    # 5. Verify scenes in DB
    scenes_resp = client.get(f"/api/v1/projects/{project_id}/scenes?act=1", headers=auth_headers)
    assert scenes_resp.status_code == 200
    scenes = scenes_resp.json()["data"]
    assert len(scenes) == 12
    assert scenes[0]["act_number"] == 1
    assert scenes[0]["scene_number"] == 1
    # Check that shots were auto-split and primary dialogue exists
    first_scene_id = scenes[0]["id"]
    shots_resp = client.get(f"/api/v1/projects/{project_id}/scenes/{first_scene_id}/shots", headers=auth_headers)
    assert shots_resp.status_code == 200
    shots = shots_resp.json()["data"]
    assert len(shots) >= 1


def test_get_act_bounds_multi_structures_scaling():
    """Verify get_act_bounds() produces strictly zero gap, zero overlap, and exact sum for all 4 structures (50-450 scenes)."""
    structures = ["3_act", "4_act", "youtube_viral", "5_act"]
    scales = [50, 100, 150, 200, 300, 420, 450]

    for st in structures:
        expected_acts = 3 if st == "3_act" else (5 if st == "5_act" else 4)
        for total in scales:
            bounds = get_act_bounds(total, structure_type=st)
            assert len(bounds) == expected_acts, f"Expected {expected_acts} acts for {st}, got {len(bounds)}"
            assert bounds[0][0] == 1, f"First act must start at 1 for {st} ({total} scenes)"
            assert bounds[-1][1] == total, f"Last act must end at {total} for {st} ({total} scenes)"

            total_calculated = 0
            for i in range(len(bounds)):
                start, end = bounds[i]
                assert start <= end, f"Inverted bounds {start} > {end} in {st} ({total} scenes)"
                total_calculated += (end - start + 1)
                if i > 0:
                    prev_start, prev_end = bounds[i - 1]
                    assert start == prev_end + 1, f"Gap or overlap detected between act {i} and {i+1} in {st}: {prev_end} -> {start}"

            assert total_calculated == total, f"Total scene sum mismatch for {st} ({total} scenes): got {total_calculated}"


def test_strict_llm_mode_no_mock_fallback_on_failure():
    """Verify Strict LLM Mode raises RuntimeError on LLM failure and never returns hardcoded sci-fi/distopian mock strings."""
    engine = PolyaScreenwriterEngine()

    async def failing_llm(*args, **kwargs):
        raise RuntimeError("OpenAI connection timed out after 120s")

    with patch.object(engine, "_call_llm", side_effect=failing_llm):
        # 1. generate_master_treatment must fail with RuntimeError
        with pytest.raises(RuntimeError) as exc_info:
            asyncio.run(
                engine.generate_master_treatment(
                    project_title="Strict Test",
                    premise="Failure scenario",
                    total_scenes=50,
                    blueprint_contract=_contract(),
                )
            )
        err_msg = str(exc_info.value)
        assert "timed out" in err_msg or "failed" in err_msg
        # Assert forbidden legacy mock phrases never appear
        assert "World Ordinary Life" not in err_msg
        assert "Sensor perimeter" not in err_msg
        assert "defensive grid" not in err_msg

        # 2. generate_act_scenes: Strict mode still forbids mock fallback —
        # no fabricated scenes are returned. Per the partial contract the
        # act returns every scene as a specific per-scene failure instead
        # of raising (valid scenes, had any succeeded, would be kept).
        act_result = asyncio.run(
            engine.generate_act_scenes(
                act_number=1,
                total_scenes=50,
                duration_mode="dynamic",
                premise="Failure scenario",
                blueprint_contract=_contract(),
            )
        )
        assert act_result["scenes"] == []
        assert act_result["used_fallback"] is False
        assert act_result["partial"] is True
        assert act_result["failed_scenes"] == list(range(1, 13))
        for failure in act_result["scene_failures"]:
            assert "timed out" in failure["error"]
        result_text = str(act_result)
        assert "World Ordinary Life" not in result_text
        assert "Sensor perimeter" not in result_text



def test_analyze_narrative_structure():
    """STEP 1: neutral advisory — no keyword heuristic, 4_act default, options retained."""
    engine = PolyaScreenwriterEngine()
    project_context = {
        "title": "Cosmic Pranks",
        "synopsis": "A clumsy space alien plays harmless slapstick pranks across the galaxy on YouTube shorts.",
        "genre_tone": "Kids Animation Slapstick",
        "master_style_code": "#Style 01",
        "total_scenes": 50,
    }
    result = engine.analyze_narrative_structure(project_context)
    assert result["recommended_structure"] == "4_act"
    assert "STEP 1" in result["strategic_rationale"]
    assert len(result["options"]) == 4
    opt_keys = {opt["structure_type"] for opt in result["options"]}
    assert opt_keys == {"3_act", "4_act", "youtube_viral", "5_act"}
    yt_opt = next(o for o in result["options"] if o["structure_type"] == "youtube_viral")
    assert yt_opt["acts_count"] == 4
    five_opt = next(o for o in result["options"] if o["structure_type"] == "5_act")
    assert five_opt["acts_count"] == 5
    # Hybrid must not force the heuristic baseline either
    import asyncio as _aio
    hybrid = _aio.run(engine.analyze_narrative_structure_hybrid(project_context))
    assert hybrid["recommended_structure"] == "4_act"
    assert hybrid.get("source") == "neutral_step1"


def test_blueprint_recommend_structure_api(client: TestClient, auth_headers: dict[str, str]):
    """Verify POST /api/v1/projects/{project_id}/blueprint/recommend-structure returns 200 with advisory data."""
    # 1. Create project with intimate indie drama synopsis
    create_p = client.post(
        "/api/v1/projects",
        json={
            "title": "Polya Advisory Test",
            "settings": {
                "synopsis": "An intimate indie drama character study exploring forgiveness and redemption.",
                "genre": "Indie Drama",
            },
        },
        headers=auth_headers,
    )
    assert create_p.status_code == 201
    project_id = create_p.json()["data"]["id"]

    resp = client.post(
        f"/api/v1/projects/{project_id}/blueprint/recommend-structure",
        json={"total_scenes": 100},
        headers=auth_headers,
    )

    assert resp.status_code == 200
    data = resp.json()["data"]
    assert data["recommended_structure"] == "4_act"
    assert "STEP 1" in data["strategic_rationale"]
    assert len(data["options"]) == 4


def test_legacy_instant_blueprint_deprecated_400(client: TestClient, auth_headers: dict[str, str]):
    """Verify legacy instant_structural on POST /projects/{project_id}/scenes returns 400 Bad Request."""
    create_p = client.post("/api/v1/projects", json={"title": "Legacy Blueprint Test"}, headers=auth_headers)
    assert create_p.status_code == 201
    project_id = create_p.json()["data"]["id"]

    resp = client.post(
        f"/api/v1/projects/{project_id}/scenes",
        json={"generate_blueprint": True, "total_scenes": 50},
        headers=auth_headers,
    )
    assert resp.status_code == 400
    err_text = (
        resp.json().get("error", {}).get("message", "")
        or resp.json().get("detail", "")
        or resp.text
    )
    assert "deprecated" in err_text.lower()
    assert "/blueprint/" in err_text
