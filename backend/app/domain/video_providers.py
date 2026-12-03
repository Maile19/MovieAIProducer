import enum
from typing import List, Dict, Any, Optional
from dataclasses import dataclass, field


class ProviderTier(str, enum.Enum):
    OFFICIAL = "official"
    AGGREGATOR = "aggregator"


@dataclass
class ProviderCapability:
    supports_mid_frame: bool
    supports_end_frame: bool
    supports_audio_input: bool
    supported_resolutions: List[str]
    supported_fps: List[int]


@dataclass
class VideoProvider:
    key: str
    name: str
    portal_url: str
    tier: ProviderTier
    default_model_id: str
    estimated_cost_per_10s: float
    default_base_url: str = ""
    discount_badge: Optional[str] = None
    capabilities: ProviderCapability = field(default_factory=lambda: ProviderCapability(
        True, True, True, ["1080p"], [30]
    ))


@dataclass
class VideoEngine:
    name: str
    providers: Dict[str, VideoProvider]


VIDEO_ENGINES: Dict[str, VideoEngine] = {
    "magi_2": VideoEngine(
        name="Magi 2",
        providers={
            "sand_ai": VideoProvider(
                "sand_ai", "Sand AI (Official)", "https://sand.ai", ProviderTier.OFFICIAL,
                "magi-2-base", 0.5, "https://api.sand.ai/v1",
            ),
            "wavespeed": VideoProvider(
                "wavespeed", "WaveSpeed", "https://wavespeed.io", ProviderTier.AGGREGATOR,
                "magi-2-base", 0.3, "https://api.wavespeed.ai/api/v3", "Top Discount",
            ),
            "kie_ai": VideoProvider(
                "kie_ai", "Kie AI", "https://kie.ai", ProviderTier.AGGREGATOR,
                "magi-2-base", 0.35, "https://api.kie.ai/api/v1", "Top Discount",
            ),
            "fal_ai": VideoProvider(
                "fal_ai", "Fal AI", "https://fal.ai", ProviderTier.AGGREGATOR,
                "magi-2-base", 0.4, "https://queue.fal.run", "Fast Queue",
            ),
        },
    ),
    "seedance_2_5": VideoEngine(
        name="Seedance 2.5",
        providers={
            "byteplus_modelark": VideoProvider(
                "byteplus_modelark", "BytePlus ModelArk (Official)", "https://byteplus.com",
                ProviderTier.OFFICIAL, "seedance-2-5-pro", 0.6,
                "https://ark.ap-southeast.bytepluses.com/api/v3",
            ),
            "wavespeed": VideoProvider(
                "wavespeed", "WaveSpeed", "https://wavespeed.io", ProviderTier.AGGREGATOR,
                "seedance-2-5-pro", 0.35, "https://api.wavespeed.ai/api/v3", "Top Discount",
            ),
            "kie_ai": VideoProvider(
                "kie_ai", "Kie AI", "https://kie.ai", ProviderTier.AGGREGATOR,
                "seedance-2-5-pro", 0.4, "https://api.kie.ai/api/v1", "Top Discount",
            ),
            "fal_ai": VideoProvider(
                "fal_ai", "Fal AI", "https://fal.ai", ProviderTier.AGGREGATOR,
                "seedance-2-5-pro", 0.45, "https://queue.fal.run", "Fast Queue",
            ),
        },
    ),
}

AUDIO_PROVIDER = {
    "key": "elevenlabs",
    "name": "ElevenLabs Audio API",
    "base_url": "https://api.elevenlabs.io/v1",
    "portal_url": "https://elevenlabs.io/app/settings/api-keys",
    "default_voice_id": "pNInz6obpgDQGcFmaJgB",
    "default_model_id": "eleven_multilingual_v2",
}


def resolve_best_provider(engine_key: str, configured_provider_keys: List[str]) -> Dict[str, Any]:
    engine = VIDEO_ENGINES.get(engine_key)
    if not engine:
        return {"error": "Engine not found"}

    candidates = [p for p in engine.providers.values() if p.key in configured_provider_keys]

    if not candidates:
        cheapest = min(engine.providers.values(), key=lambda x: x.estimated_cost_per_10s)
        return {"recommended": cheapest, "status": "none_configured", "portal_url": cheapest.portal_url}

    best = min(candidates, key=lambda x: x.estimated_cost_per_10s)
    return {"recommended": best, "status": "configured"}
