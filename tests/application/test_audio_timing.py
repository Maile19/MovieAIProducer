"""Unit tests for the Dialogue Calibration & Audio Transition Planner (TASK-013).

The planner is a pure application service: no database, no provider calls.
These tests pin the canonical screenwriter v6.1 calibration band
(``wps_min=1.8`` / ``wps_max=2.8``, ``max_words_by_duration`` 14 words per
5s cut), the J-cut lead / L-cut carry window math (primary J_CUT -1.2s,
secondary L_CUT +1.5s), validation errors, error-path rollback, and
serialization round-trips.
"""

from __future__ import annotations

import pytest

from backend.app.application.story.audio_timing import (
    AudioTimingCommand,
    AudioTimingPlan,
    AudioTimingService,
    DialogueLineInput,
    build_audio_timing_plan,
    count_dialogue_words,
    derive_dialogue_window,
    plan_audio_bridges,
    recommended_bridge_type,
    validate_dialogue_pacing,
)
from backend.app.domain.common.exceptions import BusinessRuleValidationException

# --------------------------------------------------------------------------
# word counting
# --------------------------------------------------------------------------


def test_count_dialogue_words_counts_spoken_tokens_only():
    assert count_dialogue_words("We have to leave now.") == 5
    assert count_dialogue_words("") == 0
    assert count_dialogue_words("   ") == 0
    assert count_dialogue_words("Run!") == 1


# --------------------------------------------------------------------------
# pacing validator (canonical v6.1 band: max 14 words per 5s cut)
# --------------------------------------------------------------------------


def test_validate_dialogue_pacing_accepts_line_within_the_5s_cap():
    line = "This is a spoken line that fits the scene window well."
    words = len(line.split())  # 11 words -> 2.2 WPS, inside [1.8, 2.8]

    result = validate_dialogue_pacing(line, 5.0)

    assert result.status == "ok"
    assert result.word_count == words
    assert result.wps == round(words / 5.0, 3)
    assert result.max_words == 14
    assert result.excess_words == 0


def test_validate_dialogue_pacing_flags_a_line_below_the_wps_floor():
    # 8 words in 5s = 1.6 WPS, below the 1.8 WPS floor but not silent.
    line = "This is a short line that fits well."

    result = validate_dialogue_pacing(line, 5.0)

    assert result.status == "sparse"
    assert result.word_count == 8
    assert result.wps == 1.6


def test_validate_dialogue_pacing_accepts_exactly_the_5s_cap():
    line = " ".join(["word"] * 14)

    result = validate_dialogue_pacing(line, 5.0)

    assert result.status == "ok"
    assert result.wps == 2.8
    assert result.max_words == 14
    assert result.excess_words == 0


def test_validate_dialogue_pacing_flags_a_line_over_the_5s_cap():
    line = " ".join(["word"] * 15)

    result = validate_dialogue_pacing(line, 5.0)

    assert result.status == "over_limit"
    assert result.word_count == 15
    assert result.max_words == 14
    assert result.excess_words == 1


def test_validate_dialogue_pacing_scales_the_cap_with_duration():
    assert validate_dialogue_pacing(" ".join(["word"] * 28), 10.0).max_words == 28
    assert validate_dialogue_pacing(" ".join(["word"] * 28), 10.0).status == "ok"
    assert validate_dialogue_pacing(" ".join(["word"] * 29), 10.0).status == "over_limit"


def test_validate_dialogue_pacing_flags_an_empty_line_as_silent():
    result = validate_dialogue_pacing("", 5.0)

    assert result.status == "silent"
    assert result.word_count == 0
    assert result.wps == 0.0


def test_validate_dialogue_pacing_flags_a_sparse_but_present_line():
    # 2 words in 5s = 0.4 WPS, below the 1.8 WPS floor but not silent.
    result = validate_dialogue_pacing("Go now.", 5.0)

    assert result.status == "sparse"
    assert result.word_count == 2


def test_validate_dialogue_pacing_rejects_non_positive_duration():
    with pytest.raises(BusinessRuleValidationException) as excinfo:
        validate_dialogue_pacing("Hello there.", 0.0)
    assert excinfo.value.code == "AUDIO_TIMING_INVALID_DURATION"


def test_derive_dialogue_window_clamps_a_subwindow_inside_the_scene():
    window = derive_dialogue_window(9.0, start_sec=1.0, end_sec=4.0)

    assert window.start_sec == 1.0
    assert window.end_sec == 4.0
    assert window.duration_seconds == 3.0


def test_derive_dialogue_window_rejects_an_end_outside_the_scene():
    with pytest.raises(BusinessRuleValidationException) as excinfo:
        derive_dialogue_window(5.0, start_sec=4.5, end_sec=6.0)
    assert excinfo.value.code == "AUDIO_TIMING_DIALOGUE_WINDOW_OUT_OF_BOUNDS"


# --------------------------------------------------------------------------
# J/L-cut bridge planning (canonical: primary J_CUT -1.2s, secondary L_CUT +1.5s)
# --------------------------------------------------------------------------


def test_plan_audio_bridges_applies_j_cut_lead_and_l_cut_carry():
    bridges = plan_audio_bridges((5.0, 5.0, 5.0))

    assert len(bridges) == 2
    # Scene 1 -> 2: J-cut leads by 1.2s into scene 2; L-cut carries 1.5s past the cut.
    assert bridges[0].from_scene == 1
    assert bridges[0].to_scene == 2
    assert bridges[0].bridge_type == "J_CUT"
    assert bridges[0].j_cut_offset_sec == -1.2
    assert bridges[0].l_cut_offset_sec == 1.5
    assert bridges[0].audio_lead_start_sec == 3.8
    assert bridges[0].audio_carry_end_sec == 6.5
    # Last transition ends at the final scene end, never past the film end.
    assert bridges[1].to_scene == 3
    assert bridges[1].audio_carry_end_sec == 11.5


def test_plan_audio_bridges_clamps_offsets_into_the_safe_band():
    bridges = plan_audio_bridges((5.0, 5.0), j_cut_offset_sec=99.0, l_cut_offset_sec=-3.0)

    # Offset magnitudes clamp into [0.5, 3.0]; signs normalize to the
    # canonical convention (J lead negative, L carry positive).
    assert bridges[0].j_cut_offset_sec == -3.0
    assert bridges[0].l_cut_offset_sec == 3.0


def test_plan_audio_bridges_rejects_invalid_durations():
    with pytest.raises(BusinessRuleValidationException) as excinfo:
        plan_audio_bridges((5.0, 0.0))
    assert excinfo.value.code == "AUDIO_TIMING_INVALID_SCENE"


def test_recommended_bridge_type_prefers_j_cut_for_dense_dialogue():
    assert recommended_bridge_type(2.6) == "J_CUT"
    assert recommended_bridge_type(2.0) == "L_CUT"
    assert recommended_bridge_type(0.0) == "L_CUT"


# --------------------------------------------------------------------------
# plan assembly
# --------------------------------------------------------------------------


def test_build_audio_timing_plan_validates_every_line_and_plans_bridges():
    plan = build_audio_timing_plan(
        (
            DialogueLineInput(scene_number=1, speaker="MIRA", text="We leave at dawn."),
            DialogueLineInput(
                scene_number=2,
                speaker="KIRAN",
                text=" ".join(["word"] * 15),
            ),
            DialogueLineInput(scene_number=3, speaker="MIRA", text=""),
        ),
        scene_durations=(5.0, 5.0, 6.0),
    )

    assert plan.total_scenes == 3
    assert plan.total_duration_seconds == 16.0
    assert plan.total_word_count == 4 + 15
    assert plan.over_limit_count == 1
    assert plan.silent_count == 1
    assert len(plan.bridges) == 2
    assert plan.line_for_scene(2).validation.status == "over_limit"
    assert plan.line_for_scene(1).bridge_type == "J_CUT"


def test_build_audio_timing_plan_rejects_a_line_outside_the_scenes():
    with pytest.raises(BusinessRuleValidationException) as excinfo:
        build_audio_timing_plan(
            (DialogueLineInput(scene_number=9, speaker="MIRA", text="Hello."),),
            scene_durations=(5.0,),
        )
    assert excinfo.value.code == "AUDIO_TIMING_INVALID_SCENE"


def test_build_audio_timing_plan_is_immutable():
    plan = build_audio_timing_plan(
        (DialogueLineInput(scene_number=1, speaker="MIRA", text="Hello there."),),
        scene_durations=(5.0,),
    )

    with pytest.raises(Exception):
        plan.total_word_count = 99  # type: ignore[misc]


def test_serialization_round_trip_is_lossless():
    plan = build_audio_timing_plan(
        (
            DialogueLineInput(scene_number=1, speaker="MIRA", text="We leave at dawn."),
            DialogueLineInput(scene_number=2, speaker="KIRAN", text="Not yet."),
        ),
        scene_durations=(5.0, 5.0),
    )

    payload = plan.to_dict()
    assert payload["total_scenes"] == 2
    assert payload["total_duration_seconds"] == 10.0
    assert payload["over_limit_count"] == 0
    assert payload["bridges"][0]["bridge_type"] == "J_CUT"

    rebuilt = AudioTimingPlan.from_dict(payload)
    assert rebuilt == plan
    rebuilt.validate()


def test_from_dict_rejects_a_plan_whose_lines_do_not_cover_the_scenes():
    plan = build_audio_timing_plan(
        (DialogueLineInput(scene_number=1, speaker="MIRA", text="Hello there."),),
        scene_durations=(5.0,),
    )
    payload = plan.to_dict()
    payload["lines"] = []

    with pytest.raises(BusinessRuleValidationException) as excinfo:
        AudioTimingPlan.from_dict(payload)
    assert excinfo.value.code == "AUDIO_TIMING_COUNT_MISMATCH"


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
        settings=settings
        if settings is not None
        else {
            "scene_breakdown": {
                "scenes": [
                    {"scene_number": 1, "duration_seconds": 5.0},
                    {"scene_number": 2, "duration_seconds": 5.0},
                ]
            }
        },
    )


def test_service_plans_audio_timing_and_persists_it():
    import asyncio

    project = make_project()
    repo = FakeProjectRepository(project)
    transactor = FakeTransactor()
    service = AudioTimingService(repo, transactor)

    plan = asyncio.run(
        service.execute(
            AudioTimingCommand(
                project_id=project.id,
                lines=(
                    DialogueLineInput(
                        scene_number=1, speaker="MIRA", text="We leave at dawn."
                    ),
                    DialogueLineInput(scene_number=2, speaker="KIRAN", text="Not yet."),
                ),
            )
        )
    )

    assert plan.total_scenes == 2
    assert repo.saved is project
    assert (transactor.commits, transactor.rollbacks) == (1, 0)
    persisted = project.persist_settings()
    assert persisted["audio_timing"]["total_scenes"] == 2
    assert persisted["audio_timing"]["bridges"][0]["bridge_type"] == "J_CUT"


def test_service_rejects_an_unknown_project():
    import asyncio
    from uuid import uuid4

    from backend.app.domain.common.exceptions import EntityNotFoundException

    repo = FakeProjectRepository(None)
    transactor = FakeTransactor()
    service = AudioTimingService(repo, transactor)

    with pytest.raises(EntityNotFoundException) as excinfo:
        asyncio.run(
            service.execute(
                AudioTimingCommand(
                    project_id=uuid4(),
                    lines=(
                        DialogueLineInput(
                            scene_number=1, speaker="MIRA", text="Hello there."
                        ),
                    ),
                )
            )
        )
    assert excinfo.value.code == "PROJECT_NOT_FOUND"
    assert (transactor.commits, transactor.rollbacks) == (0, 1)
    assert repo.saved is None


def test_service_rolls_back_when_the_project_has_no_breakdown():
    import asyncio

    project = make_project(settings={})
    repo = FakeProjectRepository(project)
    transactor = FakeTransactor()
    service = AudioTimingService(repo, transactor)

    with pytest.raises(BusinessRuleValidationException) as excinfo:
        asyncio.run(
            service.execute(
                AudioTimingCommand(
                    project_id=project.id,
                    lines=(
                        DialogueLineInput(
                            scene_number=1, speaker="MIRA", text="Hello there."
                        ),
                    ),
                )
            )
        )
    assert excinfo.value.code == "AUDIO_TIMING_BREAKDOWN_REQUIRED"
    assert (transactor.commits, transactor.rollbacks) == (0, 1)
    assert repo.saved is None
