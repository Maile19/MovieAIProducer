import logging
import shutil
import subprocess
import tempfile
from pathlib import Path
from typing import Any, Dict, List

from PIL import Image, ImageFilter, ImageStat

logger = logging.getLogger(__name__)


class FFmpegChainer:
    """CPU-only FFmpeg Chaining Engine with Micro-QC."""

    @staticmethod
    def check_disk_space(threshold_gb: int = 5) -> bool:
        _, _, free = shutil.disk_usage("/")
        return free > threshold_gb * 1024**3

    @staticmethod
    def get_duration(file_path: Path) -> float:
        """Get duration of video or audio using ffprobe."""
        cmd = [
            "ffprobe", "-v", "error", "-show_entries", "format=duration",
            "-of", "default=noprint_wrappers=1:nokey=1", str(file_path)
        ]
        return float(subprocess.check_output(cmd, timeout=30).decode().strip())

    @staticmethod
    def extract_last_frame(
        video_path: Path | str,
        output_image_path: Path | str,
        timeout_sec: int = 30,
    ) -> bool:
        """Extract the final frame of a video clip reliably into output_image_path."""
        src = Path(video_path)
        dest = Path(output_image_path)
        if not src.is_file() or src.stat().st_size == 0:
            return False

        dest.parent.mkdir(parents=True, exist_ok=True)
        for seek_offset in ("-0.1", "-0.02"):
            cmd = [
                "ffmpeg", "-y",
                "-sseof", seek_offset,
                "-i", str(src),
                "-update", "1",
                "-frames:v", "1",
                str(dest),
            ]
            try:
                subprocess.run(
                    cmd,
                    check=True,
                    capture_output=True,
                    timeout=timeout_sec,
                )
                if dest.is_file() and dest.stat().st_size > 0:
                    return True
            except (subprocess.SubprocessError, OSError) as exc:
                logger.warning("extract_last_frame_attempt_failed offset=%s err=%s", seek_offset, exc)
        return False

    @staticmethod
    def validate_clip_and_frame(
        video_path: Path | str,
        frame_path: Path | str,
    ) -> Dict[str, Any]:
        """Run deterministic Micro-QC on a video clip and its extracted end frame."""
        v_path = Path(video_path)
        f_path = Path(frame_path)
        if not v_path.is_file() or v_path.stat().st_size == 0:
            return {"passed": False, "reason": "Video file missing or empty.", "duration_sec": 0.0, "luma_mean": 0.0, "sharpness_score": 0.0}
        if not f_path.is_file() or f_path.stat().st_size == 0:
            return {"passed": False, "reason": "Extracted frame missing or empty.", "duration_sec": 0.0, "luma_mean": 0.0, "sharpness_score": 0.0}

        try:
            duration_sec = FFmpegChainer.get_duration(v_path)
        except Exception as exc:
            return {"passed": False, "reason": f"ffprobe failed: {exc}", "duration_sec": 0.0, "luma_mean": 0.0, "sharpness_score": 0.0}

        if duration_sec <= 0.1:
            return {"passed": False, "reason": f"Video duration too short ({duration_sec:.2f}s).", "duration_sec": duration_sec, "luma_mean": 0.0, "sharpness_score": 0.0}

        try:
            with Image.open(f_path) as img:
                gray = img.convert("L")
                luma_mean = float(ImageStat.Stat(gray).mean[0])
                edges = gray.filter(ImageFilter.FIND_EDGES)
                sharpness_score = float(ImageStat.Stat(edges).stddev[0])
        except Exception as exc:
            return {"passed": False, "reason": f"Frame image unreadable: {exc}", "duration_sec": duration_sec, "luma_mean": 0.0, "sharpness_score": 0.0}

        if luma_mean < 2.0:
            return {"passed": False, "reason": f"Extracted frame is near-black (luma={luma_mean:.2f}).", "duration_sec": duration_sec, "luma_mean": luma_mean, "sharpness_score": sharpness_score}
        if luma_mean > 253.5:
            return {"passed": False, "reason": f"Extracted frame is clipped white (luma={luma_mean:.2f}).", "duration_sec": duration_sec, "luma_mean": luma_mean, "sharpness_score": sharpness_score}

        return {
            "passed": True,
            "reason": "Micro-QC passed",
            "duration_sec": round(duration_sec, 3),
            "luma_mean": round(luma_mean, 3),
            "sharpness_score": round(sharpness_score, 3),
        }

    @staticmethod
    def normalize_segment(
        video_path: Path,
        audio_path: Path,
        output_path: Path
    ) -> bool:
        """Normalize video and audio to match durations with padding."""

        # 1. Get durations
        v_dur = FFmpegChainer.get_duration(video_path)
        a_dur = FFmpegChainer.get_duration(audio_path)

        # 2. Build FFmpeg command to sync video/audio
        # tpad freezes last frame if video is shorter than audio
        # apad adds silence if audio is shorter than video

        cmd = [
            "ffmpeg", "-y",
            "-i", str(video_path),
            "-i", str(audio_path),
            "-filter_complex",
            f"[0:v]tpad=stop_mode=clone:stop_duration={max(0, a_dur - v_dur)}[v];"
            f"[1:a]apad=pad_dur={max(0, v_dur - a_dur)}[a]",
            "-map", "[v]", "-map", "[a]",
            "-c:v", "libx264", "-preset", "veryfast", "-crf", "18",
            "-c:a", "aac", "-b:a", "192k",
            "-pix_fmt", "yuv420p",
            "-shortest",
            str(output_path)
        ]

        subprocess.run(cmd, check=True, capture_output=True)
        return True

    @staticmethod
    def stitch_chain_clips(segment_paths: List[Path], output_path: Path) -> bool:
        """Stitch prepared synced segments using a unique per-export concat list."""
        out = Path(output_path)
        out.parent.mkdir(parents=True, exist_ok=True)
        concat_path: Path | None = None
        try:
            with tempfile.NamedTemporaryFile(
                mode="w",
                suffix=".concat.txt",
                prefix="ffmpeg_stitch_",
                dir=str(out.parent),
                delete=False,
                encoding="utf-8",
            ) as tmp_file:
                concat_path = Path(tmp_file.name)
                for p in segment_paths:
                    escaped = str(Path(p).resolve()).replace("'", "'\\''")
                    tmp_file.write(f"file '{escaped}'\n")

            cmd = [
                "ffmpeg", "-y", "-f", "concat", "-safe", "0", "-i", str(concat_path),
                "-c", "copy", "-movflags", "+faststart", str(out)
            ]
            subprocess.run(cmd, check=True, capture_output=True, timeout=180)
            return out.is_file() and out.stat().st_size > 0
        except Exception as exc:
            logger.warning("stitch_chain_clips_failed err=%s", exc)
            return False
        finally:
            if concat_path is not None:
                concat_path.unlink(missing_ok=True)
