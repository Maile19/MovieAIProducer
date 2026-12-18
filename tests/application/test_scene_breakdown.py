"""Unit tests for the 50-Scene Structural Breakdown Engine (TASKS.md TASK-012).

The engine is a pure application service: no database, no provider calls.
These tests pin the dynamic under-10s pacing (explicit durations preserved,
``>= 10s`` clamped with a flag, missing/invalid derived per scene), the
canonical 50-scene count, act-boundary assignment, slugline normalization,
key-turn pinning, timing math, validation errors, error-path rollback and
serialization round-trips.
"""

from __future__ import annotations

import pytest

from backend.app.application.story.scene_breakdown import (
    PREMISE,
    SceneBreakdownCommand,
    SceneBreakdownService,
    build_scene_breakdown,
    compute_scene_timing,
    derive_breakdown_scene_duration,
    normalize_slugline,
)
from backend.app.domain.common.exceptions import BusinessRuleValidationException
from backend.app.domain.story_arc import generate_story_arc

# --------------------------------------------------------------------------
# canonical shape
# --------------------------------------------------------------------------


def _format_timecode(total_seconds: float) -> str:
    total_millis = round(total_seconds * 1000)
    hours, remainder = divmod(total_millis, 3_600_000)
    minutes, remainder = divmod(remainder, 60_000)
    seconds, millis = divmod(remainder, 1000)
    return f"{hours:02d}:{minutes:02d}:{seconds:02d}.{millis:03d}"


def test_default_breakdown_has_exactly_50_scenes_with_dynamic_durations():
    breakdown = build_scene_breakdown(PREMISE)

    assert len(breakdown.scenes) == 50
    assert breakdown.scene_count == 50
    assert breakdown.total_scenes == 50
    assert breakdown.act_count == 4
    durations = [s.duration_seconds for s in breakdown.scenes]
    # Dynamic pacing: every scene strictly under 10s inside the derived
    # band, varying by scene instead of pinning every scene to 5.0s.
    assert all(6.0 <= d <= 9.5 for d in durations)
    assert all(d < 10.0 for d in durations)
    assert len(set(durations)) > 1
    assert 5.0 not in set(durations)
    assert breakdown.total_duration_seconds == sum(durations)
    assert breakdown.scene_duration_clamped is False


def test_scene_numbers_are_contiguous_from_one():
    breakdown = build_scene_breakdown(PREMISE)

    assert [s.scene_number for s in breakdown.scenes] == list(range(1, 51))
    assert breakdown.scenes[0].timecode_in == "00:00:00.000"
    # Timecodes form one contiguous chain across the dynamic durations.
    for previous, following in zip(breakdown.scenes, breakdown.scenes[1:]):
        assert previous.timecode_out == following.timecode_in
    assert breakdown.scenes[-1].timecode_out == _format_timecode(
        breakdown.total_duration_seconds
    )
    assert breakdown.scene_by_number(26).timecode_in == (
        breakdown.scenes[24].timecode_out
    )
    assert breakdown.scene_by_number(26).timecode_out == (
        breakdown.scenes[26].timecode_in
    )


def test_every_scene_carries_act_code_number_and_timing():
    breakdown = build_scene_breakdown(PREMISE)

    assert breakdown.scenes[0].act_code == "I"
    assert breakdown.scenes[0].act_number == 1
    assert breakdown.scenes[12].act_code == "II-A"
    assert breakdown.scenes[12].act_number == 2
    assert breakdown.scenes[25].act_code == "II-B"
    assert breakdown.scenes[25].act_number == 3
    assert breakdown.scenes[38].act_code == "III"
    assert breakdown.scenes[49].act_number == 4
    assert [(a.code, a.ordinal) for a in breakdown.acts] == [
        ("I", 1),
        ("II-A", 2),
        ("II-B", 3),
        ("III", 4),
    ]


def test_key_turn_scenes_are_pinned_to_the_canonical_blueprint():
    breakdown = build_scene_breakdown(PREMISE)

    pinned = {
        scene.scene_number: scene.beat_type
        for scene in breakdown.scenes
        if scene.is_key_turn
    }
    assert pinned == {
        6: "inciting_incident",
        12: "plot_point_1",
        25: "midpoint",
        35: "all_is_lost",
        38: "plot_point_2",
        45: "climax",
        50: "final_resolution",
    }
    assert breakdown.key_scene_number("inciting_incident") == 6
    assert breakdown.key_scene_number("midpoint") == 25
    assert breakdown.key_scene_number("climax") == 45


def test_every_scene_gets_a_slugline():
    breakdown = build_scene_breakdown(PREMISE)

    assert all(scene.slugline.strip() for scene in breakdown.scenes)
    assert all(scene.slugline == scene.slugline.upper() for scene in breakdown.scenes)
    assert breakdown.scenes[0].slugline.startswith("INT./EXT.")


def test_breakdown_carries_premise_title_and_logline():
    breakdown = build_scene_breakdown(
        PREMISE, title="Tidebound", logline="A smuggler must choose."
    )

    assert breakdown.premise == PREMISE
    assert breakdown.title == "Tidebound"
    assert breakdown.logline == "A smuggler must choose."


# --------------------------------------------------------------------------
# act assignment
# --------------------------------------------------------------------------


def test_act_boundaries_match_the_story_arc():
    arc = generate_story_arc(PREMISE)
    breakdown = build_scene_breakdown(PREMISE)

    assert [(a.scene_start, a.scene_end) for a in breakdown.acts] == [
        (act.scene_start, act.scene_end) for act in arc.acts
    ]
    assert all(
        breakdown.act_for_scene(n) is breakdown.acts[arc.act_for_scene(n).ordinal - 1]
        for n in (1, 12, 13, 25, 26, 38, 39, 50)
    )
    assert breakdown.act_for_scene(1).code == "I"
    assert breakdown.act_for_scene(20).code == "II-A"
    assert breakdown.act_for_scene(35).code == "II-B"
    assert breakdown.act_for_scene(50).code == "III"


def test_supplied_arc_drives_the_breakdown():
    arc = generate_story_arc(PREMISE, total_scenes=100)
    breakdown = build_scene_breakdown(PREMISE, arc=arc)

    assert breakdown.total_scenes == 100
    assert len(breakdown.scenes) == 100
    assert breakdown.total_duration_seconds == sum(
        s.duration_seconds for s in breakdown.scenes
    )
    assert all(s.duration_seconds < 10.0 for s in breakdown.scenes)
    # scaled totals keep the same 25/25/25/25 act split
    assert breakdown.act_for_scene(25).ordinal == 1
    assert breakdown.act_for_scene(26).ordinal == 2
    assert breakdown.act_for_scene(76).ordinal == 4


def test_non_canonical_total_scenes_scales():
    breakdown = build_scene_breakdown(PREMISE, total_scenes=12)

    assert breakdown.scene_count == 12
    assert breakdown.total_duration_seconds == sum(
        s.duration_seconds for s in breakdown.scenes
    )
    assert all(6.0 <= s.duration_seconds <= 9.5 for s in breakdown.scenes)
    assert len({s.duration_seconds for s in breakdown.scenes}) > 1


# --------------------------------------------------------------------------
# sluglines
# --------------------------------------------------------------------------


def test_slugline_defaults_are_deterministic_per_position():
    breakdown = build_scene_breakdown(PREMISE)

    assert breakdown.scenes[0].slugline == "INT./EXT. - UNNAMED LOCATION - DAY"
    last = breakdown.scenes[-1]
    assert last.slugline.startswith("INT./EXT. - ")
    assert last.slugline.endswith(" - DAY")
    assert last.scene_number == 50


def test_supplied_sluglines_are_normalized():
    breakdown = build_scene_breakdown(
        PREMISE,
        sluglines={
            1: "ext. flooded market - dawn",
            2: "INT.  Control  Room - Night",
        },
    )

    assert breakdown.scenes[0].slugline == "EXT. FLOODED MARKET - DAWN"
    assert breakdown.scenes[1].slugline == "INT. CONTROL ROOM - NIGHT"
    # scenes without a supplied slugline still get a default
    assert breakdown.scenes[2].slugline.strip()
    assert all(s.slugline.strip() for s in breakdown.scenes)


def test_normalize_slugline_helper():
    assert normalize_slugline("  int. attic - night ") == "INT. ATTIC - NIGHT"
    assert normalize_slugline("") == ""
    assert normalize_slugline(None) == ""
    assert normalize_slugline("EXT/INT ROOF - DAY") == "EXT./INT. ROOF - DAY"


def test_blank_supplied_slugline_falls_back_to_the_default():
    breakdown = build_scene_breakdown(PREMISE, sluglines={1: "   ", 3: None})

    assert breakdown.scenes[0].slugline == "INT./EXT. - UNNAMED LOCATION - DAY"
    assert breakdown.scenes[2].slugline.startswith("INT./EXT. - ")
    assert all(s.slugline.strip() for s in breakdown.scenes)


# --------------------------------------------------------------------------
# timing math
# --------------------------------------------------------------------------


def test_compute_scene_timing_math():
    assert compute_scene_timing(1, 5.0) == (0.0, 5.0)
    assert compute_scene_timing(2, 5.0) == (5.0, 10.0)
    assert compute_scene_timing(50, 5.0) == (245.0, 250.0)
    assert compute_scene_timing(1, 5.0, available_seconds=20.0) == (0.0, 5.0)


def test_compute_scene_timing_cumulative_durations():
    durations = [6.0, 7.5, 9.5]

    assert compute_scene_timing(1, durations=durations) == (0.0, 6.0)
    assert compute_scene_timing(2, durations=durations) == (6.0, 13.5)
    assert compute_scene_timing(3, durations=durations) == (13.5, 23.0)


def test_compute_scene_timing_clamps_an_over_ceiling_uniform_duration():
    assert compute_scene_timing(2, 12.0) == (9.0, 18.0)


def test_compute_scene_timing_requires_an_explicit_duration():
    with pytest.raises(BusinessRuleValidationException) as excinfo:
        compute_scene_timing(1)
    assert excinfo.value.code == "SCENE_BREAKDOWN_INVALID_DURATION"


def test_non_positive_or_invalid_durations_derive_dynamically():
    for invalid in (0.0, -5.0, None, True, "not-a-number", float("nan"), float("inf")):
        breakdown = build_scene_breakdown(
            PREMISE, total_scenes=12, scene_duration_seconds=invalid
        )

        durations = [s.duration_seconds for s in breakdown.scenes]
        assert all(6.0 <= d <= 9.5 for d in durations)
        assert all(d < 10.0 for d in durations)
        assert len(set(durations)) > 1
        assert breakdown.scene_duration_clamped is False


def test_explicit_sub_10_durations_are_preserved_verbatim():
    for value in (4.5, 5.0, 6.0, 7.0, 8.0, 9.0, 9.5):
        breakdown = build_scene_breakdown(
            PREMISE, total_scenes=12, scene_duration_seconds=value
        )

        assert [s.duration_seconds for s in breakdown.scenes] == [value] * 12
        assert breakdown.duration_per_scene_seconds == value
        assert breakdown.scene_duration_clamped is False
        assert breakdown.total_duration_seconds == value * 12


def test_over_ceiling_durations_clamp_to_9_seconds_with_flag_and_warning(caplog):
    import logging

    for value in (10.0, 12.0, 15.0):
        with caplog.at_level(
            logging.WARNING,
            logger="backend.app.application.story.scene_breakdown",
        ):
            breakdown = build_scene_breakdown(
                PREMISE, total_scenes=12, scene_duration_seconds=value
            )

        assert [s.duration_seconds for s in breakdown.scenes] == [9.0] * 12
        assert breakdown.duration_per_scene_seconds == 9.0
        assert breakdown.scene_duration_clamped is True
        assert all(s.duration_seconds < 10.0 for s in breakdown.scenes)
    assert "scene_duration_clamped" in caplog.text


def test_derived_durations_vary_by_act_pacing_and_stay_in_band():
    early = derive_breakdown_scene_duration(
        1,
        narrative_function="Establish the world",
        position_in_act=0,
        act_scene_count=12,
    )
    late_key = derive_breakdown_scene_duration(
        4,
        narrative_function="Establish the world and raise the stakes",
        is_key_turn=True,
        position_in_act=11,
        act_scene_count=12,
    )
    empty = derive_breakdown_scene_duration(2)

    assert 6.0 <= early <= 9.5
    assert 6.0 <= late_key <= 9.5
    assert 6.0 <= empty <= 9.5
    assert late_key > early
    assert early != empty


def test_breakdown_rejects_out_of_range_scene_counts():
    with pytest.raises(BusinessRuleValidationException) as excinfo:
        build_scene_breakdown(PREMISE, total_scenes=9)
    assert excinfo.value.code == "SCENE_BREAKDOWN_INVALID_TOTAL_SCENES"
    assert "min" in excinfo.value.details


def test_breakdown_rejects_an_empty_premise():
    with pytest.raises(BusinessRuleValidationException) as excinfo:
        build_scene_breakdown("   ")
    assert excinfo.value.code == "SCENE_BREAKDOWN_PREMISE_REQUIRED"


def test_breakdown_rejects_an_out_of_range_slugline_key():
    with pytest.raises(BusinessRuleValidationException) as excinfo:
        build_scene_breakdown(PREMISE, sluglines={99: "INT. NOWHERE - DAY"})
    assert excinfo.value.code == "SCENE_BREAKDOWN_INVALID_SCENE"


def test_breakdown_rejects_a_non_story_arc_object():
    with pytest.raises(BusinessRuleValidationException) as excinfo:
        build_scene_breakdown(PREMISE, arc="not-an-arc")  # type: ignore[arg-type]
    assert excinfo.value.code == "SCENE_BREAKDOWN_INVALID_ARC"


# --------------------------------------------------------------------------
# invariants
# --------------------------------------------------------------------------


def test_breakdown_is_immutable():
    breakdown = build_scene_breakdown(PREMISE)

    with pytest.raises(Exception):
        breakdown.scenes[0].duration_seconds = 99.0  # type: ignore[misc]
    with pytest.raises(Exception):
        breakdown.total_scenes = 12  # type: ignore[misc]


def test_validate_rejects_a_tampered_breakdown():
    from dataclasses import replace

    breakdown = build_scene_breakdown(PREMISE)
    bad_scene = replace(breakdown.scenes[3], duration_seconds=10.0)
    bad_scenes = tuple(
        bad_scene if i == 3 else scene
        for i, scene in enumerate(breakdown.scenes)
    )
    tampered = replace(breakdown, scenes=bad_scenes)

    with pytest.raises(BusinessRuleValidationException) as excinfo:
        tampered.validate()
    assert excinfo.value.code == "SCENE_BREAKDOWN_INVALID_DURATION"


def test_serialization_round_trip_is_lossless():
    breakdown = build_scene_breakdown(
        PREMISE, title="Tidebound", sluglines={1: "EXT. PIER - DAWN"}
    )

    payload = breakdown.to_dict()
    assert payload["scene_count"] == 50
    assert payload["duration_per_scene_seconds"] == (
        breakdown.duration_per_scene_seconds
    )
    assert payload["duration_per_scene_seconds"] == round(
        sum(s.duration_seconds for s in breakdown.scenes) / 50, 2
    )
    assert payload["scene_duration_clamped"] is False
    assert payload["total_duration_seconds"] == breakdown.total_duration_seconds
    assert payload["scenes"][0]["slugline"] == "EXT. PIER - DAWN"
    assert payload["scenes"][5]["is_key_turn"] is True
    assert payload["acts"][0]["code"] == "I"

    rebuilt = type(breakdown).from_dict(payload)
    assert rebuilt == breakdown
    rebuilt.validate()


def test_from_dict_rejects_a_breakdown_whose_scenes_do_not_cover_the_arc():
    breakdown = build_scene_breakdown(PREMISE)
    payload = breakdown.to_dict()
    payload["scenes"] = payload["scenes"][:-1]

    with pytest.raises(BusinessRuleValidationException) as excinfo:
        type(breakdown).from_dict(payload)
    assert excinfo.value.code == "SCENE_BREAKDOWN_COUNT_MISMATCH"


def test_from_dict_rejects_a_non_sub_10_second_scene():
    breakdown = build_scene_breakdown(PREMISE)
    payload = breakdown.to_dict()
    payload["scenes"][0]["duration_seconds"] = 10.0

    with pytest.raises(BusinessRuleValidationException) as excinfo:
        type(breakdown).from_dict(payload)
    assert excinfo.value.code == "SCENE_BREAKDOWN_INVALID_DURATION"


def test_from_dict_accepts_a_legacy_uniform_5_second_payload():
    breakdown = build_scene_breakdown(PREMISE, scene_duration_seconds=5.0)
    payload = breakdown.to_dict()
    # Legacy payloads predate the clamp flag and may omit the per-scene field.
    payload.pop("scene_duration_clamped")
    payload.pop("duration_per_scene_seconds")

    rebuilt = type(breakdown).from_dict(payload)

    assert rebuilt == breakdown
    assert rebuilt.duration_per_scene_seconds == 5.0
    assert rebuilt.scene_duration_clamped is False
    rebuilt.validate()


def test_scene_lookup_out_of_range_raises():
    breakdown = build_scene_breakdown(PREMISE)

    with pytest.raises(BusinessRuleValidationException) as excinfo:
        breakdown.scene_by_number(51)
    assert excinfo.value.code == "SCENE_BREAKDOWN_SCENE_NOT_FOUND"

    with pytest.raises(BusinessRuleValidationException):
        breakdown.act_for_scene(0)

    with pytest.raises(BusinessRuleValidationException) as excinfo:
        breakdown.key_scene_number("nope")
    assert excinfo.value.code == "SCENE_BREAKDOWN_KEY_SCENE_MISSING"


# --------------------------------------------------------------------------
# application service
# --------------------------------------------------------------------------


class FakeProjectRepository:
    def __init__(self, project):
        self._project = project
        self.saved = None

    async def get_by_id(self, project_id):
        if self._project is None or str(self._project.id) != str(project_id):
            return None
        return self._project

    async def save(self, project) -> None:
        self.saved = project


class FakeTransactor:
    def __init__(self) -> None:
        self.commits = 0
        self.rollbacks = 0

    async def commit(self) -> None:
        self.commits += 1

    async def rollback(self) -> None:
        self.rollbacks += 1


def make_project(settings=None):
    from backend.app.domain.project import Project

    return Project.create(
        title="Tidebound",
        slug="tidebound",
        settings=settings if settings is not None else {"premise": PREMISE},
    )


def test_service_breaks_down_a_project_and_persists_it():
    import asyncio

    project = make_project()
    repo = FakeProjectRepository(project)
    transactor = FakeTransactor()
    service = SceneBreakdownService(repo, transactor)

    breakdown = asyncio.run(
        service.execute(SceneBreakdownCommand(project_id=project.id))
    )

    assert breakdown.scene_count == 50
    assert repo.saved is project
    assert (transactor.commits, transactor.rollbacks) == (1, 0)
    persisted = project.persist_settings()
    assert persisted["scene_breakdown"]["scene_count"] == 50
    assert persisted["scene_breakdown"]["scenes"][5]["beat_type"] == "inciting_incident"


def test_service_reads_the_premise_from_the_project_brief():
    import asyncio

    project = make_project(
        settings={
            "creative_brief": None,
            "premise": "",
            "logline": "A smuggler must choose between cargo and child.",
        }
    )
    repo = FakeProjectRepository(project)
    service = SceneBreakdownService(repo, FakeTransactor())

    breakdown = asyncio.run(
        service.execute(SceneBreakdownCommand(project_id=project.id))
    )
    assert breakdown.premise == "A smuggler must choose between cargo and child."
    assert breakdown.title == "Tidebound"


def test_service_builds_the_arc_when_none_is_supplied():
    import asyncio

    project = make_project()
    repo = FakeProjectRepository(project)
    service = SceneBreakdownService(repo, FakeTransactor())

    breakdown = asyncio.run(
        service.execute(
            SceneBreakdownCommand(
                project_id=project.id,
                total_scenes=24,
                duration_seconds=5.0,
            )
        )
    )
    assert breakdown.scene_count == 24
    assert breakdown.total_scenes == 24


def test_service_rejects_an_unknown_project():
    import asyncio
    from uuid import uuid4

    from backend.app.domain.common.exceptions import EntityNotFoundException

    repo = FakeProjectRepository(None)
    transactor = FakeTransactor()
    service = SceneBreakdownService(repo, transactor)

    with pytest.raises(EntityNotFoundException) as excinfo:
        asyncio.run(
            service.execute(SceneBreakdownCommand(project_id=uuid4()))
        )
    assert excinfo.value.code == "PROJECT_NOT_FOUND"
    assert (transactor.commits, transactor.rollbacks) == (0, 1)
    assert repo.saved is None


def test_service_rolls_back_when_the_project_has_no_premise_source():
    import asyncio

    project = make_project(settings={})
    repo = FakeProjectRepository(project)
    transactor = FakeTransactor()
    service = SceneBreakdownService(repo, transactor)

    with pytest.raises(BusinessRuleValidationException) as excinfo:
        asyncio.run(
            service.execute(SceneBreakdownCommand(project_id=project.id))
        )
    assert excinfo.value.code == "SCENE_BREAKDOWN_PREMISE_REQUIRED"
    assert (transactor.commits, transactor.rollbacks) == (0, 1)
    assert repo.saved is None


def test_service_clamps_an_over_ceiling_duration_and_persists_the_flag():
    import asyncio

    project = make_project()
    repo = FakeProjectRepository(project)
    transactor = FakeTransactor()
    service = SceneBreakdownService(repo, transactor)

    breakdown = asyncio.run(
        service.execute(
            SceneBreakdownCommand(project_id=project.id, duration_seconds=10.0)
        )
    )

    assert breakdown.scene_duration_clamped is True
    assert breakdown.duration_per_scene_seconds == 9.0
    assert [s.duration_seconds for s in breakdown.scenes] == [9.0] * 50
    assert all(s.duration_seconds < 10.0 for s in breakdown.scenes)
    assert (transactor.commits, transactor.rollbacks) == (1, 0)
    assert repo.saved is project
    persisted = project.persist_settings()["scene_breakdown"]
    assert persisted["scene_duration_clamped"] is True
    assert persisted["duration_per_scene_seconds"] == 9.0
