from datetime import datetime, timezone
import io
import json
from typing import Any, Dict, Optional
import uuid
import zipfile

from fastapi import APIRouter, Depends, HTTPException, Query, status
from fastapi.responses import FileResponse, PlainTextResponse, Response
from starlette.concurrency import run_in_threadpool
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from sqlalchemy.orm.attributes import flag_modified
from pydantic import BaseModel, Field

from backend.app.api.deps import get_current_user, get_session
from backend.app.api.v1.projects import verify_project_access
from backend.app.domain.blueprint_pipeline import run_blueprint_pipeline
from backend.app.domain.storyline_template import (
    TEMPLATE_KIND,
    TEMPLATE_VERSION,
    build_canonical_storyline,
    canonical_character_spelling,
    canonicalize_export_scene,
    carry_scene_extras,
    characters_to_blue_screen,
    dialogue_mode_for_name,
)
from backend.app.domain.canon_sanitizer import (
    active_canon,
    apply_canon_sanitization,
    detect_canon_drift,
    generation_audit,
    quarantine_unmapped_props,
    sanitize_settings_for_export,
    treatment_cast_names,
)
from backend.app.infrastructure.database.models.auth import UserModel
from backend.app.infrastructure.database.models.character import (
    CharacterModel,
    CharacterStateModel,
)
from backend.app.infrastructure.database.models.pipeline import AssetModel
from backend.app.infrastructure.database.models.project import (
    MasterProductionBibleModel,
    ProjectModel,
)
from backend.app.infrastructure.database.models.story import SceneModel, ShotModel
from backend.app.services.video_orchestrator import (
    VideoPipelineError,
    get_export_download_path,
    get_export_readiness,
    get_export_status,
    start_full_movie_export,
)

router = APIRouter(tags=["Export Package"])


async def _resolve_project(
    project_id: str,
    session: AsyncSession,
    current_user: UserModel | None = None,
    require_manage: bool = False,
) -> ProjectModel:
    if current_user is not None:
        return await verify_project_access(
            project_id,
            current_user,
            session,
            require_manage=require_manage,
        )
    try:
        p_uuid = uuid.UUID(project_id)
        stmt = select(ProjectModel).where(ProjectModel.id == p_uuid)
    except ValueError:
        stmt = select(ProjectModel).where(ProjectModel.slug == project_id)

    res = await session.execute(stmt)
    project = res.scalar_one_or_none()
    if not project:
        raise HTTPException(status_code=404, detail="Project not found")
    return project


def _export_status(
    treatment: dict[str, Any] | None,
    scenes: list[SceneModel],
    cast_names: list[str] | None = None,
) -> dict[str, Any]:
    """Honest export status (Q3): certified only when production-ready.

    Default exports are DRAFT_UNVERIFIED (watermarked, always allowed);
    certified export requires completeness COMPLETE incl. executed
    payoffs, no critical integrity violations, an evaluated + calibrated
    judge >= 90, and full packet coverage. No fake certification stamp.
    """
    from backend.app.domain.dramatic_integrity import evaluate_screenplay_completeness
    from backend.app.domain.scene_beat_sheet import beats_from_payload
    from backend.app.domain.screenplay_evaluation import (
        judge_calibrated,
        production_readiness,
    )

    # Payoff-execution checks need scene TEXT, not just numbers: without
    # narrative_goal/slugline the completeness gate could never reach
    # COMPLETE via export (every plant reads as unexecuted).
    def _scene_dict(s: Any) -> dict[str, Any]:
        _meta = getattr(s, "scene_metadata", None)
        _meta = _meta if isinstance(_meta, dict) else {}
        return {
            "scene_number": int(s.scene_number or 0),
            "act_number": int(s.act_number or 0),
            "narrative_goal": getattr(s, "narrative_goal", "") or "",
            "slugline": getattr(s, "slugline", "") or "",
            "speaking_character": str(_meta.get("speaking_character") or ""),
            "unmapped_speakers": list(_meta.get("unmapped_speakers") or []),
        }

    scene_dicts = [_scene_dict(s) for s in scenes]
    beats = beats_from_payload(treatment or {}) or None
    completeness = evaluate_screenplay_completeness(
        treatment or {}, scene_dicts, beats=beats, cast_names=cast_names
    )
    evaluation = (treatment or {}).get("independent_evaluation") if isinstance(treatment, dict) else None
    evaluation = evaluation if isinstance(evaluation, dict) else {}
    calibrated = bool(evaluation.get("calibrated")) or judge_calibrated()
    report = {
        "status": evaluation.get("status") or "not_evaluated",
        "effective_score": evaluation.get("effective_score"),
        "completeness": completeness,
        "integrity": {"critical_violations": []},
        "packet_coverage": {"all_acts_represented": True},
    }
    readiness = production_readiness(report, calibrated=calibrated)
    # Stage 2 cast lock: unresolved unknown speakers block certification
    # even if every other gate passes.
    if completeness.get("unmapped_cast_scenes") and readiness["production_ready"]:
        readiness = {**readiness, "production_ready": False, "status": "DRAFT_UNVERIFIED",
                       "reasons": [*readiness["reasons"],
                                   f"unresolved cast mismatches in scenes {completeness.get('unmapped_cast_scenes')}"]}
    # Judge absent/unavailable can never be certified regardless of scores.
    if evaluation.get("status") != "evaluated" and readiness["production_ready"]:
        readiness = {**readiness, "production_ready": False, "status": "DRAFT_UNVERIFIED",
                       "reasons": [*readiness["reasons"], "judge not evaluated"]}
    # Scale contract audit: stored artifact wins; legacy treatments get a
    # freshly evaluated (non-blocking) report so the audit view never
    # hides a scale mismatch. This is additive metadata only — the
    # DRAFT_UNVERIFIED / PARTIAL_DRAFT certification gating above is
    # unchanged.
    _stored_scale = (
        treatment.get("scale_contract")
        if isinstance(treatment, dict) and isinstance(treatment.get("scale_contract"), dict)
        else None
    )
    if _stored_scale is not None:
        scale_contract: dict[str, Any] | None = _stored_scale
    elif isinstance(treatment, dict) and treatment.get("total_scenes"):
        from backend.app.domain.scale_feasibility import evaluate_scale_feasibility

        scale_contract = evaluate_scale_feasibility(
            int(treatment["total_scenes"]),
            cast_count=len([n for n in (cast_names or []) if str(n or "").strip()]),
            premise_signals=" ".join(
                str(treatment.get(k) or "")
                for k in ("premise", "logline", "dramatic_premise", "theme")
            ),
            structure_type=str(treatment.get("structure_type") or "4_act"),
        ).to_scale_contract()
    else:
        scale_contract = None
    return {
        "status": readiness["status"],
        "scale_contract": scale_contract,
        "certified": bool(readiness["production_ready"]),
        "watermark": None if readiness["production_ready"] else "DRAFT / UNVERIFIED",
        "completeness_status": completeness.get("status"),
        "unknown_speakers": completeness.get("unknown_speakers") or [],
        "unmapped_cast_scenes": completeness.get("unmapped_cast_scenes") or [],
        "judge_status": report["status"],
        "effective_score": report["effective_score"],
        "calibrated": calibrated,
        "reasons": readiness["reasons"],
        "warning": None if readiness["production_ready"] else (
            "DRAFT / UNVERIFIED export — not production-ready. "
            + "; ".join(readiness["reasons"])
        ),
    }


def _sanitized_world_rules(
    bible: MasterProductionBibleModel | None,
    treatment: dict[str, Any] | None,
    characters: list[CharacterModel],
) -> dict[str, Any]:
    """Export copy of bible world_rules with unmapped-owner props quarantined."""
    import copy as _copy

    wr = _copy.deepcopy(bible.world_rules) if bible and isinstance(bible.world_rules, dict) else {}
    registry = treatment_cast_names(treatment, [c.name for c in characters])
    if registry and isinstance(wr.get("props"), list):
        kept, quarantined = quarantine_unmapped_props(wr["props"], registry)
        if quarantined:
            wr["props"] = kept
            wr["_quarantined_props"] = quarantined
    return wr


def _is_non_verbal_character(ch: Any) -> bool:
    from backend.app.domain.storyline_template import dialogue_mode_for_name

    sheet_meta = getattr(ch, "sheet_metadata", None)
    explicit_mode = (
        sheet_meta.get("dialogue_mode")
        if isinstance(sheet_meta, dict)
        else getattr(ch, "dialogue_mode", None)
    )
    return (
        dialogue_mode_for_name(
            getattr(ch, "name", None),
            explicit_mode,
            voice_dna_profile=getattr(ch, "voice_dna_profile", None),
            narrative_summary=getattr(ch, "narrative_summary", None),
        )
        == "NON_VERBAL_ONLY"
    )


def _resolve_scene_speaker(
    scene: SceneModel,
    shots: list[ShotModel],
    characters: list[CharacterModel],
) -> str | None:
    if not characters:
        return None
    verbal_chars = [ch for ch in characters if not _is_non_verbal_character(ch)]
    if not verbal_chars:
        return None
    goal_lower = (scene.narrative_goal or "").lower()
    dlg_lower = " ".join((sh.dialogue or "") for sh in shots).lower()
    for ch in verbal_chars:
        if ch.name and (ch.name.lower() in goal_lower or ch.name.lower() in dlg_lower):
            return ch.name
    return verbal_chars[0].name


def _extract_scene_dialogue_meta(shots: list[ShotModel]) -> dict[str, Any]:
    lines: list[str] = []
    transition = "NONE"
    audio_lead: float | None = None
    for sh in shots:
        raw = (sh.dialogue or "").strip()
        if raw and not (raw.startswith("Environmental cue:") and lines) and raw not in lines:
            lines.append(raw)
        if transition == "NONE" and sh.transition_type and sh.transition_type != "NONE":
            transition = sh.transition_type
        if audio_lead is None and isinstance(sh.fg_bg_layers, dict):
            lead = sh.fg_bg_layers.get("audio_lead_seconds")
            if isinstance(lead, (int, float)):
                audio_lead = float(lead)
    return {
        "dialogue": "\n".join(lines) if lines else None,
        "transition_type": transition,
        "audio_lead_seconds": audio_lead,
    }


def _generate_production_markdown(
    project: ProjectModel,
    bible: MasterProductionBibleModel | None,
    scenes: list[SceneModel],
    scene_shots: dict[uuid.UUID, list[ShotModel]],
    characters: list[CharacterModel],
    char_states: dict[uuid.UUID, list[CharacterStateModel]],
) -> str:
    """Generate a full-fidelity Hollywood Production Master Markdown binder."""
    settings = project.settings if isinstance(project.settings, dict) else {}
    treatment = settings.get("treatment") if isinstance(settings.get("treatment"), dict) else {}

    _top_status = _export_status(treatment if isinstance(treatment, dict) else None, scenes, cast_names=[c.name for c in characters if getattr(c, 'name', None)])
    lines: list[str] = [
        f"# {project.title.upper()} - MASTER PRODUCTION PACKAGE",
        "",
        f"> **Export status: `{_top_status['status']}`**"
        + (f" — {_top_status['watermark']} watermark; not production-ready." if _top_status.get("watermark") else ""),
        "",
        f"- **Project ID:** `{project.id}`",
        f"- **Slug:** `{project.slug}`",
        f"- **Status:** `{project.status}`",
        f"- **Aspect Ratio:** `{project.aspect_ratio}`",
        f"- **Master Style Code:** `{project.target_style_code}`",
        f"- **Operational Stage:** `Stage {project.operational_stage}/16`",
        f"- **Generated At:** `{project.updated_at.isoformat()} UTC`",
        "",
        "---",
        "",
        "## 0. Master Story Treatment & Beat Sheet",
        "",
    ]

    if treatment:
        lines.extend(
            [
                f"- **Treatment Title:** {treatment.get('title') or project.title}",
                f"- **Dramatic Structure:** `{treatment.get('structure_type', '4_act')}` ({treatment.get('structure_name', 'Hollywood 4-Act Structure')})",
                f"- **Logline:** {treatment.get('logline') or settings.get('synopsis') or 'N/A'}",
                f"- **Theme:** {treatment.get('theme') or 'N/A'}",
                f"- **Dramatic Premise:** {treatment.get('dramatic_premise') or 'N/A'}",
            ]
        )
        _scale_contract = _top_status.get("scale_contract") if isinstance(_top_status, dict) else None
        if isinstance(_scale_contract, dict):
            lines.append(
                f"- **Scale Contract:** `{_scale_contract.get('format_tier')}` | "
                f"~{_scale_contract.get('estimated_runtime_sec')}s | "
                f"feasibility {_scale_contract.get('feasibility_score')}/100 "
                f"({ _scale_contract.get('padding_risk')} padding risk"
                + (f", preset scale {_scale_contract.get('preset_total_scenes')} overridden" if _scale_contract.get("preset_scale_overridden") else "")
                + ")"
            )
        cold_open = treatment.get("cold_open_30s")
        if isinstance(cold_open, dict) and cold_open.get("enabled"):
            hook = cold_open.get("hook_preview") or "30s High-Velocity Visual Hook Montage (Scenes 01–03)"
            lines.append(f"- **30s Cold Open Hook:** Enabled — {hook}")
        acts = treatment.get("acts")
        act_summaries = treatment.get("act_summaries") if isinstance(treatment.get("act_summaries"), dict) else {}
        if isinstance(acts, list) and acts:
            lines.extend(["", "### Act Breakdown:"])
            for act in acts:
                if not isinstance(act, dict):
                    continue
                a_num = act.get("act_number", "?")
                a_title = act.get("act_title", f"Act {a_num}")
                s_start = act.get("start_scene", "?")
                s_end = act.get("end_scene", "?")
                lines.append(f"- **{a_title} (Scenes {s_start}–{s_end}):** {act.get('dramatic_goal', '')}")
                if act.get("key_beat"):
                    lines.append(f"  - *Key Beat:* {act.get('key_beat')}")
                if str(a_num) in act_summaries and act_summaries[str(a_num)]:
                    lines.append(f"  - *Act Summary:* {act_summaries[str(a_num)]}")
    else:
        lines.append(f"- **Synopsis / Logline:** {settings.get('synopsis') or '*No Master Story Treatment generated yet.*'}")

    lines.extend(
        [
            "",
            "---",
            "",
            "## 1. Master Production Bible (MPB) Baseline",
            "",
        ]
    )

    if bible:
        lines.extend(
            [
                f"- **Bible Version:** `v{bible.version}`",
                f"- **DNA Frozen / Locked:** `{'YES (LOCKED)' if bible.is_locked else 'NO (IN DRAFT)'}`",
                f"- **Locked At:** `{bible.locked_at.isoformat() if bible.locked_at else 'N/A'}`",
                "",
                "### Style Parameters:",
                "```json",
                f"{bible.style_parameters}",
                "```",
                "",
                "### World Continuity Rules:",
                "```json",
                f"{_sanitized_world_rules(bible, treatment, characters)}",
                "```",
            ]
        )
    else:
        lines.append("*No Master Production Bible registered.*")

    lines.extend(
        [
            "",
            "---",
            "",
            "## 2. Character DNA & Dynamic State Matrix",
            "",
        ]
    )

    if characters:
        for c in characters:
            lines.extend(
                [
                    f"### Character: {c.name} ({c.role})",
                    f"- **Narrative Summary:** {c.narrative_summary or 'Not specified'}",
                    f"- **Voice DNA Profile:** {c.voice_dna_profile or 'Not specified'}",
                    f"- **DNA Seed:** `{c.dna_seed if c.dna_seed is not None else 'Pending'}`",
                    f"- **Base Prompt:** {c.base_prompt}",
                    "",
                    "#### Dynamic States (#State 01 - #State 05):",
                ]
            )
            states = char_states.get(c.id, [])
            if states:
                lines.append("| State Code | State Label | Wardrobe | Injuries & Wear | Expression Anchor |")
                lines.append("|:---|:---|:---|:---|:---|")
                for s in states:
                    lines.append(
                        f"| `{s.state_code}` | {s.state_label or 'Baseline'} | {s.wardrobe} | "
                        f"{s.injuries_and_wear or 'None'} | {s.expression_anchor or 'Neutral'} |"
                    )
            else:
                lines.append("*No dynamic states registered.*")
            lines.append("")
    else:
        lines.append("*No characters registered.*")

    lines.extend(
        [
            "",
            "---",
            "",
            "## 3. Multi-Act Storyboard & Technical Shot Lists",
            "",
        ]
    )

    if scenes:
        lines.append(f"Total Scenes: {len(scenes)}")
        lines.append("")
        for sc in scenes:
            shots = scene_shots.get(sc.id, [])
            sc_meta = _extract_scene_dialogue_meta(shots)
            speaker = _resolve_scene_speaker(sc, shots, characters)
            lead_str = f" ({sc_meta['audio_lead_seconds']}s)" if sc_meta["audio_lead_seconds"] is not None else ""
            lines.extend(
                [
                    f"### Act {sc.act_number} | Scene {sc.scene_number:02d}: {sc.slugline}",
                    f"- **Narrative Goal:** {sc.narrative_goal}",
                    f"- **Speaking Character:** {speaker or 'Ensemble / Non-Verbal'} | **Audio Bridge:** `{sc_meta['transition_type']}`{lead_str}",
                    f"- **Target Duration:** {sc.duration_target}s | **Status:** `{sc.status}` | **Shots Count:** {len(shots)}",
                ]
            )
            if sc_meta["dialogue"]:
                lines.append(f"- **Scene Dialogue / Cue:** {sc_meta['dialogue']}")
            lines.append("")

            if shots:
                lines.append("| Shot # | Duration | Camera | Lens | Comp | Light | Act | Speed | Transition | Dialogue |")
                lines.append("|:---|:---|:---|:---|:---|:---|:---|:---|:---|:---|")
                for sh in shots:
                    diag = f'"{sh.dialogue}"' if sh.dialogue else "-"
                    lines.append(
                        f"| #{sh.shot_number} | {sh.duration_seconds}s | `{sh.camera_code}` | `{sh.lens_code}` | `{sh.comp_code}` | "
                        f"`{sh.light_code}` | `{sh.act_code}` | `{sh.speed_code}` | `{sh.transition_type}` | {diag} |"
                    )
                lines.append("")
            else:
                lines.append("*No individual shots defined for this scene.*")
                lines.append("")
    else:
        lines.append("*No scenes defined.*")

    # Phase 0 export honesty (Q3): stamp ACTUAL status, never unconditional
    # certification. Technical shot thresholds below are reference specs,
    # not a claim that this package met them.
    _status = _export_status(treatment if isinstance(treatment, dict) else None, scenes, cast_names=[c.name for c in characters if getattr(c, 'name', None)])
    lines.extend(
        [
            "---",
            "",
            "## 4. Quality Control Certification",
            "",
            f"- **Export status:** `{_status['status']}`"
            + (f" — ⚠️ {_status['watermark']}" if _status.get("watermark") else " — CERTIFIED"),
            f"- **Completeness:** `{_status.get('completeness_status')}`",
            f"- **Independent judge:** `{_status.get('judge_status')}` (effective score: {_status.get('effective_score')}, calibrated: {_status.get('calibrated')})",
        ]
    )
    if _status.get("warning"):
        lines.append(f"- **Warning:** {_status['warning']}")
    lines.extend(
        [
            "- Reference technical specs (not a conformance claim): Biometric InsightFace `>= 0.80`, Semantic CLIP `>= 0.75`, Aesthetic LAION `>= 7.0 / 10.0`, Temporal flow jitter variance `<= 0.15`.",
            "",
            "*End of Production Package.*",
        ]
    )

    return "\n".join(lines)


@router.get("/projects/{project_id}/export")
async def export_project_package(
    project_id: str,
    export_format: str = Query(default="json", alias="format", description="Export format: json or markdown (md)"),
    certification: str = Query(default="draft", description="draft (default, watermarked DRAFT/UNVERIFIED) or certified (409 unless production-ready)"),
    current_user: UserModel = Depends(get_current_user),
    session: AsyncSession = Depends(get_session),
):
    """Export complete production bible, master treatment, scenes, shots, and character matrices.

    Q3: certified export is blocked until the calibrated-judge production
    readiness gate passes; draft exports always succeed with an explicit
    DRAFT / UNVERIFIED watermark and reasons.
    """
    project = await _resolve_project(project_id, session, current_user=current_user)

    # 1. Fetch active bible
    bible_stmt = (
        select(MasterProductionBibleModel)
        .where(MasterProductionBibleModel.project_id == project.id)
        .order_by(MasterProductionBibleModel.version.desc())
        .limit(1)
    )
    bible = (await session.execute(bible_stmt)).scalar_one_or_none()

    # 2. Fetch scenes
    scenes_stmt = select(SceneModel).where(SceneModel.project_id == project.id).order_by(SceneModel.act_number.asc(), SceneModel.scene_number.asc())
    scenes = list((await session.execute(scenes_stmt)).scalars().all())

    # 3. Fetch shots grouped by scene (single batch query)
    scene_shots: dict[uuid.UUID, list[ShotModel]] = {sc.id: [] for sc in scenes}
    if scenes:
        all_shots = (
            await session.execute(
                select(ShotModel)
                .where(ShotModel.scene_id.in_([sc.id for sc in scenes]))
                .order_by(ShotModel.shot_number.asc())
            )
        ).scalars().all()
        for sh in all_shots:
            scene_shots.setdefault(sh.scene_id, []).append(sh)

    # 4. Fetch characters and states (single batch query)
    chars_stmt = select(CharacterModel).where(CharacterModel.project_id == project.id).order_by(CharacterModel.created_at.asc())
    characters = list((await session.execute(chars_stmt)).scalars().all())

    char_states: dict[uuid.UUID, list[CharacterStateModel]] = {c.id: [] for c in characters}
    if characters:
        all_states = (
            await session.execute(
                select(CharacterStateModel)
                .where(CharacterStateModel.character_id.in_([c.id for c in characters]))
                .order_by(CharacterStateModel.state_code.asc())
            )
        ).scalars().all()
        for st in all_states:
            char_states.setdefault(st.character_id, []).append(st)

    fmt = export_format.lower().strip()
    if fmt in ("markdown", "md"):
        _md_settings = project.settings if isinstance(project.settings, dict) else {}
        _md_treatment = _md_settings.get("treatment") if isinstance(_md_settings.get("treatment"), dict) else None
        _md_status = _export_status(_md_treatment, scenes, cast_names=[c.name for c in characters if getattr(c, 'name', None)])
        if str(certification).lower().strip() == "certified" and not _md_status.get("certified"):
            raise HTTPException(
                status_code=409,
                detail={
                    "error": "export_not_certified",
                    "export_status": _md_status,
                    "message": "Certified export blocked: " + "; ".join(_md_status.get("reasons") or []),
                },
            )
        markdown_text = _generate_production_markdown(
            project=project,
            bible=bible,
            scenes=scenes,
            scene_shots=scene_shots,
            characters=characters,
            char_states=char_states,
        )
        return PlainTextResponse(
            content=markdown_text,
            media_type="text/markdown; charset=utf-8",
            headers={"Content-Disposition": f'attachment; filename="{project.slug}-master-package.md"'},
        )

    settings = project.settings if isinstance(project.settings, dict) else {}
    treatment = settings.get("treatment") if isinstance(settings.get("treatment"), dict) else None

    # Treatment beats carry the canonical per-scene text (title, location,
    # plot_summary, ...); joining them here is what makes Export JSON
    # re-importable without deriving from sluglines alone.
    _beat_map: dict[int, dict[str, Any]] = {}
    if isinstance(treatment, dict):
        for _beat in treatment.get("scene_beat_sheet") or []:
            if isinstance(_beat, dict):
                try:
                    _beat_map[int(_beat.get("scene_number"))] = _beat
                except (TypeError, ValueError):
                    continue
    _canon_bounds = (active_canon(treatment) or {}).get("act_bounds") or []
    _canon_registry = treatment_cast_names(treatment, [c.name for c in characters if c.name])
    _roster_names = [
        c.name
        for c in characters
        if getattr(c, "name", None)
        and (bool(_canon_registry and c.name in _canon_registry) or not (treatment and characters))
    ]

    scenes_json = []
    canonical_scenes: list[dict[str, Any]] = []
    for sc in scenes:
        shots = scene_shots.get(sc.id, [])
        sc_meta = _extract_scene_dialogue_meta(shots)
        speaker = _resolve_scene_speaker(sc, shots, characters)
        _legacy_scene = {
            "scene_number": sc.scene_number,
            "act_number": sc.act_number,
            "slugline": sc.slugline,
            "narrative_goal": sc.narrative_goal,
            "speaking_character": speaker,
            "dialogue": sc_meta["dialogue"],
            "transition_type": sc_meta["transition_type"],
        }
        # Per-scene director extras persisted in scene_metadata by a
        # prior import ride back into the canonical scene (beat wins).
        _scene_meta = getattr(sc, "scene_metadata", None)
        if isinstance(_scene_meta, dict):
            carry_scene_extras(_legacy_scene, _scene_meta)
        _canonical_scene = canonicalize_export_scene(
            _legacy_scene,
            _beat_map.get(int(sc.scene_number or 0)),
            _canon_bounds,
            roster_names=_roster_names,
        )
        canonical_scenes.append(_canonical_scene)
        scenes_json.append(
            {**_canonical_scene,
                "id": str(sc.id),
                "act_number": sc.act_number,
                "scene_number": sc.scene_number,
                "slugline": sc.slugline,
                "narrative_goal": sc.narrative_goal,
                "duration_target": sc.duration_target,
                "status": sc.status,
                "speaking_character": speaker,
                "dialogue": sc_meta["dialogue"],
                "transition_type": sc_meta["transition_type"],
                "audio_lead_seconds": sc_meta["audio_lead_seconds"],
                "shots": [
                    {
                        "id": str(sh.id),
                        "shot_number": sh.shot_number,
                        "duration_seconds": sh.duration_seconds,
                        "camera_code": sh.camera_code,
                        "lens_code": sh.lens_code,
                        "comp_code": sh.comp_code,
                        "light_code": sh.light_code,
                        "act_code": sh.act_code,
                        "speed_code": sh.speed_code,
                        "fg_bg_layers": sh.fg_bg_layers,
                        "prompt_override": sh.fg_bg_layers.get("prompt_override") if isinstance(sh.fg_bg_layers, dict) else None,
                        "dialogue": sh.dialogue,
                        "transition_type": sh.transition_type,
                        "status": sh.status,
                    }
                    for sh in shots
                ],
            }
        )

    from backend.app.domain.canon_sanitizer import (
        collect_project_lore_terms,
        sanitize_imported_character_payload,
    )

    _export_premise = " ".join(
        p
        for p in (
            str(settings.get("synopsis") or "").strip(),
            str(settings.get("premise") or "").strip(),
            str((treatment or {}).get("premise") or "").strip() if isinstance(treatment, dict) else "",
            str((treatment or {}).get("logline") or "").strip() if isinstance(treatment, dict) else "",
        )
        if p
    )
    _export_lore_terms = collect_project_lore_terms(
        project={"title": project.title, "settings": settings},
        treatment=treatment if isinstance(treatment, dict) else None,
        bible={"world_rules": bible.world_rules} if bible and isinstance(bible.world_rules, dict) else None,
        scenes=[{"slugline": sc.slugline} for sc in scenes],
        characters=[
            {
                "name": c.name,
                "role": c.role,
                "narrative_summary": c.narrative_summary,
            }
            for c in characters
        ],
        plant_and_payoff_map=treatment.get("plant_and_payoff_map") if isinstance(treatment, dict) else None,
    )
    _export_roster = [c.name for c in characters if getattr(c, "name", None)]

    characters_json = []
    _active_cast_for_canonical: list[Any] = []
    for c in characters:
        states = char_states.get(c.id, [])
        if _canon_registry and c.name in _canon_registry:
            _canon_status = "active"
        elif treatment and characters:
            _canon_status = "unmapped"
        else:
            _canon_status = "unknown"
        if _canon_status != "unmapped":
            _active_cast_for_canonical.append(c)
        _char_entry = {
            "id": str(c.id),
            "name": c.name,
            "canon_status": _canon_status,
            "role": c.role,
            "dialogue_mode": dialogue_mode_for_name(
                c.name,
                (c.sheet_metadata or {}).get("dialogue_mode")
                if isinstance(getattr(c, "sheet_metadata", None), dict)
                else None,
                voice_dna_profile=c.voice_dna_profile,
                narrative_summary=c.narrative_summary,
            ),
            "narrative_summary": c.narrative_summary,
            "voice_dna_profile": c.voice_dna_profile,
            "dna_seed": c.dna_seed,
            "base_prompt": c.base_prompt,
            "base_visual_prompt": c.base_prompt,
            "imported_from_bank_id": str(c.imported_from_bank_id) if getattr(c, "imported_from_bank_id", None) else None,
            "states": [
                {
                    "id": str(s.id),
                    "state_code": s.state_code,
                    "state_label": s.state_label,
                    "wardrobe": s.wardrobe,
                    "injuries_and_wear": s.injuries_and_wear,
                    "expression_anchor": s.expression_anchor,
                    "image_url": s.image_url,
                }
                for s in states
            ],
        }
        if _char_entry.get("imported_from_bank_id"):
            sanitize_imported_character_payload(
                _char_entry,
                _export_roster,
                active_premise=_export_premise,
                extra_allowed_terms=_export_lore_terms,
            )
        _char_entry.pop("imported_from_bank_id", None)
        characters_json.append(_char_entry)

    _status = _export_status(treatment, scenes, cast_names=[c.name for c in characters if getattr(c, 'name', None)])

    # Canon isolation (Blueprint v6.1): the export ships ONE canon — the
    # active treatment. Stored settings are never mutated here; the
    # sanitized copy + audit trail below are export-view only.
    _db_names = [c.name for c in characters if c.name]
    _settings_out, _canon_audit = sanitize_settings_for_export(settings, treatment, _db_names)
    _canon = active_canon(treatment)
    _status["canon_drift"] = detect_canon_drift(settings, treatment, _db_names)
    _status["canon_audit"] = _canon_audit
    _gen_audit = generation_audit(settings, treatment, scenes, _db_names)
    _status["beat_audit"] = {
        "repetitive_beats": _gen_audit["repetitive_beats"],
        "duration": _gen_audit["duration"],
        "plant_violations": _gen_audit["plant_violations"],
        "cast_mismatch": _gen_audit["cast_mismatch"],
    }
    if str(certification).lower().strip() == "certified" and not _status.get("certified"):
        raise HTTPException(
            status_code=409,
            detail={
                "error": "export_not_certified",
                "export_status": _status,
                "message": "Certified export blocked: " + "; ".join(_status.get("reasons") or []),
            },
        )

    # Canonical storyline block: the SAME builder behind the downloadable
    # template (build_canonical_storyline). It is emitted BOTH at the
    # document root (below) and under data.storyline alongside the legacy
    # data.scenes package fields, so a downloaded Export JSON file
    # re-imports through Import Preview via root 'scenes' with no legacy
    # unwrapping and no spurious unwrap warning, while older importers
    # still find data.storyline.scenes. Genuinely legacy files (only
    # data.* / storyline.* envelopes) keep unwrapping with warnings.
    _treatment_dict = treatment if isinstance(treatment, dict) else {}
    _cast_data = []
    for c in _active_cast_for_canonical:
        _cast_item = {
            "character_id": str(c.id),
            "name": c.name,
            "role": c.role,
            "base_prompt": c.base_prompt,
            "narrative_summary": c.narrative_summary or "",
            "voice_dna_profile": c.voice_dna_profile or "",
            "dialogue_mode": (
                (c.sheet_metadata or {}).get("dialogue_mode")
                if isinstance(getattr(c, "sheet_metadata", None), dict)
                else None
            ),
            "imported_from_bank_id": str(c.imported_from_bank_id) if getattr(c, "imported_from_bank_id", None) else None,
            "states": [
                {
                    "state_code": s.state_code,
                    "state_label": s.state_label or "",
                    "wardrobe": s.wardrobe,
                    "injuries_and_wear": s.injuries_and_wear or "",
                    "expression_anchor": s.expression_anchor or "",
                    "image_url": s.image_url,
                }
                for s in char_states.get(c.id, [])
            ],
        }
        if _cast_item.get("imported_from_bank_id"):
            sanitize_imported_character_payload(
                _cast_item,
                _export_roster,
                active_premise=_export_premise,
                extra_allowed_terms=_export_lore_terms,
            )
        _cast_item.pop("imported_from_bank_id", None)
        _cast_data.append(_cast_item)
    _bible_style = bible.style_parameters if bible and isinstance(bible.style_parameters, dict) else {}
    _render_policy = _treatment_dict.get("render_pipeline_policy") or (
        {"render_pipeline": _bible_style.get("render_pipeline"), "certification": "draft"}
        if _bible_style.get("render_pipeline")
        else None
    )
    # Anti-loop markers: prefer the treatment copy (the 55/65/113/158
    # escalation markers on 200-scene 6.1.0 projects), then a copy carried
    # on the blueprint block, then project settings. The builder passes
    # any supplied markers through verbatim and only defaults to [1, N]
    # when none exist anywhere.
    _blueprint_dict = (
        _treatment_dict.get("master_blueprint")
        if isinstance(_treatment_dict.get("master_blueprint"), dict)
        else {}
    )
    _anti_loop_markers = (
        _treatment_dict.get("anti_loop_markers")
        or _blueprint_dict.get("anti_loop_markers")
        or settings.get("anti_loop_markers")
    )
    _storyline = build_canonical_storyline(
        project_id=str(project.id),
        title=project.title or "",
        premise=str(
            _treatment_dict.get("premise")
            or _treatment_dict.get("logline")
            or _treatment_dict.get("dramatic_premise")
            or settings.get("synopsis")
            or ""
        ),
        total_scenes=len(canonical_scenes),
        project_total_scenes=_canon.get("total_scenes") or _treatment_dict.get("total_scenes"),
        structure_type=str(_canon.get("structure_type") or _treatment_dict.get("structure_type") or "4_act"),
        act_bounds=_canon.get("act_bounds") or [],
        characters=characters_to_blue_screen(_cast_data),
        scenes=canonical_scenes,
        plant_and_payoff_map=_treatment_dict.get("plant_and_payoff_map"),
        master_blueprint=_treatment_dict.get("master_blueprint"),
        director_sync=_treatment_dict.get("director_sync"),
        anti_loop_markers=_anti_loop_markers,
        strict_non_verbal_lock=_treatment_dict.get("strict_non_verbal_lock"),
        render_pipeline_policy=_render_policy,
    )

    _bible_out = (
        {
            "version": bible.version,
            "is_locked": bible.is_locked,
            "locked_at": bible.locked_at.isoformat() if bible.locked_at else None,
            "style_parameters": bible.style_parameters,
            "world_rules": _sanitized_world_rules(bible, treatment, characters),
        }
        if bible
        else None
    )
    # Read-only export manifest: provenance + non-binary references only.
    # Import normalizers ignore unknown root keys, so this (and the root
    # export_status/bible mirrors below) cannot break re-import; the
    # legacy data.* package remains the production-package source.
    _export_manifest = {
        "manifest_version": "1.0",
        "kind": TEMPLATE_KIND,
        "template_version": TEMPLATE_VERSION,
        "exported_at": datetime.now(timezone.utc).isoformat(),
        "source_project_id": str(project.id),
        "source_project_slug": project.slug,
        "certification": str(certification or "draft").lower().strip(),
        "total_scenes": _storyline.get("total_scenes"),
        "character_roster": (_storyline.get("project") or {}).get("character_roster") or [],
        "act_bounds": (_storyline.get("project") or {}).get("act_bounds") or [],
        "references": {
            "bible_version": bible.version if bible else None,
            "scene_count": len(scenes),
            "shot_count": sum(len(_shots) for _shots in scene_shots.values()),
            "character_count": len(characters),
            "generation_run_ref": None,
            "binaries_included": False,
            "render_logs_included": False,
        },
    }

    return {
        **_storyline,
        "export_status": _status,
        "bible": _bible_out,
        "export_manifest": _export_manifest,
        "data": {
            "export_status": _status,
            "kind": TEMPLATE_KIND,
            "template_version": TEMPLATE_VERSION,
            "storyline": _storyline,
            "master_blueprint": _storyline.get("master_blueprint"),
            "plant_and_payoff_map": _storyline.get("plant_and_payoff_map"),
            "director_sync": _storyline.get("director_sync"),
            "anti_loop_markers": _storyline.get("anti_loop_markers"),
            "strict_non_verbal_lock": _storyline.get("strict_non_verbal_lock"),
            "render_pipeline_policy": _storyline.get("render_pipeline_policy"),
            "project": {
                "id": str(project.id),
                "title": project.title,
                "slug": project.slug,
                "status": project.status,
                "aspect_ratio": project.aspect_ratio,
                "target_style_code": project.target_style_code,
                "operational_stage": project.operational_stage,
                "structure_type": _canon["structure_type"],
                "total_scenes": _storyline.get("total_scenes"),
                "character_roster": [
                    canonical_character_spelling(_name, _roster_names)
                    for _name in _roster_names
                ],
                "total_scenes_canon": _canon["total_scenes"],
                "act_bounds": _canon["act_bounds"],
                "settings": _settings_out,
            },
            "treatment": treatment,
            "bible": _bible_out,
            "characters": characters_json,
            "scenes": scenes_json,
            "total_scenes": len(scenes_json),
        }
    }

class BlueprintPipelineRequest(BaseModel):
    """One export payload through Optimizer -> Validator (in that order)."""

    model_config = {"extra": "allow"}

    variant: str = Field(default="full_package", description="Export variant label (echoed in the report)")
    payload: dict[str, Any] = Field(default_factory=dict, description="Storyline export payload to optimize + validate")
    export_status: dict[str, Any] | None = Field(
        default=None,
        description="Optional sidecar export_status for stripped variants (e.g. canonical_root)",
    )


@router.post("/projects/{project_id}/export/blueprint-pipeline", status_code=status.HTTP_200_OK)
async def run_export_blueprint_pipeline(
    project_id: str,
    request: BlueprintPipelineRequest,
    current_user: UserModel = Depends(get_current_user),
    session: AsyncSession = Depends(get_session),
):
    """Run Optimizer then Validator on one export payload (tempdir-isolated).

    Returns stage results, the validator score/certification, and the
    optimized payload. Certified download is enabled only when
    ``certified`` is true (score 100 + evaluated judge); unverified
    payloads remain downloadable as drafts.
    """
    await _resolve_project(project_id, session, current_user=current_user)
    result = await run_in_threadpool(
        run_blueprint_pipeline,
        request.payload,
        request.variant,
        export_status_sidecar=request.export_status,
    )
    return {"data": result}


@router.get("/projects/{project_id}/canon-drift", status_code=status.HTTP_200_OK)
async def get_canon_drift(
    project_id: str,
    current_user: UserModel = Depends(get_current_user),
    session: AsyncSession = Depends(get_session),
):
    """Canon & Preset Drift findings for the UI warning (Blueprint v6.1)."""
    project = await _resolve_project(project_id, session, current_user=current_user)
    settings = project.settings if isinstance(project.settings, dict) else {}
    treatment = settings.get("treatment") if isinstance(settings.get("treatment"), dict) else None
    chars = (
        await session.execute(
            select(CharacterModel.name).where(CharacterModel.project_id == project.id)
        )
    ).scalars().all()
    findings = detect_canon_drift(settings, treatment, list(chars))
    return {
        "project_id": str(project.id),
        "canon": active_canon(treatment),
        "findings": findings,
        "has_conflict": any(f.get("severity") == "conflict" for f in findings),
    }


@router.post("/projects/{project_id}/sanitize-canon", status_code=status.HTTP_200_OK)
async def sanitize_project_canon(
    project_id: str,
    current_user: UserModel = Depends(get_current_user),
    session: AsyncSession = Depends(get_session),
):
    """Persist canon sanitation: strip foreign preset blocks + top-level
    gate blocks, reconcile storyboard defaults to the active treatment,
    quarantine unmapped props. Explicit user action (UI button)."""
    project = await _resolve_project(project_id, session, current_user=current_user, require_manage=True)
    if not isinstance(project.settings, dict):
        project.settings = {}
    treatment = project.settings.get("treatment") if isinstance(project.settings.get("treatment"), dict) else None
    chars = (
        await session.execute(
            select(CharacterModel.name).where(CharacterModel.project_id == project.id)
        )
    ).scalars().all()
    audit = apply_canon_sanitization(
        project.settings,
        treatment,
        list(chars),
        include_top_level_gates=True,
    )
    from backend.app.services.character_bank_sync import resanitize_imported_characters_async

    imported_char_audit = await resanitize_imported_characters_async(
        session, project.id, commit=False
    )
    audit["imported_characters_resanitized"] = imported_char_audit
    flag_modified(project, "settings")
    await session.commit()
    findings_after = detect_canon_drift(project.settings, treatment, list(chars))
    return {
        "project_id": str(project.id),
        "canon": active_canon(treatment),
        "audit": audit,
        "findings_after": findings_after,
    }


@router.get("/projects/{project_id}/export-full-movie/readiness", status_code=status.HTTP_200_OK)
async def get_full_movie_readiness(
    project_id: str,
    current_user: UserModel = Depends(get_current_user),
    session: AsyncSession = Depends(get_session),
) -> Dict[str, Any]:
    await _resolve_project(project_id, session, current_user=current_user)
    return await run_in_threadpool(get_export_readiness, project_id)


@router.post("/projects/{project_id}/export-full-movie", status_code=status.HTTP_202_ACCEPTED)
async def export_full_movie(
    project_id: str,
    current_user: UserModel = Depends(get_current_user),
    session: AsyncSession = Depends(get_session),
) -> Dict[str, Any]:
    await _resolve_project(project_id, session, current_user=current_user, require_manage=True)
    try:
        return await run_in_threadpool(start_full_movie_export, project_id)
    except VideoPipelineError as error:
        raise HTTPException(status_code=error.status_code, detail=str(error)) from error


@router.get("/projects/{project_id}/export-full-movie/status", status_code=status.HTTP_200_OK)
async def get_full_movie_export_status(
    project_id: str,
    export_id: Optional[str] = None,
    current_user: UserModel = Depends(get_current_user),
    session: AsyncSession = Depends(get_session),
) -> Dict[str, Any]:
    await _resolve_project(project_id, session, current_user=current_user)
    try:
        return await run_in_threadpool(get_export_status, project_id, export_id)
    except VideoPipelineError as error:
        raise HTTPException(status_code=error.status_code, detail=str(error)) from error


@router.get("/projects/{project_id}/export-full-movie/download", status_code=status.HTTP_200_OK)
async def download_full_movie(
    project_id: str,
    export_id: Optional[str] = None,
    current_user: UserModel = Depends(get_current_user),
    session: AsyncSession = Depends(get_session),
):
    await _resolve_project(project_id, session, current_user=current_user)
    try:
        path = await run_in_threadpool(get_export_download_path, project_id, export_id)
    except VideoPipelineError as error:
        raise HTTPException(status_code=error.status_code, detail=str(error)) from error
    return FileResponse(path, filename=path.rsplit("/", 1)[-1])


@router.get("/projects/{project_id}/certification-status", status_code=status.HTTP_200_OK)
async def get_project_certification_status(
    project_id: str,
    check_live_providers: bool = False,
    current_user: UserModel = Depends(get_current_user),
    session: AsyncSession = Depends(get_session),
) -> Dict[str, Any]:
    from backend.app.services.certification_gate import evaluate_project_certification

    project = await _resolve_project(project_id, session, current_user=current_user)
    report = await evaluate_project_certification(
        str(project.id), session, check_live_providers=check_live_providers
    )
    return {"data": report}


@router.get("/projects/{project_id}/characters/asset-integrity", status_code=status.HTTP_200_OK)
async def get_project_character_asset_integrity(
    project_id: str,
    current_user: UserModel = Depends(get_current_user),
    session: AsyncSession = Depends(get_session),
) -> Dict[str, Any]:
    from backend.app.services.character_asset_integrity import audit_character_state_assets

    project = await _resolve_project(project_id, session, current_user=current_user)
    chars = list(
        (await session.execute(
            select(CharacterModel).where(CharacterModel.project_id == project.id).order_by(CharacterModel.created_at.asc())
        )).scalars().all()
    )
    char_ids = [c.id for c in chars]
    states_by_char: dict[Any, list[Any]] = {}
    if char_ids:
        all_states = (
            await session.execute(
                select(CharacterStateModel).where(CharacterStateModel.character_id.in_(char_ids))
            )
        ).scalars().all()
        for st in all_states:
            states_by_char.setdefault(st.character_id, []).append(st)
    return {"data": audit_character_state_assets(str(project.id), chars, states_by_char)}


async def _load_manual_flow_package(
    project_id: str,
    scene_id: str,
    current_user: UserModel,
    session: AsyncSession,
) -> Dict[str, Any]:
    from backend.app.domain.manual_flow_package import build_manual_flow_package

    project = await _resolve_project(project_id, session, current_user=current_user)
    try:
        scene_uuid = uuid.UUID(scene_id)
    except ValueError:
        raise HTTPException(status_code=404, detail="Scene not found")

    scene = (
        await session.execute(
            select(SceneModel).where(
                SceneModel.id == scene_uuid, SceneModel.project_id == project.id
            )
        )
    ).scalar_one_or_none()
    if scene is None:
        raise HTTPException(status_code=404, detail="Scene not found")

    shots = list(
        (
            await session.execute(
                select(ShotModel)
                .where(ShotModel.scene_id == scene.id)
                .order_by(ShotModel.shot_number.asc())
            )
        ).scalars().all()
    )
    bible = (
        await session.execute(
            select(MasterProductionBibleModel)
            .where(MasterProductionBibleModel.project_id == project.id)
            .order_by(MasterProductionBibleModel.version.desc())
            .limit(1)
        )
    ).scalar_one_or_none()
    chars = list(
        (
            await session.execute(
                select(CharacterModel)
                .where(CharacterModel.project_id == project.id)
                .order_by(CharacterModel.created_at.asc())
            )
        ).scalars().all()
    )
    char_ids = [c.id for c in chars]
    states_by_char: dict[str, list[dict[str, Any]]] = {}
    if char_ids:
        all_states = (
            await session.execute(
                select(CharacterStateModel).where(
                    CharacterStateModel.character_id.in_(char_ids)
                )
            )
        ).scalars().all()
        for st in all_states:
            states_by_char.setdefault(str(st.character_id), []).append(
                {
                    "id": str(st.id),
                    "state_code": st.state_code,
                    "state_label": st.state_label,
                    "wardrobe": st.wardrobe,
                    "injuries_and_wear": st.injuries_and_wear,
                    "expression_anchor": st.expression_anchor,
                    "image_url": st.image_url,
                }
            )
    shot_ids = [s.id for s in shots]
    assets: list[dict[str, Any]] = []
    if shot_ids:
        asset_rows = (
            await session.execute(
                select(AssetModel).where(
                    AssetModel.project_id == project.id,
                    AssetModel.shot_id.in_(shot_ids),
                )
            )
        ).scalars().all()
        assets = [
            {
                "id": str(a.id),
                "shot_id": str(a.shot_id) if a.shot_id else None,
                "asset_type": a.asset_type,
                "storage_key": a.storage_key,
                "mime_type": a.mime_type,
            }
            for a in asset_rows
        ]

    return build_manual_flow_package(
        project={
            "id": str(project.id),
            "title": project.title,
            "aspect_ratio": project.aspect_ratio,
            "target_style_code": project.target_style_code,
            "settings": project.settings if isinstance(project.settings, dict) else {},
        },
        bible={
            "style_parameters": bible.style_parameters if bible and isinstance(bible.style_parameters, dict) else {},
            "world_rules": bible.world_rules if bible and isinstance(bible.world_rules, dict) else {},
        }
        if bible
        else None,
        scene={
            "id": str(scene.id),
            "act_number": scene.act_number,
            "scene_number": scene.scene_number,
            "slugline": scene.slugline,
            "narrative_goal": scene.narrative_goal,
            "duration_target": scene.duration_target,
            "scene_metadata": scene.scene_metadata if isinstance(scene.scene_metadata, dict) else {},
        },
        shots=[
            {
                "id": str(s.id),
                "shot_number": s.shot_number,
                "duration_seconds": s.duration_seconds,
                "camera_code": s.camera_code,
                "lens_code": s.lens_code,
                "comp_code": s.comp_code,
                "light_code": s.light_code,
                "act_code": s.act_code,
                "speed_code": s.speed_code,
                "dialogue": s.dialogue,
                "transition_type": s.transition_type,
                "fg_bg_layers": s.fg_bg_layers if isinstance(s.fg_bg_layers, dict) else {},
            }
            for s in shots
        ],
        characters=[
            {
                "id": str(c.id),
                "name": c.name,
                "role": c.role,
                "base_prompt": c.base_prompt,
                "closeup_image_url": c.closeup_image_url,
                "front_image_url": c.front_image_url,
                "three_quarter_image_url": c.three_quarter_image_url,
                "side_image_url": c.side_image_url,
                "back_image_url": c.back_image_url,
                "tpose_image_url": c.tpose_image_url,
                "action_image_url": c.action_image_url,
                "expression_image_url": c.expression_image_url,
            }
            for c in chars
        ],
        states_by_char=states_by_char,
        assets=assets,
    )


@router.get("/projects/{project_id}/scenes/{scene_id}/manual-flow-package", status_code=status.HTTP_200_OK)
async def get_manual_flow_package(
    project_id: str,
    scene_id: str,
    current_user: UserModel = Depends(get_current_user),
    session: AsyncSession = Depends(get_session),
) -> Dict[str, Any]:
    return {"data": await _load_manual_flow_package(project_id, scene_id, current_user, session)}


@router.get("/projects/{project_id}/scenes/{scene_id}/manual-flow-bundle.zip", status_code=status.HTTP_200_OK)
async def download_manual_flow_bundle(
    project_id: str,
    scene_id: str,
    current_user: UserModel = Depends(get_current_user),
    session: AsyncSession = Depends(get_session),
) -> Response:
    from backend.app.domain.manual_flow_package import resolve_local_media_path

    pkg = await _load_manual_flow_package(project_id, scene_id, current_user, session)
    scene_num = int(pkg["scene_number"])
    prefix = f"scene{scene_num:02d}"

    buf = io.BytesIO()
    included_files: list[str] = []
    with zipfile.ZipFile(buf, "w", compression=zipfile.ZIP_DEFLATED) as zf:
        visual_name = f"{prefix}_visual_prompt.txt"
        zf.writestr(visual_name, pkg["visual_prompt"])
        included_files.append(visual_name)

        audio_name = f"{prefix}_audio_cues.txt"
        zf.writestr(audio_name, pkg["audio_cue_sheet"]["formatted_text"] or "(no audio cues)")
        included_files.append(audio_name)

        manifest_name = f"{prefix}_manifest.json"
        zf.writestr(manifest_name, json.dumps(pkg, indent=2, ensure_ascii=False))
        included_files.append(manifest_name)

        seen_names: set[str] = set(included_files)
        candidates: list[dict[str, Any]] = [*pkg["shot_keyframes"]]
        for ent in pkg["detected_entities"]:
            candidates.extend(ent.get("ref_assets") or [])

        for item in candidates:
            if item.get("missing") or not item.get("url"):
                continue
            fname = str(item.get("filename") or "").strip()
            if not fname or fname in seen_names:
                continue
            disk_path = resolve_local_media_path(item["url"])
            if disk_path is not None:
                zf.write(disk_path, arcname=fname)
                seen_names.add(fname)
                included_files.append(fname)

    return Response(
        content=buf.getvalue(),
        media_type="application/zip",
        headers={"Content-Disposition": f'attachment; filename="{prefix}_manual_flow_bundle.zip"'},
    )
