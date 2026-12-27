"""Live Prompt Transpiler for Generative Cinematic Engines.

Translates Hollywood 12-Step creative matrices and MPB DNA variables into
style-family-safe, spec-hydrated prompt specifications for Google Veo, Flow,
Kling AI, Seedance, Runway Gen-3, OpenAI Sora, 9Router, FLUX.1, SD 3.5, and ComfyUI.
"""

import asyncio
from typing import Any

from backend.app.domain.catalog import (
    ACTING_MATRIX,
    CAMERA_MATRIX,
    COMPOSITION_MATRIX,
    LENS_MATRIX,
    LIGHTING_MATRIX,
    SPEED_MATRIX,
    STYLE_CATALOG,
)
from backend.app.domain.director_rag import DirectorRAGClient
from backend.app.domain.screenwriter import (
    get_style_family,
    sanitize_negative_prompts_for_style,
)
from backend.app.domain.time_segments import (
    TimeSegment,
    format_time_range,
    format_time_range_v2,
    format_timestamp_tenths,
    normalize_time_segments,
)
# Providers whose prompt is a temporal sequence: only these receive explicit
# [mm:ss-mm:ss] segment timestamps. Still-image engines (flux, sd35, comfyui)
# keep a plain visual description built from the same segment actions.
VIDEO_PROVIDER_TARGETS = frozenset(
    {
        "veo",
        "google_veo",
        "google_flow",
        "flow",
        "kling",
        "kling_ai",
        "kling_1.5",
        "kling_2.0",
        "seedance",
        "seedance_1.0",
        "bytedance_seedance",
        "runway",
        "runway_gen3",
        "gen3",
        "sora",
        "openai_sora",
        "9router",
        "nine_router",
        "9router_ai",
        "gemini_image",
        "multimodel",
    }
)

COMPILE_MODES = ("single_block", "timecoded")

# Phase 4 per-provider segment syntax profiles (tuning hooks).
# Defaults intentionally preserve the Phase 1 bracket format for every
# video engine. After real render tests against a provider, adjust ONLY
# the entry for that provider (timestamp_style / joiner / intro) and pin
# the new expectation in tests; no template code changes are needed.
# timestamp_style: "bracket_mmss" | "paren_sec" | "none".
SEGMENT_SYNTAX_PROFILES: dict[str, dict[str, str]] = {
    "veo": {"timestamp_style": "bracket_tenths", "joiner": ". ", "intro": ""},
    "kling": {"timestamp_style": "bracket_tenths", "joiner": ". ", "intro": ""},
    "seedance": {"timestamp_style": "bracket_tenths", "joiner": ". ", "intro": ""},
    "runway": {"timestamp_style": "paren_tenths", "joiner": ". ", "intro": ""},
    "sora": {"timestamp_style": "bracket_tenths", "joiner": ". ", "intro": "Timeline:"},
    "9router": {"timestamp_style": "bracket_tenths", "joiner": ". ", "intro": ""},
}
DEFAULT_SEGMENT_SYNTAX_PROFILE: dict[str, str] = {
    "timestamp_style": "bracket_tenths",
    "joiner": ". ",
    "intro": "",
}


def _segment_profile_key(target: str) -> str:
    t = target.lower().strip()
    if t in ("veo", "google_veo", "google_flow", "flow"):
        return "veo"
    if t.startswith("kling"):
        return "kling"
    if t.startswith("seedance") or t == "bytedance_seedance":
        return "seedance"
    if t.startswith("runway") or t == "gen3":
        return "runway"
    if t.startswith("sora") or t == "openai_sora":
        return "sora"
    if t in ("9router", "nine_router", "9router_ai", "gemini_image", "multimodel"):
        return "9router"
    return "default"


def _resolve_segment_syntax(
    target: str, overrides: dict[str, dict[str, str]] | None
) -> dict[str, str]:
    profile = dict(
        SEGMENT_SYNTAX_PROFILES.get(
            _segment_profile_key(target), DEFAULT_SEGMENT_SYNTAX_PROFILE
        )
    )
    if overrides:
        merged = overrides.get(target) or overrides.get(_segment_profile_key(target))
        if isinstance(merged, dict):
            profile.update({k: str(v) for k, v in merged.items()})
    if profile.get("timestamp_style") not in (
        "bracket_tenths",
        "paren_tenths",
        "bracket_mmss",
        "paren_sec",
        "none",
    ):
        profile["timestamp_style"] = "bracket_tenths"
    return profile


def _fmt_sec(value: float) -> str:
    text = f"{float(value):.1f}".rstrip("0").rstrip(".")
    return text or "0"


def _segment_prefix(seg: TimeSegment, style: str) -> str:
    if style == "paren_tenths":
        return f"({format_timestamp_tenths(seg.start_sec)}-{format_timestamp_tenths(seg.end_sec)})"
    if style == "paren_sec":
        return f"({_fmt_sec(seg.start_sec)}-{_fmt_sec(seg.end_sec)}s)"
    if style == "none":
        return ""
    if style == "bracket_mmss":
        return format_time_range(seg.start_sec, seg.end_sec)
    return format_time_range_v2(seg.start_sec, seg.end_sec)


def _normalize_compile_mode(compile_mode: str | None) -> str:
    mode = str(compile_mode or "single_block").strip().lower()
    if mode in ("timecoded", "time_coded", "segmented"):
        return "timecoded"
    return "single_block"


def _dialogue_subwindow_valid(seg: TimeSegment) -> bool:
    ds, de = seg.dialogue_start_sec, seg.dialogue_end_sec
    if ds is None and de is None:
        return False
    if ds is None or de is None:
        return False
    return 0.0 <= ds < de <= seg.duration_sec + 0.1


def _render_segment_lines(
    segments: list[TimeSegment],
    *,
    timestamps: bool,
    profile: dict[str, str] | None = None,
    fallback_fg: str = "",
    fallback_bg: str = "",
    fallback_camera_code: str = "",
    fallback_lens_code: str = "",
    fallback_speed_code: str = "",
) -> str:
    """Schema v2 lanes: VISUAL | ATMOS | CAMERA | AUDIO | CONTINUITY_DELTA | TRANSITION."""
    profile = profile or DEFAULT_SEGMENT_SYNTAX_PROFILE
    lines: list[str] = []
    for seg in segments:
        lanes: list[str] = []

        visual = seg.action.strip() if seg.action else ""
        if visual:
            lanes.append(f"VISUAL: {visual}")

        atmos_parts: list[str] = []
        if seg.atmosphere and seg.atmosphere.strip():
            atmos_parts.append(seg.atmosphere.strip())
        if seg.fg_description and seg.fg_description.strip():
            atmos_parts.append(f"foreground: {seg.fg_description.strip()}")
        if seg.bg_description and seg.bg_description.strip():
            atmos_parts.append(f"background: {seg.bg_description.strip()}")
        if not atmos_parts:
            # Shot-level fg/bg map into ATMOS for segments without their own.
            if fallback_fg and fallback_fg.strip():
                atmos_parts.append(f"foreground: {fallback_fg.strip()}")
            if fallback_bg and fallback_bg.strip():
                atmos_parts.append(f"background: {fallback_bg.strip()}")
        if atmos_parts:
            lanes.append(f"ATMOS: {'; '.join(atmos_parts)}")

        camera_parts: list[str] = []
        if seg.camera_motion:
            camera_parts.append(seg.camera_motion.strip())
        if seg.framing and seg.framing.strip():
            camera_parts.append(seg.framing.strip())
        if seg.camera_code:
            camera_parts.append(f"camera: {_lookup_name(CAMERA_MATRIX, seg.camera_code)} ({seg.camera_code})")
        if seg.lens_code:
            camera_parts.append(f"lens: {_lookup_name(LENS_MATRIX, seg.lens_code)} ({seg.lens_code})")
        if seg.speed_code:
            camera_parts.append(f"speed: {_lookup_name(SPEED_MATRIX, seg.speed_code)} ({seg.speed_code})")
        if not camera_parts:
            # Shot-level camera/lens/speed fill segments without their own.
            if fallback_camera_code:
                camera_parts.append(f"camera: {_lookup_name(CAMERA_MATRIX, fallback_camera_code)} ({fallback_camera_code})")
            if fallback_lens_code:
                camera_parts.append(f"lens: {_lookup_name(LENS_MATRIX, fallback_lens_code)} ({fallback_lens_code})")
            if fallback_speed_code:
                camera_parts.append(f"speed: {_lookup_name(SPEED_MATRIX, fallback_speed_code)} ({fallback_speed_code})")
        if camera_parts:
            lanes.append(f"CAMERA: {'; '.join(camera_parts)}")

        audio_parts: list[str] = []
        if seg.ambience and seg.ambience.strip():
            audio_parts.append(seg.ambience.strip())
        if seg.foley and seg.foley.strip():
            audio_parts.append(f"foley: {seg.foley.strip()}")
        if seg.sfx and seg.sfx.strip():
            audio_parts.append(f"SFX: {seg.sfx.strip()}")
        if seg.dialogue and seg.dialogue.strip():
            if timestamps and _dialogue_subwindow_valid(seg):
                abs_start = seg.start_sec + float(seg.dialogue_start_sec or 0.0)
                abs_end = seg.start_sec + float(seg.dialogue_end_sec or 0.0)
                audio_parts.append(
                    f'dialogue "{seg.dialogue.strip()}" '
                    f"@{format_timestamp_tenths(abs_start)}-{format_timestamp_tenths(abs_end)}"
                )
            else:
                audio_parts.append(f'dialogue "{seg.dialogue.strip()}"')
        if audio_parts:
            lanes.append(f"AUDIO: {'; '.join(audio_parts)}")

        if seg.continuity_delta and seg.continuity_delta.strip():
            lanes.append(f"CONTINUITY_DELTA: {seg.continuity_delta.strip()}")

        if seg.transition_type and seg.transition_type.upper() != "NONE":
            lanes.append(f"TRANSITION: {seg.transition_type.upper()}")

        body = " | ".join(lanes)
        if timestamps:
            prefix = _segment_prefix(seg, profile.get("timestamp_style", "bracket_tenths"))
            lines.append(f"{prefix} {body}".strip())
        elif body:
            lines.append(body)
    if not lines:
        return ""
    if timestamps:
        rendered = profile.get("joiner", ". ").join(lines)
        intro = profile.get("intro", "")
        return f"{intro} {rendered}".strip() if intro else rendered
    return ". ".join(lines)


def _lookup_item(catalog: list[dict[str, str]], code: str) -> dict[str, str]:
    """Return matching matrix entry dict or empty dict."""
    for item in catalog:
        if item.get("code") == code:
            return item
    return {}


def _lookup_name(catalog: list[dict[str, str]], code: str) -> str:
    """Helper to lookup name or designation from code."""
    item = _lookup_item(catalog, code)
    return item.get("name") or item.get("cue") or code


def _style_medium_tags(
    style_family: str,
    style_name: str,
    aesthetic_directives: str,
    color_grade_emulation: str,
) -> dict[str, str]:
    """Build style-family-authentic lead and finish phrases without cross-medium conflicts."""
    details = "; ".join(b for b in (aesthetic_directives.strip(), color_grade_emulation.strip()) if b)
    detail_suffix = f" ({details})" if details else ""

    if style_family == "anime_2d":
        return {
            "lead_still": "2D animated cinema keyframe",
            "lead_photo": f"2D animated illustration in {style_name} style",
            "finish_film": f"2D {style_name} production cel aesthetic, crisp linework{detail_suffix}",
            "finish_texture": f"hand-crafted 2D animation surface fidelity, clean ink and color{detail_suffix}",
            "finish_kling": f"crisp 2D animation linework, luminous cel shading, authentic {style_name} palette",
        }
    if style_family == "stylized_3d":
        return {
            "lead_still": "Stylized 3D animated cinema keyframe",
            "lead_photo": f"Stylized 3D animated render in {style_name} style",
            "finish_film": f"Stylized 3D {style_name} feature production rendering, clean global illumination{detail_suffix}",
            "finish_texture": f"sculpted stylized 3D PBR shading, cohesive volumetric lighting{detail_suffix}",
            "finish_kling": f"hyper-detailed stylized 3D surface shaders, raytraced highlights, {style_name} color harmony",
        }
    if style_family == "stop_motion":
        return {
            "lead_still": "Handcrafted stop-motion miniature keyframe",
            "lead_photo": f"Stop-motion miniature studio capture in {style_name} style",
            "finish_film": f"Tactile {style_name} plasticine and miniature stage production, stepped 12fps charm{detail_suffix}",
            "finish_texture": f"authentic handmade clay, felt, and miniature wood textures, macro stage depth{detail_suffix}",
            "finish_kling": f"tactile handcrafted miniature materiality, physical stage spotlights, {style_name} palette",
        }

    return {
        "lead_still": "Cinematic keyframe film still",
        "lead_photo": "Cinematic photograph",
        "finish_film": "35mm motion picture film stock, anamorphic bokeh, photorealistic, 8k uhd, master color grade",
        "finish_texture": "Photorealistic textures, natural skin details, volumetric lighting, award-winning cinematography",
        "finish_kling": "8k resolution, authentic surface textures, raytraced reflections, professional color grading",
    }


def _clean_transpiler_str(value: Any) -> str:
    """Normalize string values for transpiler assembly, stripping None/null/undefined literals."""
    if value is None:
        return ""
    text = " ".join(str(value).split())
    return "" if text.lower() in ("none", "null", "undefined") else text


class LivePromptTranspiler:
    """Transpiler engine compiling cinematic parameters to generative models."""

    @staticmethod
    def transpile(
        provider_target: str,
        style_code: str = "#Style 01",
        camera_code: str = "#Cam 01",
        lens_code: str = "#Lens 01",
        comp_code: str = "#Comp 01",
        light_code: str = "#Light 01",
        act_code: str = "#Act 01",
        speed_code: str = "#Speed 01",
        character_dna: str = "",
        state_code: str = "#State 01",
        wardrobe: str = "",
        env_dna: str = "",
        action_description: str = "",
        fg_description: str = "",
        bg_description: str = "",
        dialogue: str | None = None,
        transition_type: str = "NONE",
        aspect_ratio: str = "16:9",
        preset_rules: dict[str, Any] | None = None,
        is_non_verbal: bool = False,
        model: str | None = None,
        audio_lead_seconds: float | None = None,
        character_name: str = "",
        emotional_anchor: str = "",
        physical_damage: str = "",
        aesthetic_directives: str = "",
        color_grade_emulation: str = "",
        slugline: str = "",
        narrative_goal: str = "",
        duration_seconds: float | None = None,
        time_segments: list[TimeSegment | dict[str, Any]] | None = None,
        compile_mode: str = "single_block",
        is_oner: bool = False,
        segment_syntax_overrides: dict[str, dict[str, str]] | None = None,
        cast_members: list[dict[str, Any]] | None = None,
        subjectless: bool = False,
        genre: str | None = None,
        act_number: int | None = None,
        cold_open: bool = False,
        dramatic_beat: str = "",
        subtext: str = "",
    ) -> dict[str, Any]:
        target = provider_target.lower().strip()
        effective_compile_mode = _normalize_compile_mode(compile_mode)
        segment_profile = _resolve_segment_syntax(target, segment_syntax_overrides)

        preset_cfg = preset_rules or {}
        non_verbal = (
            is_non_verbal
            or preset_cfg.get("is_non_verbal", False)
            or preset_cfg.get("visual_non_verbal_mode", {}).get("enabled", False)
            or preset_cfg.get("world_rules", {}).get("visual_non_verbal_mode", {}).get("enabled", False)
        )

        style_item = _lookup_item(STYLE_CATALOG, style_code)
        style_name = style_item.get("name") or style_code
        style_family = str(style_item.get("family") or get_style_family(style_code) or "photorealistic")

        eff_aesthetic = aesthetic_directives.strip() or str(style_item.get("aesthetic_directives") or "").strip()
        eff_color_grade = color_grade_emulation.strip() or str(style_item.get("color_grade_emulation") or "").strip()
        if style_family != "photorealistic":
            eff_aesthetic = (
                eff_aesthetic.replace("photorealistic god rays", "luminous atmospheric god rays")
                .replace("photorealistic", "stylized luminous")
                .replace("Photorealistic", "Stylized luminous")
            )

        camera_code = _clean_transpiler_str(camera_code) or "#Cam 01"
        lens_code = _clean_transpiler_str(lens_code) or "#Lens 01"
        comp_code = _clean_transpiler_str(comp_code) or "#Comp 01"
        light_code = _clean_transpiler_str(light_code) or "#Light 01"
        act_code = _clean_transpiler_str(act_code) or "#Act 01"
        speed_code = _clean_transpiler_str(speed_code) or "#Speed 01"
        slugline = _clean_transpiler_str(slugline)
        narrative_goal = _clean_transpiler_str(narrative_goal)
        action_description = _clean_transpiler_str(action_description)
        env_dna = _clean_transpiler_str(env_dna)

        camera_name = _lookup_name(CAMERA_MATRIX, camera_code)
        lens_item = _lookup_item(LENS_MATRIX, lens_code)
        lens_name = lens_item.get("name") or lens_code
        lens_physics = (lens_item.get("optical_physics") or "").strip()
        lens_field = (lens_item.get("visual_field") or "").strip()

        comp_name = _lookup_name(COMPOSITION_MATRIX, comp_code)

        light_item = _lookup_item(LIGHTING_MATRIX, light_code)
        light_name = light_item.get("name") or light_code
        light_specs = (light_item.get("technical_specifications") or "").strip()

        act_item = _lookup_item(ACTING_MATRIX, act_code)
        act_name = act_item.get("cue") or act_item.get("name") or act_code
        act_micro = (act_item.get("micro_expressions") or "").strip()

        speed_name = _lookup_name(SPEED_MATRIX, speed_code)

        # Full 7-layer technical spec hydration
        lens_spec_bits = [b for b in (lens_physics, lens_field) if b]
        lens_spec = f"{lens_name} ({lens_code}; {' '.join(lens_spec_bits[:1])})" if lens_spec_bits else f"{lens_name} ({lens_code})"
        if lens_field and lens_field not in lens_spec:
            lens_spec = f"{lens_spec.rstrip(')')}; {lens_field})"

        light_spec = f"{light_name} ({light_code}; {light_specs})" if light_specs else f"{light_name} ({light_code})"
        act_spec = f"{act_name} — {act_micro}" if act_micro else act_name

        if subjectless:
            char_part = "empty environment scene, no people, no characters"
        else:
            char_label = character_name.strip()
            base_char = character_dna.strip()
            if char_label and base_char:
                char_part = f"{char_label}: {base_char}"
            elif base_char:
                char_part = base_char
            elif char_label:
                char_part = char_label
            else:
                char_part = "Lead subject"
            if wardrobe:
                char_part += f", dressed in {wardrobe}"
            if physical_damage:
                char_part += f", physical wear: {physical_damage}"
            if emotional_anchor:
                char_part += f", expression/emotion: {emotional_anchor}"
            if state_code:
                char_part += f" ({state_code})"
            for _member in cast_members or []:
                if not isinstance(_member, dict):
                    continue
                _m_name = str(_member.get("name") or "").strip()
                _m_dna = str(_member.get("character_dna") or "").strip()
                if not _m_name and not _m_dna:
                    continue
                _m_part = f"{_m_name}: {_m_dna}" if _m_name and _m_dna else (_m_dna or _m_name)
                if _member.get("wardrobe"):
                    _m_part += f", dressed in {_member['wardrobe']}"
                if _member.get("physical_damage"):
                    _m_part += f", physical wear: {_member['physical_damage']}"
                if _member.get("emotional_anchor"):
                    _m_part += f", expression/emotion: {_member['emotional_anchor']}"
                if _member.get("state_code"):
                    _m_part += f" ({_member['state_code']})"
                char_part += f"; {_m_part}"
        # Always hydrate somatic ACTING_MATRIX cues when a valid act_code is supplied
        if act_item:
            char_part += f", somatic performance: {act_spec}"

        # Time-coded mode: segment actions replace the single action beat.
        # Header (char_part/style/optics) and footer stay outside this block,
        # so Character DNA and RAG cues are rendered exactly once per prompt.
        normalized_segments: list[TimeSegment] = []
        segment_action_part = ""
        if effective_compile_mode == "timecoded" and time_segments:
            seg_total = (
                float(duration_seconds)
                if duration_seconds is not None
                else float(
                    TimeSegment(**dict(time_segments[-1])).end_sec
                    if isinstance(time_segments[-1], dict)
                    else time_segments[-1].end_sec
                )
            )
            normalized_segments = normalize_time_segments(
                time_segments, seg_total, is_oner=is_oner
            )
            segment_action_part = _render_segment_lines(
                normalized_segments,
                timestamps=target in VIDEO_PROVIDER_TARGETS,
                profile=segment_profile,
                fallback_fg=fg_description,
                fallback_bg=bg_description,
                fallback_camera_code=camera_code,
                fallback_lens_code=lens_code,
                fallback_speed_code=speed_code,
            )
            if segment_action_part:
                # Schema v2 CONTINUITY header: rendered once per block.
                # Character DNA itself stays only in the template subject
                # (char_part) so it is never duplicated per segment.
                continuity_parts: list[str] = []
                if character_name and character_name.strip():
                    continuity_parts.append(character_name.strip())
                if state_code:
                    continuity_parts.append(f"state {state_code}")
                if wardrobe and wardrobe.strip():
                    continuity_parts.append(wardrobe.strip())
                if physical_damage and physical_damage.strip():
                    continuity_parts.append(f"damage: {physical_damage.strip()}")
                if continuity_parts:
                    segment_action_part = (
                        f"CONTINUITY: {'; '.join(continuity_parts)}. {segment_action_part}"
                    )

        beat_parts: list[str] = []
        seen_beats: set[str] = set()
        for part in (slugline, narrative_goal):
            if part and part.lower() not in seen_beats:
                beat_parts.append(part)
                seen_beats.add(part.lower())

        if segment_action_part:
            beat_parts.append(segment_action_part)
        elif action_description:
            cleaned_action = action_description
            action_low = cleaned_action.lower()
            joined_comma = ", ".join(beat_parts).lower()
            joined_semi = "; ".join(beat_parts).lower()
            if action_low not in seen_beats and action_low != joined_comma and action_low != joined_semi:
                for existing in list(beat_parts):
                    ex_low = existing.lower()
                    for sep in (", ", "; ", " - ", " — "):
                        if action_low.startswith(ex_low + sep):
                            cleaned_action = cleaned_action[len(existing) + len(sep) :].strip()
                            action_low = cleaned_action.lower()
                if cleaned_action and action_low not in seen_beats:
                    beat_parts.append(cleaned_action)
        action_part = "; ".join(beat_parts) if beat_parts else f"performing with {act_spec}"
        if non_verbal and "slapstick" not in action_part.lower():
            action_part += " (expressive non-verbal physical staging)"

        env_part = env_dna or (slugline if slugline and slugline.lower() not in seen_beats else "cinematic environment")
        style_detail_bits = [b for b in (eff_aesthetic, eff_color_grade) if b]
        style_suffix = f" ({'; '.join(style_detail_bits)})" if style_detail_bits else ""
        medium = _style_medium_tags(style_family, style_name, eff_aesthetic, eff_color_grade)

        fg_bg_parts = []
        if fg_description:
            fg_bg_parts.append(f"Foreground: {fg_description}")
        if bg_description:
            fg_bg_parts.append(f"Background: {bg_description}")
        fg_bg_text = "; ".join(fg_bg_parts) if fg_bg_parts else "balanced depth layers"

        if non_verbal:
            effective_dialogue = None
            effective_transition = transition_type if transition_type != "NONE" else "J_CUT"
        else:
            effective_dialogue = dialogue
            effective_transition = transition_type

        norm_transition = (effective_transition or "NONE").upper().strip()
        raw_transition = (transition_type or "NONE").upper().strip()
        if non_verbal and raw_transition == "NONE" and audio_lead_seconds is None:
            j_offset = -1.2
            l_offset = 1.0
        elif norm_transition == "J_CUT":
            j_offset = -abs(float(audio_lead_seconds)) if audio_lead_seconds is not None else (-1.2 if non_verbal else -1.0)
            l_offset = None
        elif norm_transition == "L_CUT":
            j_offset = None
            l_offset = abs(float(audio_lead_seconds)) if audio_lead_seconds is not None else (1.0 if non_verbal else 0.5)
        else:
            j_offset = None
            l_offset = None

        if duration_seconds is not None:
            resolved_duration = round(min(10.0, max(1.0, float(duration_seconds))), 2)
        elif normalized_segments:
            # No explicit duration: the segment chain itself defines it.
            resolved_duration = round(
                min(10.0, max(1.0, float(normalized_segments[-1].end_sec))), 2
            )
        else:
            resolved_duration = 10.0

        if target in ("veo", "google_veo", "google_flow", "flow"):
            cadence_tail = (
                "Ultra-high definition, cohesive film grain, 24fps master print."
                if style_family == "photorealistic"
                else f"Master production fidelity, {medium['finish_texture']}."
            )
            flow_extra_bits: list[str] = []
            if target in ("google_flow", "flow"):
                clean_genre = _clean_transpiler_str(genre)
                clean_beat = _clean_transpiler_str(dramatic_beat)[:120]
                clean_subtext = _clean_transpiler_str(subtext)[:120]
                clean_dlg = _clean_transpiler_str(effective_dialogue)[:140]
                if cold_open:
                    flow_extra_bits.append("[COLD OPEN]")
                if act_number is not None:
                    flow_extra_bits.append(f"Act {int(act_number)}")
                if clean_genre:
                    flow_extra_bits.append(f"Genre: {clean_genre}")
                if clean_beat:
                    flow_extra_bits.append(f"Beat: {clean_beat}")
                if clean_subtext:
                    flow_extra_bits.append(f"Subtext: {clean_subtext}")
                if clean_dlg:
                    flow_extra_bits.append(f'Dialogue cue: "{clean_dlg}"')
                pacing_bit = f"Pacing: {resolved_duration}s"
                if norm_transition != "NONE":
                    lead_str = f", lead {audio_lead_seconds}s" if audio_lead_seconds is not None else ""
                    pacing_bit += f" ({norm_transition}{lead_str})"
                flow_extra_bits.append(pacing_bit)
            flow_extra_suffix = f" {' | '.join(flow_extra_bits)}." if flow_extra_bits else ""
            positive = (
                f"Cinematic movie shot in {aspect_ratio}. "
                f"Camera: {camera_name} ({camera_code}), {lens_spec}, composition: {comp_name} ({comp_code}). "
                f"Subject: {char_part}, {action_part}. "
                f"Environment: {env_part}. "
                f"Lighting: {light_spec}. "
                f"Motion dynamics: {speed_name} ({speed_code}), {fg_bg_text}. "
                f"Visual Style: {style_name} ({style_code}){style_suffix}. "
                f"{cadence_tail}{flow_extra_suffix}"
            )
            negative = (
                "low quality, blurry, distorted hands, extra limbs, watermark, "
                "jerky camera, unrealistic physics, text, compression artifacts"
            )
            engine = "google_flow_veo2" if target in ("google_flow", "flow") else "google_veo_2"

        elif target in ("seedance", "seedance_1.0", "bytedance_seedance"):
            positive = (
                f"Seedance motion sequence ({aspect_ratio}, 24fps): {style_name} ({style_code}){style_suffix}. "
                f"Camera blocking: {camera_name}, {lens_spec}, {comp_name}. "
                f"Character continuity: {char_part}. Action beat: {action_part}. "
                f"Setting: {env_part}. Illumination: {light_spec}. Tempo: {speed_name}. {fg_bg_text}."
            )
            negative = "flicker, identity drift, warped limbs, blurry motion, watermark, text"
            engine = "seedance_1.0_pro"

        elif target in ("kling", "kling_ai", "kling_1.5", "kling_2.0"):
            positive = (
                f"Masterpiece cinematic capture, {style_name} ({style_code}){style_suffix}. "
                f"{camera_name}, {lens_spec}, {comp_name}. "
                f"{char_part}, {action_part}. "
                f"Set in {env_part}, lit by {light_spec}. "
                f"{speed_name} speed profile. {fg_bg_text}. "
                f"{medium['finish_kling']}."
            )
            negative = (
                "deformed, blurry, low resolution, overexposed, bad anatomy, "
                "mutated fingers, floating objects, subtitles, watermark, amateur footage"
            )
            engine = "kling_v1.5_pro"

        elif target in ("runway", "runway_gen3", "gen3"):
            runway_tail = (
                "Seamless continuous motion, cinematic Hollywood grading, award-winning cinematography."
                if style_family == "photorealistic"
                else f"Seamless continuous motion, {medium['finish_texture']}."
            )
            positive = (
                f"[Camera Movement]: {camera_name}. "
                f"[Lens & Composition]: {lens_spec}, {comp_name}. "
                f"[Subject]: {char_part}. "
                f"[Action]: {action_part}. "
                f"[Lighting]: {light_spec}. "
                f"[Environment]: {env_part}. "
                f"[Layers & Motion]: {speed_name}, {fg_bg_text}. "
                f"[Aesthetic Style]: {style_name}{style_suffix}. "
                f"{runway_tail}"
            )
            negative = (
                "distorted, flickering frames, low fidelity, static poses, artificial gloss, "
                "clipping textures, unstable geometry"
            )
            engine = "runway_gen3_alpha"

        elif target in ("sora", "openai_sora"):
            positive = (
                f"Cinematic video in {aspect_ratio} widescreen. "
                f"Captured on {lens_spec} with {camera_name}, utilizing {comp_name}. "
                f"Inside {env_part}, {char_part} {action_part}. "
                f"Atmospheric illumination created by {light_spec}. "
                f"Depth is articulated with {fg_bg_text}, paced at {speed_name}. "
                f"Art direction governed by {style_name}{style_suffix} with cohesive world fidelity."
            )
            negative = (
                "blurry, rubbery bodies, morphing architecture, unnatural gravity, "
                "low frame rate, video noise, uncanny valley"
            )
            engine = "openai_sora_v1"

        elif target in ("9router", "nine_router", "9router_ai", "gemini_image", "multimodel"):
            positive = (
                f"{medium['lead_still']} in {aspect_ratio} aspect ratio. "
                f"Visual Style: {style_name} ({style_code}){style_suffix}. "
                f"Optics: {lens_spec} paired with {camera_name} ({camera_code}), framed in {comp_name} ({comp_code}). "
                f"Subject: {char_part}, {action_part}. "
                f"Scene Environment: {env_part}. "
                f"Lighting Setup: {light_spec}. "
                f"Spatial Dynamics: {speed_name} ({speed_code}), {fg_bg_text}. "
                f"{medium['finish_film']}."
            )
            negative = (
                "blurry, low quality, oversaturated, deformed anatomy, extra limbs, bad eyes, "
                "CGI render artifacts, plastic skin, "
                f"{'3d cartoon, ' if style_family == 'photorealistic' else ''}"
                "text, watermark, signature, cropped"
            )
            if model and model.strip():
                clean_model = model.strip().replace("/", "_").replace("-", "_").replace(".", "_")
                engine = f"9router_{clean_model}"
            else:
                engine = "9router_multimodel_v1"

        elif target in ("sd35", "sd35_large", "huggingface", "sd35_large_hf"):
            sd_lead = "cinematic film still" if style_family == "photorealistic" else medium["lead_still"].lower()
            sd_tail = (
                "35mm film grain, masterpiece, 8k uhd, photorealistic, cinematic composition"
                if style_family == "photorealistic"
                else f"masterpiece, {medium['finish_film']}, balanced composition"
            )
            positive = (
                f"{sd_lead}, {style_name}{style_suffix}, {lens_spec}, {camera_name}, {comp_name}, "
                f"{char_part}, {action_part}, {env_part}, dramatic {light_spec}, "
                f"{fg_bg_text}, {sd_tail}"
            )
            negative = (
                "blurry, distorted, oversaturated, deformed, bad anatomy, lowres, text, watermark, "
                "bad proportions, missing fingers, extra limbs, cartoon, illustration"
            )
            engine = "sd35_large_hf"

        elif target in ("flux", "flux_dev", "flux_schnell"):
            positive = (
                f"{medium['lead_photo']}, {aspect_ratio}. {style_name}{style_suffix}. "
                f"{char_part}, {action_part}. Setting: {env_part}. "
                f"Lighting: {light_spec}. Optics: {lens_spec}, {camera_name}. "
                f"Composition: {comp_name}. {fg_bg_text}. "
                f"{medium['finish_texture']}."
            )
            negative = (
                "ugly, deformed, noisy, blurry, distorted, out of focus, low quality"
            )
            engine = "flux.1_dev"

        else:
            comfy_tail = (
                "masterpiece, 8k uhd, photorealistic, cinematic lighting"
                if style_family == "photorealistic"
                else f"masterpiece, {medium['finish_texture']}"
            )
            positive = (
                f"cinematic shot, {style_name}{style_suffix}, {camera_name}, {lens_spec}, {comp_name}, "
                f"{char_part}, {action_part}, {env_part}, {light_spec}, {speed_name}, "
                f"{fg_bg_text}, {comfy_tail}"
            )
            negative = (
                "lowres, bad anatomy, bad hands, text, error, missing fingers, extra digit, "
                "fewer digits, cropped, worst quality, low quality, normal quality, jpeg artifacts, signature, watermark"
            )
            engine = "comfyui_wan2.1_t2v_14b"

        # Enrich with preset modifiers if provided
        pos_mod = preset_cfg.get("positive_prompt_modifiers", "")
        neg_add = preset_cfg.get("negative_prompt_additions", "")

        if pos_mod and pos_mod not in positive:
            positive = f"{positive} {pos_mod}"
        if neg_add and neg_add not in negative:
            negative = f"{negative}, {neg_add}"

        proj_negs = (
            preset_cfg.get("negative_prompts")
            or preset_cfg.get("prompt_negatives")
            or (preset_cfg.get("world_rules", {}) if isinstance(preset_cfg.get("world_rules"), dict) else {}).get("negative_prompts")
            or (preset_cfg.get("world_rules", {}) if isinstance(preset_cfg.get("world_rules"), dict) else {}).get("prompt_negatives")
        )
        if proj_negs:
            if isinstance(proj_negs, list):
                proj_neg_str = ", ".join(str(p).strip() for p in proj_negs if str(p).strip())
            else:
                proj_neg_str = str(proj_negs).strip()
            if proj_neg_str and proj_neg_str not in negative:
                negative = f"{negative}, {proj_neg_str}" if negative else proj_neg_str

        family_neg_exclusions = {
            "anime_2d": "photorealistic, live-action, RAW photo, skin pores, real-world film still, 3d CGI render",
            "stylized_3d": "photorealistic, live-action, RAW photo, DSLR skin pores, real-world film still",
            "stop_motion": "photorealistic, live-action, RAW photo, DSLR skin pores, smooth glossy 3d CGI",
        }.get(style_family, "")
        if family_neg_exclusions and family_neg_exclusions not in negative:
            negative = f"{negative}, {family_neg_exclusions}" if negative else family_neg_exclusions

        # Sanitize EVERY engine negative prompt via the 4-family style taxonomy
        sanitized_negs = sanitize_negative_prompts_for_style([negative], style_code)
        negative = ", ".join(sanitized_negs)

        if target in ("comfyui", "sd35", "sd35_large", "huggingface", "sd35_large_hf"):
            engine_params = {"cfg_scale": 5.5 if "sd35" in target else 6.5, "steps": 28, "sampler": "dpmpp_2m"}
        elif target in ("flux", "flux_dev", "flux_schnell"):
            engine_params = {"guidance_scale": 3.5, "steps": 28}
        elif target in ("9router", "nine_router", "9router_ai", "gemini_image", "multimodel"):
            engine_params = {"model": model or "ag/gemini-3.8-flash", "aspect_ratio": aspect_ratio}
        else:
            engine_params = {"fps": 24, "duration_seconds": resolved_duration, "aspect_ratio": aspect_ratio}

        prompt_tokens_est = max(1, round(len(positive.split()) * 1.35))

        metadata = {
            "target_engine": engine,
            "style_family": style_family,
            "aspect_ratio": aspect_ratio,
            "model": model,
            "selected_model": model,
            "prompt_tokens_est": prompt_tokens_est,
            "engine_params": engine_params,
            "compile_mode": effective_compile_mode if normalized_segments else "single_block",
            "segment_syntax": segment_profile,
            "format_version": 2 if normalized_segments else 1,
            "segment_count": len(normalized_segments),
            "time_segments": [s.model_dump() for s in normalized_segments],
            "is_oner": bool(is_oner),
            "codes": {
                "style": style_code,
                "camera": camera_code,
                "lens": lens_code,
                "comp": comp_code,
                "light": light_code,
                "act": act_code,
                "speed": speed_code,
                "state": state_code,
            },
            "audio_bridge": {
                "dialogue": effective_dialogue,
                "transition_type": norm_transition,
                "audio_lead_seconds": float(audio_lead_seconds) if audio_lead_seconds is not None else (abs(j_offset) if j_offset is not None else l_offset),
                "non_verbal_mode": non_verbal,
                "j_cut_offset_seconds": j_offset,
                "l_cut_offset_seconds": l_offset,
            },
        }

        return {
            "provider_target": target,
            "positive_prompt": positive,
            "negative_prompt": negative,
            "positive": positive,
            "negative": negative,
            "engine": engine,
            "metadata": metadata,
        }

    @staticmethod
    async def transpile_with_rag(
        provider_target: str,
        style_code: str = "#Style 01",
        rag_style_code: str | None = None,
        camera_code: str = "#Cam 01",
        lens_code: str = "#Lens 01",
        comp_code: str = "#Comp 01",
        light_code: str = "#Light 01",
        act_code: str = "#Act 01",
        speed_code: str = "#Speed 01",
        character_dna: str = "",
        state_code: str = "#State 01",
        wardrobe: str = "",
        env_dna: str = "",
        action_description: str = "",
        fg_description: str = "",
        bg_description: str = "",
        dialogue: str | None = None,
        transition_type: str = "NONE",
        aspect_ratio: str = "16:9",
        preset_rules: dict[str, Any] | None = None,
        is_non_verbal: bool = False,
        model: str | None = None,
        genre: str | None = None,
        top_k: int = 3,
        audio_lead_seconds: float | None = None,
        character_name: str = "",
        emotional_anchor: str = "",
        physical_damage: str = "",
        aesthetic_directives: str = "",
        color_grade_emulation: str = "",
        slugline: str = "",
        narrative_goal: str = "",
        act_number: int | None = None,
        duration_seconds: float | None = None,
        technique_slugs: list[str] | tuple[str, ...] | None = None,
        time_segments: list[TimeSegment | dict[str, Any]] | None = None,
        compile_mode: str = "single_block",
        is_oner: bool = False,
        segment_syntax_overrides: dict[str, dict[str, str]] | None = None,
        cast_members: list[dict[str, Any]] | None = None,
        subjectless: bool = False,
        cold_open: bool = False,
        dramatic_beat: str = "",
        subtext: str = "",
    ) -> dict[str, Any]:
        """Compile prompt deterministically then enrich with Dual-RAG (8765 Director + 8766 Screenwriter)."""
        base = LivePromptTranspiler.transpile(
            provider_target=provider_target,
            style_code=style_code,
            camera_code=camera_code,
            lens_code=lens_code,
            comp_code=comp_code,
            light_code=light_code,
            act_code=act_code,
            speed_code=speed_code,
            character_dna=character_dna,
            state_code=state_code,
            wardrobe=wardrobe,
            env_dna=env_dna,
            action_description=action_description,
            fg_description=fg_description,
            bg_description=bg_description,
            dialogue=dialogue,
            transition_type=transition_type,
            aspect_ratio=aspect_ratio,
            preset_rules=preset_rules,
            is_non_verbal=is_non_verbal,
            model=model,
            audio_lead_seconds=audio_lead_seconds,
            character_name=character_name,
            emotional_anchor=emotional_anchor,
            physical_damage=physical_damage,
            aesthetic_directives=aesthetic_directives,
            color_grade_emulation=color_grade_emulation,
            slugline=slugline,
            narrative_goal=narrative_goal,
            duration_seconds=duration_seconds,
            time_segments=time_segments,
            compile_mode=compile_mode,
            is_oner=is_oner,
            segment_syntax_overrides=segment_syntax_overrides,
            cast_members=cast_members,
            subjectless=subjectless,
            genre=genre,
            act_number=act_number,
            cold_open=cold_open,
            dramatic_beat=dramatic_beat,
            subtext=subtext,
        )

        beat_parts = [p.strip() for p in (slugline, narrative_goal, action_description, env_dna) if p and p.strip()]
        scene_beat = ". ".join(beat_parts) or f"{style_code} {camera_code} {light_code} cinematic shot"
        resolved_rag_style = rag_style_code or style_code

        rag_result = await DirectorRAGClient.retrieve(
            scene_beat=scene_beat,
            genre=genre,
            style_code=resolved_rag_style,
            engine=provider_target,
            top_k=top_k,
            technique_slugs=technique_slugs,
        )
        sw_result: dict[str, Any] = {}  # Screenwriter RAG removed.
        cues_text, rag_refs = DirectorRAGClient.format_transpile_cues(rag_result, max_shots=top_k)

        sw_directives = sw_result.get("writing_directives") or {}
        sw_items = sw_result.get("items") or []
        sw_cue_bits: list[str] = []
        if sw_directives.get("action_beat_grammar"):
            sw_cue_bits.append(str(sw_directives["action_beat_grammar"]))
        if sw_items and isinstance(sw_items[0], dict):
            subtext_cue = sw_items[0].get("subtext_visual_cue") or sw_items[0].get("visual_subtext") or sw_items[0].get("rule_text")
            if subtext_cue:
                sw_cue_bits.append(str(subtext_cue)[:140])
        sw_cues_text = "; ".join(sw_cue_bits).strip()

        enriched_positive = base["positive_prompt"]
        if sw_cues_text:
            enriched_positive = f"{enriched_positive} Screenwriter visual subtext & beat cues: {sw_cues_text}."
        if cues_text:
            enriched_positive = f"{enriched_positive} Director reference cinematography cues: {cues_text}."

        base["positive_prompt"] = enriched_positive
        base["positive"] = enriched_positive
        base["metadata"]["prompt_tokens_est"] = max(1, round(len(enriched_positive.split()) * 1.35))
        rag_refs = [r for r in (rag_refs or []) if r is not None]
        base["rag_references"] = rag_refs
        base["metadata"]["rag_references"] = rag_refs
        base["metadata"]["screenwriter_cues"] = sw_cues_text or None
        base["metadata"]["continuity_sources"] = {
            "style_code": style_code,
            "rag_style_code": resolved_rag_style,
            "style_family": base["metadata"]["style_family"],
            "character_name": character_name or None,
            "state_code": state_code,
            "has_character_dna": bool(character_dna.strip()),
            "has_wardrobe_dna": bool(wardrobe.strip()),
            "director_rag_hits": len(rag_refs),
            "screenwriter_rag_hits": len(sw_items),
        }

        compiled_engines: dict[str, dict[str, str]] = {}
        for eng_key in (
            "google_flow",
            "veo",
            "kling",
            "seedance",
            "runway",
            "sora",
            "comfyui",
            "9router",
            "flux",
            "sd35",
        ):
            eng_res = LivePromptTranspiler.transpile(
                provider_target=eng_key,
                style_code=style_code,
                camera_code=camera_code,
                lens_code=lens_code,
                comp_code=comp_code,
                light_code=light_code,
                act_code=act_code,
                speed_code=speed_code,
                character_dna=character_dna,
                state_code=state_code,
                wardrobe=wardrobe,
                env_dna=env_dna,
                action_description=action_description,
                fg_description=fg_description,
                bg_description=bg_description,
                dialogue=dialogue,
                transition_type=transition_type,
                aspect_ratio=aspect_ratio,
                preset_rules=preset_rules,
                is_non_verbal=is_non_verbal,
                model=model if eng_key == "9router" else None,
                audio_lead_seconds=audio_lead_seconds,
                character_name=character_name,
                emotional_anchor=emotional_anchor,
                physical_damage=physical_damage,
                aesthetic_directives=aesthetic_directives,
                color_grade_emulation=color_grade_emulation,
                slugline=slugline,
                narrative_goal=narrative_goal,
                duration_seconds=duration_seconds,
                time_segments=time_segments,
                compile_mode=compile_mode,
                is_oner=is_oner,
                segment_syntax_overrides=segment_syntax_overrides,
                genre=genre,
                act_number=act_number,
                cold_open=cold_open,
                dramatic_beat=dramatic_beat,
                subtext=subtext,
            )
            eng_pos = eng_res["positive_prompt"]
            if sw_cues_text:
                eng_pos = f"{eng_pos} Screenwriter visual subtext & beat cues: {sw_cues_text}."
            if cues_text:
                eng_pos = f"{eng_pos} Director reference cinematography cues: {cues_text}."
            compiled_engines[eng_key] = {
                "engine": eng_res["engine"],
                "positive_prompt": eng_pos,
                "negative_prompt": eng_res["negative_prompt"],
            }
        base["compiled_engines"] = compiled_engines
        return base
