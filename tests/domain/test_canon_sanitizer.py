"""Canon isolation tests (Master Blueprint v6.1): preset stripping,
structure reconciliation, plant bounds, PARTIAL_DRAFT accuracy, and the
non-blocking beat guardrails (repetition + duration sanity).
"""

from types import SimpleNamespace

from backend.app.api.v1.export import _export_status
from backend.app.domain.canon_sanitizer import (
    apply_canon_sanitization,
    detect_canon_drift,
    generation_audit,
    detect_repetitive_beats,
    duration_sanity_report,
    sanitize_preset_data,
    sanitize_settings_for_export,
    treatment_cast_names,
    validate_plant_bounds,
)


def _foreign_preset_data() -> dict:
    return {
        "project_defaults": {
            "aspect_ratio": "16:9",
            "target_style_code": "#Style 01",
            "settings": {
                "cinematic_techniques": ["handheld"],
                "logline": "LEGACY PROJECT logline",
                "premise": "legacy premise",
                "preview_url": "https://old.example/preview",
                "preview_seed": 42,
                "gate_signoffs": {"S01": "signed"},
                "gate_history": [{"gate": "S01"}],
                "blueprint_contract": {"name": "Legacy Contract"},
                "treatment": {"structure_type": "5_act", "total_scenes": 50},
            },
        },
        "storyboard_defaults": {"total_scenes": 50, "default_scene_duration": 10.0},
        "bible_blueprint": {
            "world_rules": {
                "props": [
                    {"name": "Signet", "owner_character": "Elowen Vane-Sojourn"},
                    {"name": "Old Banner", "owner_character": "Valen"},
                    {"name": "War Standard", "owner_character": "High General Malakor"},
                ]
            }
        },
    }


def _active_treatment() -> dict:
    return {
        "structure_type": "4_act",
        "total_scenes": 200,
        "duration_mode": "series",
        "acts": [
            {"act_number": 1, "start_scene": 1, "end_scene": 50},
            {"act_number": 2, "start_scene": 51, "end_scene": 100},
            {"act_number": 3, "start_scene": 101, "end_scene": 150},
            {"act_number": 4, "start_scene": 151, "end_scene": 200},
        ],
        "relationship_matrix": [
            {
                "pair": "Elowen Vane-Sojourn-Tyrant King Aldrich",
                "shared_want": "Elowen wants the brood alive",
            }
        ],
        "plant_and_payoff_map": [
            # Real ledger shape: payoff_scene arrives as string digits.
            {"plant": "three clicks", "payoff": "brood chorus (Sc197-200)", "payoff_scene": "198"},
        ],
    }


def _settings() -> dict:
    return {
        "logline": "ACTIVE project logline",
        "gate_signoffs": {"S01": "x", "S02": "y"},
        "treatment": _active_treatment(),
        "preset_data": _foreign_preset_data(),
    }


DB_NAMES = ["Elowen Vane-Sojourn", "Tyrant King Aldrich", "Valen", "Master Vaelorin"]


# (a) cross-project preset stripping ---------------------------------------

def test_sanitize_preset_data_strips_foreign_blocks_keeps_benign_defaults():
    cleaned, stripped = sanitize_preset_data(_foreign_preset_data())
    inner = cleaned["project_defaults"]["settings"]
    for key in (
        "gate_signoffs",
        "gate_history",
        "treatment",
        "blueprint_contract",
        "preview_url",
        "preview_seed",
        "logline",
        "premise",
    ):
        assert key not in inner, key
    assert inner["cinematic_techniques"] == ["handheld"]
    assert cleaned["project_defaults"]["aspect_ratio"] == "16:9"
    assert len(stripped) >= 8


def test_sanitize_preset_data_template_clone_keeps_everything():
    cleaned, stripped = sanitize_preset_data(_foreign_preset_data(), template_clone=True)
    assert stripped == []
    assert cleaned["project_defaults"]["settings"]["treatment"]["total_scenes"] == 50


def test_treatment_cast_registry_excludes_db_only_legacy_names():
    registry = treatment_cast_names(_active_treatment(), DB_NAMES)
    assert "Elowen Vane-Sojourn" in registry
    assert "Tyrant King Aldrich" in registry
    # Present in DB (seeded from preset) but absent from active treatment.
    assert "Valen" not in registry
    assert "Master Vaelorin" not in registry


# (b) structure_type / total_scenes reconciliation --------------------------

def test_drift_detection_flags_dual_canon():
    findings = detect_canon_drift(_settings(), _active_treatment(), DB_NAMES)
    codes = {f["code"] for f in findings}
    assert "preset_foreign_blocks" in codes
    assert "preset_treatment_mismatch" in codes
    assert "storyboard_defaults_mismatch" in codes
    assert "unmapped_prop_owners" in codes
    assert "top_level_gate_blocks" in codes
    assert any(f["severity"] == "conflict" for f in findings)


def test_export_sanitization_reconciles_and_never_mutates_stored_settings():
    settings = _settings()
    out, audit = sanitize_settings_for_export(settings, _active_treatment(), DB_NAMES)

    # Stored settings untouched (export is a view, not a migration).
    assert settings["preset_data"]["project_defaults"]["settings"]["treatment"]["total_scenes"] == 50
    assert "gate_signoffs" in settings

    # Export view: foreign preset state gone, defaults reconciled to 200.
    inner = out["preset_data"]["project_defaults"]["settings"]
    assert "treatment" not in inner
    assert "gate_signoffs" not in inner
    assert out["preset_data"]["storyboard_defaults"]["total_scenes"] == 200
    assert "gate_signoffs" not in out
    assert out["canon"] == {
        "structure_type": "4_act",
        "total_scenes": 200,
        "act_bounds": [
            {"act_number": 1, "start_scene": 1, "end_scene": 50},
            {"act_number": 2, "start_scene": 51, "end_scene": 100},
            {"act_number": 3, "start_scene": 101, "end_scene": 150},
            {"act_number": 4, "start_scene": 151, "end_scene": 200},
        ],
    }
    # Unmapped props quarantined with reasons; mapped prop kept.
    props = out["preset_data"]["bible_blueprint"]["world_rules"]["props"]
    assert [p["name"] for p in props] == ["Signet"]
    quarantined = out["preset_data"]["bible_blueprint"]["world_rules"]["_quarantined_props"]
    assert {q["prop"]["name"] for q in quarantined} == {"Old Banner", "War Standard"}
    assert audit["reconciled"]["storyboard_defaults.total_scenes"] == {"from": 50, "to": 200}
    assert "gate_signoffs" in audit["stripped_top_level_keys"]


def test_apply_sanitization_top_gates_only_when_explicitly_requested():
    settings = _settings()
    apply_canon_sanitization(settings, _active_treatment(), DB_NAMES)
    # Treatment-save hook: preset copy reconciled, top-level gates preserved.
    assert settings["preset_data"]["storyboard_defaults"]["total_scenes"] == 200
    assert "gate_signoffs" in settings
    # Explicit user sanitize: gates stripped too.
    apply_canon_sanitization(
        settings, _active_treatment(), DB_NAMES, include_top_level_gates=True
    )
    assert "gate_signoffs" not in settings
    assert settings["canon"]["total_scenes"] == 200


def test_empty_registry_skips_prop_quarantine():
    out, _ = sanitize_settings_for_export(_settings(), _active_treatment(), [])
    props = out["preset_data"]["bible_blueprint"]["world_rules"]["props"]
    assert len(props) == 3  # no registry loaded -> cannot judge owners


# (c) plant_and_payoff_map bounds -------------------------------------------

def test_plant_bounds_range_text_and_explicit_fields():
    ok = [{"plant": "a", "payoff": "climax (Sc197-200)"}]
    assert validate_plant_bounds(ok, 200) == []

    explicit = [{"plant": "b", "payoff_scene": 250}]
    violations = validate_plant_bounds(explicit, 200)
    assert len(violations) == 1
    assert violations[0]["payoff_scene"] == 250

    unparseable = [{"plant": "c", "payoff": "someday, somehow"}]
    violations = validate_plant_bounds(unparseable, 200)
    assert violations and "unparseable" in violations[0]["reason"]


# (d) PARTIAL_DRAFT accuracy -------------------------------------------------

def _fake_scenes(n: int) -> list:
    return [
        SimpleNamespace(
            scene_number=i,
            act_number=(i - 1) // 50 + 1,
            narrative_goal=(
                "three clicks reveals brood chorus" if i == 198 else f"goal {i}"
            ),
            slugline=f"INT. LOCATION {i} - DAY",
        )
        for i in range(1, n + 1)
    ]


def _treatment_with_beats(total: int) -> dict:
    t = _active_treatment()
    t["total_scenes"] = total
    t["scene_beat_sheet"] = [
        {"scene_number": i, "act_number": (i - 1) // 50 + 1, "narrative_goal": f"beat {i}"}
        for i in range(1, total + 1)
    ]
    return t


def test_export_status_partial_when_scenes_missing():
    status = _export_status(_treatment_with_beats(200), _fake_scenes(133))
    assert status["completeness_status"] == "PARTIAL_DRAFT"
    assert status["certified"] is False
    assert status["status"] == "DRAFT_UNVERIFIED"


def test_export_status_complete_coverage_but_never_certified_without_judge():
    status = _export_status(_treatment_with_beats(200), _fake_scenes(200))
    assert status["completeness_status"] == "COMPLETE"
    # No independent judge evaluation -> certification stays blocked.
    assert status["judge_status"] == "not_evaluated"
    assert status["certified"] is False


# Beat guardrails ------------------------------------------------------------

def test_repetitive_beats_flagged_across_acts():
    beats = [
        {"scene_number": 3, "act_number": 1,
         "narrative_goal": "Elowen refuses the oath and tests Umbra touch on the shell"},
        {"scene_number": 40, "act_number": 1,
         "narrative_goal": "Elowen refuses the oath and tests Umbra touch on the shell"},
        {"scene_number": 120, "act_number": 3,
         "narrative_goal": "Elowen refuses the oath and tests Umbra touch on the shell"},
        {"scene_number": 150, "act_number": 3,
         "narrative_goal": "Kaelo sails the black lagoon at dawn chasing ember light"},
    ]
    report = detect_repetitive_beats(beats)
    pairs = {(p["scene_a"], p["scene_b"]): p for p in report["pairs"]}
    assert (3, 40) in pairs
    assert pairs[(3, 120)]["cross_act"] is True
    assert all(150 not in (s_a, s_b) for (s_a, s_b) in pairs)


def test_drift_flags_unmapped_db_characters():
    findings = detect_canon_drift(_settings(), _active_treatment(), DB_NAMES)
    hits = [f for f in findings if f["code"] == "unmapped_db_characters"]
    assert hits and hits[0]["severity"] == "conflict"
    assert "Valen" in hits[0]["detail"]
    assert "Master Vaelorin" in hits[0]["detail"]
    assert "Elowen Vane-Sojourn" not in hits[0]["detail"]


def test_sanitize_preset_data_deep_copy_never_aliases_source():
    # save-as-preset copies the source project's live settings dict into
    # preset_data; sanitizing must not mutate/alias that source.
    source_settings = {
        "treatment": {"structure_type": "5_act", "total_scenes": 50},
        "gate_signoffs": {"S01": "signed"},
        "blueprint_contract": {"name": "Origin"},
        "cinematic_techniques": ["handheld"],
    }
    preset_data = {
        "project_defaults": {"settings": source_settings},
        "storyboard_defaults": {"total_scenes": 50},
    }
    cleaned, stripped = sanitize_preset_data(preset_data)
    assert "treatment" in source_settings  # source untouched
    inner = cleaned["project_defaults"]["settings"]
    assert inner is not source_settings
    assert "treatment" not in inner and "gate_signoffs" not in inner
    assert "blueprint_contract" not in inner
    assert inner["cinematic_techniques"] == ["handheld"]
    assert len(stripped) == 3


def test_generation_audit_combines_all_guardrails():
    treatment = _active_treatment()
    treatment["plant_and_payoff_map"] = [
        {"plant": "late payoff", "payoff_scene": 250},
    ]
    treatment["scene_beat_sheet"] = [
        {"scene_number": 3, "act_number": 1,
         "narrative_goal": "Elowen refuses the oath and tests Umbra touch on the shell",
         "decision_or_reversal": "she refuses the oath again"},
        {"scene_number": 120, "act_number": 3,
         "narrative_goal": "Elowen refuses the oath and tests Umbra touch on the shell",
         "decision_or_reversal": "she refuses the oath again"},
    ]
    scenes = [{"scene_number": 1, "act_number": 1, "duration_target": 10.0}] * 5
    audit = generation_audit(_settings(), treatment, scenes, DB_NAMES)
    assert audit["canon"]["total_scenes"] == 200
    assert audit["plant_violations"] and audit["plant_violations"][0]["payoff_scene"] == 250
    assert audit["repetitive_beats"]["pairs"]
    cross = [p for p in audit["repetitive_beats"]["pairs"] if p["cross_act"]]
    assert cross
    assert any(
        f["code"] == "preset_foreign_blocks" for f in audit["canon_drift"]
    )
    assert audit["duration"]["total_minutes"] == 0.8


def test_duration_sanity_feature_and_series_warnings():
    scenes = [{"duration_target": 10.0}] * 10  # 100s total
    feature = duration_sanity_report(scenes, {"duration_mode": "feature"})
    assert feature["total_minutes"] == 1.7
    assert feature["warnings"]

    series = duration_sanity_report(scenes, {"duration_mode": "series"})
    assert series["warnings"]

    storyboard = duration_sanity_report(scenes, {"duration_mode": "storyboard"})
    assert storyboard["warnings"] == []

