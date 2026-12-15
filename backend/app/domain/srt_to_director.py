"""Deterministic SRT -> Director adapter (3-hook integration).

Single source of truth: every visual shot spec is derived from the exact
string returned by :meth:`AudioScriptCompiler.export_clean_srt`. No separate
script buffer, no LLM re-telling of speaker/pacing/structure.

Hooks
-----
1. ``export_and_adapt`` calls ``export_clean_srt`` and parses that string.
2. One ``SrtShotSpec`` per parsed block: ``srt_index``, exact
   ``duration = end - start``, no orphan shots.
3. ``[ACTION: ...]`` becomes ``action_description``; ``dialogue`` is always
   free of bracketed cues.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, asdict
from difflib import SequenceMatcher
from typing import Any, Iterable

from backend.app.domain.audio_script import AudioScriptCompiler

_TIMESTAMP_RE = re.compile(r"(\d{2}:\d{2}:\d{2},\d{3})\s*-->\s*(\d{2}:\d{2}:\d{2},\d{3})")
_ACTION_RE = re.compile(r"\[ACTION\s*:\s*([^\]|]+?)(?:\s*\|\s*SFX\s*:\s*([^\]]+?))?\s*\]", re.IGNORECASE)
_BRACKET_RE = re.compile(r"\[[^\]]*\]")
_SPEAKER_RE = re.compile(r"^([^:]+):\s*(.*)$")

# Act-tension camera grammar deterministic lookup (no prompt-only control).
_CAM_BY_ACT: dict[int, tuple[str, str]] = {
    1: ("#Cam 33", "#Cam 04"),  # Atmospheric Establishing Master / Medium Shot
    2: ("#Cam 33", "#Cam 04"),
    3: ("#Cam 25", "#Cam 18"),  # Handheld Shaky-Cam / Tracking Shot
    4: ("#Cam 25", "#Cam 18"),
    5: ("#Cam 02", "#Cam 03"),  # Close-Up / Medium Close-Up (resolution)
}
_SPEED_BY_ACT: dict[int, str] = {
    1: "#Speed 02",
    2: "#Speed 03",
    3: "#Speed 04",
    4: "#Speed 04",
    5: "#Speed 01",
}


def parse_timestamp_to_sec(ts: str) -> float:
    hours, minutes, sec_ms = ts.split(":")
    seconds, millis = sec_ms.split(",")
    return (
        int(hours) * 3600
        + int(minutes) * 60
        + int(seconds)
        + int(millis) / 1000.0
    )


@dataclass(frozen=True)
class SrtShotSpec:
    """One sanitized SRT block, ready to become exactly one visual shot."""

    srt_index: int
    start_time: str
    end_time: str
    start_seconds: float
    end_seconds: float
    duration_seconds: float
    speaker: str
    action_description: str
    sfx_cue: str
    dialogue: str
    act_number: int
    camera_code: str
    speed_code: str
    cue_number: int | None = None
    scene_id: str | None = None
    shot_id: str | None = None
    slugline: str = ""

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)

    def transpile_overrides(self) -> dict[str, Any]:
        """Kwargs that override the legacy scene/shot-derived values."""
        return {
            "srt_index": self.srt_index,
            "action_description": self.action_description,
            "dialogue": self.dialogue,
            "character_name": self.speaker,
            "duration_seconds": self.duration_seconds,
            "camera_code": self.camera_code,
            "speed_code": self.speed_code,
            "act_number": self.act_number,
        }


class SrtToDirectorAdapter:
    """Convert the single unified SRT export into 1-to-1 Director shot specs."""

    @staticmethod
    def from_clean_srt(
        srt_text: str,
        *,
        cues: Iterable[dict[str, Any]] | None = None,
    ) -> list[SrtShotSpec]:
        """Parse cleaned SRT. Exactly one spec per block; no synthetic shots."""
        cue_list = list(cues or [])
        used_cues: set[int] = set()
        specs: list[SrtShotSpec] = []

        # Pre-count blocks so duplicate dialogue can be disambiguated by its
        # relative position (dedup/resolution-lock keeps a specific duplicate).
        raw_blocks = [
            b for b in re.split(r"\n\s*\n", (srt_text or "").strip())
            if len([ln for ln in b.splitlines() if ln.strip()]) >= 3
        ]
        total_blocks = max(1, len(raw_blocks) - 1)

        for raw in raw_blocks:
            block_lines = [ln.strip() for ln in raw.splitlines() if ln.strip()]
            if len(block_lines) < 3 or not block_lines[0].isdigit():
                continue
            ts_match = _TIMESTAMP_RE.search(block_lines[1])
            if not ts_match:
                continue
            start_str, end_str = ts_match.group(1), ts_match.group(2)
            start_s = parse_timestamp_to_sec(start_str)
            end_s = parse_timestamp_to_sec(end_str)
            duration = round(max(0.0, end_s - start_s), 3)

            payload = " ".join(block_lines[2:]).strip()
            speaker_match = _SPEAKER_RE.match(payload)
            speaker = speaker_match.group(1).strip() if speaker_match else "Narrator"
            rest = speaker_match.group(2).strip() if speaker_match else payload

            action_match = _ACTION_RE.search(rest)
            action_text = action_match.group(1).strip() if action_match else ""
            sfx_text = (action_match.group(2) or "").strip() if action_match else ""
            if action_text:
                # Ensure the action reads as a visual instruction, not a spoken line.
                action_text = f"{action_text[0].upper()}{action_text[1:]}"
            dialogue = _BRACKET_RE.sub(" ", rest)
            dialogue = re.sub(r"\s{2,}", " ", dialogue).strip()

            # Trace the block back to its source cue by text similarity.
            # Dedup may have dropped cues, so a plain ordinal zip would drift.
            norm_dialogue = re.sub(r"\s+", " ", dialogue).strip().lower()
            best_cue: dict[str, Any] | None = None
            best_score = 0.0
            for cue in cue_list:
                marker = int(cue.get("cue_number") or 0)
                if marker in used_cues:
                    continue
                cue_text = re.sub(
                    r"\s+", " ", _BRACKET_RE.sub(" ", str(cue.get("text") or ""))
                ).strip().lower()
                score = SequenceMatcher(None, norm_dialogue, cue_text).ratio() if cue_text else 0.0
                if score > best_score:
                    best_score, best_cue = score, cue
            if best_cue is not None and len(cue_list) > 1:
                # Disambiguate identical dialogue (e.g. two "The road is open"
                # lines) by expected export position: the surviving copy is
                # the one nearest this block's relative place in the SRT.
                expected = (int(block_lines[0]) - 1) * (len(cue_list) - 1) / total_blocks
                ranked = []
                for cue in cue_list:
                    marker = int(cue.get("cue_number") or 0)
                    if marker in used_cues:
                        continue
                    cue_text = re.sub(
                        r"\s+", " ", _BRACKET_RE.sub(" ", str(cue.get("text") or ""))
                    ).strip().lower()
                    sim = SequenceMatcher(None, norm_dialogue, cue_text).ratio() if cue_text else 0.0
                    if sim >= 0.5:
                        ranked.append((sim - 0.002 * abs(marker - expected), marker, cue))
                if ranked:
                    best_cue = max(ranked, key=lambda item: item[0])[2]
            if best_score < 0.5 or best_cue is None:
                # Fallback: next unconsumed cue in export order.
                best_cue = next(
                    (c for c in cue_list if int(c.get("cue_number") or 0) not in used_cues),
                    None,
                )
            if best_cue is not None:
                used_cues.add(int(best_cue.get("cue_number") or 0))
            act_no = int((best_cue or {}).get("act_number") or 1)
            cam_pair = _CAM_BY_ACT.get(act_no, ("#Cam 04", "#Cam 33"))
            camera_code = cam_pair[int(block_lines[0]) % 2]
            speed_code = _SPEED_BY_ACT.get(act_no, "#Speed 03")

            specs.append(
                SrtShotSpec(
                    srt_index=int(block_lines[0]),
                    start_time=start_str,
                    end_time=end_str,
                    start_seconds=round(start_s, 3),
                    end_seconds=round(end_s, 3),
                    duration_seconds=duration,
                    speaker=speaker,
                    action_description=action_text,
                    sfx_cue=sfx_text,
                    dialogue=dialogue,
                    act_number=act_no,
                    camera_code=camera_code,
                    speed_code=speed_code,
                    cue_number=int((best_cue or {}).get("cue_number") or 0) or None,
                    scene_id=str((best_cue or {}).get("scene_id") or "") or None,
                    shot_id=str((best_cue or {}).get("shot_id") or "") or None,
                    slugline=str((best_cue or {}).get("slugline") or ""),
                )
            )
        return specs

    @staticmethod
    def export_and_adapt(
        script_data: dict[str, Any],
        *,
        include_sfx: bool = False,
        fmt: str = "srt",
    ) -> tuple[str, list[SrtShotSpec]]:
        """Hook 1: export via the single source of truth, then adapt instantly."""
        srt_text = AudioScriptCompiler.export_clean_srt(
            script_data, include_sfx=include_sfx, fmt="srt"
        )
        specs = SrtToDirectorAdapter.from_clean_srt(
            srt_text, cues=script_data.get("cues") or []
        )
        return srt_text, specs

    @staticmethod
    def assert_one_to_one(specs: list[SrtShotSpec]) -> None:
        """Hook 2 guard: contiguous indices, unique, positive exact durations."""
        indices = [s.srt_index for s in specs]
        if indices != list(range(1, len(specs) + 1)):
            raise ValueError(f"SRT index not contiguous 1..N: {indices[:12]}")
        if any(s.duration_seconds <= 0 for s in specs):
            raise ValueError("Non-positive SRT shot duration detected")
        if any(_ACTION_RE.search(s.dialogue) for s in specs):
            raise ValueError("Bracketed [ACTION:] cue leaked into dialogue")

    @staticmethod
    def find_for_shot(
        specs: list[SrtShotSpec],
        *,
        scene_id: Any = None,
        shot_id: Any = None,
        srt_index: int | None = None,
    ) -> SrtShotSpec | None:
        """Resolve the single SRT spec that owns an ORM shot (or explicit index)."""
        if srt_index is not None:
            return next((s for s in specs if s.srt_index == srt_index), None)
        sid = str(scene_id) if scene_id is not None else None
        shid = str(shot_id) if shot_id is not None else None
        if shid:
            match = next((s for s in specs if s.shot_id == shid), None)
            if match:
                return match
        if sid:
            return next((s for s in specs if s.scene_id == sid), None)
        return None
