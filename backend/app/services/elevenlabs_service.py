import asyncio
import hashlib
import json
import logging
import os
import re
import tempfile
from pathlib import Path
from typing import Any

import httpx
from mutagen.mp3 import MP3

from backend.app.services.flow_observability import sanitize_provider_error
from backend.app.services.provider_vault import get_provider_credential

logger = logging.getLogger(__name__)

DEFAULT_VOICE_ID = "pNInz6obpgDQGcFmaJgB"
DEFAULT_MODEL_ID = "eleven_multilingual_v2"
DEFAULT_BASE_URL = "https://api.elevenlabs.io/v1"
_VOICE_ID_RE = re.compile(r"^[A-Za-z0-9_-]{4,64}$")


def _extract_character_voice_id(character: Any) -> str | None:
    if character is None:
        return None
    if isinstance(character, dict):
        raw_meta = character.get("sheet_metadata")
        if isinstance(raw_meta, str):
            try:
                raw_meta = json.loads(raw_meta)
            except (json.JSONDecodeError, TypeError, ValueError):
                raw_meta = {}
        meta = raw_meta if isinstance(raw_meta, dict) else character
        return (
            meta.get("voice_id")
            or meta.get("elevenlabs_voice_id")
            or character.get("voice_id")
        )
    raw_meta = getattr(character, "sheet_metadata", None)
    if isinstance(raw_meta, str):
        try:
            raw_meta = json.loads(raw_meta)
        except (json.JSONDecodeError, TypeError, ValueError):
            raw_meta = {}
    if isinstance(raw_meta, dict):
        vid = raw_meta.get("voice_id") or raw_meta.get("elevenlabs_voice_id")
        if vid is not None:
            return vid
    return getattr(character, "voice_id", None)


def resolve_elevenlabs_voice_id(
    *,
    voice_id: str | None = None,
    character: Any = None,
    project_default_voice_id: str | None = None,
    extra_config: dict[str, Any] | None = None,
) -> tuple[str, str]:
    """Resolve voice_id deterministically with explicit priority.

    Priority:
      1. explicit voice_id argument
      2. character metadata (sheet_metadata.voice_id / elevenlabs_voice_id)
      3. project_default_voice_id / extra_config.default_voice_id
      4. legacy DEFAULT_VOICE_ID
    Returns (resolved_voice_id, source_label).
    """
    candidates = [
        (voice_id, "explicit"),
        (_extract_character_voice_id(character), "character"),
        (project_default_voice_id, "project_default"),
        ((extra_config or {}).get("default_voice_id"), "provider_default"),
        (DEFAULT_VOICE_ID, "legacy_default"),
    ]
    for raw_val, source in candidates:
        if raw_val is None:
            continue
        cleaned = str(raw_val).strip()
        if not cleaned:
            continue
        if _VOICE_ID_RE.match(cleaned):
            return cleaned, source
        logger.warning("Ignoring invalid ElevenLabs voice_id from source=%s", source)
    return DEFAULT_VOICE_ID, "legacy_default"


def extract_audio_metadata(file_path: str | Path) -> dict[str, Any]:
    """Validate an MP3 file on disk and extract duration, MIME type, size, and SHA-256."""
    path = Path(file_path)
    if not path.is_file() or path.stat().st_size == 0:
        raise ValueError(f"Audio file missing or empty: {path}")

    raw_bytes = path.read_bytes()
    checksum = hashlib.sha256(raw_bytes).hexdigest()
    audio = MP3(str(path))
    duration = float(audio.info.length)
    if duration <= 0.0:
        raise ValueError(f"Invalid audio duration ({duration}) for {path}")

    return {
        "duration_seconds": duration,
        "mime_type": "audio/mpeg",
        "file_size_bytes": len(raw_bytes),
        "sha256_checksum": checksum,
        "bitrate": getattr(audio.info, "bitrate", None),
        "sample_rate": getattr(audio.info, "sample_rate", None),
    }


async def generate_elevenlabs_audio(
    text: str,
    project_id: str,
    srt_index: int | str,
    *,
    voice_id: str | None = None,
    character: Any = None,
    project_default_voice_id: str | None = None,
) -> tuple[str, float]:
    """Generates audio with character-aware voice routing, 3x backoff, atomic write, and Mutagen validation."""
    credentials = get_provider_credential("elevenlabs")
    if not credentials:
        raise RuntimeError("ElevenLabs credentials not configured")

    extra_config = json.loads(credentials.get("extra_config_json") or "{}")
    resolved_voice_id, voice_source = resolve_elevenlabs_voice_id(
        voice_id=voice_id,
        character=character,
        project_default_voice_id=project_default_voice_id,
        extra_config=extra_config,
    )
    model_id = extra_config.get("default_model_id") or DEFAULT_MODEL_ID
    base_url = (credentials.get("base_url_override") or DEFAULT_BASE_URL).rstrip("/")
    logger.info("ElevenLabs TTS voice resolved from source=%s", voice_source)

    output_dir = os.path.join("/home/ubuntu/storage/projects", project_id, "audio")
    os.makedirs(output_dir, exist_ok=True)
    try:
        suffix = f"{int(srt_index):03d}"
    except (TypeError, ValueError):
        suffix = str(srt_index)
    filename = f"srt_{suffix}.mp3"
    output_path = os.path.join(output_dir, filename)

    async with httpx.AsyncClient(timeout=120.0, follow_redirects=True) as client:
        for attempt in range(4):
            try:
                response = await client.post(
                    f"{base_url}/text-to-speech/{resolved_voice_id}",
                    headers={
                        "xi-api-key": credentials["api_key"],
                        "Content-Type": "application/json",
                    },
                    json={"text": text, "model_id": model_id},
                )

                if response.status_code in (429, 502, 503, 504):
                    response.raise_for_status()

                response.raise_for_status()

                fd, tmp_name = tempfile.mkstemp(prefix=".tts_", suffix=".tmp.mp3", dir=output_dir)
                os.close(fd)
                tmp_path = Path(tmp_name)
                try:
                    tmp_path.write_bytes(response.content)
                    meta = extract_audio_metadata(tmp_path)
                    os.chmod(tmp_path, 0o644)
                    os.replace(tmp_path, output_path)
                except Exception:
                    tmp_path.unlink(missing_ok=True)
                    raise
                break
            except (httpx.TimeoutException, httpx.ConnectError, httpx.HTTPStatusError) as e:
                safe_err = sanitize_provider_error(str(e)) or type(e).__name__
                api_key_val = str(credentials.get("api_key") or "")
                if api_key_val and api_key_val in safe_err:
                    safe_err = safe_err.replace(api_key_val, "[REDACTED]")
                if attempt < 3:
                    sleep_time = 2 ** (attempt + 1)
                    logger.warning(f"Audio generation attempt {attempt + 1} failed: {safe_err}. Retrying in {sleep_time}s...")
                    await asyncio.sleep(sleep_time)
                else:
                    logger.error(f"Audio generation failed after 3 retries: {safe_err}")
                    raise

    return output_path, float(meta["duration_seconds"])
