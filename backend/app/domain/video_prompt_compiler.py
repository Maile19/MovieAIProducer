import json
from typing import Dict, Any, List, Optional
from backend.app.domain.video_providers import VIDEO_ENGINES

def compile_scene_video_payload(
    job_data: Dict[str, Any],
    flow_images: Dict[str, Any],
    audio_url: Optional[str] = None
) -> Dict[str, Any]:
    
    engine_key = job_data.get("engine")
    provider_key = job_data.get("provider_key")

    engine = VIDEO_ENGINES.get(engine_key)
    if not engine or provider_key not in engine.providers:
        raise ValueError("Invalid engine or provider")

    provider = engine.providers[provider_key]
    caps = provider.capabilities

    fallback = job_data.get("prompt") or ""
    prompt = (
        f"Shot 1 (0-3s): {job_data.get('shot1_action') or fallback}. "
        f"Shot 2 (3-7s): {job_data.get('shot2_action') or fallback}. "
        f"Shot 3 (7-10s): {job_data.get('shot3_action') or fallback}."
    )
    
    # 2. Frame Mapping
    payload = {
        "prompt": prompt,
        "start_frame": flow_images.get("shot1_image_url"),
        "end_frame": flow_images.get("shot3_image_url")
    }
    
    # Mid-frame logic
    if caps.supports_mid_frame:
        payload["mid_frame"] = flow_images.get("shot2_image_url")
    else:
        # Fallback - just use start/end if mid not supported
        pass
        
    # Audio
    if audio_url and caps.supports_audio_input:
        payload["audio_input_url"] = audio_url
        
    return payload
