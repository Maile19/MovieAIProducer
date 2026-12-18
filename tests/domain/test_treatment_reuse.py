"""Saved-treatment reuse gate (P1): a complete, valid saved treatment
with matching total+structure is locked as-is instead of regenerating
the whole treatment (and its fragile beat fill) on every modal open.
"""

from __future__ import annotations

from backend.app.api.v1.scenes import _saved_treatment_is_reusable
from backend.app.domain.scene_beat_sheet import SceneBeat

BOUNDS = [(1, 2), (3, 4)]


def _valid_beats() -> list[dict]:
    beats = []
    for n in (1, 2, 3, 4):
        beats.append(
            SceneBeat(
                scene_number=n,
                act_number=1 if n <= 2 else 2,
                slugline=f"INT. LOC {n} - DAY",
                narrative_goal=f"Goal {n}",
                dramatic_objective=f"Objective {n}",
                character_objective=f"Hero wants {n}",
                conflict=f"Conflict {n}",
                obstacle=f"Obstacle {n}",
                emotional_state_before="Calm",
                emotional_state_after="Tense",
                information_revealed=f"Reveal {n}",
                decision_or_reversal=f"Decision {n}",
                continuity_requirements="Continuity holds",
                transition_to_next_scene="Cut",
                causal_parent_scene=(n - 1) if n > 1 else 0,
                previous_condition="Calm",
                new_condition="Tense",
            ).model_dump(mode="json")
        )
    return beats


def _saved(**overrides) -> dict:
    saved = {
        "total_scenes": 4,
        "structure_type": "4_act",
        "used_fallback": False,
        "scene_beat_sheet": _valid_beats(),
        "acts": [
            {"act_number": 1, "start_scene": 1, "end_scene": 2},
            {"act_number": 2, "start_scene": 3, "end_scene": 4},
        ],
    }
    saved.update(overrides)
    return saved


def test_saved_treatment_reusable_when_complete_and_matching():
    assert _saved_treatment_is_reusable(
        _saved(), total_scenes=4, structure_type="4_act", act_bounds=BOUNDS
    )


def test_saved_treatment_not_reusable_on_total_mismatch():
    assert not _saved_treatment_is_reusable(
        _saved(), total_scenes=200, structure_type="4_act", act_bounds=BOUNDS
    )


def test_saved_treatment_not_reusable_on_structure_mismatch():
    assert not _saved_treatment_is_reusable(
        _saved(), total_scenes=4, structure_type="3_act", act_bounds=BOUNDS
    )


def test_saved_treatment_not_reusable_when_fallback_or_incomplete():
    assert not _saved_treatment_is_reusable(
        _saved(used_fallback=True),
        total_scenes=4, structure_type="4_act", act_bounds=BOUNDS,
    )
    incomplete = _saved(scene_beat_sheet=_valid_beats()[:3])
    assert not _saved_treatment_is_reusable(
        incomplete, total_scenes=4, structure_type="4_act", act_bounds=BOUNDS
    )
    assert not _saved_treatment_is_reusable(
        None, total_scenes=4, structure_type="4_act", act_bounds=BOUNDS
    )


def test_saved_treatment_not_reusable_without_bounds():
    assert not _saved_treatment_is_reusable(
        _saved(), total_scenes=4, structure_type="4_act", act_bounds=None
    )
