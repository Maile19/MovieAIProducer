import json
from typing import Any, Dict

from fastapi import APIRouter, Body, Depends, HTTPException, status

from backend.app.api.deps import get_current_user, require_manager_role
from backend.app.infrastructure.database.models.auth import UserModel

from backend.app.domain.video_providers import (
    AUDIO_PROVIDER,
    VIDEO_ENGINES,
    resolve_best_provider,
)
from backend.app.services.provider_readiness import (
    evaluate_provider_readiness,
    get_all_providers_readiness,
)
from backend.app.services.provider_vault import (
    get_provider_credential,
    list_configured_provider_keys,
    mask_api_key,
    save_provider_credential,
)

router = APIRouter(prefix="/settings", tags=["Provider Settings"])


@router.get("/providers", status_code=status.HTTP_200_OK)
async def list_providers(
    current_user: UserModel = Depends(get_current_user),
) -> Dict[str, Any]:
    configured_keys = list_configured_provider_keys()
    catalog: Dict[str, Any] = {}

    for engine_key, engine in VIDEO_ENGINES.items():
        recommendation = resolve_best_provider(engine_key, configured_keys).get("recommended")
        providers = []
        for provider in engine.providers.values():
            credential = get_provider_credential(provider.key)
            configured = bool(credential and credential.get("api_key"))
            item = {
                "key": provider.key,
                "name": provider.name,
                "configured": configured,
                "readiness_status": evaluate_provider_readiness(provider.key)["status"],
                "base_url": (credential or {}).get("base_url_override") or provider.default_base_url,
                "portal_url": provider.portal_url,
                "tier": provider.tier.value,
                "discount_badge": provider.discount_badge,
                "estimated_cost_per_10s": provider.estimated_cost_per_10s,
                "default_model_id": provider.default_model_id,
            }
            if configured:
                item["masked_api_key"] = mask_api_key(credential["api_key"])
            providers.append(item)

        catalog[engine_key] = {
            "name": engine.name,
            "providers": providers,
            "best_recommendation": recommendation.key if recommendation else None,
        }

    audio_credential = get_provider_credential(AUDIO_PROVIDER["key"])
    audio_config = {
        "default_voice_id": AUDIO_PROVIDER["default_voice_id"],
        "default_model_id": AUDIO_PROVIDER["default_model_id"],
    }
    if audio_credential:
        audio_config.update(json.loads(audio_credential.get("extra_config_json") or "{}"))

    audio_configured = bool(audio_credential and audio_credential.get("api_key"))
    audio_item: Dict[str, Any] = {
        "key": AUDIO_PROVIDER["key"],
        "name": AUDIO_PROVIDER["name"],
        "base_url": (audio_credential or {}).get("base_url_override") or AUDIO_PROVIDER["base_url"],
        "portal_url": AUDIO_PROVIDER["portal_url"],
        "configured": audio_configured,
        "readiness_status": evaluate_provider_readiness(AUDIO_PROVIDER["key"])["status"],
        "extra_config": audio_config,
    }
    if audio_configured:
        audio_item["masked_api_key"] = mask_api_key(audio_credential["api_key"])
    catalog["audio_providers"] = {
        "name": "Audio Providers",
        "providers": [audio_item],
        "best_recommendation": AUDIO_PROVIDER["key"] if audio_configured else None,
        AUDIO_PROVIDER["key"]: audio_item,
    }

    return catalog


@router.get("/providers/readiness", status_code=status.HTTP_200_OK)
async def get_providers_readiness(
    check_live: bool = False,
    current_user: UserModel = Depends(get_current_user),
) -> Dict[str, Any]:
    return {"data": get_all_providers_readiness(check_live_health=check_live)}


@router.put("/providers/{provider_key}", status_code=status.HTTP_200_OK)
async def update_provider(
    provider_key: str,
    data: Dict[str, Any] = Body(...),
    current_user: UserModel = Depends(get_current_user),
) -> Dict[str, Any]:
    require_manager_role(current_user)
    api_key = data.get("api_key")
    if not api_key:
        raise HTTPException(status_code=400, detail="api_key is required")
    save_provider_credential(
        provider_key,
        api_key,
        data.get("base_url_override") or None,
        data.get("extra_config") or {},
    )
    return {"status": "updated", "provider_key": provider_key}
