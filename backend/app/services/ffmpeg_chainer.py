import subprocess
import shutil
from pathlib import Path
from typing import List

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
        return float(subprocess.check_output(cmd).decode().strip())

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
        """Stitch prepared synced segments."""
        # Create concat file
        with open("concat.txt", "w") as f:
            for p in segment_paths:
                f.write(f"file '{p.absolute()}'\n")

        cmd = [
            "ffmpeg", "-y", "-f", "concat", "-safe", "0", "-i", "concat.txt",
            "-c", "copy", "-movflags", "+faststart", str(output_path)
        ]

        try:
            subprocess.run(cmd, check=True)
            return True
        except Exception:
            return False
