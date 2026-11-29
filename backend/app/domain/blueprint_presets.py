"""Master Blueprint Preset Registry, Strict Runtime Contracts & Idempotent Seeder.

Implements the 5 Polya AI Screenwriter x Polya AI Director Master Presets for
50-to-500-scene 5-Act Freytag's Pyramid storyboards:
1. kinetic_retention_propulsion
2. prestige_psychological_crucible
3. mythic_freytag_saga
4. non_verbal_kinetic_pantomime
5. lyrical_tactile_contemplation
"""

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

PresetIdType = Literal[
    "kinetic_retention_propulsion",
    "prestige_psychological_crucible",
    "mythic_freytag_saga",
    "non_verbal_kinetic_pantomime",
    "lyrical_tactile_contemplation",
]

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
        if val not in (5.0, 10.0):
            raise ValueError("target_scene_duration_sec must be 5.0 or 10.0")
        return float(val)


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
    structure_type: Literal["5_act"] = "5_act"
    total_scenes: int = Field(default=50, ge=50, le=500)
    freytag_act_distribution: list[FreytagActDistributionItem] = Field(min_length=5, max_length=5)
    cold_open: ColdOpenConfig
    dialogue_calibration: DialogueCalibrationConfig
    rag_craft_filters: RAGCraftFilters = Field(default_factory=RAGCraftFilters)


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


# ==============================================================================
# Canonical 5 Master Blueprint Presets (Grounded in Polya 8766 + 8765 KBs)
# ==============================================================================

_RAW_MASTER_PRESETS: list[dict[str, Any]] = [
    {
        "preset_id": "kinetic_retention_propulsion",
        "slug": "blueprint-kinetic-retention-propulsion",
        "name": "Kinetic Retention Propulsion",
        "category": "blueprint_master",
        "tagline": "In-medias-res propulsion, 3–8s pattern interrupts & overlapping Zeigarnik loops.",
        "description": (
            "High-velocity 5-Act Freytag blueprint engineered from Polya Screenwriter YT-01..08, "
            "Inverted Dialogue Triage, and Polya Director #Style 01/#Style 11/#Style 15 kinetic shot grammars."
        ),
        "target_archetype": "Espionage/heist thrillers, mecha/cyberpunk chases, high-CTR episodic fiction (#Style 01, #Style 06, #Style 11, #Style 12, #Style 15).",
        "avoid_when": "Meditative character studies, slow-burn grief dramas, or stop-motion fables requiring prolonged stillness.",
        "emotional_arc_thesis": "Defeats drop-off by opening the next Zeigarnik meso-loop under physical velocity before closing the current question.",
        "kb_grounding": [
            "YT-01 (0-3s Visual Hook)",
            "YT-02 (Instant Stakes)",
            "YT-03 (Macro Open Loop)",
            "YT-04 (3-8s Pattern Interrupts)",
            "YT-05 (Overlapping Zeigarnik Loops)",
            "YT-06 (Exposition on the Run 2.5-2.8 WPS)",
            "YT-07 (Zero-Outro Cut)",
            "ING-RULE-1A637483-01 (Inverted Triage)",
            "ING-RULE-E73D631D-01 (Velocity Principle)",
            "MASTERY-S01-R02 (Propulsion Over Backstory)",
        ],
        "aspect_ratio": "16:9",
        "act_specs": [
            (1, "Act I: Cold Open Hook & Breach", 0.14, 10.0, "30s in-media-res visual anomaly + exposition on the run + irreversible lock-in."),
            (2, "Act II: Overlapping Meso-Loops", 0.28, 10.0, "Four braided 3-4 scene tactical escalations where each win triggers a trap."),
            (3, "Act III: Ticking-Clock Apex Pivot", 0.20, 10.0, "Midpoint false victory detonates into public betrayal and inverted power."),
            (4, "Act IV: Kinetic Counter-Stroke Gauntlet", 0.26, 10.0, "Relentless pursuit under War-Table deadline and Moment of Final Suspense."),
            (5, "Act V: Peak Payoff & Zero-Outro Cut", 0.12, 10.0, "High-velocity climax convergence ending abruptly on peak payoff or replay loop."),
        ],
        "cold_open": {
            "mode": "in_media_res_30s",
            "enabled": True,
            "scene_range": (1, 3),
            "duration_seconds": 30.0,
            "separation_rule": "Scenes 01-03 hook the viewer mid-crisis and plant the Macro Open Loop WITHOUT explaining or resolving Act III/V plot mechanics.",
        },
        "dialogue_calibration": {
            "spoken_dialogue_allowed": True,
            "wps_min": 2.4,
            "wps_max": 2.8,
            "subtext_ratio": 0.50,
            "visual_to_dialogue_ratio": "65:35",
            "max_words_by_duration": {"5s": 14, "10s": 28},
            "directives": [
                "Deliver exposition strictly under physical/intellectual velocity (YT-06, ING-RULE-E73D631D-01).",
                "Collapse dialogue to <=4-word micro-imperatives at peak kinetic action (ING-RULE-1A637483-01).",
            ],
        },
        "retention_blocks": [
            {"block_id": "krp_macro_hook", "order_index": 0, "act_number": 1, "scene_anchor": 3, "scene_span": (1, 3), "mechanic": "30s In-Media-Res Shock Anomaly & Macro Open Loop", "hook_type": "zeigarnik_loop", "enabled": True, "locked": False},
            {"block_id": "krp_breach_lock", "order_index": 1, "act_number": 1, "scene_anchor": 7, "scene_span": (6, 7), "mechanic": "Irreversible Threshold Breach & Ticking Clock Start", "hook_type": "pattern_interrupt", "enabled": True, "locked": False},
            {"block_id": "krp_meso_loop_1", "order_index": 2, "act_number": 2, "scene_anchor": 14, "scene_span": (11, 14), "mechanic": "Meso-Loop 1: Tactical Infiltration Trap & Pattern Interrupt", "hook_type": "zeigarnik_loop", "enabled": True, "locked": False},
            {"block_id": "krp_meso_loop_2", "order_index": 3, "act_number": 2, "scene_anchor": 21, "scene_span": (18, 21), "mechanic": "Meso-Loop 2: Rival Intercept & Escape Reversal", "hook_type": "pattern_interrupt", "enabled": True, "locked": False},
            {"block_id": "krp_apex_betrayal", "order_index": 4, "act_number": 3, "scene_anchor": 25, "scene_span": (24, 27), "mechanic": "False Victory Detonation & Power Inversion", "hook_type": "subtext_reversal", "enabled": True, "locked": False},
            {"block_id": "krp_war_table_gauntlet", "order_index": 5, "act_number": 4, "scene_anchor": 38, "scene_span": (35, 39), "mechanic": "War-Table Spatial Convergence & Counter-Stroke", "hook_type": "final_suspense", "enabled": True, "locked": False},
            {"block_id": "krp_zero_outro", "order_index": 6, "act_number": 5, "scene_anchor": 50, "scene_span": (48, 50), "mechanic": "Peak Climax Payoff & Abrupt Zero-Outro / Replay Loop", "hook_type": "zero_outro_cut", "enabled": True, "locked": False},
        ],
        "transition_rules": {
            "primary_transition": "J_CUT",
            "secondary_transition": "HARD_CUT",
            "j_cut_offset_sec": -1.15,
            "l_cut_offset_sec": 0.75,
            "match_cut_policy": "Kinetic whip-pan / velocity-vector match cuts bridging pursuit spaces.",
            "dialogue_carry_over": True,
            "recurring_motif_mandate": "Track the hero countdown/key prop state across every act boundary.",
        },
        "director_matrix_defaults": {
            "default_style_code": "#Style 11",
            "allowed_styles": ["#Style 01", "#Style 06", "#Style 11", "#Style 12", "#Style 15"],
            "allowed_cams": ["#Cam 03", "#Cam 04", "#Cam 18", "#Cam 19", "#Cam 22", "#Cam 23", "#Cam 24", "#Cam 25", "#Cam 26", "#Cam 30"],
            "forbidden_cams": ["#Cam 17"],
            "allowed_lenses": ["#Lens 04", "#Lens 02", "#Lens 01", "#Lens 03"],
            "allowed_comps": ["#Comp 04", "#Comp 01", "#Comp 05", "#Comp 07"],
            "allowed_lights": ["#Light 06", "#Light 09", "#Light 11", "#Light 14", "#Light 01"],
            "allowed_acts": ["#Act 02", "#Act 03", "#Act 05", "#Act 06", "#Act 08", "#Act 18"],
            "speed_progression_by_act": {
                "1": ["#Speed 03", "#Speed 04"],
                "2": ["#Speed 04", "#Speed 03"],
                "3": ["#Speed 04", "#Speed 05"],
                "4": ["#Speed 04", "#Speed 05"],
                "5": ["#Speed 04", "#Speed 05"],
            },
            "shot_split_policy": {
                "auto_split_shots": True,
                "shots_per_scene_by_act": {"1": 2, "2": 3, "3": 3, "4": 3, "5": 3},
                "shot_duration_min_sec": 3.0,
                "shot_duration_max_sec": 5.0,
            },
        },
        "qc_thresholds": {
            "master_dna_freeze": True,
            "insightface_min": 0.85,
            "unretouched_skin_required": False,
            "clip_min": 0.80,
            "laion_min": 8.0,
            "optical_flow_jitter_max": 0.10,
            "audio_snr_db_min": 32.0,
            "gate_enforcement": "STRICT_CRITICAL_REJECTION",
        },
    },
    {
        "preset_id": "prestige_psychological_crucible",
        "slug": "blueprint-prestige-psychological-crucible",
        "name": "Prestige Psychological Crucible",
        "category": "blueprint_master",
        "tagline": "78% unspoken subtext, Surveillance Midpoint Reframe & L-Cut micro-expression pressure.",
        "description": (
            "Prestige 5-Act psychological thriller & drama blueprint grounded in McKee's Incompatible Dilemma, "
            "Truby's 4-Corner Opposition, Ex Machina Surveillance Reframe, Parasite Thesis Object & IMAX/Noir optics."
        ),
        "target_archetype": "Moral thrillers, detective noir, corporate/family succession dramas, psychological sci-fi (#Style 02, #Style 05, #Style 08, #Style 17, #Style 18).",
        "avoid_when": "Non-verbal kids slapstick or hyper-kinetic action trailers.",
        "emotional_arc_thesis": "Sustains tension through moral complicity and subtext decoding—every polite interaction conceals a wound.",
        "kb_grounding": [
            "MCKEE-05 (Crisis Choice Incompatible Goods/Evils)",
            "TRUBY-01 & TRUBY-02 (Weakness/Need & Ghost)",
            "TRUBY-04 (Four-Corner Opposition Web)",
            "STYLE-PHOTO-01 (75% Unspoken Behavior)",
            "STYLE-PHOTO-02 (1.5-2.0s L-Cut / 1.0-1.5s J-Cut)",
            "ING-RULE-060685C6-02 (Surveillance Cut Midpoint)",
            "ING-RULE-4F499B77-02 (Domestic Thesis Object)",
            "MASTERY-S02-R01 (IMAX Scale vs Micro-Expression)",
            "MASTERY-S05-R01 (Polite Honorifics Masking Venom)",
            "MASTERY-S17-R02 (Complicity Trap)",
        ],
        "aspect_ratio": "2.39:1",
        "act_specs": [
            (1, "Act I: Behavioral Wound & Thesis Object", 0.20, 10.0, "Isolate protagonist flaw, Domestic Thesis Object, and initial moral compromise."),
            (2, "Act II: Four-Corner Friction & Complicity", 0.22, 10.0, "Polite escalations where each strategic move deepens protagonist complicity."),
            (3, "Act III: Surveillance Reframe & Mask Shatter", 0.18, 10.0, "Shift to institutional/observer POV at Scene 25 exposing concealed truth."),
            (4, "Act IV: Internal Rot & Psychological Counter-Move", 0.22, 10.0, "Alliance fracture, Dark Night reckoning, and antagonist's quiet trap."),
            (5, "Act V: Incompatible Choice & Mirrored Tableau", 0.18, 10.0, "Tragic or redemptive choice proved by irreversible action + silent Thesis Object echo."),
        ],
        "cold_open": {
            "mode": "thesis_object_prologue",
            "enabled": True,
            "scene_range": (1, 2),
            "duration_seconds": 30.0,
            "separation_rule": "Scenes 01-02 establish psychological wound and mundane Thesis Object without premature violence or plot spoilers.",
        },
        "dialogue_calibration": {
            "spoken_dialogue_allowed": True,
            "wps_min": 1.8,
            "wps_max": 2.3,
            "subtext_ratio": 0.78,
            "visual_to_dialogue_ratio": "55:45",
            "max_words_by_duration": {"5s": 11, "10s": 23},
            "directives": [
                "Never allow characters to state feelings directly; weaponize courtesy, pauses, and deflection (MASTERY-S05-R01).",
                "Anchor subtext in physical handling of the Domestic Thesis Object (ING-RULE-4F499B77-02).",
            ],
        },
        "retention_blocks": [
            {"block_id": "ppc_thesis_object", "order_index": 0, "act_number": 1, "scene_anchor": 2, "scene_span": (1, 2), "mechanic": "Opening Tableau & Domestic Thesis Object Plant", "hook_type": "ma_rupture", "enabled": True, "locked": False},
            {"block_id": "ppc_four_corner_lock", "order_index": 1, "act_number": 1, "scene_anchor": 10, "scene_span": (8, 10), "mechanic": "Irreversible Moral Compromise & Four-Corner Web", "hook_type": "subtext_reversal", "enabled": True, "locked": False},
            {"block_id": "ppc_polite_venom", "order_index": 2, "act_number": 2, "scene_anchor": 16, "scene_span": (14, 17), "mechanic": "Hospitality Interrogation & Hidden Complicity Trap", "hook_type": "subtext_reversal", "enabled": True, "locked": False},
            {"block_id": "ppc_surveillance_reframe", "order_index": 3, "act_number": 3, "scene_anchor": 25, "scene_span": (24, 26), "mechanic": "Surveillance / Institutional POV Midpoint Reframe", "hook_type": "surveillance_reframe", "enabled": True, "locked": False},
            {"block_id": "ppc_confessional_fracture", "order_index": 4, "act_number": 4, "scene_anchor": 36, "scene_span": (34, 37), "mechanic": "Dark Night Fracture & Antagonist Counter-Stroke", "hook_type": "final_suspense", "enabled": True, "locked": False},
            {"block_id": "ppc_incompatible_choice", "order_index": 5, "act_number": 5, "scene_anchor": 47, "scene_span": (46, 50), "mechanic": "Crisis Choice Between Two Incompatible Goods & Silent Echo", "hook_type": "subtext_reversal", "enabled": True, "locked": False},
        ],
        "transition_rules": {
            "primary_transition": "L_CUT",
            "secondary_transition": "J_CUT",
            "j_cut_offset_sec": -1.35,
            "l_cut_offset_sec": 1.85,
            "match_cut_policy": "Mirror, surveillance monitor, and Thesis Object geometric match cuts.",
            "dialogue_carry_over": True,
            "recurring_motif_mandate": "Revisit the Domestic Thesis Object across Acts I, III, and V without verbal commentary.",
        },
        "director_matrix_defaults": {
            "default_style_code": "#Style 02",
            "allowed_styles": ["#Style 02", "#Style 05", "#Style 08", "#Style 17", "#Style 18"],
            "allowed_cams": ["#Cam 01", "#Cam 02", "#Cam 03", "#Cam 04", "#Cam 11", "#Cam 17", "#Cam 19", "#Cam 20", "#Cam 27", "#Cam 29", "#Cam 31"],
            "forbidden_cams": ["#Cam 22", "#Cam 26", "#Cam 28"],
            "allowed_lenses": ["#Lens 03", "#Lens 02", "#Lens 05", "#Lens 01"],
            "allowed_comps": ["#Comp 06", "#Comp 03", "#Comp 01", "#Comp 08", "#Comp 05"],
            "allowed_lights": ["#Light 03", "#Light 07", "#Light 04", "#Light 12"],
            "allowed_acts": ["#Act 01", "#Act 02", "#Act 04", "#Act 12", "#Act 16", "#Act 21", "#Act 23"],
            "speed_progression_by_act": {
                "1": ["#Speed 01", "#Speed 02"],
                "2": ["#Speed 02", "#Speed 03"],
                "3": ["#Speed 01", "#Speed 03"],
                "4": ["#Speed 02", "#Speed 03"],
                "5": ["#Speed 01", "#Speed 02"],
            },
            "shot_split_policy": {
                "auto_split_shots": True,
                "shots_per_scene_by_act": {"1": 2, "2": 2, "3": 2, "4": 2, "5": 2},
                "shot_duration_min_sec": 5.0,
                "shot_duration_max_sec": 5.0,
            },
        },
        "qc_thresholds": {
            "master_dna_freeze": True,
            "insightface_min": 0.88,
            "unretouched_skin_required": True,
            "clip_min": 0.80,
            "laion_min": 8.2,
            "optical_flow_jitter_max": 0.08,
            "audio_snr_db_min": 34.0,
            "gate_enforcement": "STRICT_CRITICAL_REJECTION",
        },
    },
    {
        "preset_id": "mythic_freytag_saga",
        "slug": "blueprint-mythic-freytag-saga",
        "name": "Mythic Freytag World-Builder",
        "category": "blueprint_master",
        "tagline": "Symmetrical 20% 5-Act Pyramid, 5-scene braided mini-sequences & oath-cost epic scale.",
        "description": (
            "Classical symmetrical 5-Act Freytag architecture for multi-faction epics, Xianxia, High Fantasy, "
            "and Nusantara sagas grounded in FREYTAG-01..06, Pastoral Menace, and Oath-Cost dramatization."
        ),
        "target_archetype": "Epic fantasy, Xianxia/Wuxia martial sagas, Nusantara historical epics, political dynasties (#Style 03, #Style 04, #Style 06, #Style 07, #Style 08).",
        "avoid_when": "Single-room chamber dramas or fast slapstick shorts.",
        "emotional_arc_thesis": "Grounds monumental world-building in tactile mud-and-steel details and personal oath costs across 5-scene sequences.",
        "kb_grounding": [
            "FREYTAG-01 (Balanced 20% 5-Act Partition)",
            "FREYTAG-02 (10s Balanced Curve)",
            "FREYTAG-03 (Act III Apex Pivot)",
            "FREYTAG-04 (Act IV Moment of Final Suspense)",
            "FREYTAG-05 (5-Scene Sequence Chunking)",
            "FREYTAG-06 (Act V Moral Reckoning)",
            "MASTERY-S07-R01/R02 (Oath Cost & Mud-and-Steel)",
            "MASTERY-S04-R01 (Stillness Before the Blade)",
            "ING-RULE-A146B075-01 (Pastoral Menace)",
            "ING-RULE-D08330BE-01 (Multiversal Grounding)",
        ],
        "aspect_ratio": "2.39:1",
        "act_specs": [
            (1, "Act I: Exposition & Inciting Omen", 0.20, 10.0, "Tactile pastoral/ceremonial baseline shattered by exciting faction breach."),
            (2, "Act II: Rising Action & Oath Costs", 0.20, 10.0, "Two 5-scene braided sequences where every tactical victory carries political cost."),
            (3, "Act III: Faction Convergence & Apex Pivot", 0.20, 10.0, "All factions collide at central arena; false prophecy/alliance detonates at Scene 25."),
            (4, "Act IV: Fallout & Moment of Final Suspense", 0.20, 10.0, "Cascading aftermath, divided loyalties, and opponent's deadliest counter-stroke."),
            (5, "Act V: Stillness, Reckoning & Denouement", 0.20, 10.0, "Hyper-personal duel after three beats of stillness; new equilibrium tableau."),
        ],
        "cold_open": {
            "mode": "pastoral_menace_hook",
            "enabled": True,
            "scene_range": (1, 3),
            "duration_seconds": 40.0,
            "separation_rule": "Scenes 01-03 anchor tactile craft/ritual before an intrusive omen—never spoil the Act III arena convergence.",
        },
        "dialogue_calibration": {
            "spoken_dialogue_allowed": True,
            "wps_min": 1.8,
            "wps_max": 2.4,
            "subtext_ratio": 0.70,
            "visual_to_dialogue_ratio": "65:35",
            "max_words_by_duration": {"5s": 12, "10s": 24},
            "directives": [
                "When cosmic or kingdom stakes peak, make dialogue hyper-personal and concrete (ING-RULE-D08330BE-01).",
                "Hold three silent beats of wind/iron/breath before decisive martial or ceremonial strokes (MASTERY-S04-R01).",
            ],
        },
        "retention_blocks": [
            {"block_id": "mfs_pastoral_omen", "order_index": 0, "act_number": 1, "scene_anchor": 3, "scene_span": (1, 3), "mechanic": "Pastoral Tactile Ritual Interrupted by Border Omen", "hook_type": "ma_rupture", "enabled": True, "locked": False},
            {"block_id": "mfs_oath_threshold", "order_index": 1, "act_number": 1, "scene_anchor": 10, "scene_span": (8, 10), "mechanic": "Blood/Relic Oath & Irreversible Departure", "hook_type": "oath_cost", "enabled": True, "locked": False},
            {"block_id": "mfs_seq_a_cost", "order_index": 2, "act_number": 2, "scene_anchor": 15, "scene_span": (11, 15), "mechanic": "Mini-Sequence A Climax: Tactical Gain with Political Price", "hook_type": "oath_cost", "enabled": True, "locked": False},
            {"block_id": "mfs_seq_b_betrayal", "order_index": 3, "act_number": 2, "scene_anchor": 20, "scene_span": (16, 20), "mechanic": "Mini-Sequence B Climax: Faction Ambush & Exposed Weakness", "hook_type": "subtext_reversal", "enabled": True, "locked": False},
            {"block_id": "mfs_arena_convergence", "order_index": 4, "act_number": 3, "scene_anchor": 25, "scene_span": (24, 27), "mechanic": "All-Faction Arena Convergence & Irreversible Pivot", "hook_type": "oath_cost", "enabled": True, "locked": False},
            {"block_id": "mfs_final_suspense", "order_index": 5, "act_number": 4, "scene_anchor": 39, "scene_span": (37, 40), "mechanic": "Moment of Final Suspense & Antagonist Counter-Stroke", "hook_type": "final_suspense", "enabled": True, "locked": False},
            {"block_id": "mfs_stillness_reckoning", "order_index": 6, "act_number": 5, "scene_anchor": 48, "scene_span": (46, 50), "mechanic": "Three Beats of Stillness, Moral Reckoning & Horizon Echo", "hook_type": "ma_rupture", "enabled": True, "locked": False},
        ],
        "transition_rules": {
            "primary_transition": "MATCH_CUT",
            "secondary_transition": "L_CUT",
            "j_cut_offset_sec": -1.0,
            "l_cut_offset_sec": 1.6,
            "match_cut_policy": "Elemental & relic geometry match cuts (ember/wax seal, steel edge/mountain ridge).",
            "dialogue_carry_over": True,
            "recurring_motif_mandate": "Thread the faction relic/oath symbol visually through each 5-scene sequence climax.",
        },
        "director_matrix_defaults": {
            "default_style_code": "#Style 07",
            "allowed_styles": ["#Style 03", "#Style 04", "#Style 06", "#Style 07", "#Style 08"],
            "allowed_cams": ["#Cam 01", "#Cam 03", "#Cam 05", "#Cam 06", "#Cam 07", "#Cam 08", "#Cam 13", "#Cam 18", "#Cam 21", "#Cam 30", "#Cam 32", "#Cam 33"],
            "forbidden_cams": ["#Cam 28"],
            "allowed_lenses": ["#Lens 01", "#Lens 04", "#Lens 02", "#Lens 03"],
            "allowed_comps": ["#Comp 01", "#Comp 02", "#Comp 03", "#Comp 04", "#Comp 08"],
            "allowed_lights": ["#Light 07", "#Light 05", "#Light 02", "#Light 01", "#Light 04", "#Light 14"],
            "allowed_acts": ["#Act 06", "#Act 08", "#Act 11", "#Act 16", "#Act 20", "#Act 24"],
            "speed_progression_by_act": {
                "1": ["#Speed 02", "#Speed 03"],
                "2": ["#Speed 03", "#Speed 04"],
                "3": ["#Speed 02", "#Speed 04"],
                "4": ["#Speed 03", "#Speed 04"],
                "5": ["#Speed 01", "#Speed 03"],
            },
            "shot_split_policy": {
                "auto_split_shots": True,
                "shots_per_scene_by_act": {"1": 2, "2": 2, "3": 3, "4": 3, "5": 2},
                "shot_duration_min_sec": 3.3,
                "shot_duration_max_sec": 5.0,
            },
        },
        "qc_thresholds": {
            "master_dna_freeze": True,
            "insightface_min": 0.85,
            "unretouched_skin_required": True,
            "clip_min": 0.80,
            "laion_min": 8.0,
            "optical_flow_jitter_max": 0.10,
            "audio_snr_db_min": 32.0,
            "gate_enforcement": "STRICT_CRITICAL_REJECTION",
        },
    },
    {
        "preset_id": "non_verbal_kinetic_pantomime",
        "slug": "blueprint-non-verbal-kinetic-pantomime",
        "name": "Non-Verbal Kinetic Pantomime",
        "category": "blueprint_master",
        "tagline": "0.0 WPS spoken dialogue, Rule-of-Three visual gags & 3-Second Mute Test silhouette clarity.",
        "description": (
            "Universal language-free 5-Act visual storytelling engine combining Polya Screenwriter "
            "STYLE-3D-01/02, Pixar/2D pose-to-pose pantomime, and #Style 09/#Style 10/#Style 14 visual comedy matrices."
        ),
        "target_archetype": "Global kids/family 3D/2D comedy, silent physical adventures, buddy-prop chases (#Style 09, #Style 10, #Style 14, #Style 13).",
        "avoid_when": "Dialogue-heavy legal/political thrillers or lyrical voiceover dramas.",
        "emotional_arc_thesis": "Sustains borderless global retention via clear physical silhouettes, Rule-of-Three escalation, and tactile foley punchlines.",
        "kb_grounding": [
            "ING-RULE-CEB8AFE5-01 (Visual Hook Before Speech)",
            "STYLE-3D-01 (Pose-to-Pose Silhouette & Prop Kineticism)",
            "STYLE-3D-02 (3-5s Physical Gesture Shift)",
            "MASTERY-S09-R02 (Squash-and-Stretch Subtext)",
            "MASTERY-S14-R01 (Pose-to-Pose Visual Punchlines)",
            "ING-RULE-911280AA-01 (Let Action Steal the Line)",
            "YT-08 (3-Second Mute Test)",
        ],
        "aspect_ratio": "16:9",
        "act_specs": [
            (1, "Act I: Visual Teaser & Incompatible Prop Desire", 0.18, 10.0, "30s silent visual shock gag + baseline routine + shared rival prop desire."),
            (2, "Act II: Rule-of-Three Slapstick Escalation", 0.24, 10.0, "Four escalating Rule-of-Three visual gags where clever shortcuts backfire."),
            (3, "Act III: Public Comic Cataclysm Pivot", 0.18, 10.0, "Both rivals' traps fuse into a runaway public spectacle at Scene 25."),
            (4, "Act IV: Rube-Goldberg Chase & Forced Teamwork", 0.24, 10.0, "High-tempo physical obstacle gauntlet forcing chaotic micro-alliances."),
            (5, "Act V: Hyperactive Climax & Silent Punchline", 0.16, 10.0, "Peak physical payoff resolving in an ironic visual status inversion."),
        ],
        "cold_open": {
            "mode": "slapstick_teaser_30s",
            "enabled": True,
            "scene_range": (1, 3),
            "duration_seconds": 30.0,
            "separation_rule": "Scenes 01-03 showcase pure physical prop chaos and character rivalry without resolving the Act III/V disaster.",
        },
        "dialogue_calibration": {
            "spoken_dialogue_allowed": False,
            "wps_min": 0.0,
            "wps_max": 0.0,
            "subtext_ratio": 0.85,
            "visual_to_dialogue_ratio": "100:0",
            "max_words_by_duration": {"5s": 0, "10s": 0},
            "directives": [
                "STRICT NON-VERBAL MODE: Emit ZERO spoken words; write expressive [SFX: ...] and [VOCALIZATION: ...] cues only.",
                "Trigger a readable physical silhouette/pose shift every 3-5 seconds (STYLE-3D-02).",
            ],
        },
        "retention_blocks": [
            {"block_id": "nvk_silent_teaser", "order_index": 0, "act_number": 1, "scene_anchor": 3, "scene_span": (1, 3), "mechanic": "30s Mute-Test Visual Anomaly & Rival Prop Tease", "hook_type": "pattern_interrupt", "enabled": True, "locked": False},
            {"block_id": "nvk_rule_of_three_1", "order_index": 1, "act_number": 2, "scene_anchor": 12, "scene_span": (10, 13), "mechanic": "Rule-of-Three Gag Chain 1 (Setup / Escalate / Snap-Back)", "hook_type": "comic_rule_of_three", "enabled": True, "locked": False},
            {"block_id": "nvk_rule_of_three_2", "order_index": 2, "act_number": 2, "scene_anchor": 18, "scene_span": (16, 20), "mechanic": "Rule-of-Three Gag Chain 2 (Mechanical Overconfidence)", "hook_type": "comic_rule_of_three", "enabled": True, "locked": False},
            {"block_id": "nvk_cataclysm_pivot", "order_index": 3, "act_number": 3, "scene_anchor": 25, "scene_span": (23, 27), "mechanic": "Dual-Trap Fusion & Public Comic Cataclysm", "hook_type": "subtext_reversal", "enabled": True, "locked": False},
            {"block_id": "nvk_rube_goldberg", "order_index": 4, "act_number": 4, "scene_anchor": 36, "scene_span": (33, 39), "mechanic": "Rube-Goldberg Chase & Reluctant Buddy Save", "hook_type": "pattern_interrupt", "enabled": True, "locked": False},
            {"block_id": "nvk_silent_punchline", "order_index": 5, "act_number": 5, "scene_anchor": 50, "scene_span": (47, 50), "mechanic": "Hyperactive Finale & Ironic Status-Inversion Punchline", "hook_type": "zero_outro_cut", "enabled": True, "locked": False},
        ],
        "transition_rules": {
            "primary_transition": "J_CUT",
            "secondary_transition": "HARD_CUT",
            "j_cut_offset_sec": -0.95,
            "l_cut_offset_sec": 0.5,
            "match_cut_policy": "Pose-to-pose action continuity and rhythmic foley impact cuts.",
            "dialogue_carry_over": False,
            "recurring_motif_mandate": "Escalate physical wear/stickers/dents on the contested Hero Prop across acts.",
        },
        "director_matrix_defaults": {
            "default_style_code": "#Style 10",
            "allowed_styles": ["#Style 09", "#Style 10", "#Style 13", "#Style 14"],
            "allowed_cams": ["#Cam 03", "#Cam 04", "#Cam 06", "#Cam 07", "#Cam 18", "#Cam 19", "#Cam 23", "#Cam 25", "#Cam 26"],
            "forbidden_cams": ["#Cam 15", "#Cam 28"],
            "allowed_lenses": ["#Lens 02", "#Lens 04", "#Lens 03"],
            "allowed_comps": ["#Comp 01", "#Comp 03", "#Comp 08"],
            "allowed_lights": ["#Light 01", "#Light 02", "#Light 08", "#Light 10"],
            "allowed_acts": ["#Act 07", "#Act 08", "#Act 14", "#Act 15", "#Act 18", "#Act 21"],
            "speed_progression_by_act": {
                "1": ["#Speed 03", "#Speed 04"],
                "2": ["#Speed 03", "#Speed 04"],
                "3": ["#Speed 04"],
                "4": ["#Speed 04"],
                "5": ["#Speed 04", "#Speed 03"],
            },
            "shot_split_policy": {
                "auto_split_shots": True,
                "shots_per_scene_by_act": {"1": 2, "2": 2, "3": 3, "4": 3, "5": 2},
                "shot_duration_min_sec": 3.3,
                "shot_duration_max_sec": 5.0,
            },
        },
        "qc_thresholds": {
            "master_dna_freeze": True,
            "insightface_min": 0.85,
            "unretouched_skin_required": False,
            "clip_min": 0.80,
            "laion_min": 8.0,
            "optical_flow_jitter_max": 0.10,
            "audio_snr_db_min": 32.0,
            "gate_enforcement": "STRICT_CRITICAL_REJECTION",
        },
    },
    {
        "preset_id": "lyrical_tactile_contemplation",
        "slug": "blueprint-lyrical-tactile-contemplation",
        "name": "Lyrical 'Ma' & Tactile Contemplation",
        "category": "blueprint_master",
        "tagline": "Deliberate 'ma' stillness, L-Cut ambient decay, adjective-stripped brevity & diorama/Ghibli craft.",
        "description": (
            "Atmospheric 5-Act poetic blueprint grounded in STYLE-ANIME-01/02 ('ma' negative space), "
            "STYLE-STOP-01 (tactile economy), Toybox Mortality, Closed Diner specificity & Unfinished Sentence climaxes."
        ),
        "target_archetype": "Poetic Ghibli/Shinkai coming-of-age, handcrafted stop-motion fables, atmospheric memory cinema (#Style 13, #Style 15, #Style 16, #Style 04, #Style 09).",
        "avoid_when": "Kinetic combat action or rapid-fire corporate/cyberpunk exposition.",
        "emotional_arc_thesis": "Earns profound Act V catharsis by anchoring peak domestic sensory warmth before quiet rupture.",
        "kb_grounding": [
            "STYLE-ANIME-01 ('Ma' Negative Space)",
            "STYLE-ANIME-02 (Staccato Contrast)",
            "STYLE-STOP-01 (Miniature Tactile Economy 1.6-2.2 WPS)",
            "ING-RULE-978892F9-01 (Subtext Compression Law)",
            "ING-RULE-DE385888-01 (Unfinished Sentence Climax)",
            "ING-RULE-AC33FE76-02 (Closed Diner Principle)",
            "ING-RULE-B708D863-01 (Toybox Mortality Thesis)",
            "ING-RULE-53DEBA28-01 (Tactile Menace Compression)",
        ],
        "aspect_ratio": "16:9",
        "act_specs": [
            (1, "Act I: Sensory Baseline & Memory Anchor", 0.24, 10.0, "Establish domestic warmth, 'ma' stillness, and hyper-specific ritual before loss."),
            (2, "Act II: Threshold Drift & Tactile Totems", 0.20, 10.0, "Quiet voyage and uncanny physical totems signaling hidden emotional stakes."),
            (3, "Act III: Unspoken Rupture (Unfinished Sentence)", 0.16, 10.0, "Silent emotional pivot at Scene 25 where an interrupted line says everything."),
            (4, "Act IV: Solitary Aftermath & Handmade Ritual", 0.18, 10.0, "Quiet reflection, memory echoes, and gentle tactile resolve."),
            (5, "Act V: Staccato Truth & Transcendent 'Ma' Tableau", 0.22, 10.0, "Unhurried catharsis, single razor-sharp truth line, and lingering sky/diorama hold."),
        ],
        "cold_open": {
            "mode": "sensory_ma_anchor",
            "enabled": True,
            "scene_range": (1, 2),
            "duration_seconds": 30.0,
            "separation_rule": "Scenes 01-02 immerse the audience in quiet sensory texture and everyday love without premature shock conflict.",
        },
        "dialogue_calibration": {
            "spoken_dialogue_allowed": True,
            "wps_min": 1.5,
            "wps_max": 2.1,
            "subtext_ratio": 0.80,
            "visual_to_dialogue_ratio": "75:25",
            "max_words_by_duration": {"5s": 10, "10s": 20},
            "directives": [
                "Strip adjectives and adverbs from spoken lines (ING-RULE-978892F9-01).",
                "Use unfinished sentences (...) at emotional pivots so silence completes the thought (ING-RULE-DE385888-01).",
            ],
        },
        "retention_blocks": [
            {"block_id": "ltc_sensory_baseline", "order_index": 0, "act_number": 1, "scene_anchor": 2, "scene_span": (1, 4), "mechanic": "Toybox / Domestic Sensory Baseline & 'Ma' Stillness", "hook_type": "ma_rupture", "enabled": True, "locked": False},
            {"block_id": "ltc_closed_diner_anchor", "order_index": 1, "act_number": 1, "scene_anchor": 12, "scene_span": (10, 12), "mechanic": "Hyper-Specific Memory Object & Gentle Departure", "hook_type": "ma_rupture", "enabled": True, "locked": False},
            {"block_id": "ltc_tactile_totem", "order_index": 2, "act_number": 2, "scene_anchor": 18, "scene_span": (17, 20), "mechanic": "Uncanny Tactile Totem Discovery (Show, Never Announce)", "hook_type": "subtext_reversal", "enabled": True, "locked": False},
            {"block_id": "ltc_unfinished_pivot", "order_index": 3, "act_number": 3, "scene_anchor": 25, "scene_span": (24, 27), "mechanic": "Unfinished Sentence Emotional Rupture & Wind Hold", "hook_type": "ma_rupture", "enabled": True, "locked": False},
            {"block_id": "ltc_solitary_ritual", "order_index": 4, "act_number": 4, "scene_anchor": 36, "scene_span": (34, 38), "mechanic": "Solitary Handmade Ritual & Memory Echo", "hook_type": "final_suspense", "enabled": True, "locked": False},
            {"block_id": "ltc_transcendent_ma", "order_index": 5, "act_number": 5, "scene_anchor": 49, "scene_span": (46, 50), "mechanic": "Staccato Truth Declaration & Extended 'Ma' Closing Sky", "hook_type": "ma_rupture", "enabled": True, "locked": False},
        ],
        "transition_rules": {
            "primary_transition": "L_CUT",
            "secondary_transition": "MATCH_CUT",
            "j_cut_offset_sec": -0.85,
            "l_cut_offset_sec": 2.25,
            "match_cut_policy": "Tactile material, cloud formation, rain ripple, and miniature texture match cuts.",
            "dialogue_carry_over": True,
            "recurring_motif_mandate": "Echo ambient wind/rain/clockwork motif and specific memory object across Acts I, III, and V.",
        },
        "director_matrix_defaults": {
            "default_style_code": "#Style 13",
            "allowed_styles": ["#Style 13", "#Style 15", "#Style 16", "#Style 04", "#Style 09"],
            "allowed_cams": ["#Cam 02", "#Cam 03", "#Cam 04", "#Cam 07", "#Cam 19", "#Cam 20", "#Cam 33", "#Cam 34"],
            "forbidden_cams": ["#Cam 22", "#Cam 25", "#Cam 26", "#Cam 28"],
            "allowed_lenses": ["#Lens 02", "#Lens 06", "#Lens 03", "#Lens 04"],
            "allowed_comps": ["#Comp 02", "#Comp 01", "#Comp 06", "#Comp 03"],
            "allowed_lights": ["#Light 02", "#Light 01", "#Light 13", "#Light 10", "#Light 05", "#Light 07"],
            "allowed_acts": ["#Act 04", "#Act 08", "#Act 09", "#Act 13", "#Act 23", "#Act 24"],
            "speed_progression_by_act": {
                "1": ["#Speed 01", "#Speed 02"],
                "2": ["#Speed 02", "#Speed 01"],
                "3": ["#Speed 01", "#Speed 03"],
                "4": ["#Speed 01", "#Speed 02"],
                "5": ["#Speed 01", "#Speed 02"],
            },
            "shot_split_policy": {
                "auto_split_shots": True,
                "shots_per_scene_by_act": {"1": 1, "2": 2, "3": 2, "4": 2, "5": 1},
                "shot_duration_min_sec": 5.0,
                "shot_duration_max_sec": 10.0,
            },
        },
        "qc_thresholds": {
            "master_dna_freeze": True,
            "insightface_min": 0.85,
            "unretouched_skin_required": False,
            "clip_min": 0.80,
            "laion_min": 8.2,
            "optical_flow_jitter_max": 0.06,
            "audio_snr_db_min": 34.0,
            "gate_enforcement": "STRICT_CRITICAL_REJECTION",
        },
    },
]

MASTER_PRESETS_BY_ID: dict[str, dict[str, Any]] = {
    p["preset_id"]: p for p in _RAW_MASTER_PRESETS
}
MASTER_PRESETS_BY_SLUG: dict[str, dict[str, Any]] = {
    p["slug"]: p for p in _RAW_MASTER_PRESETS
}


def resolve_blueprint_contract(
    preset_id: str | None = None,
    total_scenes: int = 50,
    user_overrides: dict[str, Any] | BlueprintUserOverrides | None = None,
    project_style_code: str | None = None,
) -> BlueprintRuntimeContract:
    """Build a strictly validated BlueprintRuntimeContract scaled to `total_scenes` with creator overrides."""
    raw_key = (preset_id or "mythic_freytag_saga").strip()
    raw = MASTER_PRESETS_BY_ID.get(raw_key) or MASTER_PRESETS_BY_SLUG.get(raw_key)
    if not raw:
        raw = MASTER_PRESETS_BY_ID["mythic_freytag_saga"]

    safe_total = max(50, min(500, int(total_scenes or 50)))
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
        act_items.append(
            FreytagActDistributionItem(
                act_number=act_num,
                stage_name=stage_name,
                ratio=ratio,
                start_scene=s_start,
                end_scene=s_end,
                scene_count=(s_end - s_start + 1),
                target_scene_duration_sec=dur_sec,
                dramatic_mandate=mandate,
            )
        )

    sanity_warnings: list[str] = []

    # Refinement #1: Configurable Cold Open (30s teaser OR extended_spectacle_180s)
    cold_open_dict = dict(raw["cold_open"])
    if overrides.cold_open_enabled is not None:
        cold_open_dict["enabled"] = overrides.cold_open_enabled
    if overrides.cold_open_mode is not None:
        cold_open_dict["mode"] = overrides.cold_open_mode
        if overrides.cold_open_mode == "extended_spectacle_180s":
            default_end = min(max(10, act_items[0].end_scene), 12)
            if overrides.cold_open_scene_range is None:
                cold_open_dict["scene_range"] = (1, default_end)
            cold_open_dict["duration_seconds"] = 180.0
            cold_open_dict["separation_rule"] = (
                "EXTENDED VISUAL SPECTACLE (150-180s): Dedicate Cold Open scenes strictly to "
                "high-impact visual spectacle, world immersion, and sensory awe. Core dramatic "
                "conflict and antagonist escalation MUST NOT peak prematurely inside the Cold Open."
            )
        elif overrides.cold_open_scene_range is None:
            cold_open_dict["scene_range"] = (1, 3)
            cold_open_dict["duration_seconds"] = 30.0
    if overrides.cold_open_scene_range is not None:
        s_a, s_b = overrides.cold_open_scene_range
        s_b_clamped = min(s_b, safe_total)
        cold_open_dict["scene_range"] = (max(1, s_a), max(1, s_b_clamped))
        span_len = cold_open_dict["scene_range"][1] - cold_open_dict["scene_range"][0] + 1
        cold_open_dict["duration_seconds"] = float(min(240.0, max(10.0, span_len * 10.0)))
        if span_len > act_items[0].scene_count:
            sanity_warnings.append(
                f"Cold Open span (Scenes {cold_open_dict['scene_range'][0]}-{cold_open_dict['scene_range'][1]}) "
                f"extends beyond Act I ({act_items[0].scene_count} scenes); core tension separation enforced through Scene {cold_open_dict['scene_range'][1]}."
            )
    cold_open_cfg = ColdOpenConfig(**cold_open_dict)

    # Dialogue calibration + tone/subtext/WPS overrides
    dlg_dict = dict(raw["dialogue_calibration"])
    if dlg_dict["spoken_dialogue_allowed"]:
        if overrides.wps_min_override is not None:
            dlg_dict["wps_min"] = overrides.wps_min_override
        if overrides.wps_max_override is not None:
            dlg_dict["wps_max"] = max(dlg_dict["wps_min"], overrides.wps_max_override)
        subtext_val = float(dlg_dict["subtext_ratio"]) + float(overrides.subtext_density_delta)
        dlg_dict["subtext_ratio"] = round(max(0.10, min(0.95, subtext_val)), 2)
    dialogue_cfg = DialogueCalibrationConfig(**dlg_dict)

    # Refinement #2: Full 5-Act Creator Retention Sequencer
    scale_factor = safe_total / 50.0
    if overrides.retention_blocks:
        retention_list = [
            RetentionBlock(**(b.model_dump() if isinstance(b, RetentionBlock) else b))
            for b in overrides.retention_blocks
        ]
    else:
        retention_list = []
        for b in raw["retention_blocks"]:
            scaled_anchor = max(1, min(safe_total, int(round(b["scene_anchor"] * scale_factor))))
            span = b.get("scene_span")
            scaled_span = (
                (
                    max(1, min(safe_total, int(round(span[0] * scale_factor)))),
                    max(1, min(safe_total, int(round(span[1] * scale_factor)))),
                )
                if span
                else None
            )
            retention_list.append(
                RetentionBlock(
                    block_id=b["block_id"],
                    order_index=b["order_index"],
                    act_number=b["act_number"],
                    scene_anchor=scaled_anchor,
                    scene_span=scaled_span,
                    mechanic=b["mechanic"],
                    hook_type=b["hook_type"],
                    enabled=b.get("enabled", True),
                    locked=b.get("locked", False),
                )
            )
        if overrides.reordered_retention_block_ids:
            by_id = {blk.block_id: blk for blk in retention_list}
            ordered: list[RetentionBlock] = []
            for idx, bid in enumerate(overrides.reordered_retention_block_ids):
                if bid in by_id:
                    blk = by_id.pop(bid)
                    blk.order_index = idx
                    ordered.append(blk)
            for rem in retention_list:
                if rem.block_id in by_id:
                    rem.order_index = len(ordered)
                    ordered.append(rem)
            retention_list = ordered

    retention_list.sort(key=lambda b: b.order_index)
    for idx, blk in enumerate(retention_list):
        blk.order_index = idx
        act_bound = act_items[blk.act_number - 1]
        if not (act_bound.start_scene <= blk.scene_anchor <= act_bound.end_scene):
            sanity_warnings.append(
                f"Retention block '{blk.block_id}' anchor Scene {blk.scene_anchor} lies outside Act {blk.act_number} "
                f"({act_bound.start_scene}-{act_bound.end_scene}); Polya Screenwriter will honor creator placement."
            )

    # Transition rules + overrides
    tr_dict = dict(raw["transition_rules"])
    if overrides.transition_rules_override:
        for k, v in overrides.transition_rules_override.items():
            if k in tr_dict and v is not None:
                tr_dict[k] = v
    if overrides.custom_motif_prop:
        tr_dict["recurring_motif_mandate"] = (
            f"{tr_dict['recurring_motif_mandate']} | Creator Motif Prop: {overrides.custom_motif_prop.strip()}"
        )
    transition_cfg = TransitionRulesConfig(**tr_dict)

    # Director matrix defaults + target style override
    dir_dict = dict(raw["director_matrix_defaults"])
    eff_style = overrides.target_style_code or project_style_code
    if eff_style:
        canon_style = validate_matrix_code("style", eff_style)
        if canon_style:
            dir_dict["default_style_code"] = canon_style
            if canon_style not in dir_dict["allowed_styles"]:
                dir_dict["allowed_styles"] = [canon_style] + list(dir_dict["allowed_styles"])
                sanity_warnings.append(
                    f"Style {canon_style} is outside {raw['name']}'s native style list; added as creator override."
                )
    if overrides.auto_split_shots is not None:
        split_dict = dict(dir_dict["shot_split_policy"])
        split_dict["auto_split_shots"] = overrides.auto_split_shots
        dir_dict["shot_split_policy"] = split_dict

    director_cfg = DirectorMatrixDefaults(**dir_dict)
    qc_cfg = QCThresholdsConfig(**raw["qc_thresholds"])

    sw_cfg = ScreenwriterConfig(
        structure_type="5_act",
        total_scenes=safe_total,
        freytag_act_distribution=act_items,
        cold_open=cold_open_cfg,
        dialogue_calibration=dialogue_cfg,
        rag_craft_filters=RAGCraftFilters(required_rule_codes=list(raw["kb_grounding"])),
    )

    return BlueprintRuntimeContract(
        preset_id=raw["preset_id"],
        preset_version="1.0.0",
        name=raw["name"],
        tagline=raw["tagline"],
        target_archetype=raw["target_archetype"],
        avoid_when=raw["avoid_when"],
        emotional_arc_thesis=raw["emotional_arc_thesis"],
        kb_grounding=list(raw["kb_grounding"]),
        screenwriter_config=sw_cfg,
        retention_blocks=retention_list,
        transition_rules=transition_cfg,
        director_matrix_defaults=director_cfg,
        qc_thresholds=qc_cfg,
        user_overrides=overrides,
        sanity_warnings=sanity_warnings,
    )


def build_preset_db_payload(preset_id: str) -> dict[str, Any]:
    """Build holistic `production_presets.preset_data` payload for a Master Blueprint Preset."""
    raw = MASTER_PRESETS_BY_ID[preset_id]
    contract = resolve_blueprint_contract(preset_id=preset_id, total_scenes=50)
    return {
        "name": raw["name"],
        "slug": raw["slug"],
        "category": raw["category"],
        "description": raw["description"],
        "is_system": True,
        "preset_data": {
            "blueprint_contract": contract.model_dump(mode="json"),
            "project_defaults": {
                "aspect_ratio": raw["aspect_ratio"],
                "target_style_code": contract.director_matrix_defaults.default_style_code,
                "format_type": "50-Scene 5-Act Freytag's Pyramid",
                "operational_stage": 1,
            },
            "bible_blueprint": {
                "style_parameters": {
                    "master_style_code": contract.director_matrix_defaults.default_style_code,
                    "aspect_ratio": raw["aspect_ratio"],
                },
                "world_rules": {
                    "visual_non_verbal_mode": {
                        "enabled": not contract.dialogue_calibration.spoken_dialogue_allowed
                        if hasattr(contract, "dialogue_calibration")
                        else not contract.screenwriter_config.dialogue_calibration.spoken_dialogue_allowed,
                        "spoken_dialogue_allowed": contract.screenwriter_config.dialogue_calibration.spoken_dialogue_allowed,
                    }
                },
            },
            "storyboard_defaults": {
                "preset_id": raw["preset_id"],
                "structure_type": "5_act",
                "total_scenes": 50,
                "duration_mode": "flat_10s",
                "cold_open_30s": {
                    "enabled": contract.screenwriter_config.cold_open.enabled,
                    "mode": contract.screenwriter_config.cold_open.mode,
                    "scene_range": list(contract.screenwriter_config.cold_open.scene_range),
                    "duration_seconds": contract.screenwriter_config.cold_open.duration_seconds,
                },
                "pacing": {
                    "shot_duration_min": contract.director_matrix_defaults.shot_split_policy.shot_duration_min_sec,
                    "shot_duration_max": contract.director_matrix_defaults.shot_split_policy.shot_duration_max_sec,
                    "pacing_profile": raw["preset_id"],
                },
            },
            "qc_gate_thresholds": contract.qc_thresholds.model_dump(mode="json"),
        },
    }


def list_master_blueprint_presets() -> list[dict[str, Any]]:
    """Return full serialized catalog of all 5 Master Blueprint Presets for API/UI consumption."""
    out: list[dict[str, Any]] = []
    for raw in _RAW_MASTER_PRESETS:
        contract = resolve_blueprint_contract(preset_id=raw["preset_id"], total_scenes=50)
        out.append({
            "preset_id": raw["preset_id"],
            "slug": raw["slug"],
            "name": raw["name"],
            "category": raw["category"],
            "tagline": raw["tagline"],
            "description": raw["description"],
            "target_archetype": raw["target_archetype"],
            "avoid_when": raw["avoid_when"],
            "emotional_arc_thesis": raw["emotional_arc_thesis"],
            "kb_grounding": raw["kb_grounding"],
            "aspect_ratio": raw["aspect_ratio"],
            "contract": contract.model_dump(mode="json"),
        })
    return out
