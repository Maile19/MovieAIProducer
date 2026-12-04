"""Unit tests for the Project aggregate root and its lifecycle state machine.

Scope: pure domain behaviour. No database, no framework imports.
"""

from __future__ import annotations

from typing import Any
from uuid import uuid4

import pytest

from backend.app.domain.common.exceptions import (
    BusinessRuleValidationException,
    ConflictException,
)
from backend.app.domain.project import (
    ACTIVE,
    ARCHIVED,
    DRAFT,
    VALID_ASPECT_RATIOS,
    Project,
    ProjectStatus,
    from_wire_status,
)


def make_project(**kwargs: Any) -> Project:
    params = {"title": "The Long Silence", "slug": "the-long-silence"}
    params.update(kwargs)
    return Project.create(**params)


# ---------------------------------------------------------------------------
# Construction
# ---------------------------------------------------------------------------


def test_create_starts_in_draft_state():
    project = make_project()
    assert project.status is ProjectStatus.DRAFT
    assert project.is_terminal is False
    assert project.operational_stage == 1
    assert project.aspect_ratio == "16:9"
    assert project.settings == {}


def test_create_accepts_supported_invariants():
    owner = uuid4()
    project = Project.create(
        title="Night Watch",
        slug="night-watch",
        owner_id=owner,
        aspect_ratio="9:16",
        operational_stage=4,
        special_genre_slug="sci_fi",
        visual_style_mode="special_isolated_kb",
        target_style_code="#Style 07",
        settings={"wps": 2.4},
    )
    assert project.owner_id == owner
    assert project.aspect_ratio == "9:16"
    assert project.operational_stage == 4
    assert project.special_genre_slug == "sci_fi"
    assert project.visual_style_mode == "special_isolated_kb"
    assert project.target_style_code == "#Style 07"
    assert project.settings == {"wps": 2.4}


@pytest.mark.parametrize(
    "kwargs",
    [
        {"title": ""},
        {"title": "   "},
        {"slug": ""},
        {"slug": "   "},
    ],
)
def test_create_rejects_blank_required_fields(kwargs):
    with pytest.raises(BusinessRuleValidationException) as exc:
        make_project(**kwargs)
    assert exc.value.code == "PROJECT_INVALID_FIELD"


def test_create_rejects_overlong_title():
    with pytest.raises(BusinessRuleValidationException):
        make_project(title="x" * 256)


@pytest.mark.parametrize("aspect_ratio", ["2.35:1", "16:10", "", None])
def test_create_rejects_unsupported_aspect_ratio(aspect_ratio):
    with pytest.raises(BusinessRuleValidationException) as exc:
        make_project(aspect_ratio=aspect_ratio)
    assert exc.value.code == "PROJECT_INVALID_ASPECT_RATIO"


def test_valid_aspect_ratios_are_accepted():
    for ratio in VALID_ASPECT_RATIOS:
        assert make_project(aspect_ratio=ratio).aspect_ratio == ratio


@pytest.mark.parametrize("stage", [0, 17, -3])
def test_create_rejects_stage_outside_pipeline(stage):
    with pytest.raises(BusinessRuleValidationException) as exc:
        make_project(operational_stage=stage)
    assert exc.value.code == "PROJECT_INVALID_STAGE"


# ---------------------------------------------------------------------------
# State machine
# ---------------------------------------------------------------------------


def test_activate_moves_draft_to_active():
    project = make_project()
    project.activate()
    assert project.status is ACTIVE
    assert project.status.value == "IN_PRODUCTION"


def test_approve_moves_active_to_approved():
    project = make_project()
    project.activate()
    project.approve()
    assert project.status is ProjectStatus.APPROVED


def test_approve_from_draft_is_rejected():
    project = make_project()
    with pytest.raises(BusinessRuleValidationException) as exc:
        project.approve()
    assert exc.value.code == "PROJECT_INVALID_TRANSITION"
    assert exc.value.details["current"] == "PLANNING"


def test_revision_cycle_active_revision_active():
    project = make_project()
    project.activate()
    project.request_revision()
    assert project.status is ProjectStatus.REVISION
    project.resume()
    assert project.status is ACTIVE


def test_lock_from_active_and_archive_from_locked():
    project = make_project()
    project.activate()
    project.lock()
    assert project.status is ProjectStatus.LOCKED
    project.archive()
    assert project.status is ARCHIVED


def test_archive_from_active():
    project = make_project()
    project.activate()
    project.archive()
    assert project.status is ARCHIVED


def test_archived_project_is_terminal():
    project = make_project()
    project.activate()
    project.archive()
    assert project.is_terminal is True

    with pytest.raises(BusinessRuleValidationException) as exc:
        project.activate()
    assert exc.value.code == "PROJECT_INVALID_TRANSITION"


def test_archived_project_rejects_any_new_transition():
    project = make_project()
    project.activate()
    project.archive()

    for method in ("approve", "request_revision", "activate"):
        with pytest.raises(BusinessRuleValidationException) as exc:
            getattr(project, method)()
        assert exc.value.code == "PROJECT_INVALID_TRANSITION"


def test_repeated_transition_to_same_state_is_conflict():
    project = make_project()
    with pytest.raises(ConflictException) as exc:
        project.transition("PLANNING")
    assert exc.value.code == "PROJECT_ALREADY_IN_STATE"


def test_reverse_transition_to_draft_is_rejected():
    project = make_project()
    project.activate()
    with pytest.raises(BusinessRuleValidationException) as exc:
        project.transition("DRAFT")
    assert exc.value.code == "PROJECT_INVALID_TRANSITION"
    assert exc.value.details["target"] == "PLANNING"


def test_can_transition_to_reflects_table():
    project = make_project()
    assert project.can_transition_to("IN_PRODUCTION") is True
    assert project.can_transition_to(ProjectStatus.APPROVED) is False

    with pytest.raises(BusinessRuleValidationException) as exc:
        project.can_transition_to("nonsense")
    assert exc.value.code == "PROJECT_UNKNOWN_STATUS"


def test_transition_is_idempotent_safe_only_via_explicit_state():
    project = make_project()
    project.transition(ProjectStatus.ACTIVE)
    assert project.status is ACTIVE


def test_transition_records_reason_in_settings():
    project = make_project()
    project.transition(ProjectStatus.ACTIVE, reason="Kickoff gate cleared")
    assert project.settings["last_transition_reason"] == "Kickoff gate cleared"


# ---------------------------------------------------------------------------
# Status normalization
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "wire,expected",
    [
        ("PLANNING", ProjectStatus.DRAFT),
        ("planning", ProjectStatus.DRAFT),
        ("draft", ProjectStatus.DRAFT),
        ("IN_PRODUCTION", ProjectStatus.ACTIVE),
        ("in_production", ProjectStatus.ACTIVE),
        ("active", ProjectStatus.ACTIVE),
        ("APPROVED", ProjectStatus.APPROVED),
        ("REVISION", ProjectStatus.REVISION),
        ("LOCKED", ProjectStatus.LOCKED),
        ("ARCHIVED", ProjectStatus.ARCHIVED),
    ],
)
def test_from_wire_status_normalizes_known_values(wire, expected):
    assert from_wire_status(wire) is expected


@pytest.mark.parametrize("wire", [None, "", "nonsense", "ARCHIVING"])
def test_from_wire_status_rejects_unknown_values(wire):
    with pytest.raises(BusinessRuleValidationException) as exc:
        from_wire_status(wire)
    assert exc.value.code == "PROJECT_UNKNOWN_STATUS"


def test_project_accepts_wire_status_string():
    project = Project(
        title="Active Project", slug="active-project", status="active"
    )
    assert project.status is ACTIVE


def test_project_rejects_unknown_status_string():
    with pytest.raises(BusinessRuleValidationException):
        Project(title="Bad", slug="bad", status="teleported")


# ---------------------------------------------------------------------------
# Read model / identity
# ---------------------------------------------------------------------------


def test_to_dict_exposes_canonical_state():
    project = make_project()
    payload = project.to_dict()
    assert payload["status"] == "PLANNING"
    assert payload["status_name"] == "DRAFT"
    assert payload["slug"] == "the-long-silence"
    assert payload["operational_stage"] == 1
    assert payload["owner_id"] is None


def test_settings_returns_defensive_copy():
    project = make_project(settings={"a": 1})
    snapshot = project.settings
    snapshot["a"] = 999
    assert project.settings == {"a": 1}


def test_equality_is_identity_based():
    project = make_project()
    clone = Project(
        title=project.title,
        slug=project.slug,
        status=project.status,
        id_=project.id,
        created_at=project.created_at,
        updated_at=project.updated_at,
    )
    assert project == clone
    assert project != make_project()
    assert hash(project) == hash(clone)