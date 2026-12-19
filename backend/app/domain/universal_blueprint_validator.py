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


def _validate_payload(data: Dict[str, Any]) -> Tuple[str, int, List[str]]:
    score = 100
    issues: List[str] = []

    if not isinstance(data, dict):
        return "Untitled Project", 0, ["[-100] Payload harus berupa objek JSON."]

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
    if root_names != story_names:
        score -= 8
        issues.append("[-8] Daftar karakter antara root dan data.storyline.characters tidak sinkron.")

    official_set = set(root_names)
    expected_count = len(root_names)

    cast_audit = storyline.get("cast_audit", {})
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
    beat_sheet = storyline.get("scene_beat_sheet", [])
    if not isinstance(beat_sheet, list):
        beat_sheet = []
    try:
        declared_total = int(project.get("total_scenes", len(root_scenes)))
    except (TypeError, ValueError):
        declared_total = len(root_scenes)

    if len(root_scenes) != declared_total or len(story_scenes) != declared_total:
        score -= 10
        issues.append(
            f"[-10] Jumlah adegan tidak sesuai target ({declared_total}): root={len(root_scenes)}, storyline={len(story_scenes)}."
        )

    # Sinkronisasi kontinuitas kanonik: 1..N tanpa gap/duplikat/range liar.
    scene_numbers = [
        sc.get("scene_number") for sc in root_scenes if isinstance(sc, dict)
    ]
    int_numbers = [n for n in scene_numbers if isinstance(n, int) and not isinstance(n, bool)]
    if len(int_numbers) != len(scene_numbers):
        score -= 10
        issues.append("[-10] Sebagian scene_number bukan integer.")
    else:
        missing = [n for n in range(1, len(root_scenes) + 1) if n not in set(int_numbers)]
        duplicates = sorted({n for n in int_numbers if int_numbers.count(n) > 1})
        out_of_range = sorted({n for n in int_numbers if n < 1 or n > len(root_scenes)})
        if missing or duplicates or out_of_range:
            score -= 10
            issues.append(
                f"[-10] Scene numbers tidak kontigu 1..{len(root_scenes)}: "
                f"missing={missing}, duplicates={duplicates}, out_of_range={out_of_range}."
            )

    empty_tod = []
    bad_goal = []
    unmapped_cast = []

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
        if isinstance(present, list):
            for cname in present:
                if official_set and cname not in official_set:
                    unmapped_cast.append((snum, cname))

    if empty_tod:
        score -= 6
        issues.append(f"[-6] Kolom time_of_day kosong pada {len(empty_tod)} adegan (contoh: {empty_tod[:5]}).")
    if bad_goal:
        score -= 6
        issues.append(f"[-6] Kolom beat_goal kosong atau masih berisi boilerplate pada {len(bad_goal)} adegan.")
    if unmapped_cast:
        score -= 7
        issues.append(f"[-7] Karakter di luar roster resmi muncul di characters_present: {unmapped_cast[:5]}.")

    if beat_sheet:
        scene_map = {s.get("scene_number"): s for s in root_scenes if isinstance(s, dict)}
        unsynced = []
        for b in beat_sheet:
            if not isinstance(b, dict):
                continue
            snum = b.get("scene_number")
            if snum in scene_map:
                if b.get("plot_summary") and scene_map[snum].get("plot_summary") != b.get("plot_summary"):
                    unsynced.append(snum)
        if unsynced:
            score -= 8
            issues.append(f"[-8] plot_summary antara scenes dan scene_beat_sheet tidak sinkron pada {len(unsynced)} adegan.")

    missing_svp = []
    leaked_studio = []
    for ch in root_chars:
        if not isinstance(ch, dict):
            continue
        cname = ch.get("name")
        svp = str(ch.get("scene_visual_prompt", "")).strip()
        if not svp:
            missing_svp.append(cname)
        elif "#D4D4D4" in svp or "studio background" in svp.lower():
            leaked_studio.append(cname)

    if missing_svp:
        score -= 6
        issues.append(f"[-6] Karakter belum memiliki 'scene_visual_prompt': {missing_svp}.")
    if leaked_studio:
        score -= 5
        issues.append(f"[-5] 'scene_visual_prompt' masih mengandung latar studio #D4D4D4: {leaked_studio}.")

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

    exp = data.get("export_status", {})
    if not isinstance(exp, dict):
        exp = {}
    if exp.get("status") != "COMPLETE" or exp.get("certified") is not True or exp.get("effective_score") != 100:
        score -= 5
        issues.append("[-5] export_status belum terkunci pada status COMPLETE / certified=true / effective_score=100.")

    return title, max(0, score), issues


def validate_universal_blueprint(file_path: str) -> Tuple[str, int, List[str]]:
    with open(file_path, "r", encoding="utf-8") as f:
        data = json.load(f)

    if not isinstance(data, dict):
        return "Untitled Project", 0, ["[-100] Payload harus berupa objek JSON."]
    return _validate_payload(data)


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
    ("plot_summary antara scenes", "beat_sheet_out_of_sync"),
    ("belum memiliki 'scene_visual_prompt'", "scene_visual_prompt_missing"),
    ("masih mengandung latar studio", "scene_visual_prompt_studio_leak"),
    ("director_sync belum bersih", "director_sync_invalid"),
    ("export_status belum terkunci", "export_status_not_complete"),
    ("Payload harus berupa objek", "payload_not_object"),
)


def _issue_code(message: str) -> str:
    for needle, code in _CODE_RULES:
        if needle in message:
            return code
    return "validator_issue"


def validate_blueprint_payload(payload: Any) -> Dict[str, Any]:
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
    title, score, raw_issues = _validate_payload(payload)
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
