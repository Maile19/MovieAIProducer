"""Polya AI Director Batch Shot Architect & Forensic Blueprint Linter.

Replaces static SHOT_CAMERA_TEMPLATES / _STYLE_FAMILY_OPTICS_DEFAULTS bypasses
with sequence-clustered (5-6 scenes/batch) Polya AI Director shot planning
backed by Port 8765 RAG, 7-Layer DaVinci Obsidian Matrix validation,
bounded retry/repair (max_retries=2), and shot-granular reference hooks.
"""

from __future__ import annotations

import logging
import math
import re
from typing import Any, Awaitable, Callable

from backend.app.domain.blueprint_presets import (
    BlueprintRuntimeContract,
    CustomReferenceHook,
    resolve_blueprint_contract,
)
from backend.app.domain.catalog import (
    ACTING_MATRIX,
    CAMERA_MATRIX,
    COMPOSITION_MATRIX,
    LENS_MATRIX,
    LIGHTING_MATRIX,
    SPEED_MATRIX,
    validate_matrix_code,
)
from backend.app.domain.director_rag import DirectorRAGClient
from backend.app.domain.time_segments import (
    LOCKED_SEGMENT_FIELDS,
    TimeSegment,
    is_oner_marker,
    normalize_time_segments,
)
from backend.app.domain.blueprint_domains import phase_blueprint_block
from backend.app.domain.master_screenwriter_blueprint import (
    clamp_shot_dialogue,
    format_scene_metadata_for_downstream,
    max_words_for_shot,
    split_dialogue_by_shot_caps,
)

logger = logging.getLogger("polya.director_blueprint")

_VALID_TRANSITIONS = {"J_CUT", "L_CUT", "HARD_CUT", "MATCH_CUT", "NONE"}
_ALL_CAMS = [c["code"] for c in CAMERA_MATRIX]
_ALL_LENSES = [l["code"] for l in LENS_MATRIX]
_ALL_COMPS = [c["code"] for c in COMPOSITION_MATRIX]
_ALL_LIGHTS = [l["code"] for l in LIGHTING_MATRIX]
_ALL_ACTS = [a["code"] for a in ACTING_MATRIX]
_ALL_SPEEDS = [s["code"] for s in SPEED_MATRIX]

_VALID_AXIS_DIRECTIONS = frozenset({"L_TO_R", "R_TO_L", "CENTER"})
_VALID_MOTION_BUDGETS = frozenset({"STATIC", "SUBTLE", "MODERATE", "KINETIC"})
_KINETIC_CAM_CODES = frozenset(
    {"#Cam 18", "#Cam 19", "#Cam 20", "#Cam 21", "#Cam 22", "#Cam 23", "#Cam 24", "#Cam 25", "#Cam 28", "#Cam 30"}
)
_STATIC_CAM_CODES = frozenset({"#Cam 17", "#Cam 29", "#Cam 34"})
_AXIS_DIALOGUE_CAM_CODES = frozenset({"#Cam 11", "#Cam 31"})
_ACTION_BEAT_RE = re.compile(
    r"\b(chase|pursue|pursuit|sprint|run|escape|gunship|gunships|explosion|explosions|"
    r"combat|fight|ambush|crash|dodge|battle|flee|raid)\b",
    re.IGNORECASE,
)
_DIALOGUE_BEAT_RE = re.compile(
    r"\b(whisper|confess|argue|conversation|dialogue|interrogate|plead|negotiate|reveal)\b",
    re.IGNORECASE,
)


def normalize_camera_choreography(raw: Any) -> dict[str, Any] | None:
    """Validate/normalize optional ``camera_choreography`` inside ``fg_bg_layers``."""
    if raw is None:
        return None
    if not isinstance(raw, dict):
        raise ValueError("camera_choreography must be a dict or None")

    out: dict[str, Any] = {}
    if "motivation" in raw and raw["motivation"] is not None:
        out["motivation"] = str(raw["motivation"]).strip()
    if "axis_direction" in raw and raw["axis_direction"] is not None:
        axis = str(raw["axis_direction"]).strip().upper()
        if axis:
            if axis not in _VALID_AXIS_DIRECTIONS:
                raise ValueError(
                    f"Invalid axis_direction {axis!r}; expected one of {sorted(_VALID_AXIS_DIRECTIONS)}"
                )
            out["axis_direction"] = axis
    if "start_framing" in raw and raw["start_framing"] is not None:
        out["start_framing"] = str(raw["start_framing"]).strip()
    if "end_framing" in raw and raw["end_framing"] is not None:
        out["end_framing"] = str(raw["end_framing"]).strip()
    if "motion_budget" in raw and raw["motion_budget"] is not None:
        budget = str(raw["motion_budget"]).strip().upper()
        if budget:
            if budget not in _VALID_MOTION_BUDGETS:
                raise ValueError(
                    f"Invalid motion_budget {budget!r}; expected one of {sorted(_VALID_MOTION_BUDGETS)}"
                )
            out["motion_budget"] = budget
    return out or None


def attach_camera_choreography(
    fg_bg_layers: dict[str, Any] | None,
    raw_choreography: Any,
) -> dict[str, Any]:
    """Attach normalized ``camera_choreography`` to ``fg_bg_layers`` without dropping existing keys."""
    layers = dict(fg_bg_layers or {})
    norm = normalize_camera_choreography(raw_choreography)
    if norm is not None:
        layers["camera_choreography"] = norm
    return layers


def _select_beat_aware_camera_and_speed(
    sc: dict[str, Any],
    idx: int,
    allowed_cams: list[str],
    allowed_speeds: list[str],
    recent_cams: list[str],
) -> tuple[str, str]:
    """Select beat-motivated camera_code and speed_code instead of blind modulo cycling."""
    text = f"{sc.get('slugline') or ''} {sc.get('narrative_goal') or ''}"
    has_dialogue = bool(str(sc.get("dialogue") or "").strip())
    is_action = bool(_ACTION_BEAT_RE.search(text))
    is_dialogue = (not is_action) and (bool(_DIALOGUE_BEAT_RE.search(text)) or has_dialogue)

    if is_action:
        cam_prefs = ["#Cam 18", "#Cam 24", "#Cam 21", "#Cam 25", "#Cam 19"]
        spd_prefs = ["#Speed 04", "#Speed 03"]
    elif is_dialogue:
        cam_prefs = ["#Cam 11", "#Cam 03", "#Cam 04", "#Cam 31", "#Cam 02"]
        spd_prefs = ["#Speed 02", "#Speed 01", "#Speed 03"]
    else:
        cam_prefs = ["#Cam 33", "#Cam 07", "#Cam 04", "#Cam 19"]
        spd_prefs = ["#Speed 02", "#Speed 03"]

    cam_pool = [c for c in cam_prefs if c in allowed_cams] or allowed_cams
    chosen_cam = cam_pool[idx % len(cam_pool)]
    if len(recent_cams) >= 2 and recent_cams[-1] == chosen_cam and recent_cams[-2] == chosen_cam:
        for alt in cam_pool:
            if alt != chosen_cam:
                chosen_cam = alt
                break

    spd_pool = [s for s in spd_prefs if s in allowed_speeds] or allowed_speeds
    chosen_speed = spd_pool[idx % len(spd_pool)]
    return chosen_cam, chosen_speed

_DIRECTOR_BATCH_SYSTEM_PROMPT = """You are Polya AI Director — Chief Cinematographer & Shot Architect for DaVinci Obsidian AI Studio.
Your mandate is to translate Screenwriter scenes into shot-by-shot 7-Layer DaVinci Obsidian Matrix plans.
Rules:
1. Respect the active BlueprintRuntimeContract: use ONLY allowed #Cam, #Lens, #Comp, #Light, #Act, and #Speed codes, and NEVER use forbidden #Cam codes.
2. Honor the Act's target shot density (auto-split shot count & duration sum matching scene.duration_target exactly).
3. Enforce editorial continuity: apply J_CUT (negative audio_lead_seconds), L_CUT (positive audio_lead_seconds), MATCH_CUT (visual geometry/motif continuity), or HARD_CUT per transition_rules.
4. If spoken_dialogue_allowed is false (Non-Verbal mode), emit ZERO spoken words; write expressive [SFX: ...] or [VOCALIZATION: ...] cues only.
5. Output STRICT valid JSON only. No markdown prose outside JSON.
6. Every shot MUST include time_segments: contiguous beats covering duration_seconds exactly (first start_sec=0.0, last end_sec=duration_seconds, no gaps/overlaps, each segment >= 1.0s). Segment fields: start_sec, end_sec, action (required visual beat, never copy the dialogue line here), atmosphere (environment motion), fg_description, bg_description, camera_motion, framing (shot-size/lens/DOF progression), speed_code, ambience, foley, sfx, dialogue with optional dialogue_start_sec/dialogue_end_sec offsets inside the segment, continuity_delta (only when wardrobe/state changes mid-shot), transition_type.
7. Standard-shot camera lock: segments must NOT override camera_code/lens_code/comp_code/light_code/act_code; only action, camera_motion, speed_code, dialogue, and transition_type may vary per beat. ONER scenes (is_oner / visceral_oner) MAY override camera_code and lens_code per segment."""


def _count_spoken_words(text: str | None) -> int:
    if not text:
        return 0
    spoken_only = re.sub(r"\[[^\]]*\]|\([^)]*\)", " ", str(text)).strip()
    words = re.findall(r"[A-Za-z0-9]+(?:['’-][A-Za-z0-9]+)*", spoken_only)
    return len(words)


def _source_is_oner(source: dict[str, Any] | None) -> bool:
    """Oner marker from a scene/shot dict: flag, coverage style, or layers."""
    if not isinstance(source, dict):
        return False
    if source.get("is_oner") is True:
        return True
    if str(source.get("coverage_style") or "").strip().lower() == "visceral_oner":
        return True
    layers = source.get("fg_bg_layers")
    return is_oner_marker(layers if isinstance(layers, dict) else {})


def _raw_time_segments(source: dict[str, Any]) -> Any:
    if isinstance(source.get("time_segments"), list):
        return source.get("time_segments")
    layers = source.get("fg_bg_layers")
    if isinstance(layers, dict):
        return layers.get("time_segments")
    return None


def repair_shot_time_segments(
    raw_segments: Any,
    duration_seconds: float,
    *,
    is_oner: bool = False,
    fallback_action: str = "",
    fallback_dialogue: str | None = None,
) -> list[dict[str, Any]]:
    """Normalize LLM segments, else deterministic single full-shot segment."""
    duration = round(float(duration_seconds), 4)
    if isinstance(raw_segments, list) and raw_segments:
        try:
            normalized = normalize_time_segments(
                raw_segments, duration, is_oner=is_oner
            )
            return [seg.model_dump() for seg in normalized]
        except (ValueError, TypeError):
            pass
    return [
        TimeSegment(
            start_sec=0.0,
            end_sec=duration,
            action=str(fallback_action or "").strip(),
            dialogue=fallback_dialogue,
        ).model_dump()
    ]


class ForensicBlueprintLinter:
    """Deterministic pre-persistence linter verifying Screenwriter + Director outputs against contract invariants."""

    @staticmethod
    def lint_director_batch(
        scenes: list[dict[str, Any]],
        scene_plans_by_num: dict[int, list[dict[str, Any]]],
        contract: BlueprintRuntimeContract,
        act_number: int,
    ) -> tuple[list[str], list[str]]:
        """Return (critical_errors, soft_warnings) for a batch of scenes and shot plans."""
        critical_errors: list[str] = []
        soft_warnings: list[str] = []

        dir_cfg = contract.director_matrix_defaults
        dlg_cfg = contract.screenwriter_config.dialogue_calibration
        tr_cfg = contract.transition_rules
        allowed_speeds = set(
            dir_cfg.speed_progression_by_act.get(str(act_number))
            or dir_cfg.speed_progression_by_act.get("1")
            or _ALL_SPEEDS
        )
        forbidden_cams = set(dir_cfg.forbidden_cams)
        recent_cams: list[str] = []

        for sc in scenes:
            s_num = int(sc["scene_number"])
            dur_target = float(sc.get("duration_target") or 10.0)
            shots = scene_plans_by_num.get(s_num) or []
            if not shots:
                critical_errors.append(f"Scene {s_num}: missing shot plan from Director.")
                continue

            total_dur = round(sum(float(sh.get("duration_seconds") or 0.0) for sh in shots), 2)
            if abs(total_dur - dur_target) > 0.6:
                critical_errors.append(
                    f"Scene {s_num}: shot duration sum ({total_dur}s) != scene duration_target ({dur_target}s)."
                )
            prev_axis_in_scene: str | None = None

            scene_spoken_words = 0
            has_bridge = False
            # Act 2-4 quality patch: duplicate dialogue chunk across shots = critical.
            _seen_dlg: list[str] = []
            for _sh in shots:
                if not isinstance(_sh, dict):
                    continue
                _d = _sh.get("dialogue")
                if _d is None:
                    continue
                _t = str(_d).strip().lower()
                if _t and any(_t == _p or (len(_p) >= 12 and (_t in _p or _p in _t)) for _p in _seen_dlg):
                    critical_errors.append(
                        f"Scene {s_num}: duplicate dialogue chunk repeated across shots in same scene."
                    )
                    break
                if _t:
                    _seen_dlg.append(_t)
            for idx, sh in enumerate(shots, start=1):
                for layer, key in (
                    ("cam", "camera_code"),
                    ("lens", "lens_code"),
                    ("comp", "comp_code"),
                    ("light", "light_code"),
                    ("act", "act_code"),
                    ("speed", "speed_code"),
                ):
                    raw_val = sh.get(key)
                    try:
                        canon = validate_matrix_code(layer, str(raw_val or ""))
                    except ValueError:
                        canon = None
                    if not canon:
                        critical_errors.append(
                            f"Scene {s_num} Shot {idx}: invalid {key} '{raw_val}'."
                        )

                cam = str(sh.get("camera_code") or "").strip()
                if cam in forbidden_cams:
                    critical_errors.append(
                        f"Scene {s_num} Shot {idx}: camera_code {cam} is forbidden by preset '{contract.preset_id}'."
                    )

                spd = str(sh.get("speed_code") or "").strip()
                if spd and spd not in allowed_speeds:
                    soft_warnings.append(
                        f"Scene {s_num} Shot {idx}: speed {spd} outside Act {act_number} progression {sorted(allowed_speeds)}."
                    )

                trans = str(sh.get("transition_type") or "NONE").strip().upper()
                if trans not in _VALID_TRANSITIONS:
                    critical_errors.append(
                        f"Scene {s_num} Shot {idx}: invalid transition_type '{trans}'."
                    )
                elif trans != "NONE":
                    has_bridge = True

                dlg = sh.get("dialogue")
                wc = _count_spoken_words(dlg)
                scene_spoken_words += wc
                _shot_dur = float(sh.get("duration_seconds") or 0.0)
                if dlg_cfg.spoken_dialogue_allowed and wc > 0 and _shot_dur > 0:
                    _cap = max_words_for_shot(_shot_dur, dlg_cfg.wps_max)
                    if wc > _cap:
                        soft_warnings.append(
                            f"Scene {s_num} Shot {idx}: spoken words ({wc}w) exceed per-shot WPS cap { _cap}w for {_shot_dur:.1f}s @ {dlg_cfg.wps_max:.1f} wps (floor)."
                        )
                if not dlg_cfg.spoken_dialogue_allowed and wc > 0:
                    critical_errors.append(
                        f"Scene {s_num} Shot {idx}: spoken words ({wc}w) violate non-verbal preset lock."
                    )

                # Phase 2: time-coded segment validation (when present).
                raw_segs = _raw_time_segments(sh)
                if raw_segs is not None:
                    shot_is_oner = _source_is_oner(sc) or _source_is_oner(sh)
                    if not isinstance(raw_segs, list) or not raw_segs:
                        critical_errors.append(
                            f"Scene {s_num} Shot {idx}: invalid time_segments (must be a non-empty list)."
                        )
                    else:
                        starts: list[float] = []
                        parse_ok = True
                        for seg in raw_segs:
                            if not isinstance(seg, dict):
                                parse_ok = False
                                break
                            try:
                                starts.append(float(seg.get("start_sec")))
                            except (TypeError, ValueError):
                                parse_ok = False
                                break
                        if not parse_ok:
                            critical_errors.append(
                                f"Scene {s_num} Shot {idx}: invalid time_segments (each segment needs numeric start_sec/end_sec)."
                            )
                        elif starts != sorted(starts):
                            critical_errors.append(
                                f"Scene {s_num} Shot {idx}: time_segments out of order (start_sec must increase monotonically)."
                            )
                        elif not shot_is_oner and any(
                            isinstance(seg, dict) and seg.get(field)
                            for seg in raw_segs
                            for field in LOCKED_SEGMENT_FIELDS
                        ):
                            critical_errors.append(
                                f"Scene {s_num} Shot {idx}: segment camera/lens override violates camera lock on a standard shot (only action, camera_motion, and speed_code may vary; Oner shots exempt)."
                            )
                        else:
                            try:
                                normalized_segs = normalize_time_segments(
                                    raw_segs,
                                    float(sh.get("duration_seconds") or 0.0),
                                    is_oner=shot_is_oner,
                                )
                            except (ValueError, TypeError) as exc:
                                critical_errors.append(
                                    f"Scene {s_num} Shot {idx}: invalid time_segments: {exc}"
                                )
                            else:
                                for seg_idx, seg in enumerate(normalized_segs, start=1):
                                    if not (seg.action or "").strip():
                                        soft_warnings.append(
                                            f"Scene {s_num} Shot {idx} segment {seg_idx}: empty visual action."
                                        )
                                    seg_words = _count_spoken_words(seg.dialogue)
                                    effective_dur = seg.duration_sec
                                    ds, de = seg.dialogue_start_sec, seg.dialogue_end_sec
                                    if ds is not None or de is not None:
                                        if (
                                            ds is None
                                            or de is None
                                            or not (0.0 <= ds < de <= seg.duration_sec + 0.1)
                                        ):
                                            if ds == 0.0 and de == 0.0:
                                                # Auto-repair empty dialogue windows
                                                seg.dialogue_start_sec = None
                                                seg.dialogue_end_sec = None
                                                effective_dur = seg.duration_sec
                                            else:
                                                soft_warnings.append(
                                                    f"Scene {s_num} Shot {idx} segment {seg_idx}: dialogue window ({ds}-{de}) outside segment window (0.0-{seg.duration_sec:.1f}s)."
                                                )
                                        else:
                                            effective_dur = round(float(de) - float(ds), 4)
                                    if seg_words == 0:
                                        continue
                                    if not dlg_cfg.spoken_dialogue_allowed:
                                        critical_errors.append(
                                            f"Scene {s_num} Shot {idx} segment {seg_idx}: spoken words ({seg_words}w) violate non-verbal preset lock."
                                        )
                                    else:
                                        seg_allowed = max(
                                            2,
                                            int(math.ceil(effective_dur * dlg_cfg.wps_max)),
                                        )
                                        if seg_words > seg_allowed:
                                            soft_warnings.append(
                                                f"Scene {s_num} Shot {idx} segment {seg_idx}: spoken words ({seg_words}w) exceed {dlg_cfg.wps_max:.1f} WPS envelope for {effective_dur:.1f}s range ({seg_allowed}w)."
                                            )

            if dlg_cfg.spoken_dialogue_allowed and scene_spoken_words > 0:
                max_allowed = max(4, int(math.ceil(dur_target * dlg_cfg.wps_max)) + 2)
                if scene_spoken_words > max_allowed:
                    soft_warnings.append(
                        f"Scene {s_num}: spoken words ({scene_spoken_words}w) exceed {dlg_cfg.wps_max:.1f} WPS envelope ({max_allowed}w)."
                    )
                if tr_cfg.dialogue_carry_over and not has_bridge:
                    soft_warnings.append(
                        f"Scene {s_num}: spoken dialogue present without J_CUT/L_CUT/MATCH_CUT bridge."
                    )

            # Phase 3 choreography checks (contradictory camera/speed, monotony, 180° axis)
            for idx, sh in enumerate(shots, start=1):
                raw_cam = str(sh.get("camera_code") or "").strip()
                raw_spd = str(sh.get("speed_code") or "").strip()
                if raw_cam in _KINETIC_CAM_CODES and raw_spd == "#Speed 01":
                    soft_warnings.append(
                        f"Scene {s_num} Shot {idx}: contradictory camera/speed pair ({raw_cam} with {raw_spd} Static)."
                    )
                elif raw_cam in _STATIC_CAM_CODES and raw_spd == "#Speed 04":
                    soft_warnings.append(
                        f"Scene {s_num} Shot {idx}: contradictory camera/speed pair ({raw_cam} with {raw_spd} High-Octane Action)."
                    )

                if raw_cam:
                    recent_cams.append(raw_cam)
                    if (
                        len(recent_cams) >= 3
                        and recent_cams[-1] == recent_cams[-2] == recent_cams[-3]
                    ):
                        soft_warnings.append(
                            f"Scene {s_num} Shot {idx}: camera monotony ({raw_cam} repeated 3+ consecutive shots)."
                        )

                raw_choreo = sh.get("camera_choreography")
                if raw_choreo is None and isinstance(sh.get("fg_bg_layers"), dict):
                    raw_choreo = sh["fg_bg_layers"].get("camera_choreography")
                if isinstance(raw_choreo, dict):
                    cur_axis = str(raw_choreo.get("axis_direction") or "").strip().upper()
                    if cur_axis in ("L_TO_R", "R_TO_L"):
                        if (
                            raw_cam in _AXIS_DIALOGUE_CAM_CODES
                            and prev_axis_in_scene in ("L_TO_R", "R_TO_L")
                            and cur_axis != prev_axis_in_scene
                        ):
                            soft_warnings.append(
                                f"Scene {s_num} Shot {idx}: 180-degree axis flip ({prev_axis_in_scene} -> {cur_axis}) on {raw_cam}."
                            )
                        prev_axis_in_scene = cur_axis
                    elif cur_axis == "CENTER":
                        prev_axis_in_scene = None

        return critical_errors, soft_warnings


class PolyaDirectorBlueprintEngine:
    """Sequence-clustered Polya AI Director shot planner with bounded retry/repair."""

    # 10 scenes per director LLM call (was 5): halves shot-planning calls
    # per range; the RAG retrieve stays once per range.
    BATCH_SIZE = 10
    MAX_RETRIES = 2

    def __init__(
        self,
        llm_caller: Callable[[list[dict[str, str]], bool], Awaitable[dict[str, Any]]] | None = None,
    ):
        self._llm_caller = llm_caller

    async def _invoke_llm(self, messages: list[dict[str, str]]) -> dict[str, Any]:
        if self._llm_caller is not None:
            return await self._llm_caller(messages, True)
        from backend.app.domain.screenwriter import PolyaScreenwriterEngine
        engine = PolyaScreenwriterEngine()
        return await engine._call_llm(messages, retry_on_parse_error=True, phase="director")

    @staticmethod
    def _expected_shots_for_scene(
        scene: dict[str, Any],
        contract: BlueprintRuntimeContract,
        act_number: int,
        auto_split_shots: bool,
        legacy_preset_data: dict[str, Any] | None = None,
    ) -> list[float]:
        dur = min(10.0, max(1.0, float(scene.get("duration_target") or 10.0)))
        if not auto_split_shots:
            return [round(dur, 1)]

        # Respect explicit legacy cold-open 2-shot structure when legacy preset is active
        if legacy_preset_data:
            legacy_co = (legacy_preset_data.get("storyboard_defaults") or {}).get("cold_open_30s") or {}
            if legacy_co.get("enabled") and int(scene["scene_number"]) in (1, 2, 3) and dur <= 10.0:
                return [5.0, 5.0]

        policy = contract.director_matrix_defaults.shot_split_policy
        target_cnt = int(policy.shots_per_scene_by_act.get(str(act_number), 2))
        if dur <= 5.0:
            cnt = 1
        elif dur <= 10.0:
            cnt = min(max(1, target_cnt), 3)
        else:
            cnt = min(max(1, target_cnt), 3)

        if cnt == 1:
            return [round(dur, 1)]
        per = round(dur / cnt, 1)
        durations = [per] * cnt
        diff = round(dur - sum(durations), 1)
        durations[-1] = round(durations[-1] + diff, 1)
        return durations

    @staticmethod
    def _split_dialogue_across_shots(
        dialogue: str,
        shot_count: int,
        shot_durations: list[float] | None = None,
        wps: float = 2.8,
    ) -> list[str | None]:
        """Split scene dialogue across shots under per-shot floor WPS caps.

        shot_durations/wps are additive: legacy callers pass only
        (dialogue, shot_count) and get an even 5s-per-shot assumption.
        """
        raw = (dialogue or "").strip()
        n = max(1, int(shot_count or 1))
        if not raw:
            return [None] * n
        if shot_durations and len(shot_durations) == n:
            # Explicit durations: clause-preserving packing under caps.
            return split_dialogue_by_shot_caps(raw, list(shot_durations), wps)
        # Legacy callers (no durations): even word-split assumed 5s shots,
        # still clamped to the 14w per-shot cap by the splitter.
        return split_dialogue_by_shot_caps(raw, [5.0] * n, wps, distribute=True)

    @staticmethod
    def _apply_reference_hooks(
        shots: list[dict[str, Any]],
        hook: CustomReferenceHook | None,
    ) -> list[dict[str, Any]]:
        if not hook or not shots:
            return shots
        prim_layers = dict(shots[0].get("fg_bg_layers") or {})
        if hook.scene_preview_bg:
            prim_layers["preview_url"] = hook.scene_preview_bg.strip()
            prim_layers["preview_provider"] = "blueprint_hook"
        elif hook.background_url_or_env_code:
            val = hook.background_url_or_env_code.strip()
            if val.startswith("#Env") or val.startswith("#ENV"):
                prim_layers["environment_code"] = val
            else:
                prim_layers["preview_url"] = val
                prim_layers["preview_provider"] = "blueprint_hook"
        if hook.director_note:
            prim_layers["director_reference_note"] = hook.director_note.strip()
        shots[0]["fg_bg_layers"] = prim_layers

        for sh in shots:
            s_key = str(sh.get("shot_number"))
            bg_val = hook.shot_backgrounds.get(s_key)
            if bg_val:
                layers = dict(sh.get("fg_bg_layers") or {})
                layers["custom_background"] = bg_val.strip()
                layers["background_source"] = "custom"
                sh["fg_bg_layers"] = layers
        return shots

    @classmethod
    def _deterministic_schema_repair(
        cls,
        scenes: list[dict[str, Any]],
        raw_plans: dict[int, list[dict[str, Any]]],
        contract: BlueprintRuntimeContract,
        act_number: int,
        auto_split_shots: bool,
        rag_shots: list[dict[str, Any]],
        hooks_by_scene: dict[int, CustomReferenceHook],
        legacy_preset_data: dict[str, Any] | None = None,
    ) -> dict[int, list[dict[str, Any]]]:
        """Coerce any missing or invalid Director fields strictly to the active preset contract."""
        dir_cfg = contract.director_matrix_defaults
        tr_cfg = contract.transition_rules
        dlg_cfg = contract.screenwriter_config.dialogue_calibration

        allowed_cams = [c for c in dir_cfg.allowed_cams if c not in dir_cfg.forbidden_cams] or _ALL_CAMS[:4]
        allowed_lenses = dir_cfg.allowed_lenses or _ALL_LENSES[:2]
        allowed_comps = dir_cfg.allowed_comps or _ALL_COMPS[:2]
        allowed_lights = dir_cfg.allowed_lights or _ALL_LIGHTS[:2]
        allowed_acts = dir_cfg.allowed_acts or _ALL_ACTS[:2]
        allowed_speeds = (
            dir_cfg.speed_progression_by_act.get(str(act_number))
            or dir_cfg.speed_progression_by_act.get("1")
            or ["#Speed 03"]
        )

        # Optional legacy cinematography_matrix fallback (for backward compatibility with legacy kids seed)
        legacy_raw_touch = (
            (legacy_preset_data or {})
            .get("bible_blueprint", {})
            .get("style_parameters", {})
            .get("cinematography_matrix", {})
            .get("raw_authentic_touch", {})
        )

        rag_matrix_pool: list[dict[str, str]] = [
            s.get("matrix_codes") or {}
            for s in rag_shots
            if isinstance(s, dict) and isinstance(s.get("matrix_codes"), dict)
        ]

        repaired: dict[int, list[dict[str, Any]]] = {}
        recent_repair_cams: list[str] = []
        for sc in scenes:
            s_num = int(sc["scene_number"])
            shot_durs = cls._expected_shots_for_scene(
                sc, contract, act_number, auto_split_shots, legacy_preset_data=legacy_preset_data
            )
            dlg_parts = cls._split_dialogue_across_shots(
                str(sc.get("dialogue") or ""), len(shot_durs), shot_durs, dlg_cfg.wps_max
            )
            cand_list = raw_plans.get(s_num) or []

            built_shots: list[dict[str, Any]] = []
            for idx, dur_sec in enumerate(shot_durs):
                cand = cand_list[idx] if idx < len(cand_list) and isinstance(cand_list[idx], dict) else {}
                rag_mc = rag_matrix_pool[(s_num + idx) % len(rag_matrix_pool)] if rag_matrix_pool else {}

                def _pick(layer: str, key: str, allowed: list[str], fallback_idx: int) -> str:
                    for src in (cand.get(key), rag_mc.get(key)):
                        if src:
                            try:
                                c = validate_matrix_code(layer, str(src))
                                if c and (layer != "cam" or c not in dir_cfg.forbidden_cams):
                                    return c
                            except ValueError:
                                pass
                    return allowed[fallback_idx % len(allowed)]

                beat_cam, beat_speed = _select_beat_aware_camera_and_speed(
                    sc, idx, allowed_cams, allowed_speeds, recent_repair_cams
                )
                cam_code = (
                    _pick("cam", "camera_code", allowed_cams, s_num + idx)
                    if (cand.get("camera_code") or rag_mc.get("camera_code"))
                    else beat_cam
                )
                recent_repair_cams.append(cam_code)
                lens_code = _pick("lens", "lens_code", allowed_lenses, s_num + idx)
                comp_code = _pick("comp", "comp_code", allowed_comps, idx)
                light_code = _pick("light", "light_code", allowed_lights, act_number + idx)
                act_code = _pick("act", "act_code", allowed_acts, s_num + idx)
                speed_code = (
                    _pick("speed", "speed_code", allowed_speeds, idx)
                    if (cand.get("speed_code") or rag_mc.get("speed_code"))
                    else beat_speed
                )

                # Legacy kids cold-open cinematography_matrix alignment if legacy seed is used
                if legacy_raw_touch and s_num in (1, 2, 3):
                    hook_cams = legacy_raw_touch.get("hook_cameras") or []
                    react_cam = legacy_raw_touch.get("reaction_camera") or {}
                    if s_num == 1 and idx < len(hook_cams) and hook_cams[idx].get("code"):
                        cam_code = hook_cams[idx]["code"]
                    elif s_num == 2 and idx == 0 and react_cam.get("code"):
                        cam_code = react_cam["code"]

                raw_trans = str(cand.get("transition_type") or "").strip().upper()
                if raw_trans not in _VALID_TRANSITIONS or raw_trans == "NONE":
                    if s_num in (3,) and idx == len(shot_durs) - 1 and legacy_raw_touch:
                        raw_trans = "L_CUT"
                    elif idx == 0:
                        raw_trans = tr_cfg.primary_transition
                    elif idx == len(shot_durs) - 1:
                        raw_trans = tr_cfg.secondary_transition
                    else:
                        raw_trans = "HARD_CUT"

                lead_sec = cand.get("audio_lead_seconds")
                if lead_sec is None:
                    if raw_trans == "J_CUT":
                        lead_sec = tr_cfg.j_cut_offset_sec
                    elif raw_trans == "L_CUT":
                        lead_sec = tr_cfg.l_cut_offset_sec
                    else:
                        lead_sec = 0.0

                shot_dlg = cand.get("dialogue") if cand.get("dialogue") is not None else dlg_parts[idx]
                if shot_dlg and dlg_cfg.spoken_dialogue_allowed:
                    shot_dlg = clamp_shot_dialogue(str(shot_dlg), dur_sec, dlg_cfg.wps_max)
                if not dlg_cfg.spoken_dialogue_allowed:
                    if not shot_dlg or _count_spoken_words(shot_dlg) > 0:
                        beat_words = " ".join(str(sc.get("narrative_goal") or "kinetic action").split()[:8])
                        shot_dlg = f"[SFX: Physical pantomime foley — {beat_words}]"
                elif shot_dlg is None and (not any(dlg_parts) or (legacy_raw_touch and s_num in (1, 2, 3))):
                    beat_words = " ".join(str(sc.get("narrative_goal") or "SCENE").split()[:6])
                    shot_dlg = f"[SFX: Atmospheric audio bridge — {beat_words}]"

                layers: dict[str, Any] = {
                    "audio_lead_seconds": float(lead_sec),
                    "transition_policy": raw_trans,
                }
                _md_summary = format_scene_metadata_for_downstream(sc.get("scene_metadata") or {})
                if _md_summary:
                    layers["scene_metadata_summary"] = _md_summary
                    layers["plant_phrases"] = list((sc.get("scene_metadata") or {}).get("plant_phrases") or [])
                    layers["payoff_targets"] = list((sc.get("scene_metadata") or {}).get("payoff_targets") or [])
                    layers["retention_mechanisms"] = list(
                        (sc.get("scene_metadata") or {}).get("retention_mechanisms")
                        or (sc.get("scene_metadata") or {}).get("mechanic_labels")
                        or []
                    )
                if cand.get("visual_motif_cue") or sc.get("visual_motif_cue"):
                    layers["visual_motif_cue"] = str(cand.get("visual_motif_cue") or sc.get("visual_motif_cue"))
                raw_choreo = cand.get("camera_choreography") or (
                    cand.get("fg_bg_layers", {}).get("camera_choreography")
                    if isinstance(cand.get("fg_bg_layers"), dict)
                    else None
                )
                if raw_choreo is not None:
                    try:
                        layers = attach_camera_choreography(layers, raw_choreo)
                    except ValueError:
                        pass

                repair_is_oner = _source_is_oner(sc) or _source_is_oner(cand)
                repaired_segments = repair_shot_time_segments(
                    _raw_time_segments(cand),
                    dur_sec,
                    is_oner=repair_is_oner,
                    fallback_action=str(
                        cand.get("action") or sc.get("narrative_goal") or ""
                    ).strip(),
                    fallback_dialogue=str(shot_dlg) if shot_dlg else None,
                )
                layers["time_segments"] = repaired_segments
                if repair_is_oner:
                    layers["is_oner"] = True

                built_shots.append({
                    "shot_number": idx + 1,
                    "duration_seconds": dur_sec,
                    "camera_code": cam_code,
                    "lens_code": lens_code,
                    "comp_code": comp_code,
                    "light_code": light_code,
                    "act_code": act_code,
                    "speed_code": speed_code,
                    "dialogue": shot_dlg,
                    "transition_type": raw_trans,
                    "fg_bg_layers": layers,
                    "time_segments": repaired_segments,
                })

            repaired[s_num] = cls._apply_reference_hooks(built_shots, hooks_by_scene.get(s_num))
        return repaired

    async def plan_act_shots(
        self,
        *,
        scenes: list[dict[str, Any]],
        act_number: int,
        contract: BlueprintRuntimeContract | None = None,
        auto_split_shots: bool = True,
        style_code: str | None = None,
        legacy_preset_data: dict[str, Any] | None = None,
        technique_slugs: list[str] | tuple[str, ...] | None = None,
        db_blueprint: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        """Plan full 7-Layer DaVinci Matrix shots for all scenes in an Act via sequence-cluster batches."""
        eff_contract = contract or resolve_blueprint_contract(
            preset_id=None,
            total_scenes=max(50, len(scenes) * 4),
            project_style_code=style_code,
            db_blueprint=db_blueprint,
        )
        eff_style = style_code or eff_contract.director_matrix_defaults.default_style_code

        hooks_by_scene: dict[int, CustomReferenceHook] = {
            h.scene_number: h for h in (eff_contract.user_overrides.custom_reference_hooks or [])
        }

        all_shots_by_scene: dict[int, list[dict[str, Any]]] = {}
        rag_telemetry: list[dict[str, Any]] = []
        soft_warnings: list[str] = []
        repaired_scenes: list[int] = []
        batches_executed = 0

        for start_idx in range(0, len(scenes), self.BATCH_SIZE):
            batch = scenes[start_idx : start_idx + self.BATCH_SIZE]
            batches_executed += 1

            beat_summary = " | ".join(
                f"Sc{sc['scene_number']}: {sc.get('slugline', '')} - {str(sc.get('narrative_goal', ''))[:90]}"
                for sc in batch
            )
            rag_res = await DirectorRAGClient.retrieve(
                scene_beat=beat_summary,
                style_code=eff_style,
                engine="veo",
                top_k=6,
                technique_slugs=technique_slugs,
            )
            if isinstance(rag_res.get("telemetry"), dict):
                rag_telemetry.append({
                    **rag_res["telemetry"],
                    "batch_scenes": [int(s["scene_number"]) for s in batch],
                })

            rag_shots = rag_res.get("shots") or []
            rag_context_str = DirectorRAGClient.format_act_context(rag_res)

            scene_specs_lines: list[str] = []
            for sc in batch:
                s_num = int(sc["scene_number"])
                shot_durs = self._expected_shots_for_scene(
                    sc, eff_contract, act_number, auto_split_shots, legacy_preset_data=legacy_preset_data
                )
                hook = hooks_by_scene.get(s_num)
                hook_str = f" | REF_HOOK: {hook.model_dump(mode='json')}" if hook else ""
                oner_str = (
                    " | ONER: true (segments MAY override camera_code/lens_code)"
                    if _source_is_oner(sc)
                    else " | ONER: false (standard camera lock on segments)"
                )
                _caps = [max_words_for_shot(d, eff_contract.screenwriter_config.dialogue_calibration.wps_max) for d in shot_durs]
                _md = format_scene_metadata_for_downstream(sc.get("scene_metadata") or {})
                scene_specs_lines.append(
                    f"- Scene {s_num} (duration={sc.get('duration_target', 10.0)}s, required_shots={len(shot_durs)} {shot_durs}, "
                    f"WPS_WORD_CAPS={_caps} words per shot @ {eff_contract.screenwriter_config.dialogue_calibration.wps_max:.1f} wps): "
                    f"{sc.get('slugline')} | Goal: {sc.get('narrative_goal')} | Dialogue: {sc.get('dialogue', '')} "
                    f"| Intent: {sc.get('transition_intent', '')}{hook_str}{oner_str}"
                    + (f" | SCENE_METADATA (canonical plants/payoffs must stay literally visible/in action in the relevant shot): {_md}" if _md else "")
                )

            dir_cfg = eff_contract.director_matrix_defaults
            tr_cfg = eff_contract.transition_rules
            dlg_cfg = eff_contract.screenwriter_config.dialogue_calibration
            act_speeds = dir_cfg.speed_progression_by_act.get(str(act_number), ["#Speed 03"])
            _bp_manifest = eff_contract.blueprint_manifest if isinstance(getattr(eff_contract, "blueprint_manifest", None), dict) else {}
            _bp_block = str(_bp_manifest.get("prompt_block") or "").strip()
            if _bp_manifest and not _bp_block:
                raise RuntimeError(
                    "Selected screenwriter blueprint has no prompt_block; "
                    "refusing director generation without the selected blueprint."
                )
            director_blueprint_block = (
                f"[MASTER BLUEPRINT (ACTIVE DB)]\n{phase_blueprint_block(_bp_manifest, phase='director')}\n"
                if _bp_block
                else ""
            )

            base_prompt = (
                f"POLYA AI DIRECTOR BATCH SHOT ARCHITECTURE (Act {act_number} | Preset: {eff_contract.name})\n"
                f"Active #Style: {eff_style}\n"
                f"Allowed #Cam: {dir_cfg.allowed_cams}\n"
                f"FORBIDDEN #Cam: {dir_cfg.forbidden_cams}\n"
                f"Allowed #Lens: {dir_cfg.allowed_lenses} | Allowed #Comp: {dir_cfg.allowed_comps}\n"
                f"Allowed #Light: {dir_cfg.allowed_lights} | Allowed #Act: {dir_cfg.allowed_acts}\n"
                f"Act {act_number} #Speed Progression: {act_speeds}\n"
                f"Transition Grammar: primary={tr_cfg.primary_transition}, secondary={tr_cfg.secondary_transition}, "
                f"j_cut_offset={tr_cfg.j_cut_offset_sec}s, l_cut_offset={tr_cfg.l_cut_offset_sec}s, "
                f"match_cut_policy={tr_cfg.match_cut_policy}, motif={tr_cfg.recurring_motif_mandate}\n"
                f"Non-Verbal Lock: spoken_dialogue_allowed={dlg_cfg.spoken_dialogue_allowed}\n{director_blueprint_block}\n"
                f"[PORT 8765 DIRECTOR RAG GRAMMAR]\n{rag_context_str or 'No RAG grammar hits; adhere strictly to allowed matrices.'}\n\n"
                f"SCENES IN BATCH:\n" + "\n".join(scene_specs_lines) + "\n\n"
                "Return STRICT valid JSON:\n"
                "{\n"
                '  "scene_plans": [\n'
                "    {\n"
                '      "scene_number": 1,\n'
                '      "shots": [\n'
                "        {\n"
                '          "shot_number": 1, "duration_seconds": 5.0,\n'
                '          "camera_code": "#Cam 04", "lens_code": "#Lens 02", "comp_code": "#Comp 01",\n'
                '          "light_code": "#Light 03", "act_code": "#Act 01", "speed_code": "#Speed 03",\n'
                '          "dialogue": "...", "transition_type": "J_CUT|L_CUT|HARD_CUT|MATCH_CUT|NONE",\n'
                '          "audio_lead_seconds": -1.2, "visual_motif_cue": "...",\n'
                '          "time_segments": [{"start_sec": 0.0, "end_sec": 5.0, "action": "...", "atmosphere": "...", "camera_motion": "...", "framing": "...", "speed_code": "#Speed 03", "ambience": "...", "sfx": "...", "dialogue": "...", "dialogue_start_sec": 0.5, "dialogue_end_sec": 2.5, "transition_type": "NONE"}]\n'
                "        }\n"
                "      ]\n"
                "    }\n"
                "  ]\n"
                "}"
            )

            messages = [
                {"role": "system", "content": _DIRECTOR_BATCH_SYSTEM_PROMPT},
                {"role": "user", "content": base_prompt},
            ]

            parsed_plans: dict[int, list[dict[str, Any]]] = {}
            batch_crit: list[str] = []
            batch_warn: list[str] = []
            used_repair = False

            for attempt in range(self.MAX_RETRIES + 1):
                try:
                    llm_out = await self._invoke_llm(messages)
                except Exception as exc:
                    logger.warning("Director batch LLM call failed (attempt %d): %s", attempt + 1, exc)
                    llm_out = {}

                raw_list = llm_out.get("scene_plans") if isinstance(llm_out, dict) else None
                parsed_plans = {}
                if isinstance(raw_list, list):
                    for sp in raw_list:
                        if isinstance(sp, dict) and sp.get("scene_number") is not None:
                            try:
                                sn = int(sp["scene_number"])
                                if isinstance(sp.get("shots"), list):
                                    parsed_plans[sn] = [x for x in sp["shots"] if isinstance(x, dict)]
                            except (ValueError, TypeError):
                                continue

                batch_crit, batch_warn = ForensicBlueprintLinter.lint_director_batch(
                    batch, parsed_plans, eff_contract, act_number
                )
                if not batch_crit:
                    break

                if attempt < self.MAX_RETRIES:
                    messages.append({"role": "assistant", "content": str(llm_out)[:1200]})
                    messages.append({
                        "role": "user",
                        "content": (
                            "Forensic Linter detected critical violations in your shot plan:\n- "
                            + "\n- ".join(batch_crit[:10])
                            + "\nFix ALL violations immediately and return valid JSON with 'scene_plans'."
                        ),
                    })

            if batch_crit or len(parsed_plans) < len(batch):
                used_repair = True
                repaired_scenes.extend(int(s["scene_number"]) for s in batch)
                if batch_crit:
                    soft_warnings.append(
                        f"Batch {[int(s['scene_number']) for s in batch]} applied deterministic schema repair after max_retries={self.MAX_RETRIES}: {batch_crit[0]}"
                    )
                finalized_batch = self._deterministic_schema_repair(
                    batch,
                    parsed_plans,
                    eff_contract,
                    act_number,
                    auto_split_shots,
                    rag_shots,
                    hooks_by_scene,
                    legacy_preset_data=legacy_preset_data,
                )
            else:
                finalized_batch = {}
                for sc in batch:
                    s_num = int(sc["scene_number"])
                    shots_norm: list[dict[str, Any]] = []
                    for idx, sh in enumerate(parsed_plans[s_num], start=1):
                        trans = str(sh.get("transition_type") or eff_contract.transition_rules.primary_transition).strip().upper()
                        lead = sh.get("audio_lead_seconds")
                        if lead is None:
                            lead = (
                                eff_contract.transition_rules.j_cut_offset_sec
                                if trans == "J_CUT"
                                else (eff_contract.transition_rules.l_cut_offset_sec if trans == "L_CUT" else 0.0)
                            )
                        layers = {
                            "audio_lead_seconds": float(lead),
                            "transition_policy": trans,
                        }
                        _md_summary2 = format_scene_metadata_for_downstream(sc.get("scene_metadata") or {})
                        if _md_summary2:
                            layers["scene_metadata_summary"] = _md_summary2
                            layers["plant_phrases"] = list((sc.get("scene_metadata") or {}).get("plant_phrases") or [])
                            layers["payoff_targets"] = list((sc.get("scene_metadata") or {}).get("payoff_targets") or [])
                            layers["retention_mechanisms"] = list(
                                (sc.get("scene_metadata") or {}).get("retention_mechanisms")
                                or (sc.get("scene_metadata") or {}).get("mechanic_labels")
                                or []
                            )
                        _shot_dlg = sh.get("dialogue")
                        if _shot_dlg and eff_contract.screenwriter_config.dialogue_calibration.spoken_dialogue_allowed:
                            _shot_dlg = clamp_shot_dialogue(
                                str(_shot_dlg),
                                min(10.0, float(sh.get("duration_seconds") or 5.0)),
                                eff_contract.screenwriter_config.dialogue_calibration.wps_max,
                            )
                        if sh.get("visual_motif_cue") or sc.get("visual_motif_cue"):
                            layers["visual_motif_cue"] = str(sh.get("visual_motif_cue") or sc.get("visual_motif_cue"))
                        raw_choreo2 = sh.get("camera_choreography") or (
                            sh.get("fg_bg_layers", {}).get("camera_choreography")
                            if isinstance(sh.get("fg_bg_layers"), dict)
                            else None
                        )
                        if raw_choreo2 is not None:
                            try:
                                layers = attach_camera_choreography(layers, raw_choreo2)
                            except ValueError:
                                pass
                        shot_duration = min(10.0, float(sh.get("duration_seconds") or 5.0))
                        shot_is_oner = _source_is_oner(sc) or _source_is_oner(sh)
                        shot_segments = repair_shot_time_segments(
                            _raw_time_segments(sh),
                            shot_duration,
                            is_oner=shot_is_oner,
                            fallback_action=str(
                                sh.get("action") or sc.get("narrative_goal") or ""
                            ).strip(),
                            fallback_dialogue=str(sh.get("dialogue")) if sh.get("dialogue") else None,
                        )
                        layers["time_segments"] = shot_segments
                        if shot_is_oner:
                            layers["is_oner"] = True
                        shots_norm.append({
                            "shot_number": idx,
                            "duration_seconds": shot_duration,
                            "camera_code": validate_matrix_code("cam", str(sh.get("camera_code"))) or dir_cfg.allowed_cams[0],
                            "lens_code": validate_matrix_code("lens", str(sh.get("lens_code"))) or dir_cfg.allowed_lenses[0],
                            "comp_code": validate_matrix_code("comp", str(sh.get("comp_code"))) or dir_cfg.allowed_comps[0],
                            "light_code": validate_matrix_code("light", str(sh.get("light_code"))) or dir_cfg.allowed_lights[0],
                            "act_code": validate_matrix_code("act", str(sh.get("act_code"))) or dir_cfg.allowed_acts[0],
                            "speed_code": validate_matrix_code("speed", str(sh.get("speed_code"))) or act_speeds[0],
                            "dialogue": _shot_dlg,
                            "transition_type": trans,
                            "fg_bg_layers": layers,
                            "time_segments": shot_segments,
                        })
                    finalized_batch[s_num] = self._apply_reference_hooks(shots_norm, hooks_by_scene.get(s_num))
                if batch_warn:
                    soft_warnings.extend(batch_warn)

            all_shots_by_scene.update(finalized_batch)
            if used_repair:
                # Re-run linter post-repair so telemetry reflects final clean status
                post_crit, post_warn = ForensicBlueprintLinter.lint_director_batch(
                    batch, finalized_batch, eff_contract, act_number
                )
                if post_crit:
                    soft_warnings.extend(post_crit)
                if post_warn:
                    soft_warnings.extend(post_warn)

        return {
            "shots_by_scene": all_shots_by_scene,
            "batches_executed": batches_executed,
            "repaired_scenes": repaired_scenes,
            "soft_warnings": soft_warnings,
            "rag_telemetry": rag_telemetry,
        }
