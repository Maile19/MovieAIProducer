"""Unit tests for the Creative Brief domain model and its Project integration.

Covers validation, serialization round-trips, aspect-ratio compatibility with
the Project aggregate, and extraction of the brief from legacy settings.
"""

from __future__ import annotations

import json

import pytest

from backend.app.domain.common.exceptions import BusinessRuleValidationException
from backend.app.domain.creative_brief import CreativeBrief, EmotionalArc
from backend.app.domain.project import Project, ProjectStatus


def make_brief(**kwargs) -> CreativeBrief:
    params = {
        "genre": "Sci-Fi",
        "emotional_arc_primary": "Isolation to belonging",
        "aspect_ratio": "16:9",
    }
    params.update(kwargs)
    return CreativeBrief.create(**params)


# ---------------------------------------------------------------------------
# Construction & validation
# ---------------------------------------------------------------------------


def test_create_minimal_brief():
    brief = make_brief()
    assert brief.genre == "Sci-Fi"
    assert brief.sub_genre is None
    assert brief.emotional_arc.primary == "Isolation to belonging"
    assert brief.emotional_arc.secondary is None
    assert brief.aspect_ratio == "16:9"


def test_create_with_optional_fields():
    brief = make_brief(
        sub_genre="space opera",
        emotional_arc_secondary="dread",
    )
    assert brief.sub_genre == "space opera"
    assert brief.emotional_arc.secondary == "dread"


def test_values_are_trimmed():
    brief = make_brief(genre="  Drama  ", sub_genre="  family  ")
    assert brief.genre == "Drama"
    assert brief.sub_genre == "family"


def test_empty_genre_rejected():
    with pytest.raises(BusinessRuleValidationException) as exc:
        make_brief(genre="   ")
    assert exc.value.code == "CREATIVE_BRIEF_INVALID_FIELD"


def test_overlong_genre_rejected():
    with pytest.raises(BusinessRuleValidationException) as exc:
        make_brief(genre="g" * 65)
    assert exc.value.code == "CREATIVE_BRIEF_INVALID_FIELD"
    assert exc.value.details["max_length"] == 64


def test_overlong_sub_genre_rejected():
    with pytest.raises(BusinessRuleValidationException) as exc:
        make_brief(sub_genre="s" * 65)
    assert exc.value.code == "CREATIVE_BRIEF_INVALID_FIELD"


def test_empty_emotional_arc_rejected():
    with pytest.raises(BusinessRuleValidationException) as exc:
        make_brief(emotional_arc_primary="   ")
    assert exc.value.code == "CREATIVE_BRIEF_INVALID_FIELD"


def test_overlong_emotional_arc_rejected():
    with pytest.raises(BusinessRuleValidationException) as exc:
        make_brief(emotional_arc_primary="a" * 129)
    assert exc.value.code == "CREATIVE_BRIEF_INVALID_FIELD"


@pytest.mark.parametrize("aspect_ratio", ["2.35:1", "4:3", "", None])
def test_unsupported_aspect_ratio_rejected(aspect_ratio):
    with pytest.raises(BusinessRuleValidationException) as exc:
        make_brief(aspect_ratio=aspect_ratio)
    assert exc.value.code == "CREATIVE_BRIEF_INVALID_ASPECT_RATIO"


@pytest.mark.parametrize("ratio", ["16:9", "9:16", "1:1", "2.39:1"])
def test_supported_aspect_ratios_accepted(ratio):
    assert make_brief(aspect_ratio=ratio).aspect_ratio == ratio


def test_non_arc_instance_rejected():
    with pytest.raises(BusinessRuleValidationException) as exc:
        CreativeBrief(
            genre="Drama",
            emotional_arc="Isolation",  # type: ignore[arg-type]
            aspect_ratio="16:9",
        )
    assert exc.value.code == "CREATIVE_BRIEF_INVALID_FIELD"


def test_emotional_arc_requires_primary():
    with pytest.raises(BusinessRuleValidationException):
        EmotionalArc.from_dict({})
    with pytest.raises(BusinessRuleValidationException):
        EmotionalArc.from_dict(None)
    with pytest.raises(BusinessRuleValidationException):
        EmotionalArc.from_dict("not-a-mapping")  # type: ignore[arg-type]


def test_emotional_arc_equality():
    assert EmotionalArc("A", "B") == EmotionalArc("A", "B")
    assert EmotionalArc("A", "B") != EmotionalArc("A", "C")
    assert EmotionalArc("A") != "A"


# ---------------------------------------------------------------------------
# Serialization
# ---------------------------------------------------------------------------


def test_to_dict_shape():
    brief = make_brief(sub_genre="thriller", emotional_arc_secondary="fear")
    assert brief.to_dict() == {
        "genre": "Sci-Fi",
        "sub_genre": "thriller",
        "emotional_arc": {
            "primary": "Isolation to belonging",
            "secondary": "fear",
        },
        "aspect_ratio": "16:9",
    }


def test_roundtrip_via_dict():
    brief = make_brief(sub_genre="noir", emotional_arc_secondary="melancholy")
    assert CreativeBrief.from_dict(brief.to_dict()) == brief


def test_roundtrip_is_json_serializable():
    brief = make_brief()
    payload = json.loads(json.dumps(brief.to_dict()))
    assert CreativeBrief.from_dict(payload) == brief


def test_from_dict_tolerates_extra_keys():
    payload = make_brief().to_dict()
    payload["unknown_future_field"] = "ignored"
    assert CreativeBrief.from_dict(payload) == make_brief()


def test_from_dict_rejects_invalid_payloads():
    with pytest.raises(BusinessRuleValidationException):
        CreativeBrief.from_dict({"genre": "Drama"})  # missing arc
    with pytest.raises(BusinessRuleValidationException):
        CreativeBrief.from_dict(
            {
                "genre": "Drama",
                "emotional_arc": {"primary": "Hope"},
                "aspect_ratio": "16:10",
            }
        )
    with pytest.raises(BusinessRuleValidationException):
        CreativeBrief.from_dict("nope")


def test_equality_and_hash():
    assert make_brief() == make_brief()
    assert make_brief() != make_brief(genre="Drama")
    assert len({make_brief(), make_brief()}) == 1


# ---------------------------------------------------------------------------
# Project integration
# ---------------------------------------------------------------------------


def test_project_accepts_brief_with_matching_aspect_ratio():
    project = Project.create(
        title="Silent Orbit",
        slug="silent-orbit",
        aspect_ratio="9:16",
        creative_brief=make_brief(
            genre="Thriller", aspect_ratio="9:16", emotional_arc_primary="Dread"
        ),
    )
    assert project.creative_brief is not None
    assert project.creative_brief.aspect_ratio == "9:16"
    assert project.status is ProjectStatus.DRAFT


def test_project_rejects_brief_with_mismatched_aspect_ratio():
    project = Project.create(title="Locked Frame", slug="locked-frame")
    with pytest.raises(BusinessRuleValidationException) as exc:
        project.set_creative_brief(make_brief(aspect_ratio="9:16"))
    assert exc.value.code == "CREATIVE_BRIEF_ASPECT_MISMATCH"
    assert exc.value.details == {"brief": "9:16", "project": "16:9"}
    # Rejected mutation must not leak into the aggregate.
    assert project.creative_brief is None


def test_set_creative_brief_updates_and_touches():
    project = Project.create(title="Frame", slug="frame")
    brief = make_brief()
    project.set_creative_brief(brief)
    assert project.creative_brief == brief

    project.clear_creative_brief()
    assert project.creative_brief is None


def test_non_brief_instance_rejected():
    project = Project.create(title="Frame", slug="frame")
    with pytest.raises(BusinessRuleValidationException) as exc:
        project.set_creative_brief("nope")  # type: ignore[arg-type]
    assert exc.value.code == "CREATIVE_BRIEF_INVALID_FIELD"


def test_settings_exclude_brief_while_persist_settings_include_it():
    project = Project.create(
        title="Frame", slug="frame", settings={"wps": 2.4}
    )
    project.set_creative_brief(make_brief())

    assert "creative_brief" not in project.settings
    assert project.settings["wps"] == 2.4
    assert project.persist_settings()["creative_brief"]["genre"] == "Sci-Fi"


def test_to_dict_exposes_brief():
    project = Project.create(
        title="Frame",
        slug="frame",
        creative_brief=make_brief(genre="Drama"),
    )
    payload = project.to_dict()
    assert payload["creative_brief"]["genre"] == "Drama"
    assert payload["settings"] == {}


def test_legacy_settings_with_brief_are_extracted():
    brief = make_brief(genre="Western", aspect_ratio="2.39:1")
    project = Project.create(
        title="Old Project",
        slug="old-project",
        aspect_ratio="2.39:1",
        settings={"creative_brief": brief.to_dict(), "migrated": True},
    )
    assert project.creative_brief == brief
    assert project.settings == {"migrated": True}


def test_conflicting_brief_sources_rejected():
    brief = make_brief()
    with pytest.raises(BusinessRuleValidationException) as exc:
        Project(
            title="Frame",
            slug="frame",
            settings={"creative_brief": brief.to_dict()},
            creative_brief=brief,
        )
    assert exc.value.code == "CREATIVE_BRIEF_CONFLICT"


def test_invalid_brief_in_legacy_settings_fails_loudly():
    with pytest.raises(BusinessRuleValidationException) as exc:
        Project(
            title="Frame",
            slug="frame",
            settings={"creative_brief": {"genre": "Drama"}},
        )
    assert exc.value.code == "CREATIVE_BRIEF_INVALID_FIELD"