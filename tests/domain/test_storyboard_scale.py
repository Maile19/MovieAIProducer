"""Storyboard scale normalization + stale-treatment detection.

Covers the scale contract shared by the scenes page picker,
BlueprintModal, and the blueprint request models: exact scales pass
through, in-range values snap to the nearest scale, garbage falls back
to the default, and a saved treatment built for a different total is
flagged stale so range/act generation regenerates it.
"""

from __future__ import annotations

import pytest

from backend.app.domain.screenwriter import (
    is_treatment_stale_for_total,
    normalize_storyboard_scale,
)


@pytest.mark.parametrize(
    ("value", "expected"),
    [
        (50, 50),
        (100, 100),
        (200, 200),
        (300, 300),
        (400, 400),
        (450, 450),
        (75, 50),  # tie snaps down
        (76, 100),
        (425, 400),  # |425-400|=25 < |425-450|=25 -> tie -> kernel picks 400? (abs, s) min -> 400
        (426, 450),
        (0, 50),
        (999, 450),
        ("100", 100),
    ],
)
def test_normalize_storyboard_scale_snaps(value, expected):
    assert normalize_storyboard_scale(value) == expected


def test_normalize_storyboard_scale_falls_back_to_default():
    assert normalize_storyboard_scale(None) == 50
    assert normalize_storyboard_scale("nonsense") == 50
    assert normalize_storyboard_scale(None, default=200) == 200
    assert normalize_storyboard_scale(object(), default=100) == 100


def test_treatment_stale_only_on_total_mismatch():
    assert is_treatment_stale_for_total({"total_scenes": 50}, 50) is False
    assert is_treatment_stale_for_total({"total_scenes": 50}, 450) is True
    assert is_treatment_stale_for_total({"total_scenes": "100"}, 100) is False
    assert is_treatment_stale_for_total({"total_scenes": 100}, "450") is True


def test_treatment_stale_unknown_totals_are_not_stale():
    # Absent treatment: nothing saved, so not stale. A saved treatment
    # with a missing/unparseable total IS stale for an explicit request
    # (legacy treatments must regenerate instead of silently degrading
    # to derived scaffolds at unknown scale).
    assert is_treatment_stale_for_total({}, 450) is False
    assert is_treatment_stale_for_total(None, 450) is False
    assert is_treatment_stale_for_total({"total_scenes": "x"}, 450) is True
    assert is_treatment_stale_for_total({"logline": "legacy"}, 450) is True
    assert is_treatment_stale_for_total({"total_scenes": 50}, None) is False
    assert is_treatment_stale_for_total({"total_scenes": 50}, "x") is False
