import json
import os

import httpx

from backend.app.services.provider_vault import get_provider_credential

DEFAULT_VOICE_ID = "pNInz6obpgDQGcFmaJgB"
DEFAULT_MODEL_ID = "eleven_multilingual_v2"
DEFAULT_BASE_URL = "https://api.elevenlabs.io/v1"


def generate_elevenlabs_audio(text: str, project_id: str, scene_id: str) -> str:
    credentials = get_provider_credential("elevenlabs")
    if not credentials:
        raise RuntimeError("ElevenLabs credentials not configured")

    extra_config = json.loads(credentials.get("extra_config_json") or "{}")
    voice_id = extra_config.get("default_voice_id") or DEFAULT_VOICE_ID
    model_id = extra_config.get("default_model_id") or DEFAULT_MODEL_ID
    base_url = (credentials.get("base_url_override") or DEFAULT_BASE_URL).rstrip("/")

    output_dir = os.path.join("/home/ubuntu/storage/projects", project_id, "audio")
    os.makedirs(output_dir, exist_ok=True)
    output_path = os.path.join(output_dir, f"scene_{scene_id}.mp3")

    with httpx.Client(timeout=120.0, follow_redirects=True) as client:
        response = client.post(
            f"{base_url}/text-to-speech/{voice_id}",
            headers={
                "xi-api-key": credentials["api_key"],
                "Content-Type": "application/json",
            },
            json={"text": text, "model_id": model_id},
        )
        response.raise_for_status()
        with open(output_path, "wb") as handle:
            handle.write(response.content)

    return output_path
