"""Compile a scene (any number of shots) into a provider video payload.

Shot ranges are derived from each shot's actual ``duration_seconds`` and
accumulated cumulatively. Shots carrying stored ``time_segments``
(``fg_bg_layers["time_segments"]``, relative to the shot) are expanded
into timestamped sub-beats offset by the shot's cumulative start. The
legacy ``shot{N}_action`` job keys remain supported for old payloads.
"""

import json
from typing import Any, Dict, List, Optional

from backend.app.domain.time_segments import (
    format_time_range,
    is_oner_marker,
    normalize_time_segments,
)
from backend.app.domain.video_providers import VIDEO_ENGINES


def _fmt_sec(value: float) -> str:
    text = f"{float(value):.1f}".rstrip("0").rstrip(".")
    return text or "0"


# Phase 4 per-engine line syntax profiles (tuning hooks). Defaults preserve
# the current output: shot lines as "Shot 1 (0-5s): …" and stored-segment
# sub-beat lines as "Shot 1 [00:00-00:03]: …". After real render tests,
# adjust only the entry for that engine and pin expectations in tests.
SHOT_LINE_PROFILES: Dict[str, Dict[str, str]] = {
    "magi_2": {"range_style": "paren_sec", "segment_range_style": "bracket_mmss"},
    "seedance_2_5": {"range_style": "paren_sec", "segment_range_style": "bracket_mmss"},
}
DEFAULT_SHOT_LINE_PROFILE: Dict[str, str] = {
    "range_style": "paren_sec",
    "segment_range_style": "bracket_mmss",
}


def _resolve_line_profile(
    engine_key: Any, overrides: Dict[str, Dict[str, str]] | None
) -> Dict[str, str]:
    profile = dict(SHOT_LINE_PROFILES.get(str(engine_key), DEFAULT_SHOT_LINE_PROFILE))
    if overrides:
        merged = overrides.get(str(engine_key))
        if isinstance(merged, dict):
            profile.update({k: str(v) for k, v in merged.items()})
    for key in ("range_style", "segment_range_style"):
        if profile.get(key) not in ("paren_sec", "bracket_mmss", "none"):
            profile[key] = "paren_sec" if key == "range_style" else "bracket_mmss"
    return profile


def _format_range_prefix(start: float, end: float, style: str) -> str:
    if style == "bracket_mmss":
        return format_time_range(start, end)
    if style == "none":
        return ""
    return f"({_fmt_sec(start)}-{_fmt_sec(end)}s)"


def _shot_line(number: int, prefix: str, text: str) -> str:
    return f"Shot {number} {prefix}: {text}" if prefix else f"Shot {number}: {text}"


def _shot_action_text(shot: Dict[str, Any], fallback: str) -> str:
    parts = [
        str(shot[key]).strip()
        for key in ("camera_code", "lens_code", "comp_code", "light_code", "speed_code")
        if shot.get(key)
    ]
    if shot.get("dialogue"):
        parts.append(str(shot["dialogue"]).strip())
    return " ".join(parts) or fallback


def _collect_shots(job_data: Dict[str, Any], fallback: str) -> List[Dict[str, Any]]:
    """Normalize shots from the new list shape or legacy shot{N}_action keys."""
    shots: List[Dict[str, Any]] = []
    raw_shots = job_data.get("shots")
    if isinstance(raw_shots, list) and raw_shots:
        for idx, raw in enumerate(raw_shots, start=1):
            if not isinstance(raw, dict):
                continue
            shot = dict(raw)
            shot.setdefault("shot_number", idx)
            # Explicit legacy override keys win over the list action.
            override = job_data.get(f"shot{shot.get('shot_number')}_action")
            if override:
                shot["action"] = override
            if not shot.get("action"):
                shot["action"] = (
                    str(shot.get("prompt_override") or "").strip()
                    or _shot_action_text(shot, fallback)
                )
            shots.append(shot)
    else:
        durations = job_data.get("shot_durations") or []
        index = 1
        while True:
            key = f"shot{index}_action"
            if key not in job_data and index > 1:
                break
            if key not in job_data:
                break
            duration = 0.0
            if index - 1 < len(durations):
                try:
                    duration = float(durations[index - 1])
                except (TypeError, ValueError):
                    duration = 0.0
            shots.append(
                {
                    "shot_number": index,
                    "duration_seconds": duration,
                    "action": str(job_data.get(key) or "").strip() or fallback,
                }
            )
            index += 1
            if index > 1000:  # defensive bound, never triggered in practice
                break

    shots.sort(key=lambda s: int(s.get("shot_number") or 0))
    return shots


def _resolve_durations(
    shots: List[Dict[str, Any]], job_data: Dict[str, Any]
) -> List[float]:
    durations: List[float] = []
    for idx, shot in enumerate(shots):
        raw = shot.get("duration_seconds")
        try:
            value = float(raw) if raw is not None else 0.0
        except (TypeError, ValueError):
            value = 0.0
        durations.append(value)

    total_hint = job_data.get("duration_seconds") or job_data.get("duration_target")
    try:
        total_hint = float(total_hint) if total_hint is not None else None
    except (TypeError, ValueError):
        total_hint = None

    if any(d <= 0 for d in durations):
        positive = [d for d in durations if d > 0]
        missing = len(durations) - len(positive)
        if total_hint and total_hint > 0:
            remaining = round(total_hint - sum(positive), 4)
            share = round(remaining / missing, 4) if missing else 0.0
            filled: List[float] = []
            seen_missing = 0
            run = 0.0
            for idx, value in enumerate(durations):
                if value <= 0:
                    seen_missing += 1
                    # Last missing shot absorbs rounding drift.
                    if seen_missing == missing:
                        value = round(total_hint - run, 4)
                    else:
                        value = share
                filled.append(round(value, 4))
                run = round(run + value, 4)
            return filled
        return [d if d > 0 else 5.0 for d in durations]
    return [round(d, 4) for d in durations]


def _shot_image(shot: Dict[str, Any], flow_images: Dict[str, Any]) -> Optional[str]:
    if shot.get("image_url"):
        return shot["image_url"]
    number = int(shot.get("shot_number") or 0)
    return flow_images.get(f"shot{number}_image_url")


def _stored_segments(shot: Dict[str, Any]) -> List[Dict[str, Any]]:
    layers = shot.get("fg_bg_layers")
    if isinstance(layers, str):
        try:
            layers = json.loads(layers)
        except (TypeError, ValueError):
            layers = {}
    if not isinstance(layers, dict):
        return []
    stored = layers.get("time_segments")
    return stored if isinstance(stored, list) else []


def compile_scene_video_payload(
    job_data: Dict[str, Any],
    flow_images: Dict[str, Any],
    audio_url: Optional[str] = None,
    *,
    syntax_overrides: Dict[str, Dict[str, str]] | None = None,
) -> Dict[str, Any]:
    engine_key = job_data.get("engine")
    provider_key = job_data.get("provider_key")

    engine = VIDEO_ENGINES.get(engine_key)
    if not engine or provider_key not in engine.providers:
        raise ValueError("Invalid engine or provider")

    provider = engine.providers[provider_key]
    caps = provider.capabilities
    line_profile = _resolve_line_profile(engine_key, syntax_overrides)

    fallback = job_data.get("prompt") or ""
    shots = _collect_shots(job_data, fallback)
    durations = _resolve_durations(shots, job_data)

    if not shots:
        prompt = fallback
        payload: Dict[str, Any] = {
            "prompt": prompt,
            "start_frame": flow_images.get("shot1_image_url"),
            "end_frame": flow_images.get("shot3_image_url"),
        }
        if caps.supports_mid_frame:
            payload["mid_frame"] = flow_images.get("shot2_image_url")
        if audio_url and caps.supports_audio_input:
            payload["audio_input_url"] = audio_url
        return payload

    lines: List[str] = []
    offset = 0.0
    for shot, duration in zip(shots, durations):
        start = offset
        end = round(offset + duration, 4)
        number = int(shot.get("shot_number") or 0)
        stored = _stored_segments(shot)
        layers = shot.get("fg_bg_layers") if isinstance(shot.get("fg_bg_layers"), dict) else {}
        if stored:
            try:
                normalized = normalize_time_segments(
                    stored, duration, is_oner=is_oner_marker(layers)
                )
            except ValueError:
                normalized = []
            if normalized:
                for seg in normalized:
                    text = seg.action.strip() or _shot_action_text(shot, fallback)
                    motion = f" [{seg.camera_motion}]" if seg.camera_motion else ""
                    prefix = _format_range_prefix(
                        start + seg.start_sec,
                        start + seg.end_sec,
                        line_profile.get("segment_range_style", "bracket_mmss"),
                    )
                    lines.append(_shot_line(number, prefix, f"{text}{motion}"))
            else:
                prefix = _format_range_prefix(
                    start, end, line_profile.get("range_style", "paren_sec")
                )
                lines.append(_shot_line(number, prefix, shot.get("action") or fallback))
        else:
            prefix = _format_range_prefix(
                start, end, line_profile.get("range_style", "paren_sec")
            )
            lines.append(_shot_line(number, prefix, shot.get("action") or fallback))
        offset = end

    prompt = ". ".join(lines) + "." if lines else fallback

    images = [_shot_image(s, flow_images) for s in shots]
    payload = {
        "prompt": prompt,
        "start_frame": images[0] if images else None,
        "end_frame": images[-1] if images else None,
    }
    if caps.supports_mid_frame and len(images) >= 3:
        payload["mid_frame"] = images[len(images) // 2]

    if audio_url and caps.supports_audio_input:
        payload["audio_input_url"] = audio_url

    return payload
