"""Phase 0-2 execution-system tests (Screenwriter v6.1 root-cause remediation).

Covers Q1-Q6 decisions: drama-derived sizing, <10s content durations,
causal-chain strictness on boundary beats with sampled routine audits,
always-on plant registry, render-what-you-store, fail-open closures,
premise<->cast subject reconciliation, and production-readiness gating.
"""

import pytest

from backend.app.domain.blueprint_presets import (
    derive_drama_scene_count,
    drama_act_ratios,
    reconcile_premise_cast,
)
from backend.app.domain.dramatic_integrity import (
    build_continuity_ledger,
    evaluate_screenplay_completeness,
    render_continuity_ledger,
)
from backend.app.domain.qc import QCEvaluationEngine
from backend.app.domain.scene_beat_sheet import (
    SceneBeat,
    causal_chain_audit,
    normalize_dilemma_text,
    normalize_plant_phrases,
    render_beats_for_chunk,
    repair_beat_emotional_equality,
    validate_causal_chain,
)
from backend.app.domain.screenplay_evaluation import (
    guaranteed_scene_numbers,
    production_readiness,
)
from backend.app.domain.screenwriter import (
    CharacterData,
    CharacterStateData,
    _build_ledger_prompt_block,
    derive_scene_duration_seconds,
    validate_psychology_cards,
)


def _beat(n, act=1, **kw):
    base = {
        "scene_number": n,
        "act_number": act,
        "narrative_goal": f"Hero acts {n}",
        "dramatic_objective": f"Change {n}",
        "character_objective": f"Hero wants {n}",
        "conflict": f"Force {n}",
        "obstacle": f"Barrier {n}",
        "emotional_state_before": "Calm",
        "emotional_state_after": "Tense",
        "information_revealed": f"Reveal {n}",
        "decision_or_reversal": f"Decision {n}",
        "continuity_requirements": [f"Carry state {n}"],
    }
    base.update(kw)
    return SceneBeat(**base)


def _states():
    return [
        CharacterStateData(state_number=i, state_label=f"S{i}", wardrobe="w")
        for i in range(1, 6)
    ]


# --- Q1 sizing ---------------------------------------------------------------

def test_drama_scene_count_deterministic_and_bounded():
    a = derive_drama_scene_count("A courier journeys home", "Drama", "4_act")
    b = derive_drama_scene_count("A courier journeys home", "Drama", "4_act")
    assert a == b
    assert 32 <= a <= 120
    epic = derive_drama_scene_count(
        "A kingdom war epic: rival families, prophecy, betrayal, a quest across generations",
        "Epic Fantasy", "4_act",
    )
    assert epic > a
    assert derive_drama_scene_count("x", "Drama", "4_act", requested_max=40) <= 40


def test_drama_ratios_float_act2_load():
    ratios = drama_act_ratios(4)
    assert abs(sum(ratios) - 1.0) < 1e-9
    assert ratios[1] > ratios[0] > ratios[3]


# --- Q6 reconciliation --------------------------------------------------------

def test_reconcile_blocks_missing_subject_protagonist():
    report = reconcile_premise_cast(
        "Kaelen journeys to Dawn Peak while Seraphine plots betrayal",
        ["Balthazar", "Maren"],
        {"Maren": "Loyal to Jareth, she guides the party"},
    )
    assert report["premise_protagonist"] == "Kaelen"
    assert report["requires_human_review"] is True
    assert "Jareth" in report["ghost_names"]


def test_reconcile_title_words_do_not_block():
    report = reconcile_premise_cast(
        "Bloop and Clack Comedy Episode 1", ["Hero", "Sidekick"], {}
    )
    assert report["requires_human_review"] is False
    ok = reconcile_premise_cast("Kaelen journeys home", ["Kaelen"], {"Kaelen": "x"})
    assert ok["requires_human_review"] is False


# --- SceneBeat v2 + causal chain (Q4) -----------------------------------------

def test_v2_fields_derived_when_omitted_explicit_empty_kept():
    beat = _beat(2)
    assert beat.previous_condition == "Calm"
    assert beat.new_condition == "Tense"
    assert beat.causal_parent_scene == 1
    explicit = _beat(1, dilemma_chosen="", price_paid="")
    assert explicit.dilemma_chosen == ""
    errors = validate_causal_chain([explicit], act_bounds=[(1, 1)])
    assert any("dilemma_chosen" in e for e in errors)
    assert any("price_paid" in e for e in errors)


def test_causal_audit_sampled_routine_and_coverage():
    beats = [_beat(n, act=1 if n <= 5 else 2) for n in range(1, 11)]
    audit = causal_chain_audit(beats, act_bounds=[(1, 5), (6, 10)])
    assert audit["valid"] is True
    assert audit["strict_beats"]  # act boundaries present
    assert audit["sampled_audit"]["checked"] >= 1
    # Omitted v2 fields derive but report zero explicit coverage (honest).
    assert audit["explicit_field_coverage"]["dilemma_chosen"] == 0.0


def test_render_beats_includes_stored_fields():
    beat = _beat(3, dilemma_options=["Hold and pay", "Yield and lose"], dilemma_chosen="Hold and pay")
    rendered = render_beats_for_chunk([beat])
    assert "character_want:" in rendered
    assert "continuity:" in rendered
    assert "dilemma_chosen: Hold and pay" in rendered
    assert "condition:" in rendered


# --- Dilemma membership: normalization + deterministic snap (Fix Item 1) ----

_DILEMMA_OPTS = [
    "Hold course and pay the escalating cost",
    "Change course and surrender the objective",
]


def test_dilemma_normalize_strips_case_punct_articles():
    assert normalize_dilemma_text("  “The  TRUST, Kaelen!” ") == "trust kaelen"
    assert normalize_dilemma_text("A  cost   paid") == "cost paid"


def test_dilemma_exact_and_prefix24_pass_without_mutation():
    exact = _beat(1, dilemma_options=_DILEMMA_OPTS, dilemma_chosen=_DILEMMA_OPTS[0])
    repairs: list[dict] = []
    errors = validate_causal_chain([exact], act_bounds=[(1, 1)], repairs=repairs)
    assert not any("dilemma" in e for e in errors)
    assert exact.dilemma_chosen == _DILEMMA_OPTS[0]
    assert repairs == []

    prefixed = _beat(
        1, dilemma_options=_DILEMMA_OPTS, dilemma_chosen=_DILEMMA_OPTS[0] + " tonight"
    )
    repairs = []
    errors = validate_causal_chain([prefixed], act_bounds=[(1, 1)], repairs=repairs)
    assert not any("dilemma" in e for e in errors)
    assert prefixed.dilemma_chosen == _DILEMMA_OPTS[0] + " tonight"
    assert repairs == []


def test_dilemma_normalized_equal_passes_without_mutation():
    chosen = "“Hold course and pay the escalating cost.”"
    beat = _beat(1, dilemma_options=_DILEMMA_OPTS, dilemma_chosen=chosen)
    repairs: list[dict] = []
    errors = validate_causal_chain([beat], act_bounds=[(1, 1)], repairs=repairs)
    assert not any("dilemma" in e for e in errors)
    assert beat.dilemma_chosen == chosen
    assert repairs == []


def test_dilemma_derived_chosen_snaps_to_best_option():
    beat = _beat(
        1,
        decision_or_reversal="Kaelen earns her trust beside the sealed map",
        dilemma_options=["Trust Kaelen with the map", "Hide the map and flee"],
    )
    # Omitted dilemma_chosen derives from decision_or_reversal.
    assert "dilemma_chosen" in beat._derived_v2_fields
    repairs: list[dict] = []
    errors = validate_causal_chain([beat], act_bounds=[(1, 1)], repairs=repairs)
    assert not any("dilemma" in e for e in errors)
    assert beat.dilemma_chosen == "Trust Kaelen with the map"
    assert repairs == [{
        "scene_number": 1,
        "original": "Kaelen earns her trust beside the sealed map",
        "snapped": "Trust Kaelen with the map",
        "reason": "derived_fallback",
    }]


def test_dilemma_paraphrase_snaps_to_closest_option():
    beat = _beat(
        1,
        dilemma_options=["Trust Kaelen and reveal the map", "Burn the map and flee"],
        dilemma_chosen="She chooses to trust Kaelen with the secret map",
    )
    repairs: list[dict] = []
    errors = validate_causal_chain([beat], act_bounds=[(1, 1)], repairs=repairs)
    assert not any("dilemma" in e for e in errors)
    assert beat.dilemma_chosen == "Trust Kaelen and reveal the map"
    assert repairs[0]["reason"] == "paraphrase_snap"
    assert repairs[0]["original"] == "She chooses to trust Kaelen with the secret map"


def test_dilemma_zero_overlap_falls_back_to_first_option():
    beat = _beat(
        1,
        dilemma_options=["Hold course and pay", "Change course now"],
        dilemma_chosen="Completely unrelated zebra escapes the zoo",
    )
    repairs: list[dict] = []
    errors = validate_causal_chain([beat], act_bounds=[(1, 1)], repairs=repairs)
    assert not any("dilemma" in e for e in errors)
    assert beat.dilemma_chosen == "Hold course and pay"
    assert repairs[0]["reason"] == "paraphrase_snap"


def test_dilemma_empty_options_and_chosen_still_fails():
    beat = _beat(1, dilemma_options=[], dilemma_chosen="")
    repairs: list[dict] = []
    errors = validate_causal_chain([beat], act_bounds=[(1, 1)], repairs=repairs)
    assert any("dilemma_chosen" in e for e in errors)
    assert repairs == []


def test_dilemma_routine_beat_is_not_snapped():
    routine = _beat(
        2,
        dilemma_options=["Trust Kaelen and reveal the map", "Burn the map and flee"],
        dilemma_chosen="Totally different wording here",
    )
    beats = [_beat(1), routine, _beat(3)]
    repairs: list[dict] = []
    validate_causal_chain(beats, act_bounds=[(1, 3)], repairs=repairs)
    assert routine.dilemma_chosen == "Totally different wording here"
    assert repairs == []


def test_causal_audit_repairs_paraphrase_instead_of_invalid():
    # Regression: repairable membership mismatch must not abort treatment
    # (generate_master_treatment raises only on strict_errors).
    beat = _beat(
        1,
        dilemma_options=["Trust Kaelen and reveal the map", "Burn the map and flee"],
        dilemma_chosen="She chooses to trust Kaelen with the secret map",
    )
    audit = causal_chain_audit([beat], act_bounds=[(1, 1)])
    assert audit["valid"] is True
    assert audit["strict_errors"] == []
    assert audit["dilemma_repairs"][0]["reason"] == "paraphrase_snap"
    assert beat.dilemma_chosen == "Trust Kaelen and reveal the map"


def test_repair_beat_emotional_equality_only_when_equal():
    beat = _beat(1, emotional_state_before="Tense", emotional_state_after="Tense")
    assert repair_beat_emotional_equality(beat) is True
    assert beat.emotional_state_after != beat.emotional_state_before
    # Already distinct: untouched.
    ok = _beat(1, emotional_state_before="Calm", emotional_state_after="Tense")
    assert repair_beat_emotional_equality(ok) is False
    assert ok.emotional_state_after == "Tense"
    # Empty states are not repaired into fabricated progression.
    empty = _beat(1, emotional_state_before="", emotional_state_after="")
    assert repair_beat_emotional_equality(empty) is False


def test_beat_fill_windows_chunking():
    from backend.app.domain.screenwriter import beat_fill_windows

    assert beat_fill_windows([(1, 50), (51, 100)]) == [
        (1, 1, 25), (1, 26, 50), (2, 51, 75), (2, 76, 100),
    ]
    w450 = beat_fill_windows([(1, 112), (113, 225), (226, 338), (339, 450)])
    assert all(e - s + 1 <= 25 for _, s, e in w450)
    assert w450[0] == (1, 1, 25) and w450[-1] == (4, 439, 450)
    covered = [s for _, s, e in w450 for s in range(s, e + 1)]
    assert covered == list(range(1, 451))
    assert beat_fill_windows([(1, 10)]) == [(1, 1, 10)]


# --- Phase 0 registry + ledger -----------------------------------------------

def test_ledger_prompt_block_registry_always_on():
    block = _build_ledger_prompt_block(
        ledger=[{"plant": "brass key anchor motif", "payoff": "turns key", "payoff_scene": 40}],
        act_number=1, chunk_start=1, chunk_end=5, num_acts=4,
    )
    assert "REGISTRY" in block
    assert "brass key anchor motif" in block
    assert "MANDATORY PAYOFF EXECUTION" not in block


def test_normalize_plant_phrases_collapses_variants():
    canon, variants = normalize_plant_phrases(
        ["the brass key anchor", "unrelated pebble"],
        [{"plant": "brass key anchor motif"}],
    )
    assert "brass key anchor motif" in canon
    assert variants["the brass key anchor"] == "brass key anchor motif"


def test_continuity_ledger_renders_registry_and_emotion():
    treatment = {"plant_and_payoff_map": [
        {"plant": "brass key anchor motif", "payoff": "turns the key to open", "payoff_scene": 9},
    ]}
    scenes = [{"scene_number": 1, "slugline": "INT. X - DAY", "speaking_character": "Hero",
               "narrative_goal": "Hero finds brass key anchor motif"}]
    ledger = build_continuity_ledger(scenes, treatment=treatment, beats=[_beat(1)])
    assert ledger["plant_registry"][0]["status"] == "planted"
    rendered = render_continuity_ledger(ledger)
    assert "Plant registry" in rendered
    assert "Emotional state after recent scenes" in rendered


def test_completeness_missing_beats_blocks_when_supplied():
    treatment = {"total_scenes": 2, "acts": [{"act_number": 1, "start_scene": 1, "end_scene": 2}]}
    scenes = [{"scene_number": 1, "act_number": 1}, {"scene_number": 2, "act_number": 1}]
    result = evaluate_screenplay_completeness(treatment, scenes, beats=[_beat(1)])
    assert result["complete"] is False
    assert result["missing_beats"] == [2]
    legacy = evaluate_screenplay_completeness(treatment, scenes, beats=None)
    assert legacy["complete"] is True  # legacy no-beats contract preserved


# --- Q1 durations --------------------------------------------------------------

def test_scene_duration_derived_under_10s():
    short = derive_scene_duration_seconds(dialogue_lines=[{"speaker": "A", "line": "Run."}])
    long = derive_scene_duration_seconds(
        dialogue_lines=[{"speaker": "A", "line": "word " * 24}, {"speaker": "B", "line": "word " * 20}],
        action_lines=["a", "b", "c"],
    )
    assert 6.0 <= short < 10.0
    assert short < long < 10.0
    # Legacy flat modes normalize to dynamic: content-sized, still <10s.
    legacy = derive_scene_duration_seconds(
        dialogue_lines=[{"speaker": "A", "line": "word " * 30}], duration_mode="flat_5s"
    )
    assert 6.0 <= legacy < 10.0
    # LLM-provided boundary/overflow cases: valid <10s preserved, >=10s and
    # missing/invalid clamp strictly under 10s.
    assert derive_scene_duration_seconds(llm_duration_seconds=7) == 7.0
    assert derive_scene_duration_seconds(llm_duration_seconds=9) == 9.0
    assert derive_scene_duration_seconds(llm_duration_seconds=10) == 9.0
    assert derive_scene_duration_seconds(llm_duration_seconds=15) == 9.0
    assert derive_scene_duration_seconds(llm_duration_seconds="bad") < 10.0
    assert derive_scene_duration_seconds(llm_duration_seconds=None) < 10.0


# --- Q5 judge packet + readiness (Q3) ------------------------------------------

def test_guaranteed_scenes_cover_climax_and_payoffs_at_scale():
    treatment = {
        "acts": [{"act_number": i + 1, "start_scene": i * 50 + 1, "end_scene": (i + 1) * 50} for i in range(4)],
        "plant_and_payoff_map": [{"plant": "x y z", "payoff": "pays", "payoff_scene": 185}],
    }
    scenes = [{"scene_number": n, "act_number": (n - 1) // 50 + 1} for n in range(1, 201)]
    keep = guaranteed_scene_numbers(treatment, scenes)
    assert {1, 100, 150, 185, 200} <= keep


def test_production_readiness_requires_calibration():
    report = {
        "status": "evaluated",
        "effective_score": 95,
        "completeness": {"status": "COMPLETE"},
        "integrity": {"critical_violations": []},
        "packet_coverage": {"all_acts_represented": True},
    }
    assert production_readiness(report, calibrated=False)["production_ready"] is False
    assert production_readiness(report, calibrated=True)["production_ready"] is True
    weak = {**report, "effective_score": 52}
    assert production_readiness(weak, calibrated=True)["production_ready"] is False


# --- QC fail-open closure -------------------------------------------------------

def test_qc_missing_metrics_unscored_and_block_pass():
    result = QCEvaluationEngine.evaluate(face_similarity=0.95)
    assert result["passed"] is False
    assert "clip_score" in result["unavailable_metrics"]
    full = QCEvaluationEngine.evaluate(
        face_similarity=0.86, clip_score=0.82, aesthetic_score=8.1,
        temporal_jitter=0.08, audio_snr_db=33.0,
    )
    assert full["passed"] is True


# --- Psychology cards ------------------------------------------------------------

def test_psychology_card_and_distinctness_audit():
    hero = CharacterData(
        name="Kaelen", role="PROTAGONIST", base_visual_prompt="x", states=_states(),
        want="Reach Dawn Peak", need="Trust others", misbelief="I must carry everything alone",
        wound_origin="Abandoned at the pass", fear="Needing help",
        mask_vs_private_truth="Calm mask / terrified private truth",
        breaking_point="Forced to choose between Peak and crew", cost_if_refuses="Loses crew",
    )
    card = hero.psychology_card()
    assert card["misbelief"].startswith("I must")
    audit = validate_psychology_cards([hero])
    assert audit["complete_characters"] == 1
    dupe = CharacterData(
        name="Other", role="ANTAGONIST", base_visual_prompt="x", states=_states(),
        want="w", need="n", misbelief="I must carry everything alone",
        wound_origin="w", fear="f", mask_vs_private_truth="m",
        breaking_point="b", cost_if_refuses="c",
    )
    assert validate_psychology_cards([hero, dupe])["collisions"]


@pytest.mark.parametrize("mode", ["flat_10s", "dynamic", "unknown"])
def test_duration_never_flat_10_on_generation_path(mode):
    values = {
        derive_scene_duration_seconds(
            dialogue_lines=[{"speaker": "A", "line": "word " * n}], duration_mode=mode
        )
        for n in (2, 10, 24)
    }
    assert all(v < 10.0 for v in values)
    assert len(values) > 1  # content-sized, not a constant
