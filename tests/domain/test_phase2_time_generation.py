"""Phase 2: Screenwriter/Director time-coded generation, linter, repair."""

import asyncio
from unittest.mock import AsyncMock, patch

from fastapi.testclient import TestClient

from backend.app.domain.blueprint_presets import resolve_blueprint_contract
from backend.app.domain.director_blueprint import (
    ForensicBlueprintLinter,
    PolyaDirectorBlueprintEngine,
)
from backend.app.domain.director_rag import DirectorRAGClient
from backend.app.domain.screenwriter import PolyaScreenwriterEngine


def _valid_ranges(segs, duration):
    assert segs, "expected at least one segment"
    assert segs[0]["start_sec"] == 0.0
    assert segs[-1]["end_sec"] == duration
    for prev, cur in zip(segs, segs[1:]):
        assert cur["start_sec"] == prev["end_sec"]
    for seg in segs:
        assert seg["end_sec"] - seg["start_sec"] >= 0.9


def _contract():
    return resolve_blueprint_contract(
        preset_id="mythic_freytag_saga",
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


def _lint_shot(**over):
    shot = {
        "shot_number": 1,
        "duration_seconds": 5.0,
        "camera_code": "#Cam 04",
        "lens_code": "#Lens 02",
        "comp_code": "#Comp 01",
        "light_code": "#Light 03",
        "act_code": "#Act 01",
        "speed_code": "#Speed 03",
        "dialogue": "",
        "transition_type": "J_CUT",
    }
    shot.update(over)
    return shot


def _lint(segs, scene_over=None, **shot_over):
    scene = {"scene_number": 1, "duration_target": 5.0}
    if scene_over:
        scene.update(scene_over)
    shot = _lint_shot(time_segments=segs, **shot_over)
    return ForensicBlueprintLinter.lint_director_batch(
        [scene], {1: [shot]}, _contract(), act_number=1
    )


GOOD_SEGS = [
    {"start_sec": 0, "end_sec": 2, "action": "enter", "speed_code": "#Speed 03"},
    {"start_sec": 2, "end_sec": 5, "action": "advance"},
]


# --- Linter ------------------------------------------------------------------


def test_linter_accepts_valid_segments():
    crit, warn = _lint(GOOD_SEGS)
    assert crit == []
    assert warn == []


def test_linter_rejects_gap():
    crit, _ = _lint([
        {"start_sec": 0, "end_sec": 2, "action": "a"},
        {"start_sec": 3, "end_sec": 5, "action": "b"},
    ])
    assert any("contiguous" in c or "gap" in c for c in crit)


def test_linter_rejects_overlap():
    crit, _ = _lint([
        {"start_sec": 0, "end_sec": 3, "action": "a"},
        {"start_sec": 2, "end_sec": 5, "action": "b"},
    ])
    assert any("contiguous" in c or "gap" in c for c in crit)


def test_linter_rejects_end_mismatch_with_shot_duration():
    crit, _ = _lint([
        {"start_sec": 0, "end_sec": 2, "action": "a"},
        {"start_sec": 2, "end_sec": 4, "action": "b"},
    ])
    assert any("duration" in c for c in crit)


def test_linter_rejects_sub_minimum_segment():
    crit, _ = _lint([
        {"start_sec": 0, "end_sec": 0.5, "action": "a"},
        {"start_sec": 0.5, "end_sec": 5, "action": "b"},
    ])
    assert crit


def test_linter_rejects_camera_lock_override_on_standard_shot():
    crit, _ = _lint([
        {"start_sec": 0, "end_sec": 5, "action": "a", "camera_code": "#Cam 18", "lens_code": "#Lens 04"},
    ])
    assert any("camera lock" in c for c in crit)


def test_linter_allows_camera_override_on_oner_scene():
    crit, _ = _lint(
        [{"start_sec": 0, "end_sec": 5, "action": "a", "camera_code": "#Cam 18", "lens_code": "#Lens 04"}],
        scene_over={"is_oner": True},
    )
    assert crit == []


def test_linter_warns_when_segment_dialogue_exceeds_range_wps():
    segs = [
        {
            "start_sec": 0,
            "end_sec": 2,
            "action": "enter",
            "dialogue": "one two three four five six seven eight nine ten",
        },
        {"start_sec": 2, "end_sec": 5, "action": "advance"},
    ]
    crit, warn = _lint(segs)
    assert crit == []
    assert any("segment" in w and "spoken" in w for w in warn)


def test_linter_without_segments_remains_compatible():
    crit, _ = ForensicBlueprintLinter.lint_director_batch(
        [{"scene_number": 1, "duration_target": 5.0}],
        {1: [_lint_shot()]},
        _contract(),
        act_number=1,
    )
    assert crit == []


# --- Director plan_act_shots ---------------------------------------------------


def _fake_director_llm(shots, calls):
    async def fake(messages, retry_on_parse_error=True):
        calls.append(1)
        return {"scene_plans": [{"scene_number": 1, "shots": shots}]}

    return fake


def _run_director(shots, scene_over=None, contract=None):
    calls = []
    engine = PolyaDirectorBlueprintEngine(llm_caller=_fake_director_llm(shots, calls))
    scene = {
        "scene_number": 1,
        "slugline": "EXT. PLAZA - DAY",
        "narrative_goal": "Hero crosses the plaza",
        "dialogue": "",
        "duration_target": 5.0,
        "transition_intent": "J_CUT",
    }
    if scene_over:
        scene.update(scene_over)
    empty_rag = {
        "director_context": "",
        "shots": [],
        "grammars": [],
        "telemetry": {"service": "director_8765", "status": "ok", "hits": 0},
    }
    with patch.object(DirectorRAGClient, "retrieve", new=AsyncMock(return_value=empty_rag)):
        res = asyncio.run(
            engine.plan_act_shots(
                scenes=[scene],
                act_number=1,
                contract=contract or _contract(),
                auto_split_shots=False,
            )
        )
    return res, calls


def test_director_finalized_shots_carry_valid_segments():
    shots = [_lint_shot(time_segments=GOOD_SEGS)]
    res, calls = _run_director(shots)
    assert calls == [1]
    assert 1 not in res["repaired_scenes"]
    out = res["shots_by_scene"][1][0]
    segs = out["fg_bg_layers"]["time_segments"]
    _valid_ranges(segs, 5.0)
    assert segs[0]["action"] == "enter"
    assert out["time_segments"] == segs


def test_director_absent_segments_get_fallback_full_segment():
    res, _ = _run_director([_lint_shot()])
    out = res["shots_by_scene"][1][0]
    segs = out["fg_bg_layers"]["time_segments"]
    assert len(segs) == 1
    _valid_ranges(segs, 5.0)


def test_director_standard_camera_override_is_locked_by_repair():
    shots = [
        _lint_shot(
            time_segments=[
                {
                    "start_sec": 0,
                    "end_sec": 5,
                    "action": "track",
                    "camera_code": "#Cam 18",
                    "lens_code": "#Lens 04",
                    "speed_code": "#Speed 05",
                    "camera_motion": "slow push",
                }
            ]
        )
    ]
    res, calls = _run_director(shots)
    assert len(calls) == 3  # linter critical -> bounded retries -> repair
    out = res["shots_by_scene"][1][0]
    seg = out["fg_bg_layers"]["time_segments"][0]
    assert seg.get("camera_code") is None
    assert seg.get("lens_code") is None
    assert seg["speed_code"] == "#Speed 05"
    assert seg["camera_motion"] == "slow push"


def test_director_oner_keeps_segment_camera_and_lens():
    shots = [
        _lint_shot(
            time_segments=[
                {
                    "start_sec": 0,
                    "end_sec": 5,
                    "action": "track",
                    "camera_code": "#Cam 18",
                    "lens_code": "#Lens 04",
                }
            ]
        )
    ]
    res, calls = _run_director(shots, scene_over={"coverage_style": "visceral_oner"})
    assert calls == [1]
    out = res["shots_by_scene"][1][0]
    seg = out["fg_bg_layers"]["time_segments"][0]
    assert seg["camera_code"] == "#Cam 18"
    assert seg["lens_code"] == "#Lens 04"
    assert out["fg_bg_layers"].get("is_oner") is True


def test_director_malformed_segments_repaired_to_fallback():
    shots = [
        _lint_shot(
            time_segments=[
                {"start_sec": 0, "end_sec": 2, "action": "a"},
                {"start_sec": 4, "end_sec": 5, "action": "b"},
            ]
        )
    ]
    res, calls = _run_director(shots)
    assert len(calls) == 3
    assert 1 in res["repaired_scenes"]
    out = res["shots_by_scene"][1][0]
    segs = out["fg_bg_layers"]["time_segments"]
    assert len(segs) == 1
    _valid_ranges(segs, 5.0)
    crit, _ = ForensicBlueprintLinter.lint_director_batch(
        [{"scene_number": 1, "duration_target": 5.0}],
        {1: res["shots_by_scene"][1]},
        _contract(),
        act_number=1,
    )
    assert crit == []


# --- Screenwriter plan_scene_shot_split ---------------------------------------


def _run_split(llm_result, coverage="classic_coverage", target=10.0):
    engine = PolyaScreenwriterEngine()
    with patch.object(engine, "_call_llm", new=AsyncMock(return_value=llm_result)):
        return asyncio.run(
            engine.plan_scene_shot_split(
                scene_number=7,
                slugline="INT. STUDIO - NIGHT",
                narrative_goal="Hero crosses the room and stops.",
                dialogue="Hello there, wait for me now.",
                target_duration=target,
                coverage_style=coverage,
                style_code="#Style 01",
                act_number=1,
            )
        )


def _llm_shot(number, segs=None):
    shot = {
        "shot_number": number,
        "camera_code": "#Cam 04",
        "lens_code": "#Lens 02",
        "comp_code": "#Comp 01",
        "light_code": "#Light 03",
        "act_code": "#Act 01",
        "speed_code": "#Speed 03",
        "dialogue": "Hello there",
        "transition_type": "J_CUT",
    }
    if segs is not None:
        shot["time_segments"] = segs
    return shot


def test_screenwriter_split_emits_valid_segments_with_camera_lock():
    llm = {
        "shots": [
            _llm_shot(
                1,
                [
                    {
                        "start_sec": 0,
                        "end_sec": 2,
                        "action": "enter",
                        "camera_code": "#Cam 18",
                        "speed_code": "#Speed 05",
                        "camera_motion": "push in",
                    },
                    {"start_sec": 2, "end_sec": 5, "action": "advance"},
                ],
            ),
            _llm_shot(2),
        ]
    }
    planned = _run_split(llm)
    assert len(planned) == 2
    for shot in planned:
        _valid_ranges(shot["time_segments"], shot["duration_seconds"])
    first = planned[0]["time_segments"][0]
    assert first.get("camera_code") is None
    assert first["speed_code"] == "#Speed 05"
    assert first["camera_motion"] == "push in"
    assert planned[0]["is_oner"] is False


def test_screenwriter_split_malformed_segments_fall_back_to_full_segment():
    llm = {
        "shots": [
            _llm_shot(
                1,
                [
                    {"start_sec": 0, "end_sec": 2, "action": "a"},
                    {"start_sec": 4, "end_sec": 5, "action": "b"},
                ],
            ),
            _llm_shot(2),
        ]
    }
    planned = _run_split(llm)
    assert len(planned[0]["time_segments"]) == 1
    _valid_ranges(planned[0]["time_segments"], planned[0]["duration_seconds"])


def test_screenwriter_split_llm_failure_falls_back_deterministically():
    planned = _run_split(None)
    assert len(planned) == 2
    for shot in planned:
        assert len(shot["time_segments"]) == 1
        _valid_ranges(shot["time_segments"], shot["duration_seconds"])


def test_screenwriter_split_oner_keeps_segment_camera():
    """STEP 1: coverage_style no longer forces oner; LLM time_segments honored per shot."""
    llm = {
        "shots": [
            _llm_shot(
                1,
                [
                    {
                        "start_sec": 0,
                        "end_sec": 10,
                        "action": "tracking walk",
                        "camera_code": "#Cam 18",
                        "lens_code": "#Lens 04",
                    }
                ],
            )
        ]
    }
    planned = _run_split(llm, coverage="visceral_oner")
    assert len(planned) == 2
    assert planned[0]["is_oner"] is False
    assert planned[0]["coverage_style"] == "visceral_oner"
    _valid_ranges(planned[0]["time_segments"], planned[0]["duration_seconds"])



# --- API auto-split persistence -------------------------------------------------


def test_auto_split_persists_time_segments_to_shot_layers(client: TestClient, auth_headers):
    project_id = client.post(
        "/api/v1/projects", json={"title": "Phase2 AutoSplit Film"}, headers=auth_headers
    ).json()["data"]["id"]
    scene_id = client.post(
        f"/api/v1/projects/{project_id}/scenes",
        json={
            "act_number": 1,
            "scene_number": 1,
            "slugline": "INT. STUDIO - NIGHT",
            "narrative_goal": "Hero crosses the room.",
            "duration_target": 10.0,
        },
        headers=auth_headers,
    ).json()["data"]["id"]

    with patch.object(
        PolyaScreenwriterEngine, "_call_llm", side_effect=RuntimeError("offline fallback")
    ):
        split = client.post(
            f"/api/v1/scenes/{scene_id}/auto-split",
            json={"target_duration": 10.0, "coverage_style": "rapid_montage"},
            headers=auth_headers,
        )
        assert split.status_code == 200, split.text
        shots = split.json()["data"]["shots"]
        assert len(shots) == 2  # STEP 1 neutral split: 10s -> 2 shots (legacy rapid_montage 3-shot lock removed)
        for shot in shots:
            segs = shot["fg_bg_layers"]["time_segments"]
            _valid_ranges(segs, shot["duration_seconds"])
            assert shot["time_segments"] == segs

        listed = client.get(f"/api/v1/scenes/{scene_id}/shots", headers=auth_headers)
        assert listed.status_code == 200
        for shot in listed.json()["data"]:
            _valid_ranges(shot["time_segments"], shot["duration_seconds"])

        oner = client.post(
            f"/api/v1/scenes/{scene_id}/auto-split",
            json={"target_duration": 10.0, "coverage_style": "visceral_oner"},
            headers=auth_headers,
        )
        assert oner.status_code == 200, oner.text
        oner_shot = oner.json()["data"]["shots"][0]
        assert oner_shot["fg_bg_layers"].get("is_oner") is False  # STEP 1: visceral_oner lock removed
        assert len(oner.json()["data"]["shots"]) == 2
        _valid_ranges(oner_shot["time_segments"], oner_shot["duration_seconds"])
