"""Async client for the Polia AI Director Trainer RAG Bridge (127.0.0.1:8765).

Retrieves curated Sequence Grammars and Shot Templates with strict graceful
fallback so studio generation never blocks or fails if the bridge is offline,
times out, or has an empty knowledge base.
"""

from __future__ import annotations

import asyncio
import logging
import re
from typing import Any

import httpx

from backend.app.core.config import get_settings
from backend.app.domain.catalog import SPECIAL_GENRE_CATALOG, STYLE_CATALOG
from backend.app.domain.isolated_training_catalog import (
    SPECIAL_GENRE_KEYS,
    get_isolated_training_target,
    normalize_style_key,
    resolve_technique_namespaces,
)

logger = logging.getLogger("polia.director_rag")

_STYLE_CODE_RE = re.compile(r"^#?\s*style[\s_-]*0?(\d{1,2})$", re.IGNORECASE)
_STYLE_NAME_TO_CODE: dict[str, str] = {
    entry["name"].strip().lower(): entry["code"]
    for entry in STYLE_CATALOG
    if entry.get("code") and entry.get("name")
}

# Legacy narrative genres -> canonical Matrix #Style 01..#Style 18 codes
_LEGACY_GENRE_STYLE_MAP: dict[str, str] = {
    "action": "#Style 01",
    "mecha": "#Style 01",
    "blockbuster": "#Style 01",
    "superhero": "#Style 01",
    "sci-fi": "#Style 02",
    "scifi": "#Style 02",
    "science fiction": "#Style 02",
    "cyberpunk": "#Style 02",
    "thriller": "#Style 02",
    "mystery": "#Style 02",
    "cinematic": "#Style 02",
    "cinematic drama": "#Style 02",
    "cinematic film": "#Style 02",
    "imax": "#Style 02",
    "bollywood": "#Style 03",
    "musical": "#Style 03",
    "xianxia": "#Style 04",
    "wuxia": "#Style 04",
    "historical": "#Style 04",
    "k-drama": "#Style 05",
    "kdrama": "#Style 05",
    "romance": "#Style 05",
    "melodrama": "#Style 05",
    "drama": "#Style 05",
    "donghua": "#Style 06",
    "fantasy": "#Style 07",
    "high fantasy": "#Style 07",
    "medieval": "#Style 07",
    "nusantara": "#Style 08",
    "indonesian": "#Style 08",
    "indonesia": "#Style 08",
    "pixar": "#Style 09",
    "disney": "#Style 09",
    "animation": "#Style 09",
    "3d animation": "#Style 09",
    "family": "#Style 09",
    "comedy": "#Style 10",
    "dreamworks": "#Style 10",
    "illumination": "#Style 10",
    "steampunk": "#Style 11",
    "arcane": "#Style 11",
    "metahuman": "#Style 12",
    "unreal": "#Style 12",
    "stop-motion": "#Style 13",
    "stop motion": "#Style 13",
    "cartoon": "#Style 14",
    "2d": "#Style 14",
    "anime": "#Style 15",
    "ghibli": "#Style 16",
    "horror": "#Style 17",
    "noir": "#Style 17",
    "graphic novel": "#Style 17",
    "dark": "#Style 17",
    "crime": "#Style 17",
    "vintage": "#Style 18",
    "retro": "#Style 18",
    "technicolor": "#Style 18",
}


def normalize_style_code(value: str | None) -> str | None:
    """Normalize explicit `#Style 01`..`#Style 18` codes or catalog style names."""
    if not isinstance(value, str):
        return None
    cleaned = value.strip()
    if not cleaned:
        return None

    match = _STYLE_CODE_RE.match(cleaned)
    if match:
        num = int(match.group(1))
        if 1 <= num <= 18:
            return f"#Style {num:02d}"

    return _STYLE_NAME_TO_CODE.get(cleaned.lower())


_SPECIAL_NAME_TO_KEY: dict[str, str] = {
    str(entry.get("name") or "").strip().lower(): str(entry["slug"])
    for entry in SPECIAL_GENRE_CATALOG
    if entry.get("slug") and entry.get("name")
}


def _resolve_special_namespace(value: str | None) -> str | None:
    """Resolve a special genre slug/name into its canonical isolated namespace."""
    if not isinstance(value, str) or not value.strip():
        return None
    lowered = value.strip().lower()
    if lowered in SPECIAL_GENRE_KEYS:
        return lowered
    if lowered in _SPECIAL_NAME_TO_KEY:
        return _SPECIAL_NAME_TO_KEY[lowered]
    key = normalize_style_key(lowered)
    if key in SPECIAL_GENRE_KEYS:
        return key
    compact = lowered.replace(" ", "_").replace("-", "_")
    if compact in SPECIAL_GENRE_KEYS:
        return compact
    if compact in ("roblox", "minecraft", "gacha_life", "gacha"):
        aliases = {
            "roblox": "roblox_movie",
            "minecraft": "minecraft_movie",
            "gacha_life": "gacha_life_movie",
            "gacha": "gacha_life_movie",
        }
        return aliases[compact]
    return None


def resolve_style_filter(style_code: str | None = None, genre: str | None = None) -> str | None:
    """Resolve MovieAIProducer style/genre inputs into canonical RAG namespaces."""
    for candidate in (style_code, genre):
        resolved_key = normalize_style_key(candidate)
        if resolved_key:
            target = get_isolated_training_target(resolved_key)
            if target:
                return str(target["director_namespace"])
    explicit_special = _resolve_special_namespace(style_code)
    if explicit_special:
        return explicit_special

    explicit = normalize_style_code(style_code)
    if explicit:
        return explicit

    genre_special = _resolve_special_namespace(genre)
    if genre_special:
        return genre_special

    genre_as_style = normalize_style_code(genre)
    if genre_as_style:
        return genre_as_style

    if isinstance(genre, str) and genre.strip():
        lowered = genre.strip().lower()
        if lowered in SPECIAL_GENRE_KEYS:
            # Return genre verbatim so trainer performs isolated partition query, NOT photorealistic fallback
            return lowered

        if lowered in _LEGACY_GENRE_STYLE_MAP:
            return _LEGACY_GENRE_STYLE_MAP[lowered]
        for part in re.split(r"[/,&|]+", lowered):
            part_clean = part.strip()
            if part_clean in _LEGACY_GENRE_STYLE_MAP:
                return _LEGACY_GENRE_STYLE_MAP[part_clean]
        for token in re.split(r"[\s/,&|_-]+", lowered):
            if token in _LEGACY_GENRE_STYLE_MAP:
                return _LEGACY_GENRE_STYLE_MAP[token]
        return "#Style 02"

    return None

_ENGINE_MAP: dict[str, str] = {
    "veo": "veo",
    "google_veo": "veo",
    "google_flow": "veo",
    "flow": "veo",
    "runway": "runway",
    "runway_gen3": "runway",
    "gen3": "runway",
    "kling": "kling",
    "kling_ai": "kling",
    "kling_1.5": "kling",
    "kling_2.0": "kling",
    "sora": "sora",
    "openai_sora": "sora",
    "wan2.1": "wan2.1",
    "wan2_1": "wan2.1",
    "comfyui": "wan2.1",
    "comfyui_wan2.1_t2v_14b": "wan2.1",
    "flux": "flux",
    "flux_dev": "flux",
    "flux_schnell": "flux",
    "9router": "flux",
    "nine_router": "flux",
    "9router_ai": "flux",
    "gemini_image": "flux",
    "multimodel": "flux",
    "sd35": "flux",
    "sd35_large": "flux",
    "huggingface": "flux",
    "sd35_large_hf": "flux",
}


class _InstanceOrClassMethod:
    """Descriptor allowing `Client.retrieve(...)` and `Client(...).retrieve(...)`."""

    def __init__(self, func: Any):
        self._func = func

    def __get__(self, instance: Any, owner: type[Any]) -> Any:
        target = instance if instance is not None else owner()
        return self._func.__get__(target, owner)


def empty_rag_result(
    *,
    status: str = "empty",
    error: str | None = None,
    style_filter: str | None = None,
    latency_ms: float = 0.0,
) -> dict[str, Any]:
    """Return a canonical empty retrieval payload with explicit RAG provenance telemetry."""
    return {
        "director_context": "",
        "shots": [],
        "grammars": [],
        "telemetry": {
            "service": "director_8765",
            "endpoint": "/api/v1/director/retrieve",
            "status": status,
            "shots_hits": 0,
            "grammars_hits": 0,
            "hits": 0,
            "style_filter": style_filter,
            "error": error,
            "latency_ms": round(latency_ms, 2),
        },
    }


def map_target_engine(provider_target: str | None) -> str:
    """Map MovieAIProducer provider targets to trainer engines."""
    cleaned = (provider_target or "veo").lower().strip()
    return _ENGINE_MAP.get(cleaned, "veo")


class DirectorRAGClient:
    """Async HTTP client for querying the Polia AI Director RAG Bridge."""

    def __init__(
        self,
        enabled: bool | None = None,
        base_url: str | None = None,
        token: str | None = None,
        timeout_sec: float | None = None,
    ):
        settings = get_settings()
        self.enabled = settings.polia_rag_enabled if enabled is None else enabled
        self.base_url = (base_url or settings.polia_rag_url or "http://127.0.0.1:8765").rstrip("/")
        self.token = settings.polia_rag_token if token is None else token
        raw_timeout = settings.polia_rag_timeout_sec if timeout_sec is None else timeout_sec
        self.timeout_sec = max(8.0, float(raw_timeout or 8.0)) if timeout_sec is None else float(raw_timeout)

    async def _fetch_technique_contexts(
        self,
        query: str,
        technique_slugs: Any,
        headers: dict[str, str],
    ) -> dict[str, Any]:
        """Fetch isolated Director knowledge for stackable cinematic techniques."""
        namespaces = resolve_technique_namespaces(technique_slugs)
        if not namespaces or not self.enabled:
            return {
                "applied_techniques": [],
                "technique_context": "",
                "technique_cues": "",
                "technique_hits": 0,
                "technique_contexts": [],
            }

        url = f"{self.base_url}/api/v1/director/knowledge/retrieve"

        async def _query_one(tech_ns: str) -> dict[str, Any] | None:
            payload = {
                "namespace": tech_ns,
                "query": query[:1200],
                "top_k": 5,
                "track": "director",
            }
            try:
                async with httpx.AsyncClient(timeout=self.timeout_sec) as client:
                    resp = await client.post(url, json=payload, headers=headers)
                    if resp.status_code != 200:
                        return None
                    data = resp.json()
                    if not isinstance(data, dict):
                        return None
                    items = data.get("items") if isinstance(data.get("items"), list) else []
                    ctx = str(data.get("director_context") or "").strip()
                    if not items and not ctx:
                        return None
                    return {"namespace": tech_ns, "items": items, "director_context": ctx}
            except Exception:
                return None

        results = await asyncio.gather(*(_query_one(ns) for ns in namespaces))
        blocks: list[str] = []
        cue_bits: list[str] = []
        contexts: list[dict[str, Any]] = []
        total_hits = 0

        for res in results:
            if not res:
                continue
            tech_ns = res["namespace"]
            target = get_isolated_training_target(tech_ns) or {}
            label = f"{target.get('name', tech_ns)} ({target.get('code', tech_ns.upper())})"
            items = res["items"]
            total_hits += len(items)
            ctx = res["director_context"]
            if not ctx and items:
                ctx = "\n".join(
                    f"- {str(it.get('title') or tech_ns)}: {str(it.get('content') or '').strip()}"
                    for it in items[:4]
                    if isinstance(it, dict) and str(it.get("content") or "").strip()
                )
            if ctx:
                blocks.append(f"[CINEMATIC TECHNIQUE: {label} | namespace={tech_ns}]\n{ctx}")
            for it in items[:2]:
                if isinstance(it, dict):
                    snippet = str(it.get("content") or "").strip()[:140].rstrip(" ,.;")
                    if snippet:
                        cue_bits.append(f"{target.get('code', tech_ns)}: {snippet}")
            contexts.append(res)

        return {
            "applied_techniques": namespaces,
            "technique_context": "\n\n".join(blocks),
            "technique_cues": " | ".join(cue_bits),
            "technique_hits": total_hits,
            "technique_contexts": contexts,
        }

    @_InstanceOrClassMethod
    async def retrieve(
        self,
        scene_beat: str,
        genre: str | None = None,
        engine: str = "veo",
        top_k: int = 4,
        style_code: str | None = None,
        technique_slugs: list[str] | tuple[str, ...] | None = None,
    ) -> dict[str, Any]:
        """Query `/api/v1/director/retrieve` with 8.0s timeout, 1x retry, and explicit RAG telemetry."""
        if not self.enabled:
            logger.debug("Director RAG disabled via POLIA_RAG_ENABLED")
            return empty_rag_result(status="disabled")

        cleaned_beat = (scene_beat or "").strip()
        if not cleaned_beat:
            return empty_rag_result(status="empty")

        mapped_engine = map_target_engine(engine)
        clamped_top_k = max(1, min(int(top_k), 20))
        resolved_style = resolve_style_filter(style_code=style_code, genre=genre)
        payload: dict[str, Any] = {
            "scene_beat": cleaned_beat[:1200],
            "genre": resolved_style,
            "engine": mapped_engine,
            "top_k": clamped_top_k,
        }
        headers = {"Content-Type": "application/json"}
        if self.token:
            headers["X-Polia-Token"] = self.token

        import time
        url = f"{self.base_url}/api/v1/director/retrieve"
        t0 = time.perf_counter()
        data: Any = None
        last_status = "degraded_error"
        last_err = ""
        used_unfiltered_fallback = False

        for attempt in range(2):
            try:
                async with httpx.AsyncClient(timeout=self.timeout_sec) as client:
                    resp = await client.post(url, json=payload, headers=headers)
                    if resp.status_code != 200:
                        last_status = f"degraded_http_{resp.status_code}"
                        last_err = f"HTTP {resp.status_code}: {resp.text[:160]}"
                        logger.warning("Director RAG HTTP %s from bridge (attempt %d)", resp.status_code, attempt + 1)
                        continue
                    data = resp.json()
                    if (
                        isinstance(data, dict)
                        and resolved_style is not None
                        and not (data.get("shots") or data.get("grammars"))
                    ):
                        fallback_payload = {**payload, "genre": None}
                        fb_resp = await client.post(url, json=fallback_payload, headers=headers)
                        if fb_resp.status_code == 200 and isinstance(fb_resp.json(), dict):
                            data = fb_resp.json()
                            used_unfiltered_fallback = True
                    break
            except httpx.TimeoutException:
                last_status = "degraded_timeout"
                last_err = f"Timed out after {self.timeout_sec:.1f}s"
                logger.warning("Director RAG timed out after %.2fs (attempt %d)", self.timeout_sec, attempt + 1)
            except httpx.HTTPError as exc:
                last_status = "degraded_offline"
                last_err = f"{type(exc).__name__}: {exc}"
                logger.warning("Director RAG connection/HTTP error (%s)", type(exc).__name__)
                break
            except Exception as exc:
                last_status = "degraded_error"
                last_err = f"{type(exc).__name__}: {exc}"
                logger.warning("Director RAG unexpected error (%s)", type(exc).__name__)
                break

        tech_data = await self._fetch_technique_contexts(cleaned_beat, technique_slugs, headers)
        elapsed = (time.perf_counter() - t0) * 1000.0
        if not isinstance(data, dict):
            res = empty_rag_result(
                status=last_status,
                error=last_err,
                style_filter=resolved_style,
                latency_ms=elapsed,
            )
            if tech_data["technique_context"]:
                res["director_context"] = tech_data["technique_context"]
                res["technique_context"] = tech_data["technique_context"]
                res["technique_cues"] = tech_data["technique_cues"]
                res["technique_contexts"] = tech_data["technique_contexts"]
                res["telemetry"]["applied_techniques"] = tech_data["applied_techniques"]
                res["telemetry"]["technique_hits"] = tech_data["technique_hits"]
            return res

        shots = data.get("shots") if isinstance(data.get("shots"), list) else []
        grammars = data.get("grammars") if isinstance(data.get("grammars"), list) else []
        total_hits = len(shots) + len(grammars)
        base_context = str(data.get("director_context") or "").strip()
        combined_context = "\n\n".join(
            part for part in (base_context, tech_data["technique_context"]) if part
        )
        return {
            "director_context": combined_context,
            "shots": shots,
            "grammars": grammars,
            "technique_context": tech_data["technique_context"],
            "technique_cues": tech_data["technique_cues"],
            "technique_contexts": tech_data["technique_contexts"],
            "telemetry": {
                "service": "director_8765",
                "endpoint": "/api/v1/director/retrieve",
                "status": "ok" if (total_hits > 0 or tech_data["technique_hits"] > 0) else "empty",
                "shots_hits": len(shots),
                "grammars_hits": len(grammars),
                "hits": total_hits,
                "style_filter": resolved_style,
                "applied_techniques": tech_data["applied_techniques"],
                "technique_hits": tech_data["technique_hits"],
                "unfiltered_fallback": used_unfiltered_fallback,
                "error": None,
                "latency_ms": round(elapsed, 2),
            },
        }

    @staticmethod
    def format_treatment_grammar(rag_result: dict[str, Any]) -> str:
        """Format retrieved Sequence Grammar for Master Treatment prompts."""
        grammars = rag_result.get("grammars") or []
        technique_context = str(rag_result.get("technique_context") or "").strip()
        if not grammars and not technique_context:
            return ""

        lines: list[str] = []
        if grammars:
            g = grammars[0]
            lines.append("DIRECTOR KNOWLEDGE BASE REFERENCE (Optional Cinematography Inspiration):")
            if g.get("title"):
                lines.append(f"- Reference Sequence: {g['title']}")
            if g.get("director_master_rule"):
                lines.append(f"- Director Master Rule: {g['director_master_rule']}")
            if g.get("pacing_curve"):
                lines.append(f"- Pacing Curve: {g['pacing_curve']}")

            mini_arcs = g.get("dramatic_mini_arcs") or []
            if isinstance(mini_arcs, list) and mini_arcs:
                arc_bits = []
                for arc in mini_arcs[:3]:
                    if isinstance(arc, dict):
                        br = arc.get("beat_range", "")
                        intent = arc.get("narrative_intent", "")
                        strat = arc.get("visual_strategy", "")
                        arc_bits.append(f"Beats {br} ({intent}: {strat})".strip())
                if arc_bits:
                    lines.append(f"- Dramatic Mini-Arcs: {'; '.join(arc_bits)}")
            if len(lines) == 1:
                lines.clear()

        if technique_context:
            lines.append(technique_context)

        return "\n\n".join(lines) if lines else ""

    @staticmethod
    def format_act_context(rag_result: dict[str, Any]) -> str:
        """Format retrieved directing grammar/context for Act scene chunk prompts."""
        grammars = rag_result.get("grammars") or []
        shots = rag_result.get("shots") or []
        technique_context = str(rag_result.get("technique_context") or "").strip()
        if not grammars and not shots and not technique_context:
            return ""

        lines: list[str] = []
        if grammars or shots:
            lines.append("DIRECTOR DIRECTING REFERENCE (Adapt pacing & camera flow when helpful):")
            if grammars:
                g = grammars[0]
                for label, key in (
                    ("Pacing Curve", "pacing_curve"),
                    ("Lens Progression", "lens_progression"),
                    ("Lighting Evolution", "lighting_evolution"),
                    ("Audio Bridge Strategy", "audio_bridge_strategy"),
                ):
                    val = g.get(key)
                    if val:
                        lines.append(f"- {label}: {val}")
            elif shots:
                for s in shots[:2]:
                    mc = s.get("matrix_codes") or {}
                    codes = " ".join(
                        str(mc.get(k))
                        for k in ("camera_code", "lens_code", "light_code", "speed_code")
                        if mc.get(k)
                    )
                    if codes:
                        lines.append(f"- Reference Beat ({s.get('shot_id', 'shot')}): {codes}")
            if len(lines) == 1:
                lines.clear()

        if technique_context:
            lines.append(technique_context)

        return "\n\n".join(lines) if lines else ""

    @staticmethod
    def format_transpile_cues(
        rag_result: dict[str, Any],
        max_shots: int = 3,
    ) -> tuple[str, list[dict[str, Any]]]:
        """Extract compact cinematography cues and lightweight metadata from shot matches."""
        shots = (rag_result.get("shots") or [])[:max_shots]
        technique_cues = str(rag_result.get("technique_cues") or "").strip()
        if not shots and not technique_cues:
            return "", []

        cue_snippets: list[str] = []
        refs: list[dict[str, Any]] = []
        for s in shots:
            if not isinstance(s, dict):
                continue
            mc = s.get("matrix_codes") or {}
            refs.append({
                "shot_id": s.get("shot_id"),
                "similarity": s.get("similarity"),
                "genre": s.get("genre"),
                "engine": s.get("engine"),
                "matrix_codes": mc,
            })
            pos = str(s.get("positive_prompt") or "").strip()
            if pos:
                trimmed = pos[:180].rstrip(" ,.;")
                cue_snippets.append(trimmed)

        if technique_cues:
            cue_snippets.append(technique_cues[:240].rstrip(" ,.;"))

        cues_text = " | ".join(cue_snippets) if cue_snippets else ""
        return cues_text, refs

    @_InstanceOrClassMethod
    async def retrieve_character_casting_slots(
        self,
        *,
        character_name: str,
        raw_biometric_text: str,
        style_code: str | None = None,
        narrative_summary: str = "",
    ) -> dict[str, Any] | None:
        """Best-effort Polia AI Director character visual translation lookup (returns None on offline/unsupported)."""
        if not self.enabled:
            return None
        cleaned_bio = (raw_biometric_text or "").strip()
        if not cleaned_bio:
            return None

        resolved_style = resolve_style_filter(style_code=style_code) or "#Style 01"
        payload = {
            "character_name": character_name or "",
            "raw_biometric_text": cleaned_bio[:1200],
            "narrative_summary": (narrative_summary or "")[:600],
            "style_code": resolved_style,
            "slot": "closeup",
        }
        headers = {"Content-Type": "application/json"}
        if self.token:
            headers["X-Polia-Token"] = self.token

        url = f"{self.base_url}/api/v1/director/translate-character"
        try:
            async with httpx.AsyncClient(timeout=self.timeout_sec) as client:
                resp = await client.post(url, json=payload, headers=headers)
                if resp.status_code != 200:
                    return None
                data = resp.json()
                if isinstance(data, dict) and isinstance(data.get("slots"), dict):
                    return data["slots"]
                if isinstance(data, dict) and data.get("character_identity_and_facial_features"):
                    return data
        except Exception:
            return None
        return None
