"""Unit tests for the Act 2-4 quality patch.

Covers: deterministic mechanic extraction, narrative_goal scrubbing, plant
identity / generic-plant rejection, literal payoff window validation,
adjacent-beat repetition, director dialogue word-split + linter dedupe, and
the QC hard gate (label leak / payoff FAIL / legacy silence / beat repetition).
"""
from __future__ import annotations

from types import SimpleNamespace as NS

from backend.app.domain.audio_script import AudioScriptCompiler
from backend.app.domain.director_blueprint import ForensicBlueprintLinter, PolyaDirectorBlueprintEngine
from backend.app.domain.blueprint_presets import resolve_blueprint_contract
from backend.app.domain.master_screenwriter_blueprint import (
    build_scene_metadata,
    clamp_shot_dialogue,
    clean_narrative_goal,
    count_spoken_words,
    detect_adjacent_beat_repetitions,
    extract_mechanic_labels,
    format_scene_metadata_for_downstream,
    is_generic_single_word_plant,
    max_words_for_shot,
    normalize_plant_phrase,
    plant_identity_hit,
    split_dialogue_by_shot_caps,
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


# ---------------------------------------------------------------------------
# Continuum calibration: production readiness is separate from narrative
# continuum, and a missing cast is a project-level gap (not 20 scene warnings).
# ---------------------------------------------------------------------------

def test_qc_continuum_excludes_asset_readiness_but_reports_it_separately():
    audit = QCEvaluationEngine.audit_scene(
        scene=_scene(num=3, goal="Mira tests the scorched canister"),
        shots=[_shot("Hold.")],
        project=_project(),
        plant_ledger=[],
    )
    assert audit["sub_scores"]["asset_readiness"] == 0
    assert audit["production_readiness_score_100"] == 0.0
    assert audit["asset_status"] == "pending_asset"
    expected = round(
        (
            audit["sub_scores"]["narrative_pacing"]
            + audit["sub_scores"]["continuity_dna"]
            + audit["sub_scores"]["optical_coverage"]
        )
        / 3.0,
        1,
    )
    assert audit["overall_score_100"] == expected
    assert audit["continuum_score_100"] == expected


def test_qc_empty_cast_is_project_gap_not_repeated_scene_warning():
    audit = QCEvaluationEngine.audit_scene(
        scene=_scene(num=3, goal="Mira tests the scorched canister"),
        shots=[_shot("Hold.")],
        project=_project(),
        plant_ledger=[],
    )
    assert audit["cast_known"] is False
    assert all("no cast characters" not in i["message"].lower() for i in audit["issues"])
    # The missing-DNA points still count; only the repeated warning was noise.
    assert audit["sub_scores"]["continuity_dna"] == 45

    summary = QCEvaluationEngine.summarize_project_qc(
        project_id="p-castless",
        scenes=[_scene(num=3, goal="Mira tests the scorched canister")],
        shots_by_scene={"s3": [_shot("Hold.")]},
        characters=[],
        states_by_char={},
        project=_project(),
    )
    assert summary["cast_known"] is False
    assert summary["production_readiness_score"] == 0.0
    assert any(
        "no cast characters locked" in gap["message"].lower() and gap["affected_scenes"] == 1
        for gap in summary["top_gaps"]
    )


def test_qc_role_token_counts_as_cast_anchor_without_waiving_dna_checks():
    mira = NS(
        id="c1",
        name="Mira Vale",
        role="PROTAGONIST",
        voice_dna_profile="",
        closeup_image_url=None,
        front_image_url=None,
        three_quarter_image_url=None,
        side_image_url=None,
        expression_image_url=None,
    )
    audit = QCEvaluationEngine.audit_scene(
        scene=_scene(num=3, goal="The Protagonist tests the scorched canister"),
        shots=[_shot("Hold.")],
        characters=[mira],
        states_by_char={},
        project=_project(),
        plant_ledger=[],
    )
    assert audit["cast_known"] is True
    # 30 role-anchor + 20 cut bridge; Voice DNA/state points remain withheld.
    assert audit["sub_scores"]["continuity_dna"] == 50
    messages = [i["message"] for i in audit["issues"]]
    assert any("missing Voice DNA Profile" in m for m in messages)
    assert not any("No cast character explicitly referenced" in m for m in messages)


def test_audio_compiler_uses_role_token_for_speaker_attribution():
    mira = NS(
        id="c1",
        name="Mira Vale",
        role="PROTAGONIST",
        voice_dna_profile="",
    )
    antagonist = NS(
        id="c2",
        name="Vale Sorn",
        role="ANTAGONIST",
        voice_dna_profile="",
    )
    scene = NS(
        id="s19",
        act_number=4,
        scene_number=19,
        slugline="INT. PROJECTION BOOTH - NIGHT",
        narrative_goal="The Antagonist admits liability before the board.",
        duration_target=10.0,
    )
    shot = NS(
        id="sh19",
        shot_number=1,
        duration_seconds=5.0,
        dialogue="You signed the order twice.",
        transition_type="HARD_CUT",
        fg_bg_layers={"audio_lead_seconds": 0.0},
    )
    script = AudioScriptCompiler.compile_audio_script(
        project=NS(id="p1", title="Downstream Test"),
        scenes=[scene],
        scene_shots={scene.id: [shot]},
        characters=[mira, antagonist],
        char_states={},
        total_acts=4,
    )
    assert script["cues"][0]["speaker"] == "Vale Sorn"


# ---------------------------------------------------------------------------
# Downstream patch: per-shot WPS word caps, scene_metadata forwarding
# (SC17 Shot 2 overflow regression + Director/Continuous metadata plumbing)
# ---------------------------------------------------------------------------

SC17_LINE = "You cannot outrun the ledger. Hand over the feed before the house lights come up."


def test_max_words_for_shot_is_floor_wps_cap():
    assert max_words_for_shot(5.0) == 14
    assert max_words_for_shot(10.0) == 28
    assert max_words_for_shot(5.0, 2.8) == 14
    assert max_words_for_shot(1.0) == 2
    assert max_words_for_shot(0) >= 1


def test_clamp_shot_dialogue_caps_sc17_overflow_without_losing_first_sentence():
    clamped = clamp_shot_dialogue(SC17_LINE, 5.0)
    assert clamped == "You cannot outrun the ledger."
    assert count_spoken_words(clamped) == 5
    # Within-cap lines pass through untouched; SFX cues pass through.
    assert clamp_shot_dialogue("Hold.", 5.0) == "Hold."
    assert clamp_shot_dialogue("[SFX: room tone hold]", 5.0) == "[SFX: room tone hold]"
    assert clamp_shot_dialogue("", 5.0) is None


def test_split_dialogue_by_shot_caps_sc17_two_shot_regression():
    parts = split_dialogue_by_shot_caps(SC17_LINE, [5.0, 5.0])
    assert parts == [
        "You cannot outrun the ledger.",
        "Hand over the feed before the house lights come up.",
    ]
    assert count_spoken_words(parts[1]) == 10
    assert count_spoken_words(parts[1]) <= 14
    # Director engine exposes the same caps: with explicit durations the
    # clause-preserving packer runs; the legacy no-durations call keeps the
    # even word-split but still respects the 5s/14w per-shot cap.
    assert PolyaDirectorBlueprintEngine._split_dialogue_across_shots(SC17_LINE, 2, [5.0, 5.0]) == parts
    legacy = PolyaDirectorBlueprintEngine._split_dialogue_across_shots(SC17_LINE, 2)
    assert all(p is None or count_spoken_words(p) <= 14 for p in legacy)
    assert "You cannot outrun the ledger" in " ".join(p or "" for p in legacy)
    # Single 10s shot keeps the full line (15 <= 28).
    assert split_dialogue_by_shot_caps(SC17_LINE, [10.0]) == [SC17_LINE]


def test_split_dialogue_never_exceeds_any_shot_cap():
    long_line = (
        "Alpha bravo charlie delta echo foxtrot golf hotel india juliet kilo lima. "
        "Mike november oscar papa quebec romeo sierra tango uniform victor whiskey xray."
    )
    parts = split_dialogue_by_shot_caps(long_line, [5.0, 5.0, 5.0])
    for part in parts:
        assert part is None or count_spoken_words(part) <= 14


def test_director_linter_flags_per_shot_wps_overflow():
    contract = resolve_blueprint_contract(
        preset_id=None,
        total_scenes=20,
        db_blueprint={
            "id": "test-bp",
            "slug": "master_screenwriter_blueprint",
            "name": "Test Selected Blueprint",
            "version": "6.1.0",
            "tagline": "test",
            "content": {
                "pillars": {},
                "quality_aspects": [],
                "quality_rubric": {},
                "prompt_block": "TEST SELECTED BLUEPRINT BLOCK",
                "act_mandates": {"1": "m1", "2": "m2", "3": "m3", "4": "m4"},
            },
            "evaluation_srt_refs": [],
            "readiness_status": "siap_pakai",
            "is_active": True,
        },
    )
    scenes = [{
        "scene_number": 17,
        "duration_target": 10.0,
        "dialogue": SC17_LINE,
        "scene_metadata": {},
    }]
    base = {
        "camera_code": "#Cam 18", "lens_code": "#Lens 01", "comp_code": "#Comp 01",
        "light_code": "#Light 01", "act_code": "#Act 01", "speed_code": "#Speed 01",
        "transition_type": "HARD_CUT",
    }
    clean = {17: [
        {**base, "shot_number": 1, "duration_seconds": 5.0, "dialogue": "You cannot outrun the ledger."},
        {**base, "shot_number": 2, "duration_seconds": 5.0, "dialogue": "Hand over the feed before the house lights come up."},
    ]}
    crit, _warn = ForensicBlueprintLinter.lint_director_batch(scenes, clean, contract, 4)
    assert not any("per-shot WPS" in c for c in crit)

    overflow = {17: [
        {**base, "shot_number": 1, "duration_seconds": 5.0, "dialogue": "You cannot outrun the ledger."},
        {**base, "shot_number": 2, "duration_seconds": 5.0, "dialogue": SC17_LINE},
    ]}
    _crit, warn = ForensicBlueprintLinter.lint_director_batch(scenes, overflow, contract, 4)
    assert any(
        "Shot 2" in w and "exceed per-shot WPS cap 14w" in w for w in warn
    ), warn


def test_format_scene_metadata_for_downstream_carries_canonical_fields():
    meta = {
        "plant_phrases": ["scorched 35mm film canister left on the editing desk"],
        "payoff_targets": [{"payoff_action": "Protagonist uses the scorched canister to force the Antagonist to admit liability."}],
        "retention_mechanisms": ["zeigarnik_loop"],
    }
    text = format_scene_metadata_for_downstream(meta)
    assert "PLANTS=scorched 35mm film canister left on the editing desk" in text
    assert "PAYOFFS=Protagonist uses the scorched canister" in text
    assert "MECHANICS=zeigarnik_loop" in text
    assert format_scene_metadata_for_downstream({}) == ""
    assert format_scene_metadata_for_downstream(None) == ""


def test_continuous_beat_format_includes_scene_metadata():
    from backend.app.services.continuous_compiler import ContinuousCompiler

    meta = {
        "plant_phrases": ["scorched 35mm film canister"],
        "payoff_targets": [{"payoff_action": "force the Antagonist to admit liability"}],
        "retention_mechanisms": [],
    }
    beat = ContinuousCompiler._format_scene_beat(
        "INT. PROJECTION BOOTH - NIGHT",
        "Protagonist uses the scorched canister.",
        meta,
    )
    assert beat.startswith("INT. PROJECTION BOOTH - NIGHT: Protagonist uses the scorched canister.")
    assert "PLANTS=scorched 35mm film canister" in beat
    assert "PAYOFFS=force the Antagonist to admit liability" in beat
    assert ContinuousCompiler._parse_placement_scene("PRE_SCENE_19") == 19
    assert ContinuousCompiler._parse_placement_scene("PRE_SCENE_1") == 1
