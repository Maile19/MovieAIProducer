"""Stage 1-3 cast-lock tests: check-first rule, conditional auto-generate,
strict alias handling (no silent stem merges), unknown-speaker quarantine,
COMPLETE gating, bank-import duplicate governance, and 0-state rehydrate.
"""

import asyncio
import uuid
from types import SimpleNamespace

import pytest
from fastapi import HTTPException

from backend.app.api.v1.bible import CharacterGenerateCastRequest
from backend.app.api.v1.export import _export_status
from backend.app.api.v1.scenes import (
    _require_cast_registry,
    _treatment_cast_audit,
)
from backend.app.domain.dramatic_integrity import evaluate_screenplay_completeness
from backend.app.domain.screenwriter import (
    PolyaScreenwriterEngine,
    _parse_chunk_scenes,
    normalize_speaker_name,
)
from backend.app.services.character_bank_sync import (
    bank_import_conflicts,
    rehydrate_character_states_async,
)

CAST = ["Elowen Vane-Sojourn", "Kaelo Thorne-Sun", "Dr. Aris Thorne"]


# --- normalize_speaker_name: conservative alias resolution -----------------

def test_normalize_exact_and_casefold():
    assert normalize_speaker_name("Elowen Vane-Sojourn", CAST) == ("Elowen Vane-Sojourn", True)
    assert normalize_speaker_name("elowen vane-sojourn", CAST) == ("Elowen Vane-Sojourn", True)


def test_normalize_token_reorder_unique():
    assert normalize_speaker_name("Thorne-Sun, Kaelo", CAST) == ("Kaelo Thorne-Sun", True)


def test_normalize_single_token_only_when_unique():
    assert normalize_speaker_name("Kaelo", CAST) == ("Kaelo Thorne-Sun", True)
    two = CAST + ["Elowen Vane-Sojourner"]
    # Ambiguous first token (two Elowens): never guess.
    resolved, ok = normalize_speaker_name("Elowen", two)
    assert ok is False


def test_normalize_never_stem_merges_sojourn_sojourner():
    only_sojourn = ["Elowen Vane-Sojourn"]
    resolved, ok = normalize_speaker_name("Elowen Vane-Sojourner", only_sojourn)
    assert ok is False  # variant is NOT auto-merged into the sibling
    both = ["Elowen Vane-Sojourn", "Elowen Vane-Sojourner"]
    assert normalize_speaker_name("Elowen Vane-Sojourner", both) == ("Elowen Vane-Sojourner", True)
    assert normalize_speaker_name("Elowen Vane-Sojourn", both) == ("Elowen Vane-Sojourn", True)


def test_normalize_unknown_and_empty():
    assert normalize_speaker_name("Kaelen", CAST) == ("Kaelen", False)
    assert normalize_speaker_name("", CAST) == ("", False)
    assert normalize_speaker_name("Kaelen", []) == ("Kaelen", False)


# --- _parse_chunk_scenes quarantine ----------------------------------------

def _raw_scene(speaker):
    return [{
        "scene_number": 1,
        "slugline": "INT. LAGOON - DAY",
        "narrative_goal": "Elowen tests the shell",
        "speaking_character": speaker,
        "dialogue": "hello",
        "dialogue_lines": [{"speaker": speaker, "line": "hello"}],
    }]


def test_parse_quarantines_unknown_speaker():
    out = _parse_chunk_scenes(
        _raw_scene("Invented Hero"), chunk_start=1, chunk_end=1,
        act_number=1, fallback_character=CAST[0], cast_names=CAST,
    )
    sc = out[1]
    assert sc["speaking_character"] == ""
    assert sc["unmapped_speakers"] == ["Invented Hero"]
    assert sc["scene_metadata"]["unmapped_speakers"] == ["Invented Hero"]


def test_parse_maps_alias_and_casefold():
    out = _parse_chunk_scenes(
        _raw_scene("elowen vane-sojourn"), chunk_start=1, chunk_end=1,
        act_number=1, fallback_character=CAST[1], cast_names=CAST,
    )
    assert out[1]["speaking_character"] == "Elowen Vane-Sojourn"
    assert out[1]["unmapped_speakers"] == []


def test_parse_legacy_fallback_without_registry():
    out = _parse_chunk_scenes(
        _raw_scene(""), chunk_start=1, chunk_end=1,
        act_number=1, fallback_character="Fallback Lead",
    )
    assert out[1]["speaking_character"] == "Fallback Lead"


# --- empty-cast formatter honesty ------------------------------------------

def test_empty_cast_formatter_returns_no_fake_leads():
    cast_str, names = PolyaScreenwriterEngine._format_cast_continuity_context(characters=[])
    assert names == []
    assert "Protagonist (Main Lead)" not in cast_str


# --- Stage 1 guards ---------------------------------------------------------

def test_require_cast_registry_blocks_empty_without_opt_in():
    with pytest.raises(HTTPException) as exc:
        _require_cast_registry([], allow_cast_generation=False)
    assert exc.value.status_code == 409
    assert "CAST_REGISTRY_EMPTY" in str(exc.value.detail)
    # Non-empty registry and explicit opt-in both pass.
    _require_cast_registry([{"name": "X"}], allow_cast_generation=False)
    _require_cast_registry([], allow_cast_generation=True)


def test_generate_cast_defaults_to_locked_existing_cast():
    req = CharacterGenerateCastRequest()
    assert req.replace_existing is False


# --- treatment cast audit (flag-only) ---------------------------------------

def test_treatment_cast_audit_flags_unknown_without_mutating_prose():
    treatment = {
        "relationship_matrix": [
            {"pair": "Elowen Vane-Sojourn-Kaelen"},
            {"pair": "Elowen Vane-Sojourn-Kaelo Thorne-Sun"},
        ]
    }
    before = str(treatment)
    audit = _treatment_cast_audit(treatment, CAST)
    assert audit["unknown_names"] == ["Kaelen"]
    assert "Dr. Aris Thorne" in audit["registry_names_not_in_matrix"]
    assert str(treatment) == before  # prose untouched — flag only


# --- COMPLETE gate ----------------------------------------------------------

def _one_scene_treatment():
    return {
        "total_scenes": 1,
        "acts": [{"act_number": 1, "start_scene": 1, "end_scene": 1}],
        "plant_and_payoff_map": [],
    }


def test_completeness_blocks_on_unknown_speaker_with_registry():
    scenes = [{
        "scene_number": 1, "act_number": 1,
        "speaking_character": "Invented Hero",
        "narrative_goal": "x", "slugline": "INT. X - DAY",
    }]
    legacy = evaluate_screenplay_completeness(_one_scene_treatment(), scenes)
    assert legacy["status"] == "COMPLETE"  # legacy callers keep old contract
    gated = evaluate_screenplay_completeness(
        _one_scene_treatment(), scenes, cast_names=CAST
    )
    assert gated["status"] == "PARTIAL_DRAFT"
    assert gated["unknown_speakers"] == ["Invented Hero"]
    assert gated["unmapped_cast_scenes"] == [1]
    assert gated["cast_gate_applied"] is True


def test_export_status_surfaces_unmapped_cast():
    scene = SimpleNamespace(
        scene_number=1, act_number=1, narrative_goal="goal",
        slugline="INT. X - DAY",
        scene_metadata={"speaking_character": "Ghost Speaker"},
    )
    status = _export_status(_one_scene_treatment(), [scene], cast_names=CAST)
    assert status["completeness_status"] == "PARTIAL_DRAFT"
    assert status["unknown_speakers"] == ["Ghost Speaker"]
    assert status["certified"] is False


# --- bank import conflicts ---------------------------------------------------

def test_bank_conflicts_exact_and_near():
    exact = bank_import_conflicts(CAST, "elowen vane-sojourn")
    assert exact["exact_duplicate"] == "Elowen Vane-Sojourn"

    near = bank_import_conflicts(CAST, "Elowen Vane-Sojourner")
    assert near["exact_duplicate"] is None
    assert near["near_duplicate"] == "Elowen Vane-Sojourn"  # flagged, not merged


def test_bank_conflicts_distinct_siblings_pass():
    # Shared surname token only (Jaccard 0.25) must NOT block distinct cast.
    res = bank_import_conflicts(["Kaelo Thorne-Sun"], "Dr. Aris Thorne")
    assert res["exact_duplicate"] is None
    assert res["near_duplicate"] is None
    fresh = bank_import_conflicts(CAST, "Seraphine Vane")
    assert fresh["exact_duplicate"] is None
    assert fresh["near_duplicate"] is None


def test_bank_conflicts_same_entry_repeat_flagged():
    res = bank_import_conflicts(["ignis"], "Umbra", same_bank_already_imported=True)
    assert res["same_bank_entry_repeat"] is True
    assert res["exact_duplicate"] is None


# --- 0-state rehydrate -------------------------------------------------------

class _FakeResult:
    def __init__(self, items):
        self._items = items

    def scalars(self):
        return SimpleNamespace(all=lambda: list(self._items))

    def scalar_one_or_none(self):
        return self._items[0] if self._items else None


class _FakeSession:
    def __init__(self, results):
        self._results = list(results)
        self.added = []

    async def execute(self, stmt):
        return self._results.pop(0)

    def add(self, obj):
        self.added.append(obj)

    async def commit(self):
        pass

    async def refresh(self, obj):
        pass


def test_rehydrate_copies_bank_states_into_zero_state_clone():
    character = SimpleNamespace(
        id=uuid.uuid4(), imported_from_bank_id=uuid.uuid4(),
    )
    bank = SimpleNamespace(states_snapshot=[
        {"state_code": "#State 01", "state_label": "Baseline", "wardrobe": "rags"},
        {"state_code": "#State 02", "state_label": "Worn", "wardrobe": "torn rags"},
    ])
    session = _FakeSession([_FakeResult([]), _FakeResult([bank])])
    created, outcome = asyncio.run(rehydrate_character_states_async(session, character))
    assert outcome == "created"
    assert len(created) == 2
    assert session.added == created
    assert created[0].wardrobe == "rags"


def test_rehydrate_is_noop_when_already_hydrated():
    character = SimpleNamespace(id=uuid.uuid4(), imported_from_bank_id=uuid.uuid4())
    existing = SimpleNamespace(id=uuid.uuid4())
    session = _FakeSession([_FakeResult([existing])])
    created, outcome = asyncio.run(rehydrate_character_states_async(session, character))
    assert outcome == "already_hydrated"
    assert created == []


def test_rehydrate_rejects_non_bank_character():
    character = SimpleNamespace(id=uuid.uuid4(), imported_from_bank_id=None)
    session = _FakeSession([_FakeResult([])])
    created, outcome = asyncio.run(rehydrate_character_states_async(session, character))
    assert outcome == "not_from_bank"
    assert created == []
