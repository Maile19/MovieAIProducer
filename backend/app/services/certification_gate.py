"""Centralized Final Certification Gate (Phase 6.6).

Single authoritative service evaluating all 12 production certification
dimensions. Never certifies incomplete, uncalibrated, mock, or failed output.
"""

from __future__ import annotations

import json
import os
import sqlite3
from pathlib import Path
from typing import Any, Dict
import uuid

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from backend.app.domain.catalog import EXTRAS_CODES
from backend.app.domain.dramatic_integrity import (
    evaluate_dramatic_integrity,
    evaluate_screenplay_completeness,
)
from backend.app.domain.scene_beat_sheet import beats_from_payload
from backend.app.domain.screenplay_evaluation import judge_calibrated, production_readiness
from backend.app.infrastructure.database.models.character import CharacterModel, CharacterStateModel
from backend.app.infrastructure.database.models.pipeline import QCReportModel
from backend.app.infrastructure.database.models.project import MasterProductionBibleModel, ProjectModel
from backend.app.infrastructure.database.models.story import SceneModel, ShotModel
from backend.app.services.character_asset_integrity import audit_character_state_assets
from backend.app.services.provider_readiness import ProviderReadinessStatus, get_all_providers_readiness
from backend.app.services.video_orchestrator import (
    _connect as _connect_video_db,
    _probe_media_file,
    _read_export_manifest,
)


def _check_entry(passed: bool, status_label: str, reason: str, **extra: Any) -> Dict[str, Any]:
    return {"passed": passed, "status": status_label, "reason": reason, **extra}


async def evaluate_project_certification(
    project_id: str,
    session: AsyncSession,
    *,
    check_live_providers: bool = False,
) -> Dict[str, Any]:
    """Evaluate all 12 certification criteria and return an auditable verdict."""
    try:
        p_uuid = uuid.UUID(project_id)
        project = (await session.execute(select(ProjectModel).where(ProjectModel.id == p_uuid))).scalar_one_or_none()
    except ValueError:
        project = (await session.execute(select(ProjectModel).where(ProjectModel.slug == project_id))).scalar_one_or_none()

    if not project:
        return {
            "project_id": project_id,
            "status": "INCOMPLETE",
            "certified": False,
            "blocking_reasons": ["Project not found"],
            "checks": {},
        }

    pid_str = str(project.id)
    settings = project.settings if isinstance(project.settings, dict) else {}
    treatment = settings.get("treatment") if isinstance(settings.get("treatment"), dict) else {}

    scenes = list(
        (await session.execute(
            select(SceneModel).where(SceneModel.project_id == project.id).order_by(SceneModel.scene_number.asc())
        )).scalars().all()
    )
    chars = list(
        (await session.execute(
            select(CharacterModel).where(CharacterModel.project_id == project.id).order_by(CharacterModel.created_at.asc())
        )).scalars().all()
    )
    bible = (
        await session.execute(
            select(MasterProductionBibleModel)
            .where(MasterProductionBibleModel.project_id == project.id)
            .order_by(MasterProductionBibleModel.version.desc())
            .limit(1)
        )
    ).scalar_one_or_none()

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

    scene_ids = [s.id for s in scenes]
    shots: list[ShotModel] = []
    if scene_ids:
        shots = list(
            (await session.execute(select(ShotModel).where(ShotModel.scene_id.in_(scene_ids)))).scalars().all()
        )
    shot_ids = [sh.id for sh in shots]

    # 1. Screenplay completeness
    scene_dicts = [
        {
            "scene_number": int(s.scene_number or 0),
            "act_number": int(s.act_number or 0),
            "narrative_goal": s.narrative_goal or "",
            "slugline": s.slugline or "",
            "speaking_character": str((s.scene_metadata or {}).get("speaking_character") or "") if isinstance(s.scene_metadata, dict) else "",
            "unmapped_speakers": list((s.scene_metadata or {}).get("unmapped_speakers") or []) if isinstance(s.scene_metadata, dict) else [],
        }
        for s in scenes
    ]
    beats = beats_from_payload(treatment) or None
    cast_names = [c.name for c in chars if c.name]
    completeness = evaluate_screenplay_completeness(treatment, scene_dicts, beats=beats, cast_names=cast_names)
    sp_ok = completeness.get("status") == "COMPLETE" and not completeness.get("unmapped_cast_scenes")

    # 2. Scene completeness
    expected_total = int(treatment.get("total_scenes") or 50)
    sc_ok = len(scenes) >= expected_total and len(scenes) > 0

    # 3. Character roster integrity
    roster_ok = len(chars) >= 6 and not completeness.get("unmapped_cast_scenes")

    # 4. Character visual-state coverage (physical files)
    asset_audit = audit_character_state_assets(pid_str, chars, states_by_char)
    states_ok = bool(asset_audit["all_verified"])

    # 5. Extras completeness (#Extras 01-08)
    world_rules = bible.world_rules if bible and isinstance(bible.world_rules, dict) else {}
    extras_list = world_rules.get("extras") if isinstance(world_rules.get("extras"), list) else []
    present_extra_codes = {str(e.get("code") or "") for e in extras_list if isinstance(e, dict)}
    extras_ok = set(EXTRAS_CODES).issubset(present_extra_codes)

    # 6. Environment & props integrity
    env_ok = bible is not None and bool(bible.is_locked)

    # 7 & 11. Shot/video asset integrity + Final video export integrity
    video_db_error: str | None = None
    vconn = _connect_video_db()
    try:
        completed_jobs = vconn.execute(
            "SELECT scene_id, video_path FROM scene_video_jobs "
            "WHERE project_id = ? AND status = 'completed' AND video_path IS NOT NULL",
            (pid_str,),
        ).fetchall()
        latest_export = vconn.execute(
            "SELECT * FROM full_movie_exports WHERE project_id = ? ORDER BY created_at DESC, rowid DESC LIMIT 1",
            (pid_str,),
        ).fetchone()
    except sqlite3.Error as exc:
        video_db_error = f"video_db_error:{type(exc).__name__}"
        completed_jobs = []
        latest_export = None
    finally:
        vconn.close()

    valid_scene_videos: set[str] = set()
    invalid_scene_videos: list[str] = []
    scene_id_strs = {str(sid) for sid in scene_ids}
    for row in completed_jobs:
        sid = str(row["scene_id"])
        vpath = str(row["video_path"] or "")
        if sid not in scene_id_strs or not vpath:
            continue
        try:
            _probe_media_file(vpath)
            valid_scene_videos.add(sid)
        except Exception as exc:
            invalid_scene_videos.append(f"{sid}:{type(exc).__name__}")
    shots_video_ok = (
        video_db_error is None
        and bool(scene_id_strs)
        and len(valid_scene_videos) == len(scene_id_strs)
    )
    if video_db_error:
        shots_video_reason = f"Failed to read scene video jobs ({video_db_error})"
    elif invalid_scene_videos:
        shots_video_reason = (
            f"{len(valid_scene_videos)}/{len(scene_id_strs)} scene videos verified "
            f"({len(invalid_scene_videos)} invalid)"
        )
    else:
        shots_video_reason = f"{len(valid_scene_videos)}/{len(scene_id_strs)} scene videos verified"

    export_ok = False
    export_tier = "NONE"
    required_total = max(expected_total, len(scenes))
    export_reason = (
        f"Failed to read export records ({video_db_error})"
        if video_db_error
        else "No completed full movie MP4 export"
    )
    if video_db_error is None and latest_export is not None:
        exp_status = str(latest_export["status"] or "")
        exp_path = str(latest_export["video_path"] or "")
        exp_scene_count = int(latest_export["scene_count"] or 0)
        manifest = _read_export_manifest(exp_path)
        exp_scope = str(manifest.get("export_scope") or "") if manifest else ""
        manifest_project_id = str(manifest.get("project_id") or "") if manifest else ""
        manifest_scene_ids = [str(x) for x in (manifest.get("scene_ids") or [])] if manifest else []
        expected_ids = [str(s.id) for s in scenes]

        if exp_status == "subset_validated" or exp_scope == "SUBSET":
            export_tier = "SUBSET_VALIDATED"
            export_reason = f"Subset export only ({exp_scene_count}/{required_total} scenes); cannot certify full movie"
        elif exp_status == "completed" and float(latest_export["progress"] or 0.0) >= 100.0 and exp_path.endswith(".mp4"):
            if required_total <= 0 or exp_scene_count != required_total:
                export_tier = "SUBSET_VALIDATED" if exp_scene_count > 0 else "NONE"
                export_reason = f"Export covers {exp_scene_count}/{required_total} scenes; full movie required"
            elif manifest is None:
                export_tier = "NONE"
                export_reason = "Export manifest sidecar missing; cannot verify scope, project ownership, or scene order"
            elif manifest_project_id != pid_str:
                export_tier = "NONE"
                export_reason = f"Export manifest project_id mismatch (cross-project export rejected)"
            elif exp_scope != "FULL_MOVIE":
                export_tier = "SUBSET_VALIDATED" if exp_scope == "SUBSET" else "NONE"
                export_reason = f"Export manifest scope is '{exp_scope or 'UNKNOWN'}'; FULL_MOVIE required"
            elif (
                len(manifest_scene_ids) != required_total
                or len(manifest_scene_ids) != len(set(manifest_scene_ids))
                or manifest_scene_ids != expected_ids
            ):
                export_tier = "NONE"
                export_reason = "Export manifest scene_ids missing, duplicated, or out of order"
            else:
                try:
                    _probe_media_file(exp_path)
                    export_ok = True
                    export_tier = "FULL_MOVIE_VALIDATED"
                    export_reason = f"Full movie MP4 validated via FFprobe ({exp_scene_count}/{required_total} scenes)"
                except Exception as exc:
                    export_tier = "NONE"
                    export_reason = f"Final MP4 validation failed: {exc}"
        else:
            export_reason = f"Export status is '{exp_status}' (not certified full-movie MP4)"

    # 8 & 9. Provider readiness (audio & video)
    prov_report = get_all_providers_readiness(check_live_health=check_live_providers)
    audio_ready = bool(prov_report["summary"]["audio_ready"])
    video_ready = bool(prov_report["summary"]["video_ready"])
    flow_status = prov_report["summary"]["google_flow_status"]
    flow_ok = flow_status in {ProviderReadinessStatus.LIVE_CONFIGURED.value, ProviderReadinessStatus.LIVE_HEALTHY.value}
    providers_ok = audio_ready and (video_ready or flow_ok)

    # 10. QC calibration & pass status
    qc_rows: list[QCReportModel] = []
    if shot_ids:
        qc_rows = list(
            (await session.execute(
                select(QCReportModel).where(QCReportModel.shot_id.in_(shot_ids)).order_by(QCReportModel.created_at.desc())
            )).scalars().all()
        )
    qc_passed_calibrated = False
    qc_reason = "No QC reports recorded"
    if qc_rows:
        uncal = 0
        failed_qc = 0
        for qr in qc_rows:
            fj = qr.findings_json if isinstance(qr.findings_json, dict) else {}
            cal_st = str(fj.get("calibration_status") or "UNCALIBRATED").upper()
            if cal_st != "CALIBRATED":
                uncal += 1
            if not qr.passed:
                failed_qc += 1
        if failed_qc > 0:
            qc_reason = f"{failed_qc} QC report(s) failed"
        elif uncal > 0:
            qc_reason = f"{uncal} QC report(s) are UNCALIBRATED/MOCK_ONLY"
        else:
            qc_passed_calibrated = True
            qc_reason = "All QC reports calibrated and passed"

    # 12. Final package integrity (judge evaluation + real integrity/coverage)
    evaluation = treatment.get("independent_evaluation") if isinstance(treatment.get("independent_evaluation"), dict) else {}
    calibrated_judge = bool(evaluation.get("calibrated")) or judge_calibrated()
    di_report = evaluate_dramatic_integrity(
        scene_dicts,
        treatment=treatment,
        beats=beats,
        cast_names=cast_names,
    )
    required_acts = [
        int(a.get("act_number") or 0)
        for a in (treatment.get("acts") or [])
        if isinstance(a, dict) and int(a.get("act_number") or 0) > 0
    ]
    present_acts = {int(s.get("act_number") or 0) for s in scene_dicts if int(s.get("act_number") or 0) > 0}
    all_acts_represented = bool(required_acts) and set(required_acts).issubset(present_acts)
    readiness = production_readiness(
        {
            "status": evaluation.get("status") or "not_evaluated",
            "effective_score": evaluation.get("effective_score"),
            "completeness": completeness,
            "integrity": {"critical_violations": list(di_report.get("critical_violations") or [])},
            "packet_coverage": {"all_acts_represented": all_acts_represented},
        },
        calibrated=calibrated_judge,
    )
    pkg_ok = bool(readiness.get("production_ready")) and evaluation.get("status") == "evaluated"

    checks = {
        "screenplay_completeness": _check_entry(sp_ok, "PASS" if sp_ok else "INCOMPLETE", f"Completeness={completeness.get('status')}"),
        "scene_completeness": _check_entry(sc_ok, "PASS" if sc_ok else "INCOMPLETE", f"{len(scenes)}/{expected_total} scenes"),
        "character_roster_integrity": _check_entry(roster_ok, "PASS" if roster_ok else "INCOMPLETE", f"{len(chars)} characters"),
        "character_visual_state_coverage": _check_entry(states_ok, "PASS" if states_ok else "INCOMPLETE", f"{asset_audit['verified_count']}/{asset_audit['total_expected_states']} physical state images verified"),
        "extras_completeness": _check_entry(extras_ok, "PASS" if extras_ok else "INCOMPLETE", f"{len(present_extra_codes & set(EXTRAS_CODES))}/8 Extras"),
        "environment_and_props_integrity": _check_entry(env_ok, "PASS" if env_ok else "INCOMPLETE", "Bible locked" if env_ok else "Bible missing or unlocked"),
        "shot_video_asset_integrity": _check_entry(shots_video_ok, "PASS" if shots_video_ok else "INCOMPLETE", shots_video_reason),
        "dialogue_audio_readiness": _check_entry(audio_ready, "PASS" if audio_ready else "PROVIDER_UNAVAILABLE", "ElevenLabs configured" if audio_ready else "ElevenLabs NOT_CONFIGURED"),
        "provider_readiness": _check_entry(providers_ok, "PASS" if providers_ok else "PROVIDER_UNAVAILABLE", f"flow={flow_status}, audio_ready={audio_ready}, video_ready={video_ready}"),
        "qc_calibration_and_pass": _check_entry(qc_passed_calibrated, "PASS" if qc_passed_calibrated else "QC_FAILED", qc_reason),
        "final_video_export_integrity": _check_entry(export_ok, "PASS" if export_ok else "INCOMPLETE", export_reason),
        "final_package_integrity": _check_entry(pkg_ok, "PASS" if pkg_ok else "DRAFT_UNVERIFIED", "; ".join(readiness.get("reasons") or ["Calibrated judge >= 90 required"])),
    }

    blocking_reasons = [f"{k}: {v['reason']}" for k, v in checks.items() if not v["passed"]]
    passed_count = sum(1 for v in checks.values() if v["passed"])
    blocking_count = sum(1 for v in checks.values() if not v["passed"])
    if not blocking_reasons:
        overall_status = "CERTIFIED"
        export_tier = "FULL_MOVIE_CERTIFIED"
    elif not checks["qc_calibration_and_pass"]["passed"] and qc_rows:
        overall_status = "QC_FAILED"
    elif not checks["provider_readiness"]["passed"] or not checks["dialogue_audio_readiness"]["passed"]:
        overall_status = "PROVIDER_UNAVAILABLE"
    elif not checks["scene_completeness"]["passed"] or not checks["character_visual_state_coverage"]["passed"] or not checks["final_video_export_integrity"]["passed"]:
        overall_status = "INCOMPLETE"
    else:
        overall_status = "DRAFT_UNVERIFIED"

    return {
        "project_id": pid_str,
        "status": overall_status,
        "certified": overall_status == "CERTIFIED",
        "export_certification_tier": export_tier,
        "summary": {
            "total_checks": len(checks),
            "passed_checks": passed_count,
            "blocking_checks": blocking_count,
            "checks_accounted": passed_count + blocking_count,
        },
        "blocking_reasons": blocking_reasons,
        "checks": checks,
    }
