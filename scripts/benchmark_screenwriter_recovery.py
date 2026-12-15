"""Screenwriter recovery benchmark: stored-project regression metrics plus an
optional live Deep Protocol regeneration through the production engine path.

Usage:
  .venv/bin/python scripts/benchmark_screenwriter_recovery.py [--skip-live]
  .venv/bin/python scripts/benchmark_screenwriter_recovery.py --db data/movieai.db --live-total 50

The deterministic half reads the production database read-only and scores
Deep Protocol (recovery target) and Wandering (historical baseline) with the
Dramatic Integrity Engine + completeness gate. The live half regenerates a
NEW 50-scene Deep Protocol treatment + 4 acts + beat sheet through
PolyaScreenwriterEngine with phase routing, then judges it with the
independent evaluation model. Historical project rows are never modified;
results are written to docs/screenwriter-recovery/benchmark-report.json.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import sqlite3
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))


def load_stored_projects(db_path: str) -> dict[str, dict]:
    conn = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True)
    conn.row_factory = sqlite3.Row
    projects: dict[str, dict] = {}
    for row in conn.execute("SELECT id, title, settings FROM projects ORDER BY updated_at DESC"):
        title = row["title"] or ""
        key = None
        if title.startswith("Deep Protocol"):
            key = "deep_protocol"
        elif title.startswith("Wandering"):
            key = "wandering"
        if key is None or key in projects:
            continue
        pid = row["id"]
        settings = json.loads(row["settings"] or "{}")
        treatment = settings.get("treatment") or {}
        dialogue_by_scene: dict[str, list[str]] = {}
        for shot in conn.execute(
            "SELECT s.scene_id AS sid, s.dialogue AS dlg FROM shots s "
            "JOIN scenes sc ON s.scene_id = sc.id WHERE sc.project_id = ? ORDER BY sc.scene_number, s.shot_number",
            (pid,),
        ):
            if str(shot["dlg"] or "").strip():
                dialogue_by_scene.setdefault(str(shot["sid"]), []).append(str(shot["dlg"]).strip())
        scenes = []
        for sc in conn.execute(
            "SELECT id, scene_number, act_number, slugline, narrative_goal, scene_metadata FROM scenes WHERE project_id = ? ORDER BY scene_number",
            (pid,),
        ):
            try:
                meta = json.loads(sc["scene_metadata"] or "{}")
            except (TypeError, ValueError):
                meta = {}
            meta = meta if isinstance(meta, dict) else {}
            scenes.append(
                {
                    "scene_number": int(sc["scene_number"] or 0),
                    "act_number": int(sc["act_number"] or 0),
                    "slugline": sc["slugline"] or "",
                    "narrative_goal": sc["narrative_goal"] or "",
                    "dialogue": " ".join(dialogue_by_scene.get(str(sc["id"]), [])),
                    "speaking_character": str(meta.get("speaking_character") or ""),
                    "scene_metadata": meta,
                }
            )
        characters = []
        for ch in conn.execute(
            "SELECT name, role, narrative_summary, voice_dna_profile, base_prompt FROM characters WHERE project_id = ?",
            (pid,),
        ):
            characters.append(dict(ch))
        projects[key] = {
            "project_id": pid,
            "title": title,
            "treatment": treatment,
            "scenes": scenes,
            "characters": characters,
        }
    conn.close()
    return projects


def deterministic_report(stored: dict) -> dict:
    from backend.app.domain.dramatic_integrity import (
        evaluate_dramatic_integrity,
        evaluate_screenplay_completeness,
    )
    from backend.app.domain.scene_beat_sheet import beats_from_payload

    report: dict[str, dict] = {}
    for key, data in stored.items():
        treatment = data["treatment"] or {}
        scenes = data["scenes"]
        integrity = evaluate_dramatic_integrity(
            scenes, treatment=treatment, beats=beats_from_payload(treatment) or None
        )
        completeness = evaluate_screenplay_completeness(
            treatment, scenes, beats=beats_from_payload(treatment) or None
        )
        report[key] = {
            "title": data["title"],
            "stored_scenes": len(scenes),
            "planned_scenes": treatment.get("total_scenes"),
            "integrity_overall": integrity.get("overall_score"),
            "critical_violations": integrity.get("critical_violations"),
            "checks": {
                name: {"status": c.get("status"), "score": c.get("score")}
                for name, c in (integrity.get("checks") or {}).items()
            },
            "completeness_status": completeness.get("status"),
            "missing_acts": completeness.get("missing_acts"),
            "internal_keyword_score": (treatment.get("blueprint_quality") or {}).get("score"),
        }
    return report


async def live_regeneration(db_path: str, total_scenes: int) -> dict:
    from backend.app.domain.blueprint_presets import resolve_blueprint_contract
    from backend.app.domain.dramatic_integrity import evaluate_dramatic_integrity
    from backend.app.domain.scene_beat_sheet import beats_from_payload
    from backend.app.domain.screenplay_evaluation import evaluate_screenplay_independent
    from backend.app.domain.screenwriter import PolyaScreenwriterEngine

    conn = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True)
    conn.row_factory = sqlite3.Row
    row = conn.execute(
        "SELECT * FROM screenwriter_blueprints WHERE is_active = 1 ORDER BY updated_at DESC LIMIT 1"
    ).fetchone()
    content = json.loads(row["content"] or "{}")
    db_blueprint = {
        "id": str(row["id"]),
        "slug": row["slug"],
        "name": row["name"],
        "version": row["version"],
        "tagline": row["tagline"] or "",
        "content": content,
        "evaluation_srt_refs": [],
        "readiness_status": row["readiness_status"],
        "is_active": True,
    }
    deep = conn.execute(
        "SELECT settings FROM projects WHERE title LIKE 'Deep Protocol%' ORDER BY updated_at DESC LIMIT 1"
    ).fetchone()
    deep_treatment = (json.loads(deep["settings"] or "{}")).get("treatment") or {}
    pid_row = conn.execute(
        "SELECT id FROM projects WHERE title LIKE 'Deep Protocol%' ORDER BY updated_at DESC LIMIT 1"
    ).fetchone()
    cast: list[dict] = []
    for ch in conn.execute(
        "SELECT c.id AS cid, c.name, c.role, c.narrative_summary, c.voice_dna_profile, c.base_prompt "
        "FROM characters c WHERE c.project_id = ?",
        (pid_row["id"],),
    ):
        entry = dict(ch)
        states = conn.execute(
            "SELECT state_code, state_label, wardrobe, injuries_and_wear, expression_anchor "
            "FROM character_states WHERE character_id = ? ORDER BY state_code",
            (ch["cid"],),
        ).fetchall()
        # Dedupe global states per character (first scene's version wins).
        seen: dict[str, dict] = {}
        for st in states:
            seen.setdefault(st["state_code"], dict(st))
        entry["states"] = list(seen.values())
        cast.append(entry)
    conn.close()

    contract = resolve_blueprint_contract(
        total_scenes=total_scenes, project_style_code="#Style 01", db_blueprint=db_blueprint
    )
    ctx = {
        "title": "Deep Protocol: Zero Hour (Recovery)",
        "genre_tone": "Cinematic thriller",
        "world_setting": "Offshore drilling platform over an abyssal trench",
        "style_name": "Hollywood Cinematic",
        "master_style_code": "#Style 01",
        "synopsis": deep_treatment.get("logline") or deep_treatment.get("dramatic_premise") or "",
        "cast_characters": [
            {
                "name": c["name"],
                "role": c["role"],
                "narrative_summary": c.get("narrative_summary") or "",
                "voice_dna_profile": c.get("voice_dna_profile") or "",
                "base_prompt": c.get("base_prompt") or "",
                "states": c.get("states") or [],
            }
            for c in cast
        ],
    }
    engine = PolyaScreenwriterEngine()
    started = time.time()
    print("[live] generating treatment + beat sheet (phase=treatment)...", flush=True)
    treatment = await engine.generate_master_treatment(
        project_context=ctx,
        title=ctx["title"],
        total_scenes=total_scenes,
        premise=ctx["synopsis"],
        characters=ctx["cast_characters"],
        blueprint_contract=contract,
    )
    print(
        f"[live] treatment done source={treatment.get('beat_sheet_source')} "
        f"diag={treatment.get('prompt_diagnostics')} ({time.time() - started:.0f}s)",
        flush=True,
    )
    all_scenes: list[dict] = []
    summaries: dict[int, str] = {}
    act_reports: dict[str, dict] = {}
    num_acts = len(contract.screenwriter_config.freytag_act_distribution)
    for act_number in range(1, num_acts + 1):
        print(f"[live] generating act {act_number}/{num_acts}...", flush=True)
        result = await engine.generate_act_scenes(
            act_number=act_number,
            total_scenes=total_scenes,
            treatment=treatment,
            project_context=ctx,
            previous_act_summaries=summaries,
            characters=ctx["cast_characters"],
            blueprint_contract=contract,
        )
        summaries[act_number] = result.get("act_summary") or ""
        all_scenes.extend(result.get("scenes") or [])
        act_reports[str(act_number)] = {
            "scenes": result.get("scenes_count"),
            "blueprint_quality_score": (result.get("blueprint_quality") or {}).get("score"),
            "integrity_overall": (result.get("dramatic_integrity") or {}).get("overall_score"),
            "beat_sheet_source": result.get("beat_sheet_source"),
        }
        print(f"[live] act {act_number} done: {act_reports[str(act_number)]}", flush=True)

    beats = beats_from_payload(treatment) or None
    integrity = evaluate_dramatic_integrity(
        all_scenes,
        treatment=treatment,
        beats=beats,
        cast_names=[c["name"] for c in cast],
    )
    print("[live] judging with independent model (phase=judge)...", flush=True)
    evaluation = await evaluate_screenplay_independent(
        engine._call_llm,
        treatment,
        all_scenes,
        beats=beats,
        contract=contract,
        cast_names=[c["name"] for c in cast],
    )
    return {
        "total_scenes_requested": total_scenes,
        "elapsed_seconds": round(time.time() - started, 1),
        "beat_sheet_source": treatment.get("beat_sheet_source"),
        "treatment_diagnostics": treatment.get("prompt_diagnostics"),
        "treatment_quality_internal": (treatment.get("blueprint_quality") or {}).get("score"),
        "acts": act_reports,
        "scenes_generated": len(all_scenes),
        "integrity_overall": integrity.get("overall_score"),
        "integrity_critical": integrity.get("critical_violations"),
        "evaluation_status": evaluation.get("status"),
        "dimensions": {
            name: dim.get("score") for name, dim in (evaluation.get("dimensions") or {}).items()
        },
        "weighted_score_uncapped": evaluation.get("weighted_score_uncapped"),
        "effective_score": evaluation.get("effective_score"),
        "completeness": evaluation.get("completeness"),
        "scenes": [
            {
                "scene_number": s.get("scene_number"),
                "slugline": s.get("slugline"),
                "narrative_goal": s.get("narrative_goal"),
                "dialogue": s.get("dialogue"),
                "speaking_character": s.get("speaking_character"),
            }
            for s in all_scenes
        ],
        "treatment_summary": {
            "logline": treatment.get("logline"),
            "theme": treatment.get("theme"),
            "want_vs_need": treatment.get("want_vs_need"),
            "plant_and_payoff_map": treatment.get("plant_and_payoff_map"),
            "acts": treatment.get("acts"),
        },
    }


async def _main_async(args: argparse.Namespace) -> int:
    stored = load_stored_projects(args.db)
    before = deterministic_report(stored)
    print("=== STORED PROJECTS (deterministic integrity) ===")
    for key, rep in before.items():
        print(
            f"{key}: scenes={rep['stored_scenes']}/{rep['planned_scenes']} "
            f"integrity={rep['integrity_overall']} completeness={rep['completeness_status']} "
            f"internal_keyword={rep['internal_keyword_score']} missing_acts={rep['missing_acts']}"
        )
    live: dict | None = None
    if not args.skip_live:
        live = await live_regeneration(args.db, total_scenes=args.live_total)
        print("=== LIVE REGENERATION (Deep Protocol clone) ===")
        print(json.dumps({k: v for k, v in live.items() if k != "scenes"}, indent=2)[:4000])
    out = Path(args.out)
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(json.dumps({"stored": before, "live": live}, indent=2, default=str), encoding="utf-8")
    print(f"report written: {out}")
    return 0


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--db", default="data/movieai.db")
    parser.add_argument("--live-total", type=int, default=50)
    parser.add_argument("--skip-live", action="store_true")
    parser.add_argument("--out", default="docs/screenwriter-recovery/benchmark-report.json")
    args = parser.parse_args()
    return asyncio.run(_main_async(args))


if __name__ == "__main__":
    raise SystemExit(main())
