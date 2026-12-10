"""Muse multimodal ingestion for ``.mp4`` isolated-training clips.

All isolated-training cards accept raw video clips. Analysis is
routed through 9router with the combo named ``muse`` (an OpenAI-compatible
chat route). The combo route reads interleaved timestamped keyframes
reliably, so this module samples frames instead of sending a raw
``video_url`` part. This module therefore:

1. probes the clip with ``ffprobe`` (duration, resolution, fps, audio),
2. samples evenly spaced keyframes and names each one with its timestamp,
3. reads the audio envelope so pacing/silence cues are real, not invented,
4. optionally transcribes dialogue when a local Whisper build is available,
5. asks 9router combo ``muse`` for one strict-JSON analysis split into a
   Screenwriter dataset and a Director dataset,
6. renders that analysis as a clean Markdown training document.

Everything is deterministic and degrades loudly: if 9router cannot be reached
the caller receives an exception so the queue row becomes ``failed`` with the
real reason instead of silently training on empty text.
"""

from __future__ import annotations

import base64
import json
import logging
import re
import shutil
import subprocess
import tempfile
import threading
from pathlib import Path
from typing import Any

import httpx

from backend.app.core.config import get_settings

logger = logging.getLogger("polia.video_multimodal")

VIDEO_EXTENSIONS: frozenset[str] = frozenset({".mp4"})
VIDEO_MIME_TYPES: dict[str, str] = {".mp4": "video/mp4"}

_FFMPEG_CANDIDATES = (
    "/home/ubuntu/local/bin/ffmpeg",
    "/usr/local/bin/ffmpeg",
    "/usr/bin/ffmpeg",
)
_FFPROBE_CANDIDATES = (
    "/home/ubuntu/local/bin/ffprobe",
    "/usr/local/bin/ffprobe",
    "/usr/bin/ffprobe",
)

_MIN_FRAMES = 6
_MAX_FRAMES_HARD = 20
_MIN_FRAME_INTERVAL_SEC = 4.0

# Muse is a reasoning-style multimodal model: give it a bounded, explicit contract.
_SYSTEM_PROMPT = (
    "You are Polya Vision, a dual-discipline film analyst serving two training datasets: "
    "Polya AI Screenwriter (narrative craft) and Polya AI Director (cinematography). "
    "You receive keyframes sampled from ONE video clip, each labelled with its timestamp, "
    "plus real audio-envelope cues measured from the clip's soundtrack. "
    "Watch the clip as a continuous piece of film language: track camera behaviour across "
    "frames (static, pan, tilt, dolly, tracking, handheld, crane, whip-pan, continuous "
    "single-take movement), framing and composition changes, lighting direction and quality, "
    "colour grading, blocking and subject movement, and how shots connect (cut, match cut, "
    "audio bridge, invisible transition, unbroken take). "
    "On the writing side, read the clip as an opening: what hook lands in the first seconds, "
    "how tension escalates, where beats fall, how pacing changes, and what dialogue, "
    "voiceover or audio cues carry meaning. "
    "Ground every claim in what the frames and audio cues actually show. If a detail cannot "
    "be determined from sampled frames, write 'tidak terlihat pada sampel frame' rather than "
    "guessing. Never invent dialogue that the audio cues do not support. "
    "Answer with a single JSON object only, in Indonesian for prose fields while keeping "
    "standard cinematography terms in English."
)

_USER_CONTRACT = """Analisis klip ini secara menyeluruh dan kembalikan HANYA JSON valid
(tanpa penjelasan, tanpa markdown fence) dengan skema persis berikut:

{
  "clip": {
    "title_suggestion": "string",
    "logline": "string",
    "hook_window_sec": number,
    "pacing_profile": "string"
  },
  "screenwriter": {
    "narrative_structure": ["string"],
    "hook_mechanics": ["string"],
    "story_beats": [{"timestamp": "MM:SS", "beat": "string", "narrative_purpose": "string"}],
    "pacing_tension": [{"timestamp": "MM:SS", "observation": "string"}],
    "dialogue_audio_cues": [{"timestamp": "MM:SS", "type": "dialogue|voiceover|sfx|music|silence", "cue": "string"}]
  },
  "director": {
    "shot_list": [{
      "shot": number,
      "timestamp": "MM:SS",
      "duration_sec": number,
      "framing": "string",
      "camera_movement": "string",
      "lens": "string",
      "lighting": "string",
      "color_grade": "string",
      "blocking": "string",
      "transition_out": "string"
    }],
    "camera_language": ["string"],
    "lighting_color": ["string"],
    "blocking_staging": ["string"],
    "visual_storytelling": ["string"]
  }
}"""


# ----------------------------------------------------------------------
# Binary resolution
# ----------------------------------------------------------------------
def _resolve_bin(candidates: tuple[str, ...], fallback: str) -> str:
    found = shutil.which(fallback)
    if found:
        return found
    for candidate in candidates:
        if Path(candidate).is_file():
            return candidate
    return fallback


def ffmpeg_bin() -> str:
    return _resolve_bin(_FFMPEG_CANDIDATES, "ffmpeg")


def ffprobe_bin() -> str:
    return _resolve_bin(_FFPROBE_CANDIDATES, "ffprobe")


def is_video_filename(filename: str) -> bool:
    return Path(str(filename or "")).suffix.lower() in VIDEO_EXTENSIONS


def video_mime_type(filename: str) -> str:
    return VIDEO_MIME_TYPES.get(Path(str(filename or "")).suffix.lower(), "video/mp4")


# ----------------------------------------------------------------------
# Probing & frame sampling
# ----------------------------------------------------------------------
def _run(cmd: list[str], *, timeout: float = 120.0) -> subprocess.CompletedProcess:
    return subprocess.run(
        cmd,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        timeout=timeout,
        check=False,
    )


def probe_video(path: str | Path) -> dict[str, Any]:
    """Return real container metadata, or raise ``ValueError`` if it is unreadable."""
    cmd = [
        ffprobe_bin(),
        "-v",
        "error",
        "-print_format",
        "json",
        "-show_format",
        "-show_streams",
        str(path),
    ]
    try:
        completed = _run(cmd, timeout=60.0)
    except FileNotFoundError as exc:  # pragma: no cover - environment guard
        raise ValueError("ffprobe tidak tersedia di server.") from exc
    except subprocess.TimeoutExpired as exc:
        raise ValueError("ffprobe timeout saat membaca video.") from exc
    if completed.returncode != 0:
        detail = completed.stderr.decode("utf-8", "replace").strip()[:200]
        raise ValueError(f"Video tidak dapat dibaca (ffprobe): {detail or 'unknown error'}")

    data = json.loads(completed.stdout.decode("utf-8", "replace") or "{}")
    streams = data.get("streams") or []
    video_stream = next((s for s in streams if s.get("codec_type") == "video"), None)
    audio_stream = next((s for s in streams if s.get("codec_type") == "audio"), None)
    if video_stream is None:
        raise ValueError("File .mp4 tidak memiliki video stream.")

    fmt = data.get("format") or {}
    duration = _to_float(fmt.get("duration")) or _to_float(video_stream.get("duration")) or 0.0
    if duration <= 0:
        raise ValueError("Durasi video tidak terbaca.")

    return {
        "duration_sec": round(duration, 3),
        "width": int(video_stream.get("width") or 0),
        "height": int(video_stream.get("height") or 0),
        "fps": _parse_fps(video_stream.get("avg_frame_rate") or video_stream.get("r_frame_rate")),
        "video_codec": str(video_stream.get("codec_name") or ""),
        "has_audio": audio_stream is not None,
        "audio_codec": str((audio_stream or {}).get("codec_name") or ""),
        "size_bytes": int(_to_float(fmt.get("size")) or 0),
        "bit_rate": int(_to_float(fmt.get("bit_rate")) or 0),
    }


def _to_float(value: Any) -> float:
    try:
        return float(value)
    except (TypeError, ValueError):
        return 0.0


def _parse_fps(value: Any) -> float:
    text = str(value or "")
    if "/" in text:
        num, _, den = text.partition("/")
        denominator = _to_float(den) or 1.0
        return round(_to_float(num) / denominator, 3)
    return round(_to_float(text), 3)


def plan_frame_timestamps(duration_sec: float, max_frames: int) -> list[float]:
    """Evenly spread sampling points, front-loaded so the opening hook is never skipped."""
    duration = max(0.1, float(duration_sec or 0.0))
    budget = max(_MIN_FRAMES, min(int(max_frames or 12), _MAX_FRAMES_HARD))
    by_interval = int(duration // _MIN_FRAME_INTERVAL_SEC) + 1
    count = max(_MIN_FRAMES, min(budget, by_interval))
    if duration <= 3.0:
        count = min(count, 4)
    step = duration / count
    last = max(0.0, duration - 0.15)
    return [round(min(last, 0.5 + step * index), 3) for index in range(count)]


def extract_frames(
    video_path: str | Path,
    out_dir: str | Path,
    *,
    duration_sec: float,
    max_frames: int,
    long_edge: int = 960,
) -> list[dict[str, Any]]:
    """Sample keyframes to JPEG and return ``[{timestamp, path, bytes}]``."""
    target_dir = Path(out_dir)
    target_dir.mkdir(parents=True, exist_ok=True)
    timestamps = plan_frame_timestamps(duration_sec, max_frames)
    frames: list[dict[str, Any]] = []
    scale = f"scale='min({int(long_edge)},iw)':-2"
    for index, stamp in enumerate(timestamps, start=1):
        frame_path = target_dir / f"frame_{index:02d}.jpg"
        cmd = [
            ffmpeg_bin(),
            "-y",
            "-loglevel",
            "error",
            "-ss",
            f"{stamp:.3f}",
            "-i",
            str(video_path),
            "-frames:v",
            "1",
            "-vf",
            scale,
            "-q:v",
            "3",
            str(frame_path),
        ]
        completed = _run(cmd, timeout=90.0)
        if completed.returncode != 0 or not frame_path.is_file() or frame_path.stat().st_size == 0:
            logger.warning(
                "Frame extraction failed at %.2fs for %s: %s",
                stamp,
                video_path,
                completed.stderr.decode("utf-8", "replace")[:160],
            )
            continue
        frames.append(
            {
                "index": index,
                "timestamp": stamp,
                "label": format_timestamp(stamp),
                "path": str(frame_path),
                "bytes": frame_path.stat().st_size,
            }
        )
    if not frames:
        raise ValueError("Gagal mengekstrak frame dari video (ffmpeg tidak menghasilkan gambar).")
    return frames


def format_timestamp(seconds: float) -> str:
    total = max(0.0, float(seconds or 0.0))
    minutes = int(total // 60)
    remainder = total - minutes * 60
    return f"{minutes:02d}:{remainder:04.1f}"


# ----------------------------------------------------------------------
# Audio envelope + optional local transcription
# ----------------------------------------------------------------------
def extract_audio_cues(video_path: str | Path) -> list[dict[str, Any]]:
    """Derive real speech/silence windows from the soundtrack via silenceremove stats."""
    cmd = [
        ffmpeg_bin(),
        "-hide_banner",
        "-nostats",
        "-i",
        str(video_path),
        "-vn",
        "-af",
        "silencedetect=noise=-35dB:d=0.6",
        "-f",
        "null",
        "-",
    ]
    try:
        completed = _run(cmd, timeout=180.0)
    except (FileNotFoundError, subprocess.TimeoutExpired):
        return []
    if completed.returncode != 0:
        return []
    text = completed.stderr.decode("utf-8", "replace")
    silences: list[tuple[float, float]] = []
    start: float | None = None
    for line in text.splitlines():
        start_match = re.search(r"silence_start:\s*(-?\d+(?:\.\d+)?)", line)
        if start_match:
            start = max(0.0, _to_float(start_match.group(1)))
            continue
        end_match = re.search(r"silence_end:\s*(-?\d+(?:\.\d+)?)", line)
        if end_match and start is not None:
            end = max(start, _to_float(end_match.group(1)))
            silences.append((start, end))
            start = None

    cues: list[dict[str, Any]] = []
    cursor = 0.0
    for silence_start, silence_end in silences:
        if silence_start - cursor >= 0.35:
            cues.append(
                {
                    "kind": "audio_present",
                    "start": round(cursor, 2),
                    "end": round(silence_start, 2),
                    "label": (
                        f"{format_timestamp(cursor)}-{format_timestamp(silence_start)} "
                        "audio aktif (dialog/voiceover/SFX/musik)"
                    ),
                }
            )
        cues.append(
            {
                "kind": "silence",
                "start": round(silence_start, 2),
                "end": round(silence_end, 2),
                "label": (
                    f"{format_timestamp(silence_start)}-{format_timestamp(silence_end)} "
                    "senyap (jeda dramatik / beat)"
                ),
            }
        )
        cursor = silence_end
    return cues[:40]


_WHISPER_LOCK = threading.Lock()
_WHISPER_MODEL: Any = None


def transcribe_audio(video_path: str | Path) -> str | None:
    """Optional local Whisper pass; returns ``None`` when no backend is installed."""
    global _WHISPER_MODEL
    try:  # pragma: no cover - depends on optional runtime packages
        from faster_whisper import WhisperModel  # type: ignore
    except Exception:
        WhisperModel = None  # type: ignore
    if WhisperModel is not None:  # pragma: no cover - optional runtime path
        try:
            with _WHISPER_LOCK:
                if _WHISPER_MODEL is None:
                    _WHISPER_MODEL = WhisperModel("base", device="cpu", compute_type="int8")
                model = _WHISPER_MODEL
            segments, _ = model.transcribe(str(video_path), vad_filter=True)
            text = " ".join(segment.text.strip() for segment in segments).strip()
            return text or None
        except Exception as exc:
            logger.warning("faster-whisper transcription failed: %s", exc)
    return None


# ----------------------------------------------------------------------
# Muse multimodal call
# ----------------------------------------------------------------------
def _build_content(frames: list[dict[str, Any]], cues: list[dict[str, Any]], transcript: str | None) -> list[dict[str, Any]]:
    parts: list[dict[str, Any]] = [
        {
            "type": "text",
            "text": (
                f"{_USER_CONTRACT}\n\n"
                f"KEYFRAME SAMPLES: {len(frames)} frame, diberi label timestamp aslinya."
            ),
        }
    ]
    for frame in frames:
        parts.append({"type": "text", "text": f"[KEYFRAME {frame['index']} @ {frame['label']}]"})
        encoded = base64.b64encode(Path(frame["path"]).read_bytes()).decode("ascii")
        parts.append(
            {
                "type": "image_url",
                "image_url": {"url": f"data:image/jpeg;base64,{encoded}"},
            }
        )

    cue_lines = "\n".join(f"- {cue['label']}" for cue in cues) or "- tidak ada data audio"
    parts.append({"type": "text", "text": f"AUDIO ENVELOPE (terukur dari soundtrack):\n{cue_lines}"})
    if transcript:
        parts.append(
            {
                "type": "text",
                "text": f"TRANSKRIP DIALOG (Whisper lokal):\n{transcript[:6000]}",
            }
        )
    else:
        parts.append(
            {
                "type": "text",
                "text": (
                    "TRANSKRIP DIALOG: tidak tersedia (tidak ada mesin transkripsi lokal). "
                    "Simpulkan hanya dari audio envelope; jangan mengarang dialog."
                ),
            }
        )
    return parts


def _extract_json(raw: str) -> dict[str, Any]:
    """Extract strict JSON from a 9router/muse response, tolerating fences."""
    text = (raw or "").strip()
    if text.startswith("```"):
        text = re.sub(r"^```[a-zA-Z]*\s*", "", text)
        text = re.sub(r"```\s*$", "", text).strip()
    try:
        return json.loads(text)
    except json.JSONDecodeError:
        pass
    start = text.find("{")
    end = text.rfind("}")
    if start != -1 and end > start:
        candidate = text[start : end + 1]
        try:
            return json.loads(candidate)
        except json.JSONDecodeError:
            repaired = re.sub(r",\s*([}\]])", r"\1", candidate)
            try:
                return json.loads(repaired)
            except json.JSONDecodeError:
                pass
    raise ValueError("Respons Muse bukan JSON valid.")


def analyze_with_muse(
    frames: list[dict[str, Any]],
    cues: list[dict[str, Any]],
    transcript: str | None,
    *,
    clip_name: str,
) -> dict[str, Any]:
    """Ask Muse for the dual-dataset analysis. Raises on unrecoverable failure."""
    settings = get_settings()
    base_url = settings.effective_muse_video_base_url
    api_key = settings.effective_muse_video_api_key
    model = (settings.muse_video_model or "muse").strip()
    payload = {
        "model": model,
        "messages": [
            {"role": "system", "content": _SYSTEM_PROMPT},
            {
                "role": "user",
                "content": _build_content(frames, cues, transcript)
                + [
                    {
                        "type": "text",
                        "text": f"NAMA FILE KLIP: {clip_name}. Kembalikan JSON sesuai skema.",
                    }
                ],
            },
        ],
        "temperature": 0.4,
        "max_tokens": 3000,
        "stream": False,
    }
    headers = {"Authorization": f"Bearer {api_key}"} if api_key else {}
    last_error: str = ""
    for attempt in (1, 2):
        try:
            with httpx.Client(timeout=float(settings.muse_video_timeout_seconds)) as client:
                response = client.post(
                    f"{base_url}/chat/completions", json=payload, headers=headers
                )
            if response.status_code != 200:
                last_error = f"9router/{model} HTTP {response.status_code}: {response.text[:240]}"
                if response.status_code in (401, 403):
                    last_error += (
                        " — periksa MUSE_VIDEO_API_KEY / LLM_API_KEY (kunci 9router yang aktif)."
                    )
            else:
                data = response.json()
                content = (
                    ((data.get("choices") or [{}])[0].get("message") or {}).get("content") or ""
                )
                if isinstance(content, list):
                    content = "".join(
                        str(part.get("text") or "")
                        for part in content
                        if isinstance(part, dict)
                    )
                parsed = _extract_json(str(content))
                parsed.setdefault("clip", {})
                parsed.setdefault("screenwriter", {})
                parsed.setdefault("director", {})
                parsed["_meta"] = {
                    "provider": "9router",
                    "combo": model,
                    "model": model,
                    "attempt": attempt,
                    "usage": data.get("usage") or {},
                    "frames": len(frames),
                    "transcript_available": bool(transcript),
                }
                return parsed
        except Exception as exc:  # noqa: BLE001 - surface the real bridge error
            last_error = f"9router bridge error: {exc}"
        logger.warning("9router/%s video analysis attempt %s failed: %s", model, attempt, last_error)
    raise ValueError(last_error or f"Analisis multimodal 9router/{model} gagal.")


# ----------------------------------------------------------------------
# Dataset rendering
# ----------------------------------------------------------------------
def _bullets(values: Any) -> list[str]:
    if not isinstance(values, (list, tuple)):
        return []
    return [f"- {str(item).strip()}" for item in values if str(item).strip()]


def render_dataset_markdown(
    analysis: dict[str, Any],
    *,
    clip_name: str,
    style_name: str,
    probe: dict[str, Any],
    frames: list[dict[str, Any]],
    cues: list[dict[str, Any]],
    transcript: str | None,
) -> str:
    clip = analysis.get("clip") or {}
    writer = analysis.get("screenwriter") or {}
    director = analysis.get("director") or {}

    lines: list[str] = [
        f"# Analisis Multimodal Klip — {style_name}",
        "",
        f"- Sumber: `{clip_name}`",
        f"- Durasi: {probe.get('duration_sec', 0)}s · "
        f"{probe.get('width', 0)}x{probe.get('height', 0)} · {probe.get('fps', 0)} fps",
        f"- Frame dianalisis: {len(frames)} · Audio: "
        f"{'ada (' + str(probe.get('audio_codec') or 'unknown') + ')' if probe.get('has_audio') else 'tidak ada'}",
        f"- Mesin analisis: {(analysis.get('_meta') or {}).get('model') or 'muse'}",
        f"- Judul usulan: {clip.get('title_suggestion') or '-'}",
        f"- Logline: {clip.get('logline') or '-'}",
        f"- Hook window: {clip.get('hook_window_sec') or '-'} detik",
        f"- Profil pacing: {clip.get('pacing_profile') or '-'}",
        "",
        "## SCREENWRITER DATASET — Polya AI Screenwriter",
        "",
        "### Narrative Structure",
        *_bullets(writer.get("narrative_structure")),
        "",
        "### Hook Mechanics",
        *_bullets(writer.get("hook_mechanics")),
        "",
        "### Story Beats",
    ]
    beats = writer.get("story_beats") or []
    for beat in beats if isinstance(beats, list) else []:
        if not isinstance(beat, dict):
            continue
        lines.append(
            f"- [{beat.get('timestamp') or '?'}] {beat.get('beat') or ''} "
            f"— tujuan naratif: {beat.get('narrative_purpose') or '-'}"
        )
    if not beats:
        lines.append("- tidak teridentifikasi dari sampel frame")

    lines += ["", "### Pacing & Tension"]
    tension = writer.get("pacing_tension") or []
    for entry in tension if isinstance(tension, list) else []:
        if not isinstance(entry, dict):
            continue
        lines.append(f"- [{entry.get('timestamp') or '?'}] {entry.get('observation') or ''}")
    if not tension:
        lines.append("- tidak teridentifikasi dari sampel frame")

    lines += ["", "### Dialogue & Audio Cues"]
    dialogue = writer.get("dialogue_audio_cues") or []
    for entry in dialogue if isinstance(dialogue, list) else []:
        if not isinstance(entry, dict):
            continue
        lines.append(
            f"- [{entry.get('timestamp') or '?'}] ({entry.get('type') or 'audio'}) "
            f"{entry.get('cue') or ''}"
        )
    if not dialogue:
        lines.append("- tidak teridentifikasi dari sampel frame")

    lines += ["", "## DIRECTOR DATASET — Polya AI Director", "", "### Shot List"]
    shots = director.get("shot_list") or []
    for shot in shots if isinstance(shots, list) else []:
        if not isinstance(shot, dict):
            continue
        lines.append(
            "- Shot {n} @ {ts} ({dur}s) · framing: {framing} · camera: {cam} · lensa: {lens} · "
            "lighting: {light} · color grade: {grade} · blocking: {block} · transisi keluar: {tr}".format(
                n=shot.get("shot") or "?",
                ts=shot.get("timestamp") or "?",
                dur=shot.get("duration_sec") or "?",
                framing=shot.get("framing") or "-",
                cam=shot.get("camera_movement") or "-",
                lens=shot.get("lens") or "-",
                light=shot.get("lighting") or "-",
                grade=shot.get("color_grade") or "-",
                block=shot.get("blocking") or "-",
                tr=shot.get("transition_out") or "-",
            )
        )
    if not shots:
        lines.append("- tidak teridentifikasi dari sampel frame")

    lines += [
        "",
        "### Camera Language",
        *_bullets(director.get("camera_language")),
        "",
        "### Lighting & Color",
        *_bullets(director.get("lighting_color")),
        "",
        "### Blocking & Staging",
        *_bullets(director.get("blocking_staging")),
        "",
        "### Visual Storytelling",
        *_bullets(director.get("visual_storytelling")),
        "",
        "## AUDIO ENVELOPE (terukur, bukan inferensi)",
        *[f"- {cue['label']}" for cue in cues],
        "",
    ]
    if transcript:
        lines += ["## TRANSKRIP DIALOG (Whisper lokal)", "", transcript.strip(), ""]
    lines += [
        "## SAMPLING FRAME",
        *[f"- Frame {frame['index']} @ {frame['label']}" for frame in frames],
        "",
        f"_Dihasilkan otomatis oleh pipeline multimodal Muse untuk dataset {style_name}. "
        "Semua timestamp relatif terhadap awal klip._",
    ]
    return "\n".join(line for line in lines if line is not None).strip() + "\n"


# ----------------------------------------------------------------------
# Orchestration
# ----------------------------------------------------------------------
def analyze_video_file(
    video_path: str | Path,
    *,
    clip_name: str,
    style_name: str,
    max_frames: int | None = None,
) -> dict[str, Any]:
    """Full pipeline: probe -> frames -> audio cues -> Muse -> markdown."""
    settings = get_settings()
    probe = probe_video(video_path)
    duration = float(probe["duration_sec"])
    max_duration = float(settings.video_max_duration_seconds or 0)
    if max_duration and duration > max_duration:
        raise ValueError(
            f"Durasi klip {duration:.0f}s melebihi batas {max_duration:.0f}s. "
            "Potong klip menjadi 1-3 menit."
        )

    frames_dir = Path(tempfile.mkdtemp(prefix="polia_video_frames_"))
    try:
        frames = extract_frames(
            video_path,
            frames_dir,
            duration_sec=duration,
            max_frames=max_frames or settings.muse_video_max_frames,
            long_edge=settings.muse_video_frame_long_edge,
        )
        cues = extract_audio_cues(video_path) if probe.get("has_audio") else []
        transcript = transcribe_audio(video_path) if probe.get("has_audio") else None
        analysis = analyze_with_muse(frames, cues, transcript, clip_name=clip_name)
        markdown = render_dataset_markdown(
            analysis,
            clip_name=clip_name,
            style_name=style_name,
            probe=probe,
            frames=frames,
            cues=cues,
            transcript=transcript,
        )
        return {
            "probe": probe,
            "frames": frames,
            "audio_cues": cues,
            "transcript": transcript,
            "analysis": analysis,
            "markdown": markdown,
        }
    finally:
        shutil.rmtree(frames_dir, ignore_errors=True)


def cleanup_video(video_path: str | Path | None) -> bool:
    """Delete a temporary upload once its analysis is safely stored."""
    if not video_path:
        return False
    path = Path(str(video_path))
    try:
        if path.is_file():
            path.unlink()
            return True
    except OSError as exc:
        logger.warning("Failed to delete temporary video %s: %s", path, exc)
    return False
