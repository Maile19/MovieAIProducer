#!/usr/bin/env python3
"""
Universal Blueprint Validator (movieai_blue_screen_storyline)
Memvalidasi file JSON storyline film apapun secara generik dan menghitung skor kualitas (0-100).

Skema penalti (BUKAN rata 100 - 10 per issue; setiap temuan punya bobot):
  -15 characters root kosong            -8  beat_sheet plot_summary tak sinkron
  -10 duplikasi karakter                -6  scene_visual_prompt hilang
  -10 jumlah scene != declared total    -5  scene_visual_prompt bocor #D4D4D4
  -10 scene_number tak kontigu/duplikat -8  director_sync kotor/tak lengkap
   -8 roster root != storyline          -5  export_status belum COMPLETE
   -7 cast di luar roster               -4  cast_audit.registry_size mismatch
   -6 time_of_day kosong / beat_goal boilerplate

Sinkronisasi MovieAIProducer (adaptasi terdokumentasi dari referensi):
- Cek kontinuitas scene_number (1..N tanpa gap/duplikat, penalti -10)
  ditambahkan agar validator konsisten dengan kontrak kanonik storyline
  dan test pipeline yang sudah ada; tanpa cek ini file bergap bisa lulus
  100 padahal import menolaknya.
- Inti validasi bekerja pada dict (``_validate_payload``) agar
  ``validate_blueprint_payload`` lama tetap tersedia sebagai adapter
  terstruktur untuk blueprint_pipeline; fungsi file referensi
  ``validate_universal_blueprint`` mengembalikan
  ``(title, score, issues: list[str])`` persis seperti referensi.
- Tidak ada ``sys.exit`` di luar blok ``if __name__ == "__main__":``.
"""

import json
import re
import sys
from typing import Any, Dict, List, Tuple


BOILERPLATE_PREFIXES = (
    "Advance the turn:",
    "Navigate:",
    "<scene",
)


def _strict_pipeline_certification(override: bool | None = None) -> bool:
    if override is not None:
        return bool(override)
    try:
        from backend.app.core.config import get_settings

        return bool(get_settings().strict_pipeline_certification)
    except Exception:
        return True


def _validate_payload(
    data: Dict[str, Any],
    *,
    variant: str = "full_package",
    strict_certification: bool | None = None,
) -> Tuple[str, int, List[str]]:
    score = 100
    issues: List[str] = []

    if not isinstance(data, dict):
        return "Untitled Project", 0, ["[-100] Payload harus berupa objek JSON."]

    norm_variant = str(variant or "full_package").strip().lower()
    require_dual_envelope = norm_variant == "full_package"
    strict_cert = _strict_pipeline_certification(strict_certification)

    storyline = data.get("data", {}).get("storyline", {})
    if not isinstance(storyline, dict):
        storyline = {}
    project = data.get("project") or storyline.get("project") or {}
    if not isinstance(project, dict):
        project = {}
    title = project.get("title", "Untitled Project")

    root_chars = data.get("characters", [])
    if not isinstance(root_chars, list):
        root_chars = []
    story_chars = storyline.get("characters", [])
    if not isinstance(story_chars, list):
        story_chars = []
    root_names = [c.get("name") for c in root_chars if isinstance(c, dict)]
    story_names = [c.get("name") for c in story_chars if isinstance(c, dict)]

    if not root_names:
        score -= 15
        issues.append("[-15] Array 'characters' di root kosong.")
    if len(root_names) != len(set(root_names)):
        score -= 10
        issues.append("[-10] Ditemukan duplikasi nama karakter di 'characters'.")
    if require_dual_envelope and root_names != story_names:
        score -= 8
        issues.append("[-8] Daftar karakter antara root dan data.storyline.characters tidak sinkron.")

    official_set = set(root_names)
    expected_count = len(root_names)

    cast_audit = storyline.get("cast_audit") if isinstance(storyline.get("cast_audit"), dict) else data.get("cast_audit", {})
    reg_size = cast_audit.get("registry_size") if isinstance(cast_audit, dict) else None
    if reg_size is not None and reg_size != expected_count:
        score -= 4
        issues.append(f"[-4] cast_audit.registry_size ({reg_size}) != jumlah karakter unik ({expected_count}).")

    root_scenes = data.get("scenes", [])
    if not isinstance(root_scenes, list):
        root_scenes = []
    story_scenes = storyline.get("scenes", [])
    if not isinstance(story_scenes, list):
        story_scenes = []
    beat_sheet = storyline.get("scene_beat_sheet") if isinstance(storyline.get("scene_beat_sheet"), list) else data.get("scene_beat_sheet", [])
    if not isinstance(beat_sheet, list):
        beat_sheet = []
    try:
        declared_total = int(project.get("total_scenes", len(root_scenes)))
    except (TypeError, ValueError):
        declared_total = len(root_scenes)

    if len(root_scenes) != declared_total or (require_dual_envelope and len(story_scenes) != declared_total):
        score -= 10
        issues.append(
            f"[-10] Jumlah adegan tidak sesuai target ({declared_total}): root={len(root_scenes)}, storyline={len(story_scenes)}."
        )

    # Sinkronisasi kontinuitas kanonik: 1..N (atau batch_range.start_scene..end) tanpa gap/duplikat/range liar.
    scene_numbers = [
        sc.get("scene_number") for sc in root_scenes if isinstance(sc, dict)
    ]
    int_numbers = [n for n in scene_numbers if isinstance(n, int) and not isinstance(n, bool)]
    batch_range_meta = project.get("batch_range") if isinstance(project.get("batch_range"), dict) else {}
    raw_batch_start = batch_range_meta.get("start_scene")
    expected_start = (
        raw_batch_start
        if isinstance(raw_batch_start, int) and not isinstance(raw_batch_start, bool) and raw_batch_start >= 1
        else 1
    )
    expected_end = expected_start + len(root_scenes) - 1 if root_scenes else expected_start - 1
    if len(int_numbers) != len(scene_numbers):
        score -= 10
        issues.append("[-10] Sebagian scene_number bukan integer.")
    else:
        missing = [n for n in range(expected_start, expected_end + 1) if n not in set(int_numbers)]
        duplicates = sorted({n for n in int_numbers if int_numbers.count(n) > 1})
        out_of_range = sorted({n for n in int_numbers if n < expected_start or n > expected_end})
        if missing or duplicates or out_of_range:
            score -= 10
            issues.append(
                f"[-10] Scene numbers tidak kontigu {expected_start}..{expected_end}: "
                f"missing={missing}, duplicates={duplicates}, out_of_range={out_of_range}."
            )

    empty_tod = []
    bad_goal = []
    unmapped_cast = []
    missing_present = []
    roster_list = [str(n).strip() for n in root_names if str(n or "").strip()]
    if roster_list:
        from backend.app.domain.dramatic_integrity import find_mentioned_roster_characters
    else:
        find_mentioned_roster_characters = None  # type: ignore[assignment]

    for sc in root_scenes:
        if not isinstance(sc, dict):
            continue
        snum = sc.get("scene_number")
        if not str(sc.get("time_of_day", "")).strip():
            empty_tod.append(snum)
        bg = str(sc.get("beat_goal", "")).strip()
        if not bg or bg.startswith(BOILERPLATE_PREFIXES):
            bad_goal.append(snum)
        present = sc.get("characters_present", [])
        present_lower: set[str] = set()
        if isinstance(present, list):
            for cname in present:
                if isinstance(cname, str) and cname.strip():
                    present_lower.add(cname.strip().lower())
                if official_set and cname not in official_set:
                    unmapped_cast.append((snum, cname))
        if find_mentioned_roster_characters is not None:
            mentioned = find_mentioned_roster_characters(sc, roster_list)
            absent = [m for m in mentioned if m.lower() not in present_lower]
            if absent:
                missing_present.append((snum, absent))

    if empty_tod:
        score -= 6
        issues.append(f"[-6] Kolom time_of_day kosong pada {len(empty_tod)} adegan (contoh: {empty_tod[:5]}).")
    if bad_goal:
        score -= 6
        issues.append(f"[-6] Kolom beat_goal kosong atau masih berisi boilerplate pada {len(bad_goal)} adegan.")
    if unmapped_cast:
        score -= 7
        issues.append(f"[-7] Karakter di luar roster resmi muncul di characters_present: {unmapped_cast[:5]}.")
    if missing_present:
        score -= 6
        issues.append(f"[-6] Karakter roster yang disebut di narasi/dialog belum masuk characters_present: {missing_present[:5]}.")

    if beat_sheet:
        scene_map = {s.get("scene_number"): s for s in root_scenes if isinstance(s, dict)}
        beat_map = {b.get("scene_number"): b for b in beat_sheet if isinstance(b, dict) and b.get("scene_number") is not None}
        unsynced = []
        non_causal_setups = []
        unpaired_setups = []
        incomplete_psych = []
        is_v61_strict = (
            str(project.get("blueprint_version") or data.get("blueprint_version") or "").strip() == "6.1.0"
            or bool(data.get("validate_v61_psychology"))
        )
        for b in beat_sheet:
            if not isinstance(b, dict):
                continue
            snum = b.get("scene_number")
            if snum in scene_map:
                if b.get("plot_summary") and scene_map[snum].get("plot_summary") != b.get("plot_summary"):
                    unsynced.append(snum)
            if isinstance(snum, int) and not isinstance(snum, bool):
                for ref in b.get("setup_references") or []:
                    if isinstance(ref, int) and not isinstance(ref, bool):
                        if ref < 1 or ref >= snum:
                            non_causal_setups.append((snum, ref))
                        elif ref in beat_map:
                            src_payoffs = beat_map[ref].get("payoff_references") or []
                            if snum not in src_payoffs:
                                unpaired_setups.append((ref, snum))
                if is_v61_strict:
                    missing_p = [
                        pf for pf in (
                            "fear_triggered", "relationship_before", "relationship_after",
                            "emotion_subject", "dilemma_chosen", "misbelief_challenged",
                            "previous_condition", "new_condition",
                        )
                        if not str(b.get(pf) or "").strip()
                    ]
                    if missing_p or not (b.get("dilemma_options") or []):
                        incomplete_psych.append(snum)
        if unsynced:
            score -= 8
            issues.append(f"[-8] plot_summary antara scenes dan scene_beat_sheet tidak sinkron pada {len(unsynced)} adegan.")
        if non_causal_setups:
            score -= 8
            issues.append(f"[-8] setup_references non-kausal (>= scene_number) pada scene_beat_sheet: {non_causal_setups[:5]}.")
        if unpaired_setups:
            score -= 6
            issues.append(f"[-6] payoff_references tidak berpasangan (missing reciprocal link) pada {len(unpaired_setups)} edge: {unpaired_setups[:5]}.")
        if incomplete_psych:
            score -= 6
            issues.append(f"[-6] Field psikologi v6.1 belum lengkap pada {len(incomplete_psych)} adegan: {incomplete_psych[:5]}.")

    missing_svp = []
    leaked_studio = []
    voice_dna_contradictions = []
    from backend.app.domain.storyline_template import voice_dna_indicates_non_verbal

    for ch in root_chars:
        if not isinstance(ch, dict):
            continue
        cname = ch.get("name")
        svp = str(ch.get("scene_visual_prompt", "")).strip()
        if not svp:
            missing_svp.append(cname)
        elif "#D4D4D4" in svp or "studio background" in svp.lower():
            leaked_studio.append(cname)
        dmode = str(ch.get("dialogue_mode") or "").strip().upper()
        if dmode == "VERBAL_ALLOWED" and voice_dna_indicates_non_verbal(ch.get("voice_dna_profile")):
            voice_dna_contradictions.append(cname)

    if missing_svp:
        score -= 6
        issues.append(f"[-6] Karakter belum memiliki 'scene_visual_prompt': {missing_svp}.")
    if leaked_studio:
        score -= 5
        issues.append(f"[-5] 'scene_visual_prompt' masih mengandung latar studio #D4D4D4: {leaked_studio}.")
    if voice_dna_contradictions:
        score -= 10
        issues.append(
            f"[-10] Kontradiksi Voice DNA non-verbal vs dialogue_mode=VERBAL_ALLOWED pada karakter: {voice_dna_contradictions}."
        )

    dsync = data.get("director_sync", [])
    if not isinstance(dsync, list):
        dsync = []
    bad_dsync = [
        d.get("scene_number")
        for d in dsync
        if isinstance(d, dict)
        and (
            "<scene" in str(d.get("spatial_anchor", ""))
            or "<scene" in str(d.get("exposition_budget", ""))
            or d.get("backdrop_policy") == "studio_gray_D4D4D4"
        )
    ]
    if len(dsync) != len(root_scenes) or bad_dsync:
        score -= 8
        issues.append(f"[-8] director_sync belum bersih/lengkap (total={len(dsync)}, bermasalah={len(bad_dsync)}).")

    # Phase 3 checks: partial-batch act_bounds, premature echo_cold_open, plant_and_payoff_map
    batch_range = project.get("batch_range") if isinstance(project.get("batch_range"), dict) else {}
    batch_end = batch_range.get("end_scene") if isinstance(batch_range.get("end_scene"), int) else (max(int_numbers) if int_numbers else len(root_scenes))
    try:
        project_total = int(project.get("project_total_scenes") or declared_total or len(root_scenes))
    except (TypeError, ValueError):
        project_total = len(root_scenes)
    project_total = max(project_total, batch_end, len(root_scenes))

    act_bounds = project.get("act_bounds")
    if isinstance(act_bounds, list) and root_scenes:
        bad_bounds = [
            ab for ab in act_bounds
            if isinstance(ab, dict) and isinstance(ab.get("end_scene"), int) and ab["end_scene"] > batch_end
        ]
        if bad_bounds:
            score -= 6
            issues.append(f"[-6] act_bounds melewati batas batch ({batch_end}): {bad_bounds[:3]}.")

    markers = data.get("anti_loop_markers")
    if markers is None:
        markers = storyline.get("anti_loop_markers")
    has_cold_open_plant = False
    if isinstance(markers, list):
        premature_echo = []
        for m in markers:
            if not isinstance(m, dict):
                continue
            if m.get("marker") == "cold_open_plant":
                has_cold_open_plant = True
            if m.get("marker") == "echo_cold_open":
                m_scene = m.get("scene_number")
                if isinstance(m_scene, int) and m_scene < project_total:
                    premature_echo.append(m_scene)
        if premature_echo:
            score -= 6
            issues.append(f"[-6] echo_cold_open ditempatkan sebelum climax ({project_total}): {premature_echo}.")

    plant_map = data.get("plant_and_payoff_map")
    if plant_map is None:
        plant_map = storyline.get("plant_and_payoff_map")
    if has_cold_open_plant and isinstance(plant_map, list) and not plant_map:
        score -= 5
        issues.append("[-5] anti_loop_markers memiliki cold_open_plant tetapi plant_and_payoff_map kosong.")
    if isinstance(plant_map, list):
        oob_plants = []
        undeferred_plants = []
        for idx_p, entry in enumerate(plant_map):
            if not isinstance(entry, dict):
                continue
            ps = entry.get("payoff_scene")
            if not isinstance(ps, int) or ps < 1 or ps > project_total:
                oob_plants.append((idx_p, ps))
            elif ps > batch_end and entry.get("deferred_to_next_batch") is not True:
                undeferred_plants.append((idx_p, ps))
        if oob_plants:
            score -= 6
            issues.append(f"[-6] plant_and_payoff_map memiliki payoff_scene di luar 1..{project_total}: {oob_plants[:5]}.")
        if undeferred_plants:
            score -= 4
            issues.append(f"[-4] plant_and_payoff_map pada partial batch belum ditandai deferred_to_next_batch: {undeferred_plants[:5]}.")

    has_export_status = isinstance(data.get("export_status"), dict)
    exp = data.get("export_status", {}) if has_export_status else {}
    if norm_variant == "canonical_root" and not has_export_status:
        pass
    elif strict_cert:
        eff_score = exp.get("effective_score")
        score_ok = isinstance(eff_score, (int, float)) and eff_score >= 90
        judge_ok = exp.get("judge_status") == "evaluated"
        if exp.get("status") != "COMPLETE" or exp.get("certified") is not True or not (judge_ok and score_ok):
            score -= 5
            issues.append("[-5] export_status belum terkunci pada status COMPLETE / certified=true / effective_score>=90 (evaluated).")
    else:
        if exp.get("status") != "COMPLETE" or exp.get("certified") is not True or exp.get("effective_score") != 100:
            score -= 5
            issues.append("[-5] export_status belum terkunci pada status COMPLETE / certified=true / effective_score=100.")

    return title, max(0, score), issues


def validate_universal_blueprint(
    file_path: str,
    *,
    variant: str = "full_package",
    strict_certification: bool | None = None,
) -> Tuple[str, int, List[str]]:
    with open(file_path, "r", encoding="utf-8") as f:
        data = json.load(f)

    if not isinstance(data, dict):
        return "Untitled Project", 0, ["[-100] Payload harus berupa objek JSON."]
    return _validate_payload(
        data, variant=variant, strict_certification=strict_certification
    )


_CODE_RULES = (
    ("scene_number bukan integer", "scene_number_not_int"),
    ("Scene numbers tidak kontigu", "missing_scene_numbers"),
    ("Array 'characters' di root kosong", "characters_empty"),
    ("duplikasi nama karakter", "duplicate_characters"),
    ("Daftar karakter antara root", "characters_out_of_sync"),
    ("cast_audit.registry_size", "cast_audit_registry_size_mismatch"),
    ("Jumlah adegan tidak sesuai target", "scene_count_mismatch"),
    ("time_of_day kosong", "time_of_day_empty"),
    ("beat_goal kosong", "beat_goal_invalid"),
    ("Karakter di luar roster", "unmapped_cast"),
    ("belum masuk characters_present", "characters_present_mismatch"),
    ("Kontradiksi Voice DNA non-verbal", "voice_dna_dialogue_mode_mismatch"),
    ("plot_summary antara scenes", "beat_sheet_out_of_sync"),
    ("setup_references non-kausal", "non_causal_setup_reference"),
    ("payoff_references tidak berpasangan", "unpaired_payoff_graph"),
    ("Field psikologi v6.1 belum lengkap", "incomplete_v61_psychology"),
    ("belum memiliki 'scene_visual_prompt'", "scene_visual_prompt_missing"),
    ("masih mengandung latar studio", "scene_visual_prompt_studio_leak"),
    ("director_sync belum bersih", "director_sync_invalid"),
    ("act_bounds melewati batas batch", "act_bounds_out_of_batch"),
    ("echo_cold_open ditempatkan sebelum climax", "premature_echo_cold_open"),
    ("cold_open_plant tetapi plant_and_payoff_map kosong", "cold_open_plant_missing_payoff"),
    ("payoff_scene di luar", "plant_payoff_out_of_bounds"),
    ("belum ditandai deferred_to_next_batch", "plant_missing_deferred_flag"),
    ("export_status belum terkunci", "export_status_not_complete"),
    ("Payload harus berupa objek", "payload_not_object"),
)


def _issue_code(message: str) -> str:
    for needle, code in _CODE_RULES:
        if needle in message:
            return code
    return "validator_issue"


def validate_blueprint_payload(
    payload: Any,
    *,
    variant: str = "full_package",
    strict_certification: bool | None = None,
) -> Dict[str, Any]:
    """Adapter terstruktur kompatibilitas lama untuk blueprint_pipeline."""
    if not isinstance(payload, dict):
        return {
            "score": 0,
            "certified": False,
            "status": "fail",
            "issues": [
                {
                    "severity": "error",
                    "code": "payload_not_object",
                    "message": "[-100] Payload harus berupa objek JSON.",
                    "path": "$",
                }
            ],
            "scene_count": 0,
            "project_title": "Untitled Project",
        }
    title, score, raw_issues = _validate_payload(
        payload, variant=variant, strict_certification=strict_certification
    )
    issues = []
    for raw in raw_issues:
        penalty = re.match(r"^\[(-?\d+)\]\s*", raw)
        issues.append(
            {
                "severity": "error",
                "code": _issue_code(raw),
                "message": raw,
                "path": "$",
                "penalty": int(penalty.group(1)) if penalty else None,
            }
        )
    scenes = payload.get("scenes")
    certified = score == 100 and not raw_issues
    return {
        "score": score,
        "certified": certified,
        "status": "pass" if certified else "fail",
        "issues": issues,
        "scene_count": len(scenes) if isinstance(scenes, list) else 0,
        "project_title": title,
    }


def main(argv: List[str] | None = None) -> int:
    args = list(sys.argv[1:] if argv is None else argv)
    if not args:
        print("Penggunaan: python3 universal_blueprint_validator.py <file_storyline.json>")
        return 1

    target = args[0]
    proj_title, final_score, found_issues = validate_universal_blueprint(target)

    print("=" * 64)
    print(f"UNIVERSAL STORYLINE AUDIT : {proj_title}")
    print(f"FILE TARGET               : {target}")
    print("=" * 64)
    print(f"SKOR KELAYAKAN PRODUKSI   : {final_score} / 100")
    if not found_issues:
        print("STATUS                    : LULUS SEMPURNA (CERTIFIED 100/100)")
        print("CATATAN                   : 0 anomali ditemukan. Siap untuk produksi.")
    else:
        print("STATUS                    : PERLU PERBAIKAN")
        print("TEMUAN:")
        for item in found_issues:
            print(f"  * {item}")
    print("=" * 64)
    return 0 if final_score == 100 else 1


if __name__ == "__main__":
    sys.exit(main())
