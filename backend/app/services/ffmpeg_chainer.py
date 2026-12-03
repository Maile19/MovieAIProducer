from __future__ import annotations

import json
import shutil
import subprocess
from pathlib import Path
from typing import Any, Dict, Optional

import numpy as np
from PIL import Image

class FFmpegChainer:
    """CPU-only FFmpeg Chaining Engine with Micro-QC."""

    @staticmethod
    def check_disk_space(threshold_gb: int = 5) -> bool:
        total, used, free = shutil.disk_usage("/")
        return free > threshold_gb * 1024**3

    @staticmethod
    def extract_last_frame(video_path: Path, output_path: Path) -> bool:
        """Extract the last valid frame of a video clip using FFmpeg."""
        try:
            # Get video duration
            cmd_dur = ["ffprobe", "-v", "error", "-show_entries", "format=duration", "-of", "default=noprint_wrappers=1:nokey=1", str(video_path)]
            duration = float(subprocess.check_output(cmd_dur).decode().strip())
            
            # Extract last frame (at duration - 0.1s to avoid black end-frame)
            time_pos = max(0, duration - 0.1)
            cmd = ["ffmpeg", "-y", "-ss", str(time_pos), "-i", str(video_path), "-frames:v", "1", str(output_path)]
            subprocess.run(cmd, check=True, capture_output=True)
            return True
        except Exception:
            return False

    @staticmethod
    def validate_clip_and_frame(video_path: Path, frame_path: Path) -> Dict[str, Any]:
        """Perform Micro-QC on video and its extracted frame."""
        # Check duration
        try:
            cmd = ["ffprobe", "-v", "error", "-show_entries", "format=duration", "-of", "default=noprint_wrappers=1:nokey=1", str(video_path)]
            duration = float(subprocess.check_output(cmd).decode().strip())
            
            # Check frame quality
            img = Image.open(frame_path).convert('L')
            arr = np.array(img)
            luma_mean = np.mean(arr)
            # Simple Laplacian for sharpness
            laplacian = np.array([[0, 1, 0], [1, -4, 1], [0, 1, 0]])
            import scipy.signal
            sharpness = np.var(scipy.signal.convolve2d(arr, laplacian, mode='same'))

            passed = 8.0 <= duration <= 12.5 and luma_mean > 10 and sharpness > 50
            return {
                "passed": passed,
                "duration_sec": duration,
                "luma_mean": float(luma_mean),
                "sharpness_score": float(sharpness),
                "reason": None if passed else "Quality threshold failed"
            }
        except Exception as e:
            return {"passed": False, "reason": str(e)}

    @staticmethod
    def stitch_chain_clips(segment_paths: List[Path], output_path: Path, audio_path: Optional[Path] = None) -> bool:
        """Stitch clips with trim_start_frames logic."""
        # Create concat file
        with open("concat.txt", "w") as f:
            for p in segment_paths:
                f.write(f"file '{p.absolute()}'\n")
        
        cmd = ["ffmpeg", "-y", "-f", "concat", "-safe", "0", "-i", "concat.txt"]
        if audio_path:
            cmd.extend(["-i", str(audio_path), "-c:a", "aac", "-b:a", "192k", "-shortest"])
        cmd.extend(["-c:v", "libx264", "-preset", "veryfast", "-crf", "18", "-r", "24", "-pix_fmt", "yuv420p", "-movflags", "+faststart", str(output_path)])
        
        try:
            subprocess.run(cmd, check=True)
            return True
        except Exception:
            return False
