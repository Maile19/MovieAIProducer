"""Shared Scene/Shot Batch Compilation, Dual-RAG Pre-Compilation & Enqueue Service.

Ensures batch jobs in Render All Scenes (Google Flow) use the exact same
LivePromptTranspiler + Dual-RAG + Character/State DNA + Reference Path logic
as manual preview endpoints, across both FastAPI (async) and flow_image_worker (sync).
"""

from __future__ import annotations

import httpx
import json
import logging
import sqlite3
from typing import Any
from datetime import datetime, timedelta, timezone
from concurrent.futures import ThreadPoolExecutor
import asyncio
import uuid

from sqlalchemy import func, select, update
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm.attributes import flag_modified

from backend.app.core.config import get_settings
from backend.app.core.media_cleanup import (
    safe_delete_old_media_file_async,
    safe_delete_old_preview_file_async,
)

from backend.app.domain.screenwriter import PolyaScreenwriterEngine, sanitize_negative_prompts_for_style
from backend.app.domain.flow_image_prompt_compiler import compile_flow_image_prompt, COMPILER_VERSION, flow_job_provenance_fields
from backend.app.domain.character_prompt_compiler import (
    build_scene_character_description,
    resolve_scene_cast,
)
from backend.app.domain.transpiler import LivePromptTranspiler
from backend.app.domain.srt_to_director import SrtShotSpec, SrtToDirectorAdapter
from backend.app.infrastructure.database.engine import create_database_engine, run_sqlite_immediate_tx
from backend.app.infrastructure.database.session import create_session_factory
from backend.app.infrastructure.database.models.character import (
    CharacterModel,
    CharacterStateModel,
)
from backend.app.infrastructure.database.models.flow import (
    FlowAccountModel,
    FlowImageJobModel,
    SceneRenderBatchModel,
)
from backend.app.infrastructure.universal_image_adapter import UniversalImageAdapter, UniversalImageRequest
from backend.app.core import media_cleanup
from backend.app.infrastructure.database.models.project import (
    MasterProductionBibleModel,
    ProjectModel,
)
from backend.app.infrastructure.database.models.story import SceneModel, ShotModel
from backend.app.infrastructure.reference_paths import (
    build_cast_reference_paths,
    validate_reference_image_paths,
)

logger = logging.getLogger(__name__)


def _parse_json_dict(raw: Any) -> dict[str, Any]:
    if isinstance(raw, dict):
        return dict(raw)
    if isinstance(raw, str) and raw.strip():
        try:
            parsed = json.loads(raw)
            if isinstance(parsed, dict):
                return parsed
        except Exception:
            pass
    return {}


def is_scene_completed_for_skip(scene: SceneModel, scene_shots: list[ShotModel]) -> bool:
    """Return True if a scene is already COMPLETED and every shot has a rendered preview_url."""
    if (scene.status or "").strip().upper() != "COMPLETED":
        return False
    if not scene_shots:
        return False
    for sh in scene_shots:
        layers = _parse_json_dict(sh.fg_bg_layers)
        if not str(layers.get("preview_url") or "").strip():
            return False
    return True


def resolve_effective_negative_prompt(
    payload_negative: str | None,
    transpiled_negative: str | None,
    style_code: str,
) -> str:
    """Merge engine negative prompt with caller guidance and strip style-contradicting bans."""
    seen: set[str] = set()
    merged_tokens: list[str] = []
    for source in (transpiled_negative, payload_negative):
        if not source or not isinstance(source, str):
            continue
        for tok in source.split(","):
            t = tok.strip()
            if not t:
                continue
            low = t.lower()
            if low not in seen:
                seen.add(low)
                merged_tokens.append(t)
    if not merged_tokens:
        return ""
    sanitized = sanitize_negative_prompts_for_style([", ".join(merged_tokens)], style_code)
    return sanitized[0] if sanitized else ""


def resolve_target_background_candidate(
    *,
    shot_layers: dict[str, Any] | None,
    primary_shot_layers: dict[str, Any] | None,
    is_primary_or_first_shot: bool,
    ignore_existing_preview: bool,
) -> str | None:
    """Resolve background reference candidate safely for overwrite and shot continuity.

    - For Shot #1 (or a scene without shots): when ignore_existing_preview=True,
      NEVER reuse Shot #1's old preview_url as reference anchor (only custom_background if set).
    - For Shot #2..N: never use Shot #i's own old preview_url; allow custom_background or
      Shot #1's preview_url (which is the newly rendered Shot #1 image once unlocked).
    """
    layers = shot_layers or {}
    prim = primary_shot_layers or {}
    custom_bg = layers.get("custom_background")

    if is_primary_or_first_shot:
        if ignore_existing_preview:
            return custom_bg or None
        return custom_bg or layers.get("preview_url") or prim.get("preview_url")

    # Shot #2..N continuity: allow Shot #1's preview_url (or custom_background), never self preview_url
    scene_bg = prim.get("preview_url")
    return custom_bg or scene_bg


def _select_lead_character_and_state(
    chars: list[dict[str, Any]],
    states_by_char: dict[str, list[dict[str, Any]]],
    narrative_goal: str,
    act_number: int,
) -> tuple[dict[str, Any] | None, dict[str, Any] | None]:
    if not chars:
        return None, None
    goal_low = (narrative_goal or "").lower()
    lead_char = next(
        (c for c in chars if c.get("name") and str(c["name"]).lower() in goal_low),
        chars[0],
    )
    st_rows = states_by_char.get(str(lead_char["id"]), [])
    lead_state = None
    if st_rows:
        t_num = PolyaScreenwriterEngine._resolve_act_to_state_number(act_number, 4) or 1
        t_code = f"#State 0{t_num}"
        lead_state = next(
            (s for s in st_rows if (s.get("state_code") or "").upper() == t_code.upper()),
            st_rows[0],
        )
    return lead_char, lead_state


async def _load_project_compile_context_async(
    session: AsyncSession,
    project_id: uuid.UUID,
    *,
    aspect_ratio: str = "16:9",
) -> dict[str, Any]:
    """Load shared project/bible/character/account context once for batch or single-target compile."""
    project = (
        await session.execute(select(ProjectModel).where(ProjectModel.id == project_id))
    ).scalar_one_or_none()
    bible = (
        await session.execute(
            select(MasterProductionBibleModel)
            .where(MasterProductionBibleModel.project_id == project_id)
            .order_by(MasterProductionBibleModel.version.desc())
            .limit(1)
        )
    ).scalar_one_or_none()

    bible_styles = bible.style_parameters if (bible and isinstance(bible.style_parameters, dict)) else {}
    style_code = (
        bible_styles.get("master_style_code")
        or (project.target_style_code if project else None)
        or "#Style 01"
    )
    proj_settings = project.settings if (project and isinstance(project.settings, dict)) else {}
    proj_genre = proj_settings.get("genre") or proj_settings.get("genre_tone")
    eff_aspect = aspect_ratio or (project.aspect_ratio if project else None) or "16:9"

    chars_orm = list(
        (
            await session.execute(
                select(CharacterModel)
                .where(CharacterModel.project_id == project_id)
                .order_by(CharacterModel.created_at.asc())
            )
        ).scalars().all()
    )
    chars_dicts = [
        {
            "id": str(c.id),
            "name": c.name,
            "base_prompt": c.base_prompt,
            "closeup_image_url": c.closeup_image_url,
            "front_image_url": c.front_image_url,
            "dna_seed": c.dna_seed,
            "sheet_metadata": c.sheet_metadata,
        }
        for c in chars_orm
    ]
    states_by_char: dict[str, list[dict[str, Any]]] = {}
    if chars_dicts:
        char_ids = [c.id for c in chars_orm]
        st_rows = list(
            (
                await session.execute(
                    select(CharacterStateModel)
                    .where(CharacterStateModel.character_id.in_(char_ids))
                    .order_by(CharacterStateModel.state_code.asc())
                )
            ).scalars().all()
        )
        for st in st_rows:
            states_by_char.setdefault(str(st.character_id), []).append(
                {
                    "id": str(st.id),
                    "scene_id": str(st.scene_id) if st.scene_id else None,
                    "state_code": st.state_code,
                    "wardrobe": st.wardrobe,
                    "injuries_and_wear": st.injuries_and_wear,
                    "expression_anchor": st.expression_anchor,
                }
            )

    active_acc_count = (
        await session.execute(
            select(func.count(FlowAccountModel.id)).where(FlowAccountModel.status == "active")
        )
    ).scalar() or 0

    return {
        "style_code": style_code,
        "proj_genre": proj_genre,
        "eff_aspect": eff_aspect,
        "chars_dicts": chars_dicts,
        "states_by_char": states_by_char,
        "max_retries": max(int(active_acc_count) - 1, 0),
    }


def _character_match_payload(resolved: dict[str, Any]) -> dict[str, Any]:
    return {
        "fallback_first_char": bool(resolved.get("fallback_first_char")),
        "establishing": bool(resolved.get("establishing")),
        "cast": [
            {
                "character_id": str(e["character"].get("id") or ""),
                "name": e["character"].get("name"),
                "match_source": e.get("match_source"),
                "state_code": (e.get("state") or {}).get("state_code"),
                "state_source": e.get("state_source"),
            }
            for e in (resolved.get("cast") or [])
        ],
    }


def _build_compile_spec(
    *,
    ctx: dict[str, Any],
    scene: SceneModel,
    shot: ShotModel | None,
    primary_shot: ShotModel | None,
    provider_target: str,
    ignore_existing_preview: bool,
    suppress_primary_preview_until_unlock: bool = False,
    srt_shot: SrtShotSpec | None = None,
) -> dict[str, Any]:
    """Build pure-Python transpile kwargs and reference candidates from preloaded ORM objects."""
    active_shot = shot or primary_shot
    shot_layers = _parse_json_dict(active_shot.fg_bg_layers if active_shot else None)
    primary_layers = (
        {}
        if suppress_primary_preview_until_unlock
        else _parse_json_dict(primary_shot.fg_bg_layers if primary_shot else None)
    )

    t_num = PolyaScreenwriterEngine._resolve_act_to_state_number(scene.act_number, 4) or 1
    resolved = resolve_scene_cast(
        characters=ctx["chars_dicts"],
        states_by_char=ctx["states_by_char"],
        narrative_goal=scene.narrative_goal or "",
        slugline=scene.slugline or "",
        dialogues=[
            active_shot.dialogue if active_shot else None,
            primary_shot.dialogue if primary_shot else None,
        ],
        shot_layers=shot_layers,
        scene_id=str(scene.id),
        preferred_state_code=f"#State 0{t_num}",
    )
    cast_entries = resolved["cast"]
    lead_entry = cast_entries[0] if cast_entries else None
    lead_char = lead_entry["character"] if lead_entry else None

    def _member_payload(entry: dict[str, Any]) -> dict[str, Any]:
        ch = entry["character"]
        st = entry["state"] or {}
        return {
            "name": ch.get("name") or "",
            "character_dna": build_scene_character_description(ch.get("base_prompt")),
            "state_code": st.get("state_code") or "",
            "wardrobe": st.get("wardrobe") or "",
            "physical_damage": st.get("injuries_and_wear") or "",
            "emotional_anchor": st.get("expression_anchor") or "",
        }

    lead_member = _member_payload(lead_entry) if lead_entry else None
    cast_members = [_member_payload(e) for e in cast_entries[1:]]
    subjectless = bool(resolved["establishing"])

    transpile_kwargs = {
        "provider_target": provider_target,
        "style_code": ctx["style_code"],
        "camera_code": active_shot.camera_code if active_shot else "#Cam 01",
        "lens_code": active_shot.lens_code if active_shot else "#Lens 01",
        "comp_code": active_shot.comp_code if active_shot else "#Comp 01",
        "light_code": active_shot.light_code if active_shot else "#Light 01",
        "act_code": active_shot.act_code if active_shot else "#Act 01",
        "speed_code": active_shot.speed_code if active_shot else "#Speed 01",
        "character_dna": lead_member["character_dna"] if lead_member else "",
        "character_name": lead_member["name"] if lead_member else "",
        "state_code": (lead_member["state_code"] if lead_member else "") or "#State 01",
        "wardrobe": lead_member["wardrobe"] if lead_member else "",
        "physical_damage": lead_member["physical_damage"] if lead_member else "",
        "emotional_anchor": lead_member["emotional_anchor"] if lead_member else "",
        "cast_members": cast_members,
        "subjectless": subjectless,
        "slugline": scene.slugline,
        "narrative_goal": scene.narrative_goal,
        "action_description": (
            str(shot_layers.get("prompt_override") or "").strip()
            or f"{scene.slugline}, {scene.narrative_goal}"
        ),
        "dialogue": active_shot.dialogue if active_shot else None,
        "transition_type": active_shot.transition_type if active_shot else "NONE",
        "audio_lead_seconds": shot_layers.get("audio_lead_seconds"),
        "aspect_ratio": ctx["eff_aspect"],
        "genre": ctx["proj_genre"],
        "act_number": scene.act_number,
        "duration_seconds": active_shot.duration_seconds if active_shot else scene.duration_target,
    }

    if srt_shot is not None:
        # V3.4-clean SRT is authoritative for action, dialogue, speaker,
        # duration and cinematography. Legacy ORM values are only fallback.
        overrides = srt_shot.transpile_overrides()
        overrides.pop("srt_index", None)
        if not overrides.get("action_description"):
            overrides.pop("action_description", None)
        transpile_kwargs.update(overrides)

    is_first = (
        shot is None
        or (primary_shot is not None and shot.id == primary_shot.id)
        or (shot is not None and shot.shot_number == 1 and primary_shot is None)
    )
    bg_cand = resolve_target_background_candidate(
        shot_layers=shot_layers,
        primary_shot_layers=primary_layers,
        is_primary_or_first_shot=is_first,
        ignore_existing_preview=ignore_existing_preview,
    )
    cast_refs = []
    for e in cast_entries:
        ch = e["character"]
        ch_meta = ch.get("sheet_metadata") if isinstance(ch.get("sheet_metadata"), dict) else {}
        anchors_stale = bool(ch_meta.get("downstream_anchor_stale"))
        front_url = ch.get("front_image_url")
        if anchors_stale and bool((ch_meta.get("front") or {}).get("anchor_stale")):
            front_url = None
        cast_refs.append({"closeup": ch.get("closeup_image_url"), "front": front_url})
    validated_refs = build_cast_reference_paths(bg_cand, cast_refs)

    return {
        "transpile_kwargs": transpile_kwargs,
        "validated_refs": validated_refs,
        "aspect_ratio": ctx["eff_aspect"],
        "max_retries": ctx["max_retries"],
        "seed": lead_char.get("dna_seed") if lead_char else None,
        "character_match": _character_match_payload(resolved),
        "subjectless": subjectless,
        "srt_index": srt_shot.srt_index if srt_shot is not None else None,
        "srt_shot": srt_shot.to_dict() if srt_shot is not None else None,
    }


async def compile_target_flow_job_inputs_async(
    session: AsyncSession,
    *,
    scene: SceneModel,
    shot: ShotModel | None,
    primary_shot: ShotModel | None,
    aspect_ratio: str = "16:9",
    provider_target: str = "google_flow",
    ignore_existing_preview: bool = True,
    srt_shot: SrtShotSpec | None = None,
) -> dict[str, Any]:
    """Compile prompt, RAG enrichment, and canonical reference paths for a scene/shot target."""
    ctx = await _load_project_compile_context_async(
        session,
        scene.project_id,
        aspect_ratio=aspect_ratio,
    )
    spec = _build_compile_spec(
        ctx=ctx,
        scene=scene,
        shot=shot,
        primary_shot=primary_shot,
        provider_target=provider_target,
        ignore_existing_preview=ignore_existing_preview,
        srt_shot=srt_shot,
    )
    transpile_res = await LivePromptTranspiler.transpile_with_rag(**spec["transpile_kwargs"])
    prompt = transpile_res["positive_prompt"]
    seed_val = spec.get("seed")
    if seed_val is not None and not spec.get("subjectless") and "--seed:" not in prompt:
        prompt = f"{prompt}\n--seed: {seed_val}"

    return {
        "prompt": prompt,
        "negative_prompt": transpile_res.get("negative_prompt"),
        "aspect_ratio": spec["aspect_ratio"],
        "reference_image_paths": spec["validated_refs"],
        "max_retries": spec["max_retries"],
        "seed": seed_val,
        "character_match": spec.get("character_match"),
        "srt_index": spec.get("srt_index"),
        "srt_shot": spec.get("srt_shot"),
    }


async def compile_srt_backed_flow_job_inputs_async(
    session: AsyncSession,
    *,
    script_data: dict[str, Any],
    scene: SceneModel,
    shot: ShotModel | None,
    primary_shot: ShotModel | None,
    aspect_ratio: str = "16:9",
    provider_target: str = "google_flow",
    ignore_existing_preview: bool = True,
    include_sfx: bool = False,
) -> dict[str, Any]:
    """Hook 1/2/3: compile a visual target from the single unified SRT export.

    ``AudioScriptCompiler.export_clean_srt()`` is called here and its exact
    text is adapted into 1-to-1 shot specs. The spec matching this ORM shot
    overrides action/dialogue/speaker/duration/camera/speed in the transpiler.
    """
    srt_text, specs = SrtToDirectorAdapter.export_and_adapt(
        script_data, include_sfx=include_sfx, fmt="srt"
    )
    SrtToDirectorAdapter.assert_one_to_one(specs)
    srt_shot = SrtToDirectorAdapter.find_for_shot(
        specs,
        scene_id=getattr(scene, "id", None),
        shot_id=getattr(shot or primary_shot, "id", None),
    )
    compiled = await compile_target_flow_job_inputs_async(
        session,
        scene=scene,
        shot=shot,
        primary_shot=primary_shot,
        aspect_ratio=aspect_ratio,
        provider_target=provider_target,
        ignore_existing_preview=ignore_existing_preview,
        srt_shot=srt_shot,
    )
    compiled["srt_text"] = srt_text
    compiled["srt_shot_count"] = len(specs)
    return compiled


async def run_muse_batch_shot_async(
    session: AsyncSession,
    job: FlowImageJobModel,
    scene: SceneModel,
    shot: ShotModel | None,
    *,
    prompt: str,
    negative_prompt: str | None,
    aspect_ratio: str,
    reference_image_paths: list[str] | None,
    seed: int | None,
    style_code: str,
    filename_suffix: str,
    delete_old_file: bool = True,
    base_url_override: str | None = None,
    api_key_override: str | None = None,
    model_id: str | None = None,
):
    """Render one batch target with Muse Image, cleaning the replaced asset safely first."""
    old_preview_url = None
    if shot is not None:
        old_preview_url = _parse_json_dict(shot.fg_bg_layers).get("preview_url")

    req = UniversalImageRequest(
        provider_id="muse_image",
        model_id=model_id,
        prompt=prompt,
        negative_prompt=negative_prompt,
        aspect_ratio=aspect_ratio,
        seed=seed,
        reference_image_paths=reference_image_paths or None,
        style_code=style_code,
        filename_suffix=filename_suffix,
        base_url_override=base_url_override,
        api_key_override=api_key_override,
    )

    for attempt in range(4):
        try:
            result = await UniversalImageAdapter().generate_image(req)
            break
        except (httpx.TimeoutException, httpx.ConnectError, TimeoutError, asyncio.TimeoutError, RuntimeError) as e:
            if attempt < 3:
                if isinstance(e, RuntimeError):
                    msg = str(e).lower()
                    if not any(marker in msg for marker in ["429", "502", "503", "504", "rate limit"]):
                        raise

                attempt_str = attempt + 1
                shot_num = shot.shot_number if shot else "N/A"
                logger.warning(f"[RETRY {attempt_str}/3] Shot #{shot_num} transient error, retrying in {2**attempt_str:.1f}s... Error: {e}")
                await asyncio.sleep(2 ** attempt_str)
                continue
            else:
                raise
    else:
        # Should not be reachable if raise in else
        raise RuntimeError("Generation failed after retries")

    # Remove the superseded asset only after the new image is safely on disk.
    if old_preview_url:
        if str(old_preview_url).startswith("/media/images/"):
            await safe_delete_old_media_file_async(
                session,
                old_preview_url,
                result.local_url,
                delete_old_file=delete_old_file,
            )
        else:
            await safe_delete_old_preview_file_async(session, old_preview_url, result.local_url)
    return result


def _resolve_muse_batch_credentials(project_id: uuid.UUID) -> dict[str, Any]:
    """Resolve Muse Image credentials from the saved Global Acuan config.

    Single-scene previews read ``project_render_settings`` (encrypted apiKey,
    baseUrl, modelId) via ``resolve_effective_render_provider``. The batch
    runner must use the exact same source — the historical bug was constructing
    ``UniversalImageRequest`` without overrides, so the adapter fell back to the
    empty ``muse_image_api_key`` env value and every batch shot failed with
    "API Key is required".

    ``respect_request_provider=True`` mirrors the explicit Muse Image button:
    the saved Muse config is used even if the project's global active provider
    is something else. When the resolved config has no key, returns an empty
    ``api_key`` so callers can fail fast (the adapter's ``.env`` fallback still
    applies inside ``UniversalImageAdapter`` when no override is supplied).
    """
    # Local import: render_settings imports from routes; avoid any import cycle
    # at module load time in the orchestrator.
    from backend.app.api.v1.render_settings import resolve_effective_render_provider

    resolved = resolve_effective_render_provider(
        project_id=str(project_id),
        requested_provider="muse_image",
        respect_request_provider=True,
    )
    return {
        "base_url": (resolved.get("base_url") or "").strip() or None,
        "api_key": (resolved.get("api_key") or "").strip() or None,
        "model_id": (resolved.get("model_id") or "").strip() or None,
    }


async def process_muse_batch_async(batch_id: uuid.UUID) -> None:
    """Execute a Muse Image batch sequentially inside FastAPI's async context.

    Credentials (base_url / api_key / model_id) are resolved from the saved
    Global Acuan (``project_render_settings``) — the same source single-scene
    previews use — and re-resolved before every shot so pressing
    "Save Global Provider" mid-batch takes effect on the next shot.
    """
    settings = get_settings()
    engine = create_database_engine(settings.async_database_url)
    session_factory = create_session_factory(engine)

    try:
        async with session_factory() as session:
            batch = await session.get(SceneRenderBatchModel, batch_id)
            if batch is None or batch.status != "running" or batch.provider != "muse_image":
                return

            # Fail fast when neither the Global Acuan config nor the adapter's
            # env fallback provides a key — otherwise every shot fails one by one.
            credentials = _resolve_muse_batch_credentials(batch.project_id)
            if not credentials.get("api_key") and not (
                get_settings().effective_muse_image_api_key or ""
            ).strip():
                err = (
                    "Konfigurasi Muse Image (Global Acuan) belum memiliki API key. "
                    "Simpan API key di panel AI Render Provider (Global Acuan), lalu jalankan ulang batch."
                )
                batch.status = "failed"
                batch.last_error = err
                batch.completed_at = datetime.now(timezone.utc)
                batch.updated_at = datetime.now(timezone.utc)
                await session.execute(
                    update(FlowImageJobModel)
                    .where(
                        FlowImageJobModel.batch_id == batch.id,
                        FlowImageJobModel.status == "muse_queued",
                    )
                    .values(status="failed", error_message=err)
                )
                await session.commit()
                logger.warning(f"muse_batch_preflight_failed batch_id={batch.id} error={err}")
                return

            ctx = await _load_project_compile_context_async(session, batch.project_id)
            style_code = ctx["style_code"]
            jobs = list(
                (
                    await session.execute(
                        select(FlowImageJobModel)
                        .where(
                            FlowImageJobModel.batch_id == batch.id,
                            FlowImageJobModel.status == "muse_queued",
                        )
                        .order_by(FlowImageJobModel.created_at.asc())
                    )
                ).scalars().all()
            )

            for job in jobs:
                fresh = await session.get(SceneRenderBatchModel, batch_id)
                if fresh is None or fresh.status != "running":
                    break
                scene = await session.get(SceneModel, job.scene_id) if job.scene_id else None
                if scene is None:
                    job.status = "failed"
                    job.error_message = "Scene not found"
                    job.completed_at = datetime.now(timezone.utc)
                    batch.failed_shots = int(batch.failed_shots or 0) + 1
                    batch.last_error = "Scene not found"
                    batch.updated_at = datetime.now(timezone.utc)
                    await session.commit()
                    continue
                shot = await session.get(ShotModel, job.shot_id) if job.shot_id else None
                primary_shot = (
                    (
                        await session.execute(
                            select(ShotModel)
                            .where(ShotModel.scene_id == scene.id)
                            .order_by(ShotModel.shot_number.asc())
                            .limit(1)
                        )
                    ).scalar_one_or_none()
                    if shot is None
                    else (
                        await session.execute(
                            select(ShotModel)
                            .where(ShotModel.scene_id == scene.id)
                            .order_by(ShotModel.shot_number.asc())
                            .limit(1)
                        )
                    ).scalar_one_or_none()
                )
                try:
                    compiled = await compile_target_flow_job_inputs_async(
                        session,
                        scene=scene,
                        shot=shot,
                        primary_shot=primary_shot,
                        aspect_ratio=job.aspect_ratio or "16:9",
                        provider_target="muse_image",
                    )
                    suffix = f"_s{scene.scene_number}_sh{(shot.shot_number if shot else 1) or 1}"
                    # Re-resolve per shot: a fresh "Save Global Provider" applies immediately.
                    credentials = _resolve_muse_batch_credentials(batch.project_id)
                    result = await run_muse_batch_shot_async(
                        session,
                        job,
                        scene,
                        shot,
                        prompt=compiled["prompt"],
                        negative_prompt=compiled.get("negative_prompt"),
                        aspect_ratio=compiled["aspect_ratio"],
                        reference_image_paths=compiled.get("reference_image_paths"),
                        seed=compiled.get("seed"),
                        style_code=style_code,
                        filename_suffix=suffix,
                        delete_old_file=bool(batch.delete_old_files),
                        base_url_override=credentials.get("base_url"),
                        api_key_override=credentials.get("api_key"),
                        model_id=credentials.get("model_id"),
                    )
                    if shot is not None:
                        layers = _parse_json_dict(shot.fg_bg_layers)
                        layers["preview_url"] = result.local_url
                        layers["preview_provider"] = "muse_image"
                        layers["preview_model"] = result.model_id
                        layers["preview_seed"] = result.seed
                        shot.fg_bg_layers = layers
                        flag_modified(shot, "fg_bg_layers")
                    job.status = "completed"
                    job.error_message = None
                    job.completed_at = datetime.now(timezone.utc)
                    batch.completed_shots = int(batch.completed_shots or 0) + 1
                    batch.active_flow_job_id = job.id
                    batch.current_scene_id = scene.id
                    batch.current_scene_number = scene.scene_number
                    batch.current_shot_id = shot.id if shot else None
                    batch.current_shot_number = shot.shot_number if shot else None
                    batch.last_error = None
                except Exception as exc:
                    logger.warning(f"muse_batch_shot_failed job_id={job.id} error={exc}")
                    job.status = "failed"
                    job.error_message = str(exc)[:1000]
                    job.completed_at = datetime.now(timezone.utc)
                    batch.failed_shots = int(batch.failed_shots or 0) + 1
                    batch.last_error = str(exc)[:500]
                batch.updated_at = datetime.now(timezone.utc)
                await session.commit()

                all_jobs = list(
                    (
                        await session.execute(
                            select(FlowImageJobModel).where(FlowImageJobModel.batch_id == batch.id)
                        )
                    ).scalars().all()
                )
                by_scene: dict[uuid.UUID, list[FlowImageJobModel]] = {}
                for j in all_jobs:
                    if j.scene_id is not None:
                        by_scene.setdefault(j.scene_id, []).append(j)
                batch.completed_scenes = sum(
                    1 for sc_jobs in by_scene.values()
                    if sc_jobs and all(j.status == "completed" for j in sc_jobs)
                )
                await session.commit()

                await asyncio.sleep(2.0)

            final = await session.get(SceneRenderBatchModel, batch_id)
            if final is not None and final.status == "running":
                final.status = "completed" if int(final.completed_shots or 0) > 0 else "failed"
                final.completed_at = datetime.now(timezone.utc)
                final.updated_at = datetime.now(timezone.utc)
                await session.commit()
    finally:
        await engine.dispose()

async def enqueue_batch_target_async(
    session: AsyncSession,
    *,
    batch_id: uuid.UUID,
    scene: SceneModel,
    shot: ShotModel | None,
    primary_shot: ShotModel | None,
    ignore_existing_preview: bool,
    delete_old_file: bool,
    depends_on_job_id: uuid.UUID | None = None,
    initial_status: str = "queued",
) -> FlowImageJobModel:
    """Compile and insert 1 FlowImageJobModel for the given batch target."""
    compiled = await compile_target_flow_job_inputs_async(
        session,
        scene=scene,
        shot=shot,
        primary_shot=primary_shot,
        ignore_existing_preview=ignore_existing_preview,
    )
    job = FlowImageJobModel(
        id=uuid.uuid4(),
        project_id=scene.project_id,
        scene_id=scene.id,
        shot_id=shot.id if shot else None,
        prompt=compiled["prompt"],
        aspect_ratio=compiled["aspect_ratio"],
        reference_image_paths=compiled["reference_image_paths"] or None,
        status=initial_status,
        retry_count=0,
        max_retries=compiled["max_retries"],
        failed_account_ids=[],
        batch_id=batch_id,
        depends_on_job_id=depends_on_job_id,
        ignore_existing_preview=ignore_existing_preview,
        delete_old_file=delete_old_file,
        created_at=datetime.now(timezone.utc),
    )
    session.add(job)
    scene.status = "GENERATING"
    await session.flush()
    return job


async def enqueue_full_batch_async(
    session: AsyncSession,
    *,
    batch_id: uuid.UUID,
    project_id: uuid.UUID,
    scenes: list[SceneModel],
    shots_by_scene: dict[uuid.UUID, list[ShotModel]],
    ignore_existing_preview: bool,
    delete_old_file: bool,
    aspect_ratio: str = "16:9",
    provider_target: str = "google_flow",
    provider: str = "google_flow",
    rag_concurrency: int = 8,
) -> list[FlowImageJobModel]:
    """Pre-compile Dual-RAG prompts in FastAPI async context and enqueue the entire batch up front.

    - Shot #1 of every scene starts with status='queued' and depends_on_job_id=None so worker
      slots immediately claim and render independent scenes concurrently.
    - Shot #2..N of each scene start with status='waiting_parent' and depends_on_job_id=<shot_1_job_id>,
      and their background reference anchor is atomically resolved & attached when Shot #1 commits.
    """
    if not scenes:
        return []

    ctx = await _load_project_compile_context_async(
        session,
        project_id,
        aspect_ratio=aspect_ratio,
    )

    target_entries: list[dict[str, Any]] = []
    for scene in scenes:
        sc_shots = shots_by_scene.get(scene.id, [])
        if sc_shots:
            primary_shot = sc_shots[0]
            for idx, sh in enumerate(sc_shots):
                is_first = idx == 0
                spec = _build_compile_spec(
                    ctx=ctx,
                    scene=scene,
                    shot=sh,
                    primary_shot=primary_shot,
                    provider_target=provider_target,
                    ignore_existing_preview=ignore_existing_preview,
                    suppress_primary_preview_until_unlock=(not is_first and ignore_existing_preview),
                )
                target_entries.append(
                    {
                        "scene": scene,
                        "shot": sh,
                        "is_first": is_first,
                        "spec": spec,
                    }
                )
        else:
            spec = _build_compile_spec(
                ctx=ctx,
                scene=scene,
                shot=None,
                primary_shot=None,
                provider_target=provider_target,
                ignore_existing_preview=ignore_existing_preview,
            )
            target_entries.append(
                {
                    "scene": scene,
                    "shot": None,
                    "is_first": True,
                    "spec": spec,
                }
            )

    sem = asyncio.Semaphore(max(1, rag_concurrency))

    async def _compile_one(kwargs: dict[str, Any]) -> dict[str, Any]:
        async with sem:
            return await LivePromptTranspiler.transpile_with_rag(**kwargs)

    compiled_results = await asyncio.gather(
        *[_compile_one(entry["spec"]["transpile_kwargs"]) for entry in target_entries]
    )

    base_now = datetime.now(timezone.utc)
    shot1_job_id_by_scene: dict[uuid.UUID, uuid.UUID] = {}
    created_jobs: list[FlowImageJobModel] = []

    for seq_idx, (entry, transpile_res) in enumerate(zip(target_entries, compiled_results)):
        scene: SceneModel = entry["scene"]
        shot: ShotModel | None = entry["shot"]
        is_first: bool = entry["is_first"]
        spec: dict[str, Any] = entry["spec"]

        job_id = uuid.uuid4()
        if provider == "muse_image":
            # Muse jobs are executed in-process by process_muse_batch_async, never by the
            # Google Flow Playwright worker. A distinct status keeps them out of its queue.
            shot1_job_id_by_scene[scene.id] = job_id
            depends_on = None
            job_status = "muse_queued"
        elif is_first:
            shot1_job_id_by_scene[scene.id] = job_id
            depends_on = None
            job_status = "queued"
        else:
            depends_on = shot1_job_id_by_scene[scene.id]
            job_status = "waiting_parent"

        provenance = compile_flow_image_prompt(
            raw_prompt=transpile_res["positive_prompt"],
            negative_prompt=transpile_res.get("negative_prompt"), scope_mode="single_block",
            seed=spec.get("seed"), aspect_ratio=spec["aspect_ratio"], anchors=spec.get("validated_refs") or [],
            project={"project_id": str(scene.project_id)}, scene_id=str(scene.id), shot_id=str(shot.id) if shot else None,
        )
        job = FlowImageJobModel(
            id=job_id,
            project_id=scene.project_id,
            scene_id=scene.id,
            shot_id=shot.id if shot else None,
            prompt=provenance["final_prompt"],
            **flow_job_provenance_fields(
                provenance, project_id=str(scene.project_id), scene_id=str(scene.id),
                shot_id=str(shot.id) if shot else None,
            ),
            aspect_ratio=provenance["aspect_ratio"],
            reference_image_paths=spec["validated_refs"] or None,
            status=job_status,
            retry_count=0,
            max_retries=spec["max_retries"],
            failed_account_ids=[],
            batch_id=batch_id,
            depends_on_job_id=depends_on,
            ignore_existing_preview=ignore_existing_preview,
            delete_old_file=delete_old_file,
            created_at=base_now + timedelta(milliseconds=seq_idx),
        )
        session.add(job)
        created_jobs.append(job)

    for scene in scenes:
        scene.status = "GENERATING"

    await session.flush()
    return created_jobs


def _run_coro_in_fresh_thread(coro_factory) -> dict[str, Any]:
    """Execute an async coroutine via asyncio.run() inside a clean worker thread."""
    with ThreadPoolExecutor(max_workers=1, thread_name_prefix="rag-sync") as executor:
        fut = executor.submit(lambda: asyncio.run(coro_factory()))
        return fut.result(timeout=30.0)


def _transpile_with_rag_sync(**kwargs: Any) -> dict[str, Any]:
    """Run LivePromptTranspiler.transpile_with_rag safely even inside Playwright's event loop."""
    try:
        try:
            asyncio.get_running_loop()
            has_running_loop = True
        except RuntimeError:
            has_running_loop = False

        if has_running_loop:
            return _run_coro_in_fresh_thread(
                lambda: LivePromptTranspiler.transpile_with_rag(**kwargs)
            )
        return asyncio.run(LivePromptTranspiler.transpile_with_rag(**kwargs))
    except Exception as exc:
        logger.warning(f"[BatchOrchestrator] transpile_with_rag fallback to sync transpile: {exc}")
        return LivePromptTranspiler.transpile(
            provider_target=kwargs.get("provider_target", "google_flow"),
            style_code=kwargs.get("style_code", "#Style 01"),
            camera_code=kwargs.get("camera_code", "#Cam 01"),
            lens_code=kwargs.get("lens_code", "#Lens 01"),
            comp_code=kwargs.get("comp_code", "#Comp 01"),
            light_code=kwargs.get("light_code", "#Light 01"),
            act_code=kwargs.get("act_code", "#Act 01"),
            speed_code=kwargs.get("speed_code", "#Speed 01"),
            character_dna=kwargs.get("character_dna", ""),
            state_code=kwargs.get("state_code", "#State 01"),
            wardrobe=kwargs.get("wardrobe", ""),
            action_description=kwargs.get("action_description", ""),
            dialogue=kwargs.get("dialogue"),
            transition_type=kwargs.get("transition_type", "NONE"),
            aspect_ratio=kwargs.get("aspect_ratio", "16:9"),
            audio_lead_seconds=kwargs.get("audio_lead_seconds"),
            character_name=kwargs.get("character_name", ""),
            emotional_anchor=kwargs.get("emotional_anchor", ""),
            physical_damage=kwargs.get("physical_damage", ""),
            slugline=kwargs.get("slugline", ""),
            narrative_goal=kwargs.get("narrative_goal", ""),
            duration_seconds=kwargs.get("duration_seconds"),
        )


def _sqlite_columns(conn: sqlite3.Connection, table: str) -> set[str]:
    try:
        return {str(r[1]) for r in conn.execute(f"PRAGMA table_info({table})").fetchall()}
    except Exception:
        return set()


def _load_lead_character_refs_sqlite(
    conn: sqlite3.Connection,
    *,
    project_id: str | None,
    narrative_goal: str,
    act_number: int,
) -> tuple[str | None, str | None]:
    """Load lead character face/front anchor paths from SQLite if characters table exists."""
    if not project_id:
        return None, None
    tbl = conn.execute(
        "SELECT 1 FROM sqlite_master WHERE type='table' AND name='characters'"
    ).fetchone()
    if not tbl:
        return None, None

    _seed_col = ", dna_seed" if "dna_seed" in _sqlite_columns(conn, "characters") else ""
    char_rows = conn.execute(
        f"SELECT id, name, base_prompt, closeup_image_url, front_image_url{_seed_col} FROM characters WHERE project_id = ? ORDER BY created_at ASC",
        (project_id,),
    ).fetchall()
    chars_dicts = [dict(r) for r in char_rows]
    if not chars_dicts:
        return None, None

    states_by_char: dict[str, list[dict[str, Any]]] = {}
    st_tbl = conn.execute(
        "SELECT 1 FROM sqlite_master WHERE type='table' AND name='character_states'"
    ).fetchone()
    if st_tbl:
        placeholders = ",".join("?" for _ in chars_dicts)
        _st_cols = _sqlite_columns(conn, "character_states")
        _select_cols: list[str] = ["character_id"]
        if "id" in _st_cols:
            _select_cols.insert(0, "id")
        if "scene_id" in _st_cols:
            _select_cols.append("scene_id")
        _select_cols += ["state_code", "wardrobe", "injuries_and_wear", "expression_anchor"]
        _select_sql = ", ".join(_select_cols)
        st_rows = conn.execute(
            f"SELECT {_select_sql} FROM character_states WHERE character_id IN ({placeholders}) ORDER BY state_code ASC",
            tuple(str(c["id"]) for c in chars_dicts),
        ).fetchall()
        for st in st_rows:
            states_by_char.setdefault(str(st["character_id"]), []).append(dict(st))

    lead_char, _ = _select_lead_character_and_state(
        chars_dicts,
        states_by_char,
        narrative_goal,
        act_number,
    )
    if not lead_char:
        return None, None
    return lead_char.get("closeup_image_url"), lead_char.get("front_image_url")


def resolve_batch_target_reference_paths_sync(
    conn: sqlite3.Connection,
    *,
    scene_row: sqlite3.Row | None,
    shot_row: sqlite3.Row | None,
    primary_shot_row: sqlite3.Row | None,
    ignore_existing_preview: bool,
    is_primary_or_first_shot: bool = False,
) -> list[str]:
    """Compile and validate reference_image_paths after Shot #1 commits its preview_url."""
    active_shot = shot_row or primary_shot_row
    shot_layers = _parse_json_dict(active_shot["fg_bg_layers"] if active_shot else None)
    primary_layers = _parse_json_dict(primary_shot_row["fg_bg_layers"] if primary_shot_row else None)

    bg_cand = resolve_target_background_candidate(
        shot_layers=shot_layers,
        primary_shot_layers=primary_layers,
        is_primary_or_first_shot=is_primary_or_first_shot,
        ignore_existing_preview=ignore_existing_preview,
    )

    project_id = str(scene_row["project_id"]) if (scene_row and "project_id" in scene_row.keys() and scene_row["project_id"]) else None
    narrative_goal = str(scene_row["narrative_goal"] or "") if (scene_row and "narrative_goal" in scene_row.keys()) else ""
    act_number = int(scene_row["act_number"] or 1) if (scene_row and "act_number" in scene_row.keys() and scene_row["act_number"] is not None) else 1

    face_cand, front_cand = _load_lead_character_refs_sqlite(
        conn,
        project_id=project_id,
        narrative_goal=narrative_goal,
        act_number=act_number,
    )

    return validate_reference_image_paths(
        background_path=bg_cand,
        char_face_path=face_cand,
        char_front_path=front_cand,
    )


def compile_and_enqueue_batch_target_sync(
    conn: sqlite3.Connection,
    *,
    batch_id: str,
    scene_row: sqlite3.Row,
    shot_row: sqlite3.Row | None,
    primary_shot_row: sqlite3.Row | None,
    ignore_existing_preview: bool,
    delete_old_file: bool,
    depends_on_job_id: str | None = None,
    initial_status: str = "queued",
) -> str:
    """Sync sqlite3 counterpart used by flow_image_worker to enqueue or recover a shot job."""
    project_id = str(scene_row["project_id"])
    scene_id = str(scene_row["id"])

    proj_row = conn.execute(
        "SELECT aspect_ratio, target_style_code, settings FROM projects WHERE id = ?",
        (project_id,),
    ).fetchone()
    bible_row = conn.execute(
        "SELECT style_parameters FROM master_production_bibles WHERE project_id = ? ORDER BY version DESC LIMIT 1",
        (project_id,),
    ).fetchone()

    bible_styles = _parse_json_dict(bible_row["style_parameters"] if bible_row else None)
    style_code = (
        bible_styles.get("master_style_code")
        or (proj_row["target_style_code"] if proj_row else None)
        or "#Style 01"
    )
    proj_settings = _parse_json_dict(proj_row["settings"] if proj_row else None)
    proj_genre = proj_settings.get("genre") or proj_settings.get("genre_tone")
    eff_aspect = (proj_row["aspect_ratio"] if proj_row else None) or "16:9"

    _seed_col = ", dna_seed" if "dna_seed" in _sqlite_columns(conn, "characters") else ""
    char_rows = conn.execute(
        f"SELECT id, name, base_prompt, closeup_image_url, front_image_url{_seed_col} FROM characters WHERE project_id = ? ORDER BY created_at ASC",
        (project_id,),
    ).fetchall()
    chars_dicts = [dict(r) for r in char_rows]

    states_by_char: dict[str, list[dict[str, Any]]] = {}
    if chars_dicts:
        placeholders = ",".join("?" for _ in chars_dicts)
        _st_cols = _sqlite_columns(conn, "character_states")
        _select_cols: list[str] = ["character_id"]
        if "id" in _st_cols:
            _select_cols.insert(0, "id")
        if "scene_id" in _st_cols:
            _select_cols.append("scene_id")
        _select_cols += ["state_code", "wardrobe", "injuries_and_wear", "expression_anchor"]
        _select_sql = ", ".join(_select_cols)
        st_rows = conn.execute(
            f"SELECT {_select_sql} FROM character_states WHERE character_id IN ({placeholders}) ORDER BY state_code ASC",
            tuple(str(c["id"]) for c in chars_dicts),
        ).fetchall()
        for st in st_rows:
            states_by_char.setdefault(str(st["character_id"]), []).append(dict(st))

    active_shot = shot_row or primary_shot_row
    shot_layers = _parse_json_dict(active_shot["fg_bg_layers"] if active_shot else None)
    primary_layers = _parse_json_dict(primary_shot_row["fg_bg_layers"] if primary_shot_row else None)

    _t_num = PolyaScreenwriterEngine._resolve_act_to_state_number(int(scene_row["act_number"] or 1), 4) or 1
    resolved = resolve_scene_cast(
        characters=chars_dicts,
        states_by_char=states_by_char,
        narrative_goal=scene_row["narrative_goal"] or "",
        slugline=scene_row["slugline"] or "",
        dialogues=[
            active_shot["dialogue"] if active_shot else None,
            primary_shot_row["dialogue"] if primary_shot_row else None,
        ],
        shot_layers=shot_layers,
        scene_id=scene_id,
        preferred_state_code=f"#State 0{_t_num}",
    )
    cast_entries = resolved["cast"]
    lead_entry = cast_entries[0] if cast_entries else None
    lead_char = lead_entry["character"] if lead_entry else None

    def _sync_member(entry: dict[str, Any]) -> dict[str, Any]:
        ch = entry["character"]
        st = entry["state"] or {}
        return {
            "name": ch.get("name") or "",
            "character_dna": build_scene_character_description(ch.get("base_prompt")),
            "state_code": st.get("state_code") or "",
            "wardrobe": st.get("wardrobe") or "",
            "physical_damage": st.get("injuries_and_wear") or "",
            "emotional_anchor": st.get("expression_anchor") or "",
        }

    lead_member = _sync_member(lead_entry) if lead_entry else None
    cast_members = [_sync_member(e) for e in cast_entries[1:]]
    subjectless = bool(resolved["establishing"])

    transpile_res = _transpile_with_rag_sync(
        provider_target="google_flow",
        style_code=style_code,
        camera_code=active_shot["camera_code"] if active_shot else "#Cam 01",
        lens_code=active_shot["lens_code"] if active_shot else "#Lens 01",
        comp_code=active_shot["comp_code"] if active_shot else "#Comp 01",
        light_code=active_shot["light_code"] if active_shot else "#Light 01",
        act_code=active_shot["act_code"] if active_shot else "#Act 01",
        speed_code=active_shot["speed_code"] if active_shot else "#Speed 01",
        character_dna=lead_member["character_dna"] if lead_member else "",
        character_name=lead_member["name"] if lead_member else "",
        state_code=(lead_member["state_code"] if lead_member else "") or "#State 01",
        wardrobe=lead_member["wardrobe"] if lead_member else "",
        physical_damage=lead_member["physical_damage"] if lead_member else "",
        emotional_anchor=lead_member["emotional_anchor"] if lead_member else "",
        cast_members=cast_members,
        subjectless=subjectless,
        slugline=scene_row["slugline"] or "",
        narrative_goal=scene_row["narrative_goal"] or "",
        action_description=str(shot_layers.get("prompt_override") or "").strip()
        or f"{scene_row['slugline']}, {scene_row['narrative_goal']}",
        dialogue=active_shot["dialogue"] if active_shot else None,
        transition_type=active_shot["transition_type"] if active_shot else "NONE",
        audio_lead_seconds=shot_layers.get("audio_lead_seconds"),
        aspect_ratio=eff_aspect,
        genre=proj_genre,
        act_number=int(scene_row["act_number"] or 1),
        duration_seconds=float(active_shot["duration_seconds"]) if active_shot else float(scene_row["duration_target"] or 9.0),
    )

    is_first = (
        shot_row is None
        or (primary_shot_row is not None and str(shot_row["id"]) == str(primary_shot_row["id"]))
        or (shot_row is not None and int(shot_row["shot_number"] or 1) == 1 and primary_shot_row is None)
    )
    bg_cand = resolve_target_background_candidate(
        shot_layers=shot_layers,
        primary_shot_layers=primary_layers,
        is_primary_or_first_shot=is_first,
        ignore_existing_preview=ignore_existing_preview,
    )
    cast_refs = [
        {
            "closeup": e["character"].get("closeup_image_url"),
            "front": e["character"].get("front_image_url"),
        }
        for e in cast_entries
    ]
    validated_refs = build_cast_reference_paths(bg_cand, cast_refs)
    final_prompt = transpile_res["positive_prompt"]
    _seed_val = lead_char.get("dna_seed") if lead_char else None
    if _seed_val is not None and not subjectless and "--seed:" not in final_prompt:
        final_prompt = f"{final_prompt}\n--seed: {_seed_val}"

    active_row = conn.execute("SELECT COUNT(*) FROM flow_accounts WHERE status = 'active'").fetchone()
    active_count = int(active_row[0]) if active_row else 0
    max_retries = max(active_count - 1, 0)

    new_job_id = str(uuid.uuid4())
    now_iso = datetime.now(timezone.utc).isoformat()
    shot_id_val = str(shot_row["id"]) if shot_row else None
    ref_json = json.dumps(validated_refs) if validated_refs else None

    cols = {c[1] for c in conn.execute("PRAGMA table_info(flow_image_jobs)").fetchall()}
    insert_cols = [
        "id",
        "project_id",
        "scene_id",
        "shot_id",
        "prompt",
        "aspect_ratio",
        "reference_image_paths",
        "status",
        "retry_count",
        "max_retries",
        "created_at",
    ]
    insert_vals: list[Any] = [
        new_job_id,
        project_id,
        scene_id,
        shot_id_val,
        final_prompt,
        eff_aspect,
        ref_json,
        initial_status,
        0,
        max_retries,
        now_iso,
    ]
    if "failed_account_ids" in cols:
        insert_cols.append("failed_account_ids")
        insert_vals.append("[]")
    if "batch_id" in cols:
        insert_cols.append("batch_id")
        insert_vals.append(str(batch_id))
    if "depends_on_job_id" in cols:
        insert_cols.append("depends_on_job_id")
        insert_vals.append(str(depends_on_job_id) if depends_on_job_id else None)
    if "ignore_existing_preview" in cols:
        insert_cols.append("ignore_existing_preview")
        insert_vals.append(1 if ignore_existing_preview else 0)
    if "delete_old_file" in cols:
        insert_cols.append("delete_old_file")
        insert_vals.append(1 if delete_old_file else 0)

    placeholders = ", ".join("?" for _ in insert_cols)
    col_str = ", ".join(insert_cols)

    def _insert_tx(tx_conn: sqlite3.Connection) -> None:
        tx_conn.execute(
            f"INSERT INTO flow_image_jobs ({col_str}) VALUES ({placeholders})",
            tuple(insert_vals),
        )
        tx_conn.execute(
            "UPDATE scenes SET status = 'GENERATING' WHERE id = ?",
            (scene_id,),
        )

    run_sqlite_immediate_tx(conn, _insert_tx)
    return new_job_id

async def _stamp_scene_with_ctx(
    session: AsyncSession,
    *,
    scene: SceneModel,
    ctx: dict[str, Any],
) -> tuple[int, bool]:
    """Stamp one scene using an already-loaded compile context.

    Does not commit; isolation/transaction boundaries belong to the
    caller (single-shot wrapper or bulk helper).
    """
    # Auto-populate CharacterState.scene_id for act-mapped/first states resolved
    # for this scene (first binding wins; explicit scene_bound rows untouched).
    _t_num_scene = PolyaScreenwriterEngine._resolve_act_to_state_number(scene.act_number, 4) or 1
    _scene_resolved = resolve_scene_cast(
        characters=ctx["chars_dicts"],
        states_by_char=ctx["states_by_char"],
        narrative_goal=scene.narrative_goal or "",
        slugline=scene.slugline or "",
        dialogues=[],
        shot_layers={},
        scene_id=str(scene.id),
        preferred_state_code=f"#State 0{_t_num_scene}",
    )
    for _entry in _scene_resolved["cast"]:
        _st = _entry.get("state") or {}
        if not _st.get("id") or _entry.get("state_source") in (None, "scene_bound"):
            continue
        _st_orm = await session.get(CharacterStateModel, _st["id"])
        if _st_orm is not None and not _st_orm.scene_id:
            _st_orm.scene_id = scene.id

    shots = list(
        (
            await session.execute(
                select(ShotModel)
                .where(ShotModel.scene_id == scene.id)
                .order_by(ShotModel.shot_number.asc())
            )
        ).scalars().all()
    )
    stamped = 0
    for shot in shots:
        layers = _parse_json_dict(shot.fg_bg_layers)
        t_num = PolyaScreenwriterEngine._resolve_act_to_state_number(scene.act_number, 4) or 1
        resolved = resolve_scene_cast(
            characters=ctx["chars_dicts"],
            states_by_char=ctx["states_by_char"],
            narrative_goal=scene.narrative_goal or "",
            slugline=scene.slugline or "",
            dialogues=[shot.dialogue],
            shot_layers=layers,
            scene_id=str(scene.id),
            preferred_state_code=f"#State 0{t_num}",
        )
        layers["cast_bindings"] = [
            {
                "character_id": str(e["character"].get("id") or ""),
                "name": e["character"].get("name"),
                "state_id": str(e["state"]["id"]) if e.get("state") and e["state"].get("id") else None,
                "state_code": (e.get("state") or {}).get("state_code"),
                "match_source": e.get("match_source"),
                "state_source": e.get("state_source"),
            }
            for e in resolved["cast"]
        ]
        layers["character_match"] = _character_match_payload(resolved)
        shot.fg_bg_layers = layers
        stamped += 1
    return stamped, bool(_scene_resolved["cast"])


async def stamp_shot_cast_bindings_async(
    session: AsyncSession,
    *,
    scene: SceneModel,
) -> int:
    """Persist resolved per-shot cast_bindings + character_match into fg_bg_layers.

    Called by storyboard/state sync hooks so shot generation later reuses the
    cast resolved at blueprint time instead of re-guessing at render time.
    Commits the session when at least one shot was stamped.
    """
    ctx = await _load_project_compile_context_async(session, scene.project_id)
    stamped, _dirty = await _stamp_scene_with_ctx(session, scene=scene, ctx=ctx)
    if stamped or _dirty:
        await session.commit()
    return stamped


async def stamp_scenes_cast_bindings_async(
    session: AsyncSession,
    *,
    scenes: list[SceneModel],
) -> int:
    """Bulk stamp for a generated batch: one context load, one commit.

    Per-scene work runs inside a savepoint so one failing scene does not
    discard the rest of the batch. Returns total shots stamped.
    """
    usable = [s for s in (scenes or []) if s is not None]
    if not usable:
        return 0
    ctx = await _load_project_compile_context_async(session, usable[0].project_id)
    total = 0
    for sc in usable:
        try:
            async with session.begin_nested():
                _n, _dirty = await _stamp_scene_with_ctx(session, scene=sc, ctx=ctx)
                total += _n
        except Exception:
            logger.warning("cast_bindings_stamp_failed scene_id=%s", str(sc.id), exc_info=True)
    await session.commit()
    return total

async def stamp_project_cast_bindings_async(
    session: AsyncSession,
    *,
    project_id: uuid.UUID,
) -> int:
    """Stamp cast bindings for every scene in a project (cast/state sync hook)."""
    scenes = list(
        (
            await session.execute(
                select(SceneModel)
                .where(SceneModel.project_id == project_id)
                .order_by(SceneModel.scene_number.asc())
            )
        ).scalars().all()
    )
    return await stamp_scenes_cast_bindings_async(session, scenes=scenes)
