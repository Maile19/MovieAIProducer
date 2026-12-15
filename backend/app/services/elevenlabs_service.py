import json
import os
import asyncio
import logging
import httpx
from mutagen.mp3 import MP3

from backend.app.services.provider_vault import get_provider_credential

logger = logging.getLogger(__name__)

DEFAULT_VOICE_ID = "pNInz6obpgDQGcFmaJgB"
DEFAULT_MODEL_ID = "eleven_multilingual_v2"
DEFAULT_BASE_URL = "https://api.elevenlabs.io/v1"


async def generate_elevenlabs_audio(text: str, project_id: str, srt_index: int | str) -> tuple[str, float]:
    """Generates audio with 3x exponential backoff and returns path and actual duration."""
    credentials = get_provider_credential("elevenlabs")
    if not credentials:
        raise RuntimeError("ElevenLabs credentials not configured")

    extra_config = json.loads(credentials.get("extra_config_json") or "{}")
    voice_id = extra_config.get("default_voice_id") or DEFAULT_VOICE_ID
    model_id = extra_config.get("default_model_id") or DEFAULT_MODEL_ID
    base_url = (credentials.get("base_url_override") or DEFAULT_BASE_URL).rstrip("/")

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
                    f"{base_url}/text-to-speech/{voice_id}",
                    headers={
                        "xi-api-key": credentials["api_key"],
                        "Content-Type": "application/json",
                    },
                    json={"text": text, "model_id": model_id},
                )

                # Check for rate limiting or server errors to trigger retry
                if response.status_code in (429, 502, 503, 504):
                    response.raise_for_status()

                response.raise_for_status()

                with open(output_path, "wb") as handle:
                    handle.write(response.content)
                break
            except (httpx.TimeoutException, httpx.ConnectError, httpx.HTTPStatusError) as e:
                if attempt < 3:
                    sleep_time = 2 ** (attempt + 1)
                    logger.warning(f"Audio generation attempt {attempt + 1} failed: {e}. Retrying in {sleep_time}s...")
                    await asyncio.sleep(sleep_time)
                else:
                    logger.error(f"Audio generation failed after 3 retries: {e}")
                    raise

    # Measure duration
    audio = MP3(output_path)
    duration = float(audio.info.length)

    return output_path, duration
