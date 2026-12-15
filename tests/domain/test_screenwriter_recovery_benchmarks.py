"""Phase 9 regression benchmarks.

Fixtures reproduce the audited Deep Protocol defects (wardrobe-loop goals,
verbatim dialogue Sc5==Sc11, missing plants/payoffs, Acts 2-4 absent) and
the healthy Wandering shape (complete 4 acts, distinct goals). The suite
must fail if any audited defect stops being detected.
"""

from backend.app.domain.dramatic_integrity import (
    evaluate_dramatic_integrity,
    evaluate_screenplay_completeness,
)


def _deep_defect_scenes():
    wardrobe_goal = (
        "Marcus Cole in his pristine dark grey high-density security commander rig uniform "
        "stands with steady gaze watching the bulkhead warning lights"
    )
    scenes = []
    for i in range(1, 51):
        scenes.append(
            {
                "scene_number": i,
                "act_number": 1,
                "slugline": f"INT. RIG SPACE {i} - NIGHT",
                "narrative_goal": wardrobe_goal,
                "dialogue": (
                    "The ancient structure awakens when the magnetic alignment peaks."
                    if i in (5, 11)
                    else f"Status relay {i} acknowledged by command."
                ),
                "speaking_character": "Marcus Cole",
                "scene_metadata": {"plant_phrases": [], "retention_mechanisms": []},
            }
        )
    return scenes


def _deep_treatment():
    return {
        "total_scenes": 200,
        "acts": [
            {"act_number": n, "start_scene": (n - 1) * 50 + 1, "end_scene": n * 50}
            for n in range(1, 5)
        ],
        "plant_and_payoff_map": [
            {"plant": "flashing amber security seal", "payoff": "Marcus overrides the amber seal", "payoff_scene": 185},
            {"plant": "rhythmic diagnostic tapping", "payoff": "tapping signals through pipes", "payoff_scene": 142},
        ],
    }


def test_deep_protocol_defects_detected():
    scenes = _deep_defect_scenes()
    treatment = _deep_treatment()
    integrity = evaluate_dramatic_integrity(scenes, treatment=treatment)
    # Wardrobe loop: goals are near-duplicates across the act.
    assert integrity["checks"]["semantic_repetition"]["status"] == "warn"
    assert integrity["checks"]["semantic_repetition"]["score"] < 50
    # Verbatim dialogue Sc5 == Sc11.
    dialogue = integrity["checks"]["dialogue_similarity"]
    assert dialogue["duplicate_count"] >= 1
    # Missing plants/payoffs + out-of-range payoff scenes.
    payoff = integrity["checks"]["setup_payoff"]
    assert payoff["status"] == "warn"
    assert any("185" in v for v in payoff["violations"])
    # Incomplete acts 2-4.
    completeness = evaluate_screenplay_completeness(treatment, scenes)
    assert completeness["status"] == "PARTIAL_DRAFT"
    assert completeness["missing_acts"] == [2, 3, 4]
    assert completeness["present_scenes"] == 50
    assert completeness["required_scenes"] == 200
    assert completeness["score_cap"] == 59
    # Integrity overall must stay far below the old keyword score of 100.
    assert integrity["overall_score"] < 70


def _wandering_like_scenes():
    beats = [
        "Jareth spots imperial scouts crossing the moraine and warns the party",
        "Maren argues the route map is forged and burns the false copy",
        "Orin repairs the broken signal lantern under firelight pressure",
        "Soren confesses the stolen supply ledger to Kiran at dawn",
        "The party crosses the fissure by anchoring ropes to ice horns",
        "Kiran refuses the elder's order and shelters the stranded scouts",
        "Jareth trades his cloak for medicine at the border market",
        "Maren decodes the scout signals hidden in lantern flashes",
        "Orin discovers the beacon fuel was sabotaged by rat poison",
        "Soren challenges the elder's tally before the whole caravan",
        "The party buries the fallen guide under river stones at dusk",
        "Kiran burns the caravan contracts and frees the pledged porters",
    ]
    scenes = []
    for idx in range(12):
        act = 1 if idx < 3 else 2 if idx < 6 else 3 if idx < 9 else 4
        scenes.append(
            {
                "scene_number": idx + 1,
                "act_number": act,
                "slugline": f"EXT. MORaine SECTOR {idx + 1} - DAY",
                "narrative_goal": beats[idx],
                "dialogue": f"Distinct spoken line number {idx + 1} here.",
                "speaking_character": "Jareth Thorne",
                "scene_metadata": {"plant_phrases": [], "retention_mechanisms": []},
            }
        )
    return scenes


def test_wandering_like_complete_screenplay_passes_gates():
    scenes = _wandering_like_scenes()
    treatment = {
        "total_scenes": 12,
        "acts": [
            {"act_number": 1, "start_scene": 1, "end_scene": 3},
            {"act_number": 2, "start_scene": 4, "end_scene": 6},
            {"act_number": 3, "start_scene": 7, "end_scene": 9},
            {"act_number": 4, "start_scene": 10, "end_scene": 12},
        ],
        "plant_and_payoff_map": [],
    }
    integrity = evaluate_dramatic_integrity(scenes, treatment=treatment)
    assert integrity["checks"]["semantic_repetition"]["score"] >= 70
    assert integrity["checks"]["dialogue_similarity"]["duplicate_count"] == 0
    completeness = evaluate_screenplay_completeness(treatment, scenes)
    assert completeness["complete"] is True
    assert completeness["status"] == "COMPLETE"
