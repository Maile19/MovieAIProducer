"""Time-coded segment contracts for intra-shot breakdowns (Phase 1).

Segments are stored relative to their parent shot in
``shots.fg_bg_layers["time_segments"]`` and rendered cumulatively at
scene level when a whole scene is compiled. No DB migration: the JSON
column already exists and is managed with ``flag_modified`` by shots.py.
"""

from __future__ import annotations

from typing import Any, Iterable

from pydantic import BaseModel, Field

MIN_SEGMENT_SEC = 1.0
ROUNDING_TOLERANCE_SEC = 0.1

# Shot identity fields a standard (non-Oner) segment may not override.
LOCKED_SEGMENT_FIELDS = ("camera_code", "lens_code", "comp_code", "light_code", "act_code")


class TimeSegment(BaseModel):
    """One contiguous beat inside a shot, times relative to the shot."""

    start_sec: float = Field(ge=0.0)
    end_sec: float = Field(gt=0.0)
    action: str = ""
    camera_motion: str | None = None
    speed_code: str | None = None
    # Only honoured when the parent shot is an Oner; stripped otherwise.
    camera_code: str | None = None
    lens_code: str | None = None
    comp_code: str | None = None
    light_code: str | None = None
    act_code: str | None = None
    dialogue: str | None = None
    transition_type: str | None = None
    fg_description: str | None = None
    bg_description: str | None = None
    shot_number: int | None = None
    # Schema v2 lanes (additive; legacy segments simply leave them empty).
    atmosphere: str | None = None
    framing: str | None = None
    sfx: str | None = None
    ambience: str | None = None
    foley: str | None = None
    dialogue_start_sec: float | None = Field(default=None, ge=0.0)
    dialogue_end_sec: float | None = Field(default=None, ge=0.0)
    continuity_delta: str | None = None

    @property
    def duration_sec(self) -> float:
        return round(self.end_sec - self.start_sec, 4)


def is_oner_marker(layers: dict[str, Any] | None) -> bool:
    """A shot is an Oner via explicit flag or visceral_oner coverage style."""
    if not isinstance(layers, dict):
        return False
    if layers.get("is_oner") is True:
        return True
    return str(layers.get("coverage_style") or "").strip().lower() == "visceral_oner"


def _coerce(segment: TimeSegment | dict[str, Any]) -> TimeSegment:
    if isinstance(segment, TimeSegment):
        return segment.model_copy(deep=True)
    return TimeSegment(**dict(segment))


def normalize_time_segments(
    segments: Iterable[TimeSegment | dict[str, Any]] | None,
    duration_seconds: float,
    *,
    is_oner: bool = False,
) -> list[TimeSegment]:
    """Validate (and lightly repair) contiguous coverage of one shot.

    Guarantees: first segment starts at 0.0, segments are contiguous with
    no gap or overlap beyond rounding tolerance, the last segment ends
    exactly at ``duration_seconds`` (absorbing <=0.1s rounding drift), and
    every segment lasts at least ``MIN_SEGMENT_SEC``. For standard shots
    the locked identity fields are stripped; Oner shots keep them.
    """
    if segments is None:
        return []
    items = [_coerce(s) for s in segments]
    if not items:
        return []

    total = float(duration_seconds)
    if total <= 0:
        raise ValueError(f"duration_seconds must be positive, got {duration_seconds!r}")

    items.sort(key=lambda s: s.start_sec)

    if abs(items[0].start_sec) > ROUNDING_TOLERANCE_SEC:
        raise ValueError(
            f"first segment must start at 0.0s, got start_sec={items[0].start_sec}"
        )
    items[0].start_sec = 0.0

    for idx, seg in enumerate(items):
        if seg.end_sec <= seg.start_sec:
            raise ValueError(
                f"segment {idx} end_sec ({seg.end_sec}) must be after start_sec ({seg.start_sec})"
            )
        if idx > 0:
            prev_end = items[idx - 1].end_sec
            if abs(seg.start_sec - prev_end) > ROUNDING_TOLERANCE_SEC:
                raise ValueError(
                    f"segments must be contiguous with no gap: segment {idx} "
                    f"starts at {seg.start_sec}s after previous segment ended at {prev_end}s"
                )
            seg.start_sec = round(prev_end, 4)
        if seg.duration_sec < MIN_SEGMENT_SEC - ROUNDING_TOLERANCE_SEC:
            raise ValueError(
                f"segment {idx} duration {seg.duration_sec}s is below the "
                f"minimum segment duration of {MIN_SEGMENT_SEC}s"
            )

    drift = round(total - items[-1].end_sec, 4)
    if abs(drift) > ROUNDING_TOLERANCE_SEC:
        raise ValueError(
            f"segments must end exactly at duration_seconds={total}s, "
            f"last segment ends at {items[-1].end_sec}s"
        )
    items[-1].end_sec = round(total, 4)

    if not is_oner:
        for seg in items:
            for field in LOCKED_SEGMENT_FIELDS:
                setattr(seg, field, None)
    return items


def cumulative_time_segments(shots: Iterable[dict[str, Any]]) -> list[TimeSegment]:
    """Flatten per-shot stored segments into scene-cumulative segments.

    Shots without stored segments contribute one segment spanning the
    whole shot, using ``prompt_override`` (or dialogue) as its action.
    """
    out: list[TimeSegment] = []
    offset = 0.0
    for shot in shots:
        duration = float(shot.get("duration_seconds") or 0.0)
        if duration <= 0:
            continue
        layers = shot.get("fg_bg_layers") if isinstance(shot.get("fg_bg_layers"), dict) else {}
        stored = layers.get("time_segments") if layers else None
        shot_number = shot.get("shot_number")
        if stored:
            normalized = normalize_time_segments(
                stored, duration, is_oner=is_oner_marker(layers)
            )
            for seg in normalized:
                out.append(
                    seg.model_copy(
                        update={
                            "start_sec": round(offset + seg.start_sec, 4),
                            "end_sec": round(offset + seg.end_sec, 4),
                            "shot_number": shot_number,
                        }
                    )
                )
        else:
            # v2 fallback enrichment: visual action comes from the prompt
            # override (never the dialogue, which belongs to the AUDIO
            # lane); atmosphere comes from fg/bg layer descriptions.
            action = (
                str(layers.get("prompt_override") or "").strip() if layers else ""
            )
            out.append(
                TimeSegment(
                    start_sec=round(offset, 4),
                    end_sec=round(offset + duration, 4),
                    action=action,
                    dialogue=shot.get("dialogue"),
                    transition_type=shot.get("transition_type"),
                    speed_code=shot.get("speed_code"),
                    fg_description=(
                        str(layers.get("foreground_description") or "").strip() or None
                    )
                    if layers
                    else None,
                    bg_description=(
                        str(layers.get("background_description") or "").strip() or None
                    )
                    if layers
                    else None,
                    shot_number=shot_number,
                )
            )
        offset = round(offset + duration, 4)
    return out


def format_timestamp(sec: float) -> str:
    total = int(round(float(sec)))
    minutes, seconds = divmod(total, 60)
    return f"{minutes:02d}:{seconds:02d}"


def format_time_range(start_sec: float, end_sec: float) -> str:
    return f"[{format_timestamp(start_sec)}-{format_timestamp(end_sec)}]"


def format_timestamp_tenths(sec: float) -> str:
    """Schema v2 timestamp with tenths precision, e.g. 3.3 -> '00:03.3'."""
    total_tenths = int(round(float(sec) * 10))
    minutes, remainder = divmod(total_tenths, 600)
    seconds, tenths = divmod(remainder, 10)
    return f"{minutes:02d}:{seconds:02d}.{tenths}"


def format_time_range_v2(start_sec: float, end_sec: float) -> str:
    return f"[{format_timestamp_tenths(start_sec)}-{format_timestamp_tenths(end_sec)}]"
