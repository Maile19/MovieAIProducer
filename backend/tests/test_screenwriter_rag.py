"""Regression tests retained after retirement of legacy screenwriter_rag.

The obsolete ``backend.app.services.screenwriter_rag`` module was retired in favor
of Master Blueprint Screenwriter v6.1 (covered by ``tests/api/test_screenwriter_blueprints_*.py``
and ``tests/api/test_polya_blueprint_screenwriter.py``). This module preserves
pure domain regression coverage for ``parse_structured_slugline`` and
``PolyaScreenwriterEngine`` initialization without the retired RAG client.
"""

from __future__ import annotations

from backend.app.domain.screenwriter import (
    PolyaScreenwriterEngine,
    parse_structured_slugline,
)


def test_parse_structured_slugline_edge_cases():
    p1 = parse_structured_slugline("EXT. ASH WASTES - TWILIGHT")
    assert p1 == {
        "setting": "EXT.",
        "location": "ASH WASTES",
        "time_of_day": "TWILIGHT",
        "normalized": "EXT. ASH WASTES - TWILIGHT",
    }

    p2 = parse_structured_slugline("INT./EXT. MECH COCKPIT - RAINY NIGHT")
    assert p2["setting"] == "INT./EXT."
    assert p2["location"] == "MECH COCKPIT"
    assert p2["time_of_day"] == "RAINY NIGHT"
    assert p2["normalized"] == "INT./EXT. MECH COCKPIT - RAINY NIGHT"

    p3 = parse_structured_slugline("EXT. RUINED CITY")
    assert p3["setting"] == "EXT."
    assert p3["location"] == "RUINED CITY"
    assert p3["time_of_day"] == ""
    assert p3["normalized"] == "EXT. RUINED CITY"

    p4 = parse_structured_slugline("ROOFTOP - NIGHT")
    assert p4["setting"] == ""
    assert p4["location"] == "ROOFTOP"
    assert p4["time_of_day"] == "NIGHT"

    p5 = parse_structured_slugline("   ")
    assert p5 == {"setting": "", "location": "", "time_of_day": "", "normalized": ""}


def test_polya_screenwriter_engine_instantiates_without_legacy_rag():
    engine = PolyaScreenwriterEngine()
    assert engine is not None
