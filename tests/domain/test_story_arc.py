"""Unit tests for the 4-Act story curve generator (TASKS.md TASK-011).

The generator is pure domain logic: these tests pin the canonical 50-scene
blueprint (act ranges, key-turn scene numbers, beat ordering), proportional
scaling for other totals, compression behavior on short films, validation
errors and serialization round-trips.
"""

from __future__ import annotations

import itertools
import json
from dataclasses import FrozenInstanceError

import pytest

from backend.app.domain.common.exceptions import BusinessRuleValidationException
from backend.app.domain.story_arc import (
    ACT_CODES,
    CANONICAL_KEY_SCENES,
    CANONICAL_TOTAL_SCENES,
    MIN_TOTAL_SCENES,
    StoryArc,
    generate_story_arc,
    partition_acts,
)

PREMISE = (
    "A smuggler in a flooded city must choose between the cargo she was hired "
    "to move and the child carrying it."
)


def make_arc(**kwargs) -> StoryArc:
    params = {"premise": PREMISE, "title": "Tidebound"}
    params.update(kwargs)
    return generate_story_arc(**params)


# ---------------------------------------------------------------------------
# Canonical 50-scene blueprint
# ---------------------------------------------------------------------------


def test_canonical_acts_and_key_scenes():
    arc = make_arc()

    assert arc.total_scenes == CANONICAL_TOTAL_SCENES
    assert [(a.scene_start, a.scene_end) for a in arc.acts] == [
        (1, 12),
        (13, 25),
        (26, 38),
        (39, 50),
    ]
    assert arc.key_scenes == CANONICAL_KEY_SCENES
    assert arc.key_scene("inciting_incident") == 6
    assert arc.key_scene("midpoint") == 25
    assert arc.key_scene("all_is_lost") == 35
    assert arc.key_scene("climax") == 45


def test_act_titles_match_production_blueprint():
    arc = make_arc()
    assert [act.code for act in arc.acts] == list(ACT_CODES)
    assert [act.ordinal for act in arc.acts] == [1, 2, 3, 4]
    assert arc.acts[0].title == "The Setup & Catalyst"
    assert arc.acts[1].title == "Rising Action & Promise of Premise"
    assert arc.acts[2].title == "Descent & Dark Night of the Soul"
    assert arc.acts[3].title == "Climax, Final Battle & Resolution"


def test_act_descriptions_include_actual_scene_ranges():
    arc = make_arc()
    assert arc.acts[0].description == (
        "Ordinary World, Inciting Incident & Threshold Crossing (Scenes 01-12)."
    )
    assert arc.acts[2].description.startswith("Midpoint Shift & The Crisis")
    assert "(Scenes 26-38)." in arc.acts[2].description


def test_scene_ranges_are_contiguous_and_gap_free():
    arc = make_arc()
    assert arc.acts[0].scene_start == 1
    assert arc.acts[-1].scene_end == arc.total_scenes
    for previous, current in zip(arc.acts, arc.acts[1:]):
        assert previous.scene_end + 1 == current.scene_start


def test_every_beat_is_placed_inside_its_act_and_in_order():
    arc = make_arc()
    for act in arc.acts:
        scenes = [beat.scene for beat in act.beats]
        assert scenes == sorted(scenes)
        assert all(act.scene_start <= scene <= act.scene_end for scene in scenes)
        assert len({beat.code for beat in act.beats}) == len(act.beats)


def test_all_33_blueprint_beats_are_present_for_50_scenes():
    arc = make_arc()
    assert len(arc.beats) == 33
    assert arc.acts[0].scene_count == 12
    assert len(arc.acts[0].beats) == 12
    assert len(arc.acts[1].beats) == 7
    assert len(arc.acts[2].beats) == 7
    assert len(arc.acts[3].beats) == 7


def test_anchor_beats_are_marked():
    arc = make_arc()
    anchors = [beat for beat in arc.beats if beat.anchor]
    anchor_types = {beat.beat_type for beat in anchors}
    assert set(CANONICAL_KEY_SCENES) <= anchor_types
    # Act openings of II-A / II-B / III are structural anchors too.
    assert {"NEW_WORLD", "BAD_GUYS_CLOSE_IN", "STORM_BEFORE_CALM"} <= {
        beat.code for beat in anchors
    }
    for beat in anchors:
        if beat.beat_type in CANONICAL_KEY_SCENES:
            assert beat.scene == CANONICAL_KEY_SCENES[beat.beat_type]


def test_lookups_by_scene_and_code():
    arc = make_arc()
    assert arc.act_for_scene(1).code == "I"
    assert arc.act_for_scene(12).code == "I"
    assert arc.act_for_scene(13).code == "II-A"
    assert arc.act_for_scene(25).code == "II-A"
    assert arc.act_for_scene(26).code == "II-B"
    assert arc.act_for_scene(38).code == "II-B"
    assert arc.act_for_scene(39).code == "III"
    assert arc.act_for_scene(50).code == "III"

    assert arc.beat_for_scene(12).code == "PLOT_POINT_1"
    assert arc.beat_for_scene(13).code == "NEW_WORLD"
    assert arc.beat_for_scene(14) is None
    assert arc.beat_by_code("ALL_IS_LOST").scene == 35


def test_scene_and_beat_lookup_validation():
    arc = make_arc()
    with pytest.raises(BusinessRuleValidationException) as exc:
        arc.act_for_scene(0)
    assert exc.value.code == "STORY_ARC_SCENE_OUT_OF_RANGE"

    with pytest.raises(BusinessRuleValidationException):
        arc.beat_by_code("DOES_NOT_EXIST")

    with pytest.raises(BusinessRuleValidationException):
        arc.key_scene("not_a_beat_type")


def test_arc_is_immutable():
    arc = make_arc()
    with pytest.raises(FrozenInstanceError):
        arc.title = "Another Title"  # type: ignore[misc]


# ---------------------------------------------------------------------------
# Scaling, compression and partitioning
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("total", [12, 20, 30, 40, 50, 100, 200, 500])
def test_partition_is_always_contiguous_and_covering(total):
    ranges = partition_acts(total)
    assert len(ranges) == 4
    assert ranges[0][0] == 1
    assert ranges[-1][1] == total
    for (start, end), (next_start, _) in itertools.pairwise(ranges):
        assert start <= end
        assert end + 1 == next_start


@pytest.mark.parametrize("total", [12, 20, 30, 40, 100, 200, 500])
def test_generated_arc_matches_partition(total):
    arc = make_arc(total_scenes=total)
    assert [(a.scene_start, a.scene_end) for a in arc.acts] == partition_acts(total)
    assert sum(a.scene_count for a in arc.acts) == total
    assert arc.acts[-1].scene_end == total


def test_hundred_scenes_scale_proportionally():
    arc = make_arc(total_scenes=100)
    assert [(a.scene_start, a.scene_end) for a in arc.acts] == [
        (1, 25),
        (26, 50),
        (51, 75),
        (76, 100),
    ]
    assert arc.key_scenes == {
        "inciting_incident": 12,
        "plot_point_1": 25,
        "midpoint": 50,
        "all_is_lost": 69,
        "plot_point_2": 75,
        "climax": 89,
        "final_resolution": 100,
    }
    assert arc.key_scenes["plot_point_2"] < arc.acts[3].scene_start


def test_short_film_compresses_but_keeps_every_key_turn():
    arc = make_arc(total_scenes=20)
    assert arc.total_scenes == 20
    assert all(act.scene_count >= 3 for act in arc.acts)
    for act in arc.acts:
        assert len(act.beats) <= act.scene_count
        assert [b.scene for b in act.beats] == sorted(b.scene for b in act.beats)
    assert set(CANONICAL_KEY_SCENES) <= set(arc.key_scenes)
    scenes = list(arc.key_scenes.values())
    assert scenes == sorted(scenes)
    assert scenes[0] >= 1 and scenes[-1] <= 20


def test_partition_matches_scene_blueprint_act_bounds():
    """The curve must agree with the act mapping used by the scene blueprint."""
    from backend.app.domain.screenwriter import get_act_bounds

    for total in (50, 100, 200):
        assert [tuple(range_) for range_ in partition_acts(total)] == [
            tuple(range_) for range_ in get_act_bounds(total, "4_act")
        ]


def test_minimum_supported_total_is_twelve():
    arc = make_arc(total_scenes=MIN_TOTAL_SCENES)
    assert arc.total_scenes == 12
    assert sum(len(act.beats) for act in arc.acts) <= 12
    assert len(arc.acts) == 4
    assert set(CANONICAL_KEY_SCENES) <= set(arc.key_scenes)


@pytest.mark.parametrize("total", [0, 1, 11, 501, -10])
def test_total_scenes_outside_supported_range_rejected(total):
    with pytest.raises(BusinessRuleValidationException) as exc:
        make_arc(total_scenes=total)
    assert exc.value.code == "STORY_ARC_TOTAL_SCENES_INVALID"


@pytest.mark.parametrize("total", [12.5, "50", None, True])
def test_non_integer_total_scenes_rejected(total):
    with pytest.raises(BusinessRuleValidationException) as exc:
        make_arc(total_scenes=total)  # type: ignore[arg-type]
    assert exc.value.code == "STORY_ARC_TOTAL_SCENES_INVALID"


def test_structure_type_normalization_and_rejection():
    assert make_arc(structure_type="4-act").total_scenes == CANONICAL_TOTAL_SCENES
    assert make_arc(structure_type=" 4_ACT ").total_scenes == CANONICAL_TOTAL_SCENES
    with pytest.raises(BusinessRuleValidationException) as exc:
        make_arc(structure_type="5_act")
    assert exc.value.code == "STORY_ARC_STRUCTURE_UNSUPPORTED"


# ---------------------------------------------------------------------------
# Input validation & serialization
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("premise", ["", "   ", None])
def test_premise_is_required(premise):
    with pytest.raises(BusinessRuleValidationException) as exc:
        generate_story_arc(premise)  # type: ignore[arg-type]
    assert exc.value.code == "STORY_ARC_PREMISE_REQUIRED"


def test_premise_length_limit():
    with pytest.raises(BusinessRuleValidationException):
        generate_story_arc("x" * 4001)


def test_optional_fields_are_trimmed_and_defaulted():
    arc = generate_story_arc(
        f"  {PREMISE}  ", title="  Tidebound  ", genre_tone="  Neon Noir  "
    )
    assert arc.premise == PREMISE
    assert arc.title == "Tidebound"
    assert arc.genre_tone == "Neon Noir"
    assert arc.logline == ""

    default = generate_story_arc(PREMISE)
    assert default.title == "Untitled Story"
    assert default.logline == ""
    assert default.genre_tone == ""


def test_long_logline_rejected():
    with pytest.raises(BusinessRuleValidationException):
        make_arc(logline="x" * 501)


def test_deterministic_generation():
    first = make_arc()
    second = make_arc()
    assert first == second
    assert first.to_dict() == second.to_dict()


def test_to_dict_roundtrip_is_lossless():
    arc = make_arc(logline="A heist in the floods becomes a rescue.")
    payload = arc.to_dict()
    assert json.loads(json.dumps(payload)) == payload
    assert payload["key_scenes"] == CANONICAL_KEY_SCENES
    assert StoryArc.from_dict(payload) == arc


def test_from_dict_rejects_out_of_range_act():
    arc = make_arc()
    payload = arc.to_dict()
    payload["acts"][1]["scene_end"] = 24
    with pytest.raises(BusinessRuleValidationException) as exc:
        StoryArc.from_dict(payload)
    assert exc.value.code == "STORY_ARC_INVALID"


def test_from_dict_rejects_missing_key_turn():
    arc = make_arc()
    payload = arc.to_dict()
    midpoint_beat = next(
        beat for beat in payload["acts"][1]["beats"] if beat["beat_type"] == "midpoint"
    )
    payload["acts"][1]["beats"] = [
        beat for beat in payload["acts"][1]["beats"] if beat["beat_type"] != "midpoint"
    ]
    with pytest.raises(BusinessRuleValidationException) as exc:
        StoryArc.from_dict(payload)
    assert exc.value.code == "STORY_ARC_INVALID"
    assert midpoint_beat["code"]


def test_from_dict_rejects_non_object_payload():
    with pytest.raises(BusinessRuleValidationException):
        StoryArc.from_dict(["not", "an", "arc"])  # type: ignore[arg-type]


def test_describe_contains_acts_and_key_turns():
    text = make_arc().describe()
    assert "4_ACT story curve — Tidebound" in text
    assert "Act I — The Setup & Catalyst (Scenes 01-12, 12 scenes)" in text
    assert (
        "Act III — Climax, Final Battle & Resolution (Scenes 39-50, 12 scenes)" in text
    )
    assert "Inciting Incident 06" in text
    assert "Final Resolution 50" in text
