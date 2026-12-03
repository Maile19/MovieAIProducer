from __future__ import annotations

from typing import Any, Dict, List


class AudioTimelinePlanner:
    """Calibrates continuous dialogue script against 2.2-2.8 WPS and plans J-Cut/L-Cut offsets."""

    MIN_WPS = 2.2
    MAX_WPS = 2.8
    SEGMENT_DURATION_SEC = 10.0

    def plan_timeline(
        self,
        dialogue_script: str,
        total_segments: int,
        j_cut_offset_sec: float = 0.75,
        l_cut_offset_sec: float = 0.75,
    ) -> Dict[str, Any]:
        total_duration = total_segments * self.SEGMENT_DURATION_SEC
        words = [w for w in dialogue_script.strip().split() if w]
        word_count = len(words)
        wps = round(word_count / total_duration, 3) if total_duration > 0 else 0.0

        j_cut = max(0.5, min(1.5, float(j_cut_offset_sec)))
        l_cut = max(0.5, min(1.5, float(l_cut_offset_sec)))

        calibration_warning = None
        if wps > self.MAX_WPS:
            max_words = int(total_duration * self.MAX_WPS)
            calibration_warning = (
                f"Dialogue density ({wps} WPS, {word_count} words) exceeds {self.MAX_WPS} WPS "
                f"capacity for {total_duration:.0f}s. Recommend compacting to <= {max_words} words."
            )
        elif word_count > 0 and wps < self.MIN_WPS:
            calibration_warning = (
                f"Dialogue density ({wps} WPS, {word_count} words) is below {self.MIN_WPS} WPS; "
                f"room tone / atmospheric pauses will fill remaining beats."
            )

        segment_windows: List[Dict[str, float]] = []
        for idx in range(total_segments):
            base_start = idx * self.SEGMENT_DURATION_SEC
            base_end = (idx + 1) * self.SEGMENT_DURATION_SEC

            # Apply J-Cut on segments after the first, L-Cut on segments before the last
            audio_start = max(0.0, round(base_start - (j_cut if idx > 0 else 0.0), 3))
            audio_end = min(
                total_duration,
                round(base_end + (l_cut if idx < total_segments - 1 else 0.0), 3),
            )
            segment_windows.append(
                {
                    "segment_index": idx + 1,
                    "audio_start_sec": audio_start,
                    "audio_end_sec": audio_end,
                }
            )

        return {
            "word_count": word_count,
            "total_duration_sec": total_duration,
            "wps": wps,
            "calibration_warning": calibration_warning,
            "j_cut_offset_sec": j_cut,
            "l_cut_offset_sec": l_cut,
            "segment_windows": segment_windows,
        }
