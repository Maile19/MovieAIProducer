"""Master Screenwriter Blueprint (STEP 2) preset registry.
Single canonical blueprint owns dramaturgy; legacy five presets + heuristics stay removed (STEP 1)."""

from __future__ import annotations

from typing import Any, Literal

from pydantic import BaseModel, Field, field_validator, model_validator

from backend.app.domain.catalog import (
    ACTING_MATRIX,
    CAMERA_MATRIX,
    COMPOSITION_MATRIX,
    LENS_MATRIX,
    LIGHTING_MATRIX,
    SPEED_MATRIX,
    STYLE_CATALOG,
    validate_matrix_code,
)

PresetIdType = str  # STEP 2: only MASTER_BLUEPRINT_ID is canonical; legacy IDs resolve to it.

from backend.app.domain.master_screenwriter_blueprint import (  # noqa: E402
    ACT_MANDATES,
    COLD_OPEN_SEPARATION_RULE,
    MASTER_BLUEPRINT_ID,
    MASTER_BLUEPRINT_NAME,
    MASTER_BLUEPRINT_SLUG,
    MASTER_BLUEPRINT_TAGLINE,
    MASTER_BLUEPRINT_VERSION,
    build_retention_skeleton,
)

ColdOpenModeType = Literal[
    "in_media_res_30s",
    "thesis_object_prologue",
    "pastoral_menace_hook",
    "slapstick_teaser_30s",
    "sensory_ma_anchor",
    "extended_spectacle_180s",
]

TransitionType = Literal["J_CUT", "L_CUT", "HARD_CUT", "MATCH_CUT"]

HookType = Literal[
    "zeigarnik_loop",
    "pattern_interrupt",
    "subtext_reversal",
    "surveillance_reframe",
    "oath_cost",
    "comic_rule_of_three",
    "ma_rupture",
    "final_suspense",
    "zero_outro_cut",
]

_ALL_STYLE_CODES = [s["code"] for s in STYLE_CATALOG]
_ALL_CAM_CODES = [c["code"] for c in CAMERA_MATRIX]
_ALL_LENS_CODES = [l["code"] for l in LENS_MATRIX]
_ALL_COMP_CODES = [c["code"] for c in COMPOSITION_MATRIX]
_ALL_LIGHT_CODES = [l["code"] for l in LIGHTING_MATRIX]
_ALL_ACT_CODES = [a["code"] for a in ACTING_MATRIX]
_ALL_SPEED_CODES = [s["code"] for s in SPEED_MATRIX]


def compute_scaled_act_bounds(total_scenes: int, ratios: list[float]) -> list[tuple[int, int]]:
    """Partition `total_scenes` across N acts with zero gaps, zero overlaps, and exact sum."""
    safe_total = max(len(ratios), int(total_scenes or 50))
    num_acts = len(ratios)
    norm_sum = sum(ratios) or 1.0
    norm_ratios = [r / norm_sum for r in ratios]

    bounds: list[tuple[int, int]] = []
    cum = 0.0
    prev_end = 0
    for idx, r in enumerate(norm_ratios):
        cum += r
        if idx == num_acts - 1:
            end = safe_total
        else:
            end = max(prev_end + 1, int(round(safe_total * cum)))
            remaining_acts = num_acts - 1 - idx
            if end > safe_total - remaining_acts:
                end = safe_total - remaining_acts
        bounds.append((prev_end + 1, end))
        prev_end = end
    return bounds


class FreytagActDistributionItem(BaseModel):
    act_number: int = Field(ge=1, le=5)
    stage_name: str
    ratio: float = Field(gt=0.0, lt=1.0)
    start_scene: int = Field(ge=1)
    end_scene: int = Field(ge=1)
    scene_count: int = Field(ge=1)
    target_scene_duration_sec: float = Field(default=10.0)
    dramatic_mandate: str

    @field_validator("target_scene_duration_sec")
    @classmethod
    def _validate_dur(cls, val: float) -> float:
        # STEP 1 wipe: legacy 5.0/10.0 lock removed; any positive duration is valid.
        v = float(val)
        if v <= 0:
            raise ValueError("target_scene_duration_sec must be positive")
        return v


class ColdOpenConfig(BaseModel):
    mode: ColdOpenModeType
    enabled: bool = True
    scene_range: tuple[int, int] = (1, 3)
    duration_seconds: float = Field(default=30.0, ge=10.0, le=240.0)
    separation_rule: str = Field(
        default=(
            "Cold Open MUST withhold core dramatic climax/conflict resolution and focus "
            "strictly on visual hook, world immersion, or thematic anomaly."
        )
    )

    @model_validator(mode="after")
    def _validate_range(self) -> "ColdOpenConfig":
        start, end = self.scene_range
        if start < 1 or end < start:
            raise ValueError(f"Invalid cold_open.scene_range {self.scene_range}")
        return self


class DialogueCalibrationConfig(BaseModel):
    spoken_dialogue_allowed: bool = True
    wps_min: float = Field(default=1.8, ge=0.0, le=3.5)
    wps_max: float = Field(default=2.5, ge=0.0, le=3.5)
    subtext_ratio: float = Field(default=0.70, ge=0.0, le=1.0)
    visual_to_dialogue_ratio: str = "65:35"
    max_words_by_duration: dict[str, int] = Field(
        default_factory=lambda: {"5s": 14, "10s": 28}
    )
    directives: list[str] = Field(default_factory=list)

    @model_validator(mode="after")
    def _check_wps(self) -> "DialogueCalibrationConfig":
        if self.wps_max < self.wps_min:
            raise ValueError("wps_max must be >= wps_min")
        if not self.spoken_dialogue_allowed:
            self.wps_min = 0.0
            self.wps_max = 0.0
            self.max_words_by_duration = {"5s": 0, "10s": 0}
        return self


class RAGCraftFilters(BaseModel):
    required_rule_codes: list[str] = Field(default_factory=list)
    avoid_anti_patterns: list[str] = Field(default_factory=list)


class ScreenwriterConfig(BaseModel):
    structure_type: str = "4_act"
    total_scenes: int = Field(default=50, ge=1, le=500)
    freytag_act_distribution: list[FreytagActDistributionItem] = Field(min_length=3, max_length=5)
    cold_open: ColdOpenConfig
    dialogue_calibration: DialogueCalibrationConfig
    rag_craft_filters: RAGCraftFilters = Field(default_factory=RAGCraftFilters)
    # STEP 2 — Master Screenwriter Blueprint pipeline fields (additive, backward-compatible)
    blueprint_id: str = MASTER_BLUEPRINT_ID
    blueprint_version: str = MASTER_BLUEPRINT_VERSION
    theme_statement: str = ""
    want_vs_need: str = ""
    plant_and_payoff_map: list[dict[str, Any]] = Field(default_factory=list)
    fair_play_twist_plan: str = ""
    micro_fluctuation_plan: str = ""
    quality_aspects: list[str] = Field(default_factory=list)


class RetentionBlock(BaseModel):
    block_id: str
    order_index: int = Field(ge=0)
    act_number: int = Field(ge=1, le=5)
    scene_anchor: int = Field(ge=1, le=500)
    scene_span: tuple[int, int] | None = None
    mechanic: str
    hook_type: HookType
    enabled: bool = True
    locked: bool = False


class TransitionRulesConfig(BaseModel):
    primary_transition: TransitionType
    secondary_transition: TransitionType
    j_cut_offset_sec: float = Field(default=-1.2, ge=-5.0, le=0.0)
    l_cut_offset_sec: float = Field(default=1.5, ge=0.0, le=5.0)
    match_cut_policy: str
    dialogue_carry_over: bool = True
    recurring_motif_mandate: str


class ShotSplitPolicy(BaseModel):
    auto_split_shots: bool = True
    shots_per_scene_by_act: dict[str, int] = Field(
        default_factory=lambda: {"1": 2, "2": 2, "3": 2, "4": 2, "5": 2}
    )
    shot_duration_min_sec: float = Field(default=3.0, ge=1.0, le=10.0)
    shot_duration_max_sec: float = Field(default=5.0, ge=1.0, le=10.0)


class DirectorMatrixDefaults(BaseModel):
    default_style_code: str
    allowed_styles: list[str]
    allowed_cams: list[str]
    forbidden_cams: list[str] = Field(default_factory=list)
    allowed_lenses: list[str]
    allowed_comps: list[str]
    allowed_lights: list[str]
    allowed_acts: list[str]
    speed_progression_by_act: dict[str, list[str]]
    shot_split_policy: ShotSplitPolicy

    @field_validator("default_style_code")
    @classmethod
    def _val_style(cls, v: str) -> str:
        return validate_matrix_code("style", v) or "#Style 01"

    @field_validator("allowed_styles")
    @classmethod
    def _val_styles(cls, vals: list[str]) -> list[str]:
        return [validate_matrix_code("style", v) or v for v in vals]

    @field_validator("allowed_cams", "forbidden_cams")
    @classmethod
    def _val_cams(cls, vals: list[str]) -> list[str]:
        return [validate_matrix_code("cam", v) or v for v in vals]

    @field_validator("allowed_lenses")
    @classmethod
    def _val_lenses(cls, vals: list[str]) -> list[str]:
        return [validate_matrix_code("lens", v) or v for v in vals]

    @field_validator("allowed_comps")
    @classmethod
    def _val_comps(cls, vals: list[str]) -> list[str]:
        return [validate_matrix_code("comp", v) or v for v in vals]

    @field_validator("allowed_lights")
    @classmethod
    def _val_lights(cls, vals: list[str]) -> list[str]:
        return [validate_matrix_code("light", v) or v for v in vals]

    @field_validator("allowed_acts")
    @classmethod
    def _val_acts(cls, vals: list[str]) -> list[str]:
        return [validate_matrix_code("act", v) or v for v in vals]


class QCThresholdsConfig(BaseModel):
    master_dna_freeze: Literal[True] = True
    insightface_min: float = Field(default=0.85, ge=0.85, le=1.0)
    unretouched_skin_required: bool = True
    clip_min: float = Field(default=0.80, ge=0.80, le=1.0)
    laion_min: float = Field(default=8.0, ge=8.0, le=10.0)
    optical_flow_jitter_max: float = Field(default=0.10, ge=0.0, le=0.10)
    audio_snr_db_min: float = Field(default=32.0, ge=32.0, le=60.0)
    gate_enforcement: Literal["STRICT_CRITICAL_REJECTION"] = "STRICT_CRITICAL_REJECTION"


class CustomReferenceHook(BaseModel):
    """Scene & shot-granular visual background/reference hook (Refinement #5)."""

    scene_number: int = Field(ge=1, le=500)
    scene_preview_bg: str | None = None
    shot_backgrounds: dict[str, str] = Field(default_factory=dict)
    background_url_or_env_code: str | None = None
    director_note: str | None = None

    @field_validator("shot_backgrounds")
    @classmethod
    def _clean_shot_bgs(cls, value: dict[str, str]) -> dict[str, str]:
        cleaned: dict[str, str] = {}
        for k, v in (value or {}).items():
            key_str = str(k).strip()
            val_str = str(v or "").strip()
            if key_str and val_str:
                cleaned[key_str] = val_str
        return cleaned


class BlueprintUserOverrides(BaseModel):
    premise: str = ""
    target_style_code: str | None = None
    tone_shift: float = Field(default=0.0, ge=-1.0, le=1.0)
    subtext_density_delta: float = Field(default=0.0, ge=-0.2, le=0.2)
    wps_min_override: float | None = Field(default=None, ge=0.0, le=3.5)
    wps_max_override: float | None = Field(default=None, ge=0.0, le=3.5)
    cold_open_mode: ColdOpenModeType | None = None
    cold_open_enabled: bool | None = None
    cold_open_scene_range: tuple[int, int] | None = None
    retention_blocks: list[RetentionBlock] | None = None
    reordered_retention_block_ids: list[str] = Field(default_factory=list)
    transition_rules_override: dict[str, Any] | None = None
    custom_motif_prop: str | None = None
    custom_reference_hooks: list[CustomReferenceHook] = Field(default_factory=list)
    auto_split_shots: bool | None = None
    clear_existing: bool = True

    @field_validator("target_style_code")
    @classmethod
    def _val_target_style(cls, v: str | None) -> str | None:
        if v is None or not str(v).strip():
            return None
        return validate_matrix_code("style", v)


class BlueprintRuntimeContract(BaseModel):
    preset_id: PresetIdType
    preset_version: str = "1.0.0"
    name: str
    tagline: str
    target_archetype: str
    avoid_when: str
    emotional_arc_thesis: str
    kb_grounding: list[str] = Field(default_factory=list)
    screenwriter_config: ScreenwriterConfig
    retention_blocks: list[RetentionBlock]
    transition_rules: TransitionRulesConfig
    director_matrix_defaults: DirectorMatrixDefaults
    qc_thresholds: QCThresholdsConfig
    user_overrides: BlueprintUserOverrides = Field(default_factory=BlueprintUserOverrides)
    sanity_warnings: list[str] = Field(default_factory=list)
    # STEP 2 additive manifest (pillars + 6-aspect rubric) for consumers/UI/tests
    blueprint_manifest: dict[str, Any] = Field(default_factory=dict)
    # Dynamic-blueprint registry fields (additive; populated when the
    # contract was resolved from a screenwriter_blueprints DB row).
    blueprint_db_id: str | None = None
    blueprint_slug: str | None = None
    blueprint_readiness_status: str | None = None
    blueprint_is_active: bool = False
    evaluation_srt_refs: list[dict[str, Any]] = Field(default_factory=list)


# ==============================================================================
# Canonical 5 Master Blueprint Presets (Grounded in Polya 8766 + 8765 KBs)
# ==============================================================================

# STEP 2: single canonical Master Screenwriter Blueprint. Legacy five presets stay removed.
_RAW_MASTER_PRESETS: list[dict[str, Any]] = [
    {
        "preset_id": MASTER_BLUEPRINT_ID,
        "slug": MASTER_BLUEPRINT_SLUG,
        "name": MASTER_BLUEPRINT_NAME,
        "category": "master_blueprint",
        "tagline": MASTER_BLUEPRINT_TAGLINE,
        "description": "Canonical dramaturgy core injected in STEP 2.",
    }
]

MASTER_PRESETS_BY_ID: dict[str, dict[str, Any]] = {p["preset_id"]: p for p in _RAW_MASTER_PRESETS}
MASTER_PRESETS_BY_SLUG: dict[str, dict[str, Any]] = {p["slug"]: p for p in _RAW_MASTER_PRESETS}
# Alias-aware lookup: canonical underscore ID resolves the hyphen legacy slug too.
MASTER_PRESETS_BY_SLUG[MASTER_BLUEPRINT_ID] = _RAW_MASTER_PRESETS[0]



def _master_blueprint_raw(
    total_scenes: int,
    project_style_code: str | None = None,
    db_blueprint: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """STEP 2 canonical raw blueprint: Master Screenwriter Blueprint pillars as contract data.

    When ``db_blueprint`` (a screenwriter_blueprints row payload) is given,
    its editable text content overrides the static text fields: prompt
    block / pillars / quality rubric / act mandates, plus any structured
    ``contract_raw`` overrides (cold_open, dialogue_calibration,
    transition_rules, act_specs, emotional_arc_thesis, tagline, ...).
    Structural defaults (director matrices, QC thresholds) stay static
    unless overridden. Without ``db_blueprint`` the output is byte-identical
    to the historical static blueprint.
    """
    from backend.app.domain.master_screenwriter_blueprint import blueprint_manifest

    style = validate_matrix_code("style", project_style_code or "#Style 01") or "#Style 01"
    manifest = blueprint_manifest()
    db_content: dict[str, Any] = {}
    if isinstance(db_blueprint, dict):
        raw_content = db_blueprint.get("content")
        db_content = dict(raw_content) if isinstance(raw_content, dict) else {}
    contract_raw: dict[str, Any] = {}
    if isinstance(db_content.get("contract_raw"), dict):
        contract_raw = dict(db_content["contract_raw"])
    # Editable text layer: manifest rebuilt from DB content when supplied.
    if db_content.get("prompt_block") or db_content.get("pillars"):
        manifest = {
            "preset_id": MASTER_BLUEPRINT_ID,
            "version": (db_blueprint or {}).get("version") or manifest.get("version"),
            "slug": (db_blueprint or {}).get("slug") or manifest.get("slug"),
            "name": (db_blueprint or {}).get("name") or manifest.get("name"),
            "tagline": (db_blueprint or {}).get("tagline") or manifest.get("tagline"),
            "pillars": db_content.get("pillars") or manifest.get("pillars", {}),
            "quality_aspects": db_content.get("quality_aspects") or manifest.get("quality_aspects", []),
            "quality_rubric": db_content.get("quality_rubric") or manifest.get("quality_rubric", {}),
            "prompt_block": db_content.get("prompt_block") or manifest.get("prompt_block", ""),
            "act_mandates": db_content.get("act_mandates") or manifest.get("act_mandates", {}),
        }
    act_mandates = manifest.get("act_mandates") or {}
    # Equal-quarter partition matches the canonical story_arc curve
    # (TASK-011): 50 scenes -> 12/13/13/12, 100 scenes -> 25/25/25/25.
    default_act_specs = [
        (1, "Act 1 — Cold Open & Threshold", 0.25, 10.0, act_mandates.get("1") or ACT_MANDATES[1]),
        (2, "Act 2 — Escalation & Midpoint Reversal", 0.25, 10.0, act_mandates.get("2") or ACT_MANDATES[2]),
        (3, "Act 3 — Descent & Twist Convergence", 0.25, 10.0, act_mandates.get("3") or ACT_MANDATES[3]),
        (4, "Act 4 — Convergent Climax & Echo", 0.25, 10.0, act_mandates.get("4") or ACT_MANDATES[4]),
    ]
    raw: dict[str, Any] = {
        "preset_id": MASTER_BLUEPRINT_ID,
        "slug": (db_blueprint or {}).get("slug") or MASTER_BLUEPRINT_SLUG,
        "name": (db_blueprint or {}).get("name") or MASTER_BLUEPRINT_NAME,
        "category": "master_blueprint",
        "tagline": (db_blueprint or {}).get("tagline") or MASTER_BLUEPRINT_TAGLINE,
        "description": "Canonical Master Screenwriter Blueprint (STEP 2): cold open, plant-and-payoff, fair-play twist, micro-fluctuation, convergent climax.",
        "target_archetype": "Any genre/scale, including premise-driven epic warfare",
        "avoid_when": "",
        "emotional_arc_thesis": (
            "External conflict mirrors want vs need; planted anchors pay off as the protagonist's "
            "active choice resolves the theme with a philosophical echo of the cold open."
        ),
        "kb_grounding": [MASTER_BLUEPRINT_ID],
        "aspect_ratio": "16:9",
        "act_specs": default_act_specs,
        "cold_open": {
            "mode": "in_media_res_30s",
            "enabled": True,
            "scene_range": (1, 3),
            "duration_seconds": 30.0,
            "separation_rule": COLD_OPEN_SEPARATION_RULE,
        },
        "dialogue_calibration": {
            "spoken_dialogue_allowed": True,
            "wps_min": 1.8,
            "wps_max": 2.8,
            "subtext_ratio": 0.7,
            "visual_to_dialogue_ratio": "65:35",
            "max_words_by_duration": {"5s": 14, "10s": 28},
            "directives": [
                "Fast sharp volleys; say one thing, mean another (subtext).",
                "Dialogue triggers blocking/framing/angle/dynamic camera movement.",
                "Register plants in plant_and_payoff_map; twists must be fair play.",
            ],
        },
        "retention_blocks": build_retention_skeleton(
            total_scenes,
            act_bounds=compute_scaled_act_bounds(
                max(4, min(500, int(total_scenes or 50))),
                [float(s[2]) for s in default_act_specs],
            ),
        ),
        "transition_rules": {
            "primary_transition": "J_CUT",
            "secondary_transition": "L_CUT",
            "j_cut_offset_sec": -1.2,
            "l_cut_offset_sec": 1.5,
            "match_cut_policy": "Echo cold-open anchor image at climax payoff via match cut when the plant returns.",
            "dialogue_carry_over": True,
            "recurring_motif_mandate": "Cold-open planted anchor recurs at midpoint, crisis, and climax payoff.",
        },
        "director_matrix_defaults": {
            "default_style_code": style,
            "allowed_styles": list(_ALL_STYLE_CODES),
            "allowed_cams": list(_ALL_CAM_CODES),
            "forbidden_cams": [],
            "allowed_lenses": list(_ALL_LENS_CODES),
            "allowed_comps": list(_ALL_COMP_CODES),
            "allowed_lights": list(_ALL_LIGHT_CODES),
            "allowed_acts": list(_ALL_ACT_CODES),
            "speed_progression_by_act": {str(i): list(_ALL_SPEED_CODES) for i in range(1, 6)},
            "shot_split_policy": {"auto_split_shots": True, "shots_per_scene_by_act": {str(i): 2 for i in range(1, 6)}, "shot_duration_min_sec": 3.0, "shot_duration_max_sec": 5.0},
        },
        "qc_thresholds": {},
        "blueprint_manifest": manifest,
    }
    # Structured DB overrides (contract_raw) win over static defaults.
    # Dict sections merge over the static defaults so partial overrides stay
    # valid; legacy rows written before write-time validation still resolve.
    for key, value in contract_raw.items():
        if value is None:
            continue
        if isinstance(value, dict) and isinstance(raw.get(key), dict):
            merged_section = dict(raw[key])
            merged_section.update(value)
            if key == "director_matrix_defaults" and isinstance(value.get("shot_split_policy"), dict) and isinstance(merged_section.get("shot_split_policy"), dict):
                nested_policy = dict(raw[key].get("shot_split_policy") or {})
                nested_policy.update(value["shot_split_policy"])
                merged_section["shot_split_policy"] = nested_policy
            raw[key] = merged_section
        else:
            raw[key] = value
    if isinstance(raw.get("cold_open"), dict) and "separation_rule" not in raw["cold_open"]:
        raw["cold_open"]["separation_rule"] = COLD_OPEN_SEPARATION_RULE
    return raw


# Backward-compatible alias (STEP 1 name imported by older callers)
_neutral_blueprint_raw = _master_blueprint_raw



def resolve_blueprint_contract(
    preset_id: str | None = None,
    total_scenes: int = 50,
    user_overrides: dict[str, Any] | BlueprintUserOverrides | None = None,
    project_style_code: str | None = None,
    db_blueprint: dict[str, Any] | None = None,
) -> BlueprintRuntimeContract:
    """STEP 2 resolver: the Master Screenwriter Blueprint is canonical.

    Any preset_id (None, master id, or a legacy id) maps to the single Master
    Blueprint — legacy presets/heuristic defaults are NOT resurrected. User
    overrides (cold open, retention reorder/custom blocks, transitions, WPS,
    motif/hooks) remain honored so scenes/director/QC contracts are unchanged.

    Dynamic registry: when ``db_blueprint`` (a screenwriter_blueprints row
    payload with slug/version/name/tagline/content/evaluation_srt_refs/
    readiness_status/is_active) is supplied, its editable text drives the
    manifest and its registry fields are copied onto the contract. Without
    it, behavior is exactly the historical static resolution.
    """
    from backend.app.domain.master_screenwriter_blueprint import QUALITY_ASPECTS

    raw = _master_blueprint_raw(total_scenes, project_style_code, db_blueprint=db_blueprint)
    safe_total = max(4, min(500, int(total_scenes or 50)))
    overrides = (
        user_overrides
        if isinstance(user_overrides, BlueprintUserOverrides)
        else BlueprintUserOverrides(**(user_overrides or {}))
    )
    ratios = [float(spec[2]) for spec in raw["act_specs"]]
    bounds = compute_scaled_act_bounds(safe_total, ratios)
    act_items: list[FreytagActDistributionItem] = []
    for idx, (act_num, stage_name, ratio, dur_sec, mandate) in enumerate(raw["act_specs"]):
        s_start, s_end = bounds[idx]
        act_items.append(FreytagActDistributionItem(act_number=act_num, stage_name=stage_name, ratio=ratio, start_scene=s_start, end_scene=s_end, scene_count=(s_end - s_start + 1), target_scene_duration_sec=dur_sec, dramatic_mandate=mandate))
    sanity_warnings: list[str] = []
    cold_open_dict = dict(raw["cold_open"])
    if overrides.cold_open_enabled is not None:
        cold_open_dict["enabled"] = overrides.cold_open_enabled
    if overrides.cold_open_mode is not None:
        cold_open_dict["mode"] = overrides.cold_open_mode
    if overrides.cold_open_scene_range is not None:
        s_a, s_b = overrides.cold_open_scene_range
        cold_open_dict["scene_range"] = (max(1, s_a), max(1, min(s_b, safe_total)))
    cold_open_cfg = ColdOpenConfig(**cold_open_dict)
    dlg_dict = dict(raw["dialogue_calibration"])
    if dlg_dict["spoken_dialogue_allowed"]:
        if overrides.wps_min_override is not None:
            dlg_dict["wps_min"] = overrides.wps_min_override
        if overrides.wps_max_override is not None:
            dlg_dict["wps_max"] = max(dlg_dict["wps_min"], overrides.wps_max_override)
        dlg_dict["subtext_ratio"] = round(max(0.0, min(1.0, float(dlg_dict["subtext_ratio"]) + float(overrides.subtext_density_delta))), 2)
    dialogue_cfg = DialogueCalibrationConfig(**dlg_dict)
    if overrides.retention_blocks:
        retention_list = [RetentionBlock(**(b.model_dump() if isinstance(b, RetentionBlock) else b)) for b in overrides.retention_blocks]
    else:
        retention_list = [RetentionBlock(**b) for b in build_retention_skeleton(safe_total, act_bounds=bounds)]
    if retention_list and overrides.reordered_retention_block_ids:
        by_id = {blk.block_id: blk for blk in retention_list}
        ordered: list[RetentionBlock] = []
        for idx, bid in enumerate(overrides.reordered_retention_block_ids):
            if bid in by_id:
                blk = by_id.pop(bid); blk.order_index = idx; ordered.append(blk)
        for rem in retention_list:
            if rem.block_id in by_id:
                rem.order_index = len(ordered); ordered.append(rem)
        retention_list = ordered
    retention_list.sort(key=lambda b: b.order_index)
    for idx, blk in enumerate(retention_list):
        blk.order_index = idx
    tr_dict = dict(raw["transition_rules"])
    if overrides.transition_rules_override:
        for k, v in overrides.transition_rules_override.items():
            if k in tr_dict and v is not None:
                tr_dict[k] = v
    if overrides.custom_motif_prop:
        tr_dict["recurring_motif_mandate"] = str(tr_dict.get("recurring_motif_mandate") or "").strip()
        if tr_dict["recurring_motif_mandate"]:
            tr_dict["recurring_motif_mandate"] = f"{tr_dict['recurring_motif_mandate']} | {overrides.custom_motif_prop.strip()}"
        else:
            tr_dict["recurring_motif_mandate"] = overrides.custom_motif_prop.strip()
    transition_cfg = TransitionRulesConfig(**tr_dict)
    dir_dict = dict(raw["director_matrix_defaults"])
    eff_style = overrides.target_style_code or project_style_code
    if eff_style:
        canon_style = validate_matrix_code("style", eff_style)
        if canon_style:
            dir_dict["default_style_code"] = canon_style
    if overrides.auto_split_shots is not None:
        split_dict = dict(dir_dict["shot_split_policy"]); split_dict["auto_split_shots"] = overrides.auto_split_shots; dir_dict["shot_split_policy"] = split_dict
    director_cfg = DirectorMatrixDefaults(**dir_dict)
    qc_cfg = QCThresholdsConfig(**raw["qc_thresholds"])
    manifest_qa = raw.get("blueprint_manifest", {}).get("quality_aspects") or []
    _num_acts = len(act_items)
    sw_cfg = ScreenwriterConfig(
        structure_type=f"{_num_acts}_act" if _num_acts in (3, 4, 5) else "4_act",
        total_scenes=safe_total,
        freytag_act_distribution=act_items,
        cold_open=cold_open_cfg,
        dialogue_calibration=dialogue_cfg,
        rag_craft_filters=RAGCraftFilters(required_rule_codes=[MASTER_BLUEPRINT_ID]),
        blueprint_id=MASTER_BLUEPRINT_ID,
        blueprint_version=(
            (db_blueprint or {}).get("version") if isinstance(db_blueprint, dict) else None
        ) or MASTER_BLUEPRINT_VERSION,
        theme_statement="External conflict mirrors want vs need; subtext carries the theme, never exposition.",
        want_vs_need="Protagonist WANT (stated goal) vs NEED (unacknowledged truth) — resolved by active choice at climax.",
        plant_and_payoff_map=[],
        fair_play_twist_plan=f"Plan at least one fair-play twist: plant re-readable clues in Acts 1-{max(1, _num_acts - 2)}, converge in Act {max(1, _num_acts - 1)}, pay off by protagonist choice in Act {_num_acts}.",
        micro_fluctuation_plan="Vary micro-rhythm every 2-4 scenes (tension / organic comedy-irony / intimacy / complication); honor retention block order.",
        quality_aspects=list(manifest_qa) if manifest_qa else list(QUALITY_ASPECTS),
    )
    db_slug = (db_blueprint or {}).get("slug") if isinstance(db_blueprint, dict) else None
    db_version = (db_blueprint or {}).get("version") if isinstance(db_blueprint, dict) else None
    return BlueprintRuntimeContract(
        preset_id=MASTER_BLUEPRINT_ID,
        preset_version=db_version or MASTER_BLUEPRINT_VERSION,
        name=raw["name"],
        tagline=raw["tagline"],
        target_archetype=raw["target_archetype"],
        avoid_when=raw["avoid_when"],
        emotional_arc_thesis=raw["emotional_arc_thesis"],
        kb_grounding=[MASTER_BLUEPRINT_ID],
        screenwriter_config=sw_cfg,
        retention_blocks=retention_list,
        transition_rules=transition_cfg,
        director_matrix_defaults=director_cfg,
        qc_thresholds=qc_cfg,
        user_overrides=overrides,
        sanity_warnings=sanity_warnings,
        blueprint_manifest=raw.get("blueprint_manifest", {}),
        blueprint_db_id=str(db_blueprint["id"]) if isinstance(db_blueprint, dict) and db_blueprint.get("id") else None,
        blueprint_slug=db_slug,
        blueprint_readiness_status=(db_blueprint or {}).get("readiness_status") if isinstance(db_blueprint, dict) else None,
        blueprint_is_active=bool(db_blueprint.get("is_active")) if isinstance(db_blueprint, dict) else False,
        evaluation_srt_refs=(
            [dict(r) for r in (db_blueprint.get("evaluation_srt_refs") or []) if isinstance(r, dict)]
            if isinstance(db_blueprint, dict)
            else []
        ),
    )




def build_preset_db_payload(preset_id: str) -> dict[str, Any]:
    """STEP 2 payload: canonical Master Screenwriter Blueprint (any legacy id maps here)."""
    contract = resolve_blueprint_contract(preset_id=preset_id, total_scenes=50)
    return {
        "name": contract.name,
        "slug": MASTER_BLUEPRINT_SLUG,
        "category": "master_blueprint",
        "description": contract.screenwriter_config.structure_type,
        "is_system": True,
        "preset_data": {
            "blueprint_contract": contract.model_dump(mode="json"),
            "project_defaults": {"aspect_ratio": "16:9", "target_style_code": contract.director_matrix_defaults.default_style_code, "format_type": "Master Screenwriter Blueprint (STEP 2)", "operational_stage": 1},
            "bible_blueprint": {"style_parameters": {"master_style_code": contract.director_matrix_defaults.default_style_code, "aspect_ratio": "16:9"}, "world_rules": {"visual_non_verbal_mode": {"enabled": False, "spoken_dialogue_allowed": contract.screenwriter_config.dialogue_calibration.spoken_dialogue_allowed}}},
            "storyboard_defaults": {"preset_id": contract.preset_id, "structure_type": contract.screenwriter_config.structure_type, "total_scenes": 50, "duration_mode": "flat_10s", "cold_open_30s": {"enabled": contract.screenwriter_config.cold_open.enabled, "mode": contract.screenwriter_config.cold_open.mode, "scene_range": list(contract.screenwriter_config.cold_open.scene_range), "duration_seconds": contract.screenwriter_config.cold_open.duration_seconds}, "pacing": {"shot_duration_min": contract.director_matrix_defaults.shot_split_policy.shot_duration_min_sec, "shot_duration_max": contract.director_matrix_defaults.shot_split_policy.shot_duration_max_sec, "pacing_profile": "master_blueprint"}},
            "qc_gate_thresholds": contract.qc_thresholds.model_dump(mode="json"),
        },
    }




def list_master_blueprint_presets() -> list[dict[str, Any]]:
    """STEP 2 catalog: the single canonical Master Screenwriter Blueprint entry."""
    contract = resolve_blueprint_contract(total_scenes=50)
    return [{
        "preset_id": contract.preset_id,
        "slug": MASTER_BLUEPRINT_SLUG,
        "name": contract.name,
        "category": "master_blueprint",
        "tagline": contract.tagline,
        "description": "Canonical Master Screenwriter Blueprint (STEP 2, dynamic registry SSOT).",
        "target_archetype": contract.target_archetype,
        "avoid_when": contract.avoid_when,
        "emotional_arc_thesis": contract.emotional_arc_thesis,
        "kb_grounding": [MASTER_BLUEPRINT_ID],
        "aspect_ratio": "16:9",
        "contract": contract.model_dump(mode="json"),
    }]
