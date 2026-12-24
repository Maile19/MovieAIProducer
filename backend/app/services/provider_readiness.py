"""Provider Readiness Integrity service (Phase 6.4).

Separates provider readiness into explicit, auditable states so mock or
unconfigured providers are never conflated with live-healthy providers.
Never exposes credentials or secrets.
"""

from __future__ import annotations

import enum
import os
import sqlite3
from pathlib import Path
from typing import Any, Dict

from backend.app.core.config import get_settings
from backend.app.core.proxy_health import check_socks5_health
from backend.app.domain.video_providers import AUDIO_PROVIDER, VIDEO_ENGINES
from backend.app.services.provider_vault import get_provider_credential, mask_api_key


class ProviderReadinessStatus(str, enum.Enum):
    LIVE_CONFIGURED = "LIVE_CONFIGURED"
    LIVE_HEALTHY = "LIVE_HEALTHY"
    LIVE_UNAVAILABLE = "LIVE_UNAVAILABLE"
    AUTH_FAILED = "AUTH_FAILED"
    NOT_CONFIGURED = "NOT_CONFIGURED"
    MOCK_ONLY = "MOCK_ONLY"
    UNKNOWN = "UNKNOWN"


def _flow_readiness(*, check_live_health: bool = False) -> Dict[str, Any]:
    db_path = Path(get_settings().database_path)
    if not db_path.is_absolute():
        db_path = Path(__file__).resolve().parents[3] / db_path

    active_accounts = 0
    need_relogin = 0
    proxy_url = None
    if db_path.is_file():
        conn = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True)
        try:
            rows = conn.execute("SELECT status, profile_dir FROM flow_accounts").fetchall()
            for st, pdir in rows:
                if st == "active" and pdir and os.path.isdir(pdir):
                    active_accounts += 1
                elif st == "need_relogin":
                    need_relogin += 1
            try:
                prow = conn.execute(
                    "SELECT value FROM flow_settings WHERE key = 'socks5_proxy'"
                ).fetchone()
                if prow:
                    proxy_url = prow[0]
            except sqlite3.Error:
                pass
        except sqlite3.Error:
            return {
                "provider_key": "google_flow",
                "status": ProviderReadinessStatus.UNKNOWN.value,
                "live_verified": False,
                "detail": "flow_accounts table unreadable",
            }
        finally:
            conn.close()

    if active_accounts == 0 and need_relogin == 0:
        return {
            "provider_key": "google_flow",
            "status": ProviderReadinessStatus.NOT_CONFIGURED.value,
            "live_verified": False,
            "active_accounts": 0,
            "need_relogin_accounts": 0,
            "detail": "No Google Flow accounts configured",
        }

    if active_accounts == 0:
        return {
            "provider_key": "google_flow",
            "status": ProviderReadinessStatus.AUTH_FAILED.value,
            "live_verified": False,
            "active_accounts": 0,
            "need_relogin_accounts": need_relogin,
            "detail": "All Google Flow accounts require relogin",
        }

    if not check_live_health:
        return {
            "provider_key": "google_flow",
            "status": ProviderReadinessStatus.LIVE_CONFIGURED.value,
            "live_verified": False,
            "active_accounts": active_accounts,
            "need_relogin_accounts": need_relogin,
            "detail": "Active Flow profiles configured; live proxy/session check not executed",
        }

    proxy_res = check_socks5_health(proxy_url, timeout=3.5)
    if proxy_res.get("healthy"):
        return {
            "provider_key": "google_flow",
            "status": ProviderReadinessStatus.LIVE_HEALTHY.value,
            "live_verified": True,
            "active_accounts": active_accounts,
            "need_relogin_accounts": need_relogin,
            "proxy_healthy": True,
            "detail": proxy_res.get("detail") or "SOCKS5 proxy healthy and active profiles present",
        }

    return {
        "provider_key": "google_flow",
        "status": ProviderReadinessStatus.LIVE_UNAVAILABLE.value,
        "live_verified": False,
        "active_accounts": active_accounts,
        "need_relogin_accounts": need_relogin,
        "proxy_healthy": False,
        "detail": proxy_res.get("detail") or "SOCKS5 proxy unavailable",
    }


def evaluate_provider_readiness(
    provider_key: str,
    *,
    check_live_health: bool = False,
    mock_mode: bool = False,
) -> Dict[str, Any]:
    """Return honest, auditable readiness status for a single provider."""
    if mock_mode:
        return {
            "provider_key": provider_key,
            "status": ProviderReadinessStatus.MOCK_ONLY.value,
            "live_verified": False,
            "detail": "Explicit mock mode active; not a live provider",
        }

    if provider_key == "google_flow":
        return _flow_readiness(check_live_health=check_live_health)

    credential = get_provider_credential(provider_key)
    if not credential or not credential.get("api_key"):
        return {
            "provider_key": provider_key,
            "status": ProviderReadinessStatus.NOT_CONFIGURED.value,
            "live_verified": False,
            "detail": f"Provider '{provider_key}' is not configured in vault",
        }

    return {
        "provider_key": provider_key,
        "status": ProviderReadinessStatus.LIVE_CONFIGURED.value,
        "live_verified": False,
        "masked_api_key": mask_api_key(credential["api_key"]),
        "detail": "Credential present in vault; live API call not executed",
    }


def get_all_providers_readiness(*, check_live_health: bool = False) -> Dict[str, Any]:
    """Return readiness summary across Google Flow, ElevenLabs, and all video adapters."""
    video_keys = sorted({p.key for eng in VIDEO_ENGINES.values() for p in eng.providers.values()})
    providers: Dict[str, Dict[str, Any]] = {
        "google_flow": evaluate_provider_readiness("google_flow", check_live_health=check_live_health),
        AUDIO_PROVIDER["key"]: evaluate_provider_readiness(AUDIO_PROVIDER["key"], check_live_health=check_live_health),
    }
    for key in video_keys:
        providers[key] = evaluate_provider_readiness(key, check_live_health=check_live_health)

    any_video_configured = any(
        providers[k]["status"] in {ProviderReadinessStatus.LIVE_CONFIGURED.value, ProviderReadinessStatus.LIVE_HEALTHY.value}
        for k in video_keys
    )
    audio_status = providers[AUDIO_PROVIDER["key"]]["status"]
    audio_configured = audio_status in {ProviderReadinessStatus.LIVE_CONFIGURED.value, ProviderReadinessStatus.LIVE_HEALTHY.value}

    return {
        "providers": providers,
        "summary": {
            "google_flow_status": providers["google_flow"]["status"],
            "audio_ready": audio_configured,
            "video_ready": any_video_configured,
        },
    }
