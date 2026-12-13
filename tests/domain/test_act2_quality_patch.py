"""Unit tests for the Act 2-4 quality patch.

Covers: deterministic mechanic extraction, narrative_goal scrubbing, plant
identity / generic-plant rejection, literal payoff window validation,
adjacent-beat repetition, director dialogue word-split + linter dedupe, and
the QC hard gate (label leak / payoff FAIL / legacy silence / beat repetition).
"""
from __future__ import annotations

from types import SimpleNamespace as NS

from backend.app.domain.director_blueprint import ForensicBlueprintLinter, PolyaDirectorBlueprintEngine
from backend.app.domain.master_screenwriter_blueprint import (
    build_scene_metadata,
    clean_narrative_goal,
    detect_adjacent_beat_repetitions,
    extract_mechanic_labels,
    is_generic_single_word_plant,
    normalize_plant_phrase,
    plant_identity_hit,
    validate_payoff_window,
)
from backend.app.domain.qc import QCEvaluationEngine


EPIC_ENTRY = {
    "plant": "The fractured obsidian seal bearing the crown insignia in the burning capital.",
    "payoff": "The protagonist shatters the physical seal to free the primordial dragon, rejecting her kingdom forever.",
    "payoff_scene": 19,
}
GOOD_19 = "Mira shatters the fractured obsidian seal bearing the crown insignia and frees the dragon"
BAD_19 = "The primordial dragon awakens amid awe; wings unfurl in SFX"


# ---------------------------------------------------------------------------
# Mechanic extraction + goal scrubbing
# ---------------------------------------------------------------------------

def test_extract_labels_canonicalizes_spaced_and_snake_forms():
    assert extract_mechanic_labels("pattern interrupt occurs") == ["pattern_interrupt"]
    assert extract_mechanic_labels("the pattern_interrupt lands") == ["pattern_interrupt"]
    assert set(extract_mechanic_labels("oath cost and surveillance reframe")) == {"oath_cost", "surveillance_reframe"}


def test_clean_goal_strips_leading_label_prefix():
    cleaned, labels = clean_narrative_goal("Pattern interrupt occurs: Mira breaks the seal")
    assert cleaned == "Mira breaks the seal"
    assert labels == ["pattern_interrupt"]


def test_clean_goal_drops_pure_label_announcement():
    cleaned, labels = clean_narrative_goal("Pattern interrupt occurs")
    assert cleaned == ""
    assert labels == ["pattern_interrupt"]


def test_clean_goal_preserves_clean_goal_verbatim():
    cleaned, labels = clean_narrative_goal("Mira guards the vault")
    assert cleaned == "Mira guards the vault"
    assert labels == []


def test_build_scene_metadata_carries_mechanics_as_metadata():
    meta = build_scene_metadata(
        narrative_goal="pattern interrupt: Mira acts",
        plant_phrases=["fractured obsidian seal bearing the crown insignia"],
    )
    assert meta["retention_mechanisms"] == ["pattern_interrupt"]
    assert meta["plant_phrases"] == ["fractured obsidian seal bearing crown insignia"]


# ---------------------------------------------------------------------------
# Plant identity + payoff window
# ---------------------------------------------------------------------------

def test_normalize_plant_phrase_drops_stopwords():
    assert normalize_plant_phrase("the fractured obsidian seal bearing the crown insignia") == (
        "fractured obsidian seal bearing crown insignia"
    )


def test_generic_single_word_plant_flagged():
    assert is_generic_single_word_plant("seal")
    assert not is_generic_single_word_plant("fractured obsidian seal")


def test_plant_identity_hit_requires_distinctive_tokens():
    assert plant_identity_hit(EPIC_ENTRY["plant"], GOOD_19)
    assert not plant_identity_hit(EPIC_ENTRY["plant"], BAD_19)
    assert not plant_identity_hit("seal", "Mira shatters the seal")


def test_payoff_window_passes_on_literal_execution():
    scenes = {19: {"narrative_goal": GOOD_19}}
    rep = validate_payoff_window(EPIC_ENTRY, scenes)
    assert rep["status"] == "PASS"
    assert rep["payoff_in_window"] is True


def test_payoff_window_fails_on_thematic_only_payoff():
    scenes = {19: {"narrative_goal": BAD_19}}
    rep = validate_payoff_window(EPIC_ENTRY, scenes)
    assert rep["status"] == "FAIL"
    assert rep["plant_phrase_in_window"] is False


def test_payoff_window_fails_for_generic_plant_definition():
    scenes = {19: {"narrative_goal": "Mira shatters the seal"}}
    rep = validate_payoff_window({"plant": "seal", "payoff": "shatters the seal", "payoff_scene": 19}, scenes)
    assert rep["status"] == "FAIL"
    assert rep["generic_plant_warning"] is True


def test_payoff_window_allows_plus_minus_one_scene():
    scenes = {20: {"narrative_goal": GOOD_19}}
    rep = validate_payoff_window(EPIC_ENTRY, scenes)
    assert 20 in rep["window_scenes"]
    assert rep["status"] == "PASS"


# ---------------------------------------------------------------------------
# Adjacent beat repetition
# ---------------------------------------------------------------------------

def test_adjacent_beat_repetition_detects_close_reuse():
    scenes = [
        {"scene_number": 11, "scene_metadata": {"retention_mechanisms": ["oath_cost"]}, "narrative_goal": "x"},
        {"scene_number": 14, "narrative_goal": "oath cost weighs again"},
        {"scene_number": 30, "narrative_goal": "quiet aftermath"},
    ]
    hits = detect_adjacent_beat_repetitions(scenes)
    assert any(h["mechanic"] == "oath_cost" and h["scenes"] == [11, 14] for h in hits)


def test_adjacent_beat_repetition_ignores_distant_reuse():
    scenes = [
        {"scene_number": 2, "scene_metadata": {"retention_mechanisms": ["pattern_interrupt"]}, "narrative_goal": "x"},
        {"scene_number": 15, "scene_metadata": {"retention_mechanisms": ["pattern_interrupt"]}, "narrative_goal": "y"},
    ]
    assert detect_adjacent_beat_repetitions(scenes) == []


# ---------------------------------------------------------------------------
# Director dialogue split + dedupe
# ---------------------------------------------------------------------------

def test_director_word_split_never_repeats_chunks():
    chunks = PolyaDirectorBlueprintEngine._split_dialogue_across_shots(
        "One two three four five six seven eight", 4
    )
    assert chunks == ["One two", "three four", "five six", "seven eight"]
    norms = [c.strip().lower() for c in chunks if c]
    assert len(norms) == len(set(norms))


def test_director_short_dialogue_stays_single_chunk():
    chunks = PolyaDirectorBlueprintEngine._split_dialogue_across_shots("Hello there", 3)
    assert chunks[0] == "Hello there"
    assert chunks[1:] == [None, None]


# ---------------------------------------------------------------------------
# QC hard gate
# ---------------------------------------------------------------------------

def _scene(num=19, goal=GOOD_19, meta=None):
    return NS(
        id=f"s{num}",
        scene_number=num,
        slugline="INT. VAULT - NIGHT",
        narrative_goal=goal,
        duration_target=10.0,
        act_number=4,
        scene_metadata=meta or {},
    )


def _shot(dlg="Fly."):
    return NS(
        dialogue=dlg,
        duration_seconds=5.0,
        camera_code="#Cam 18",
        lens_code="#Lens 01",
        comp_code="#Comp 01",
        light_code="#Light 01",
        transition_type="HARD_CUT",
        fg_bg_layers={},
    )


def _project(ledger=None):
    settings = {"treatment": {"plant_and_payoff_map": ledger}} if ledger else {}
    return NS(settings=settings, target_style_code="#Style 01")


def test_qc_hard_gate_passes_literal_payoff_scene():
    ledger = [EPIC_ENTRY]
    idx = {19: {"scene_number": 19, "narrative_goal": GOOD_19, "slugline": "", "dialogue": "Fly.", "scene_metadata": {}}}
    audit = QCEvaluationEngine.audit_scene(
        scene=_scene(), shots=[_shot()], project=_project(ledger), scene_index=idx, plant_ledger=ledger
    )
    assert audit["hard_gate_failures"] == []
    assert audit["status"] != "FAIL"


def test_qc_hard_gate_fails_thematic_only_payoff():
    ledger = [EPIC_ENTRY]
    idx = {19: {"scene_number": 19, "narrative_goal": BAD_19, "slugline": "", "dialogue": "", "scene_metadata": {}}}
    audit = QCEvaluationEngine.audit_scene(
        scene=_scene(goal=BAD_19), shots=[_shot()], project=_project(ledger), scene_index=idx, plant_ledger=ledger
    )
    assert audit["status"] == "FAIL"
    assert any("Plant payoff FAIL" in m for m in audit["hard_gate_failures"])


def test_qc_hard_gate_fails_raw_label_leak():
    audit = QCEvaluationEngine.audit_scene(
        scene=_scene(num=5, goal="pattern interrupt: Mira breaks the seal"),
        shots=[_shot("Run.")],
        project=_project(),
        plant_ledger=[],
    )
    assert audit["status"] == "FAIL"
    assert any("mechanic label" in m.lower() for m in audit["hard_gate_failures"])


def test_qc_hard_gate_silent_without_ledger_for_legacy_projects():
    audit = QCEvaluationEngine.audit_scene(
        scene=_scene(num=5, goal="Mira breaks the seal"),
        shots=[_shot("Run.")],
        project=_project(),
    )
    assert audit["hard_gate_failures"] == []
    assert audit["status"] != "FAIL"


def test_qc_summary_fails_adjacent_beat_repetition():
    scenes = [
        _scene(num=11, goal="Mira pays a heavy price", meta={"retention_mechanisms": ["oath_cost"]}),
        _scene(num=14, goal="Mira pays again", meta={"retention_mechanisms": ["oath_cost"]}),
    ]
    shots_by_scene = {sc.id: [_shot("Hold.")] for sc in scenes}
    summary = QCEvaluationEngine.summarize_project_qc(
        project_id="p-test",
        scenes=scenes,
        shots_by_scene=shots_by_scene,
        characters=[],
        states_by_char={},
        project=_project(),
    )
    assert summary["status"] == "FAIL"
    assert summary["adjacent_beat_repetitions"]
    failed = [a for a in summary["scene_audits"] if a["status"] == "FAIL"]
    assert failed
    assert any(
        "Adjacent beat repetition" in m
        for a in failed
        for m in (a.get("hard_gate_failures") or [])
    )


def test_qc_hard_gate_payoff_failure_attaches_only_to_window_scene():
    ledger = [EPIC_ENTRY]
    idx = {19: {"scene_number": 19, "narrative_goal": BAD_19, "slugline": "", "dialogue": "", "scene_metadata": {}}}
    early = QCEvaluationEngine.audit_scene(
        scene=_scene(num=3, goal="Mira plants the seed of rebellion"),
        shots=[_shot("Wait.")],
        project=_project(ledger),
        scene_index=idx,
        plant_ledger=ledger,
    )
    assert early["hard_gate_failures"] == []
    assert early["status"] != "FAIL"
