"""Unit tests for generate-act ledger lock + anti-repetition prompt injection.

Covers: active ledger extraction (treatment/contract), canonical plant phrase
verbatim in the Act prompt, mandatory literal payoff execution in the target
window, final-act carry requirement, anti-repetition block from prior acts,
deterministic post-generation guard, and trailing-label scrubbing.
"""
from backend.app.domain.master_screenwriter_blueprint import clean_narrative_goal
from backend.app.domain.screenwriter import (
    _apply_deterministic_anti_repetition,
    _build_anti_repetition_block,
    _build_ledger_prompt_block,
    _extract_active_ledger,
)

LEDGER = [
    {
        "plant": "A scorched 35mm film canister left on the editing desk in the cold open.",
        "payoff": "Used as physical leverage to force the antagonist to admit liability during the climactic projection room confrontation.",
        "payoff_scene": 19,
    }
]


def test_extract_ledger_prefers_contract_then_treatment():
    class _Cfg:
        plant_and_payoff_map = LEDGER

    class _Contract:
        screenwriter_config = _Cfg()

    entries = _extract_active_ledger({"plant_and_payoff_map": []}, _Contract())
    assert entries and entries[0]["payoff_scene"] == 19
    entries2 = _extract_active_ledger({"plant_and_payoff_map": LEDGER}, None)
    assert entries2 and "canister" in entries2[0]["plant"]
    assert _extract_active_ledger({}, None) == []


def test_ledger_block_locks_canonical_phrase_and_window():
    block = _build_ledger_prompt_block(ledger=LEDGER, act_number=4, chunk_start=17, chunk_end=20, num_acts=4)
    assert "ACTIVE PLANT-AND-PAYOFF LEDGER" in block
    assert "scorched 35mm film canister" in block
    assert "Scenes 18-20" in block
    assert "MANDATORY PAYOFF EXECUTION" in block
    assert "symbolic echo" in block.lower() or "does NOT satisfy" in block


def test_ledger_block_final_act_carry_without_window_overlap():
    block = _build_ledger_prompt_block(ledger=LEDGER, act_number=4, chunk_start=17, chunk_end=17, num_acts=4)
    assert "scorched 35mm film canister" in block
    assert "final act" in block.lower()


def test_ledger_block_registry_visible_for_early_act_without_overlap():
    # Phase 0 (user decision): the plant registry is ALWAYS on so early
    # chunks establish canonical phrases instead of window-gated silence;
    # mandatory payoff execution stays window-only.
    block = _build_ledger_prompt_block(ledger=LEDGER, act_number=1, chunk_start=1, chunk_end=5, num_acts=4)
    assert "REGISTRY" in block
    assert "scorched 35mm film canister" in block
    assert "MANDATORY PAYOFF EXECUTION" not in block


def test_anti_repetition_block_forbids_recent_mechanic_and_stacked_location():
    block = _build_anti_repetition_block(
        prior_mechanics={10: ["pattern_interrupt"], 11: ["oath_cost"]},
        prior_locations={7: "LOADING DOCK", 10: "LOADING DOCK", 12: "LOADING DOCK"},
        chunk_start=13,
    )
    assert "FORBIDDEN: pattern_interrupt" in block
    assert "STACKED LOCATION: LOADING DOCK" in block


def test_anti_repetition_block_silent_when_clean():
    block = _build_anti_repetition_block(
        prior_mechanics={1: ["pattern_interrupt"], 9: ["oath_cost"]},
        prior_locations={3: "PROJECTION BOOTH"},
        chunk_start=13,
    )
    assert block == ""


def test_deterministic_guard_drops_near_repeat_keeps_first():
    scenes = [
        {"scene_number": 9, "scene_metadata": {"retention_mechanisms": ["pattern_interrupt"], "mechanic_labels": ["pattern_interrupt"]}},
        {"scene_number": 10, "scene_metadata": {"retention_mechanisms": ["oath_cost"], "mechanic_labels": ["oath_cost"]}},
        {"scene_number": 12, "scene_metadata": {"retention_mechanisms": ["pattern_interrupt"], "mechanic_labels": ["pattern_interrupt"]}},
        {"scene_number": 16, "scene_metadata": {"retention_mechanisms": ["pattern_interrupt"], "mechanic_labels": ["pattern_interrupt"]}},
    ]
    out = _apply_deterministic_anti_repetition(scenes)
    assert out[0]["scene_metadata"]["retention_mechanisms"] == ["pattern_interrupt"]
    assert out[2]["scene_metadata"]["retention_mechanisms"] == []
    assert out[3]["scene_metadata"]["retention_mechanisms"] == ["pattern_interrupt"]


def test_trailing_label_tail_scrubbed_without_dangling_fragment():
    clean, labels = clean_narrative_goal(
        "Protagonist faces the Antagonist across the crowded screening hall as the "
        "unredacted master print projects onto the silver screen, triggering the final suspense choice"
    )
    assert "final_suspense" in labels
    assert "final suspense" not in clean.lower()
    assert not clean.lower().endswith("triggering the")
    assert "silver screen" in clean.lower()
