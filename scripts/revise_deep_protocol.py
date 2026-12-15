"""Revision iteration: re-judge the geminis-regenerated Deep Protocol, feed
the judge's weaknesses/revision instructions back into act generation on the
stronger `muse` channel (per-act/per-chunk calls only — the single-call
treatment+beats response that timed out on muse is avoided by generating
the treatment on the fast channel first), then re-judge independently.

Usage: .venv/bin/python scripts/revise_deep_protocol.py
Output: docs/screenwriter-recovery/benchmark-report-revised.json
"""

from __future__ import annotations

import asyncio
import json
import os
import sys
import time
from pathlib import Path

# Channel split (verified 2026-12-16): treatment (one response holding 50
# beats) on the fast geminis channel; act/chunk generation (small responses)
# on muse; judge stays the independent deepseek-free channel by default.
os.environ.setdefault("SCREENWRITER_MODEL_TREATMENT", "geminis")
os.environ.setdefault("SCREENWRITER_MODEL_ACT", "muse")
os.environ.setdefault("SCREENWRITER_MODEL_SCENE", "muse")
os.environ.setdefault("LLM_TIMEOUT_SECONDS", "600")

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))


async def main() -> int:
    from backend.app.domain.blueprint_presets import resolve_blueprint_contract
    from backend.app.domain.dramatic_integrity import evaluate_dramatic_integrity
    from backend.app.domain.scene_beat_sheet import beats_from_payload
    from backend.app.domain.screenplay_evaluation import evaluate_screenplay_independent
    from backend.app.domain.screenwriter import PolyaScreenwriterEngine

    source = json.loads(
        Path("docs/screenwriter-recovery/benchmark-report.json").read_text(encoding="utf-8")
    )
    live = source["live"]
    summary = live["treatment_summary"]
    old_scenes = [
        {
            "scene_number": s["scene_number"],
            "act_number": next(
                (a["act_number"] for a in summary["acts"] if a["start_scene"] <= s["scene_number"] <= a["end_scene"]),
                1,
            ),
            "slugline": s.get("slugline") or "",
            "narrative_goal": s.get("narrative_goal") or "",
            "dialogue": s.get("dialogue") or "",
            "speaking_character": s.get("speaking_character") or "",
        }
        for s in live["scenes"]
    ]
    base_treatment = {
        "title": "Deep Protocol: Zero Hour (Recovery)",
        "logline": summary.get("logline") or "",
        "theme": summary.get("theme") or "",
        "want_vs_need": summary.get("want_vs_need") or "",
        "plant_and_payoff_map": summary.get("plant_and_payoff_map") or [],
        "acts": summary.get("acts") or [],
    }

    import sqlite3

    conn = sqlite3.connect("file:data/movieai.db?mode=ro", uri=True)
    conn.row_factory = sqlite3.Row
    row = conn.execute(
        "SELECT * FROM screenwriter_blueprints WHERE is_active = 1 ORDER BY updated_at DESC LIMIT 1"
    ).fetchone()
    db_blueprint = {
        "id": str(row["id"]), "slug": row["slug"], "name": row["name"], "version": row["version"],
        "tagline": row["tagline"] or "", "content": json.loads(row["content"] or "{}"),
        "evaluation_srt_refs": [], "readiness_status": row["readiness_status"], "is_active": True,
    }
    pid = conn.execute("SELECT id FROM projects WHERE title LIKE 'Deep Protocol%' ORDER BY updated_at DESC LIMIT 1").fetchone()["id"]
    cast: list[dict] = []
    for ch in conn.execute(
        "SELECT c.id AS cid, c.name, c.role, c.narrative_summary, c.voice_dna_profile, c.base_prompt FROM characters c WHERE c.project_id = ?",
        (pid,),
    ):
        entry = dict(ch)
        seen: dict[str, dict] = {}
        for st in conn.execute(
            "SELECT state_code, state_label, wardrobe, injuries_and_wear, expression_anchor FROM character_states WHERE character_id = ? ORDER BY state_code",
            (ch["cid"],),
        ):
            seen.setdefault(st["state_code"], dict(st))
        entry["states"] = list(seen.values())
        cast.append(entry)
    conn.close()

    contract = resolve_blueprint_contract(total_scenes=50, project_style_code="#Style 01", db_blueprint=db_blueprint)
    ctx = {
        "title": base_treatment["title"],
        "genre_tone": "Cinematic thriller",
        "world_setting": "Offshore drilling platform over an abyssal trench",
        "style_name": "Hollywood Cinematic",
        "master_style_code": "#Style 01",
        "synopsis": base_treatment["logline"],
        "cast_characters": [
            {
                "name": c["name"], "role": c["role"],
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

    print("[revise] re-judging previous regeneration for revision instructions...", flush=True)
    first_judge = await evaluate_screenplay_independent(
        engine._call_llm, base_treatment, old_scenes, beats=None, contract=contract,
        cast_names=[c["name"] for c in cast],
    )
    print(f"[revise] previous judge: {first_judge.get('weighted_score_uncapped')} status={first_judge.get('status')}", flush=True)

    feedback_lines: list[str] = []
    for name, dim in (first_judge.get("dimensions") or {}).items():
        for weak in dim.get("weaknesses") or []:
            feedback_lines.append(f"- [{name}] weakness: {weak}")
        for revision in dim.get("revision_instructions") or []:
            feedback_lines.append(f"- [{name}] fix: {revision}")
    judge_feedback = "\n".join(feedback_lines)[:3500]
    print(f"[revise] feedback chars={len(judge_feedback)}", flush=True)

    print("[revise] generating treatment+beats on fast channel...", flush=True)
    treatment = await engine.generate_master_treatment(
        project_context=ctx, title=ctx["title"], total_scenes=50,
        premise=ctx["synopsis"], characters=ctx["cast_characters"], blueprint_contract=contract,
    )
    print(f"[revise] treatment source={treatment.get('beat_sheet_source')} diag={treatment.get('prompt_diagnostics')}", flush=True)

    revised_scenes: list[dict] = []
    summaries: dict[int, str] = {}
    act_reports: dict[str, dict] = {}
    for act_number in range(1, 5):
        print(f"[revise] generating act {act_number} on muse with judge feedback...", flush=True)
        result = await engine.generate_act_scenes(
            act_number=act_number, total_scenes=50, treatment=treatment,
            project_context=ctx, previous_act_summaries=summaries,
            characters=ctx["cast_characters"], blueprint_contract=contract,
            _qc_feedback=judge_feedback,
        )
        summaries[act_number] = result.get("act_summary") or ""
        revised_scenes.extend(result.get("scenes") or [])
        act_reports[str(act_number)] = {
            "scenes": result.get("scenes_count"),
            "blueprint_quality_score": (result.get("blueprint_quality") or {}).get("score"),
            "integrity_overall": (result.get("dramatic_integrity") or {}).get("overall_score"),
            "model_provenance": result.get("model_provenance"),
        }
        print(f"[revise] act {act_number}: {act_reports[str(act_number)]}", flush=True)

    beats = beats_from_payload(treatment) or None
    integrity = evaluate_dramatic_integrity(
        revised_scenes, treatment=treatment, beats=beats, cast_names=[c["name"] for c in cast]
    )
    print("[revise] re-judging revised screenplay...", flush=True)
    second_judge = await evaluate_screenplay_independent(
        engine._call_llm, treatment, revised_scenes, beats=beats, contract=contract,
        cast_names=[c["name"] for c in cast],
    )
    report = {
        "elapsed_seconds": round(time.time() - started, 1),
        "channels": {"treatment": "geminis", "act_scene": "muse", "judge": "oc/deepseek-v4.1-flash-free (default)"},
        "previous_judge_scores": {n: d.get("score") for n, d in (first_judge.get("dimensions") or {}).items()},
        "previous_weighted": first_judge.get("weighted_score_uncapped"),
        "judge_feedback_used": judge_feedback,
        "acts": act_reports,
        "scenes_generated": len(revised_scenes),
        "integrity_overall": integrity.get("overall_score"),
        "integrity_critical": integrity.get("critical_violations"),
        "evaluation_status": second_judge.get("status"),
        "dimensions": {n: d.get("score") for n, d in (second_judge.get("dimensions") or {}).items()},
        "weighted_score_uncapped": second_judge.get("weighted_score_uncapped"),
        "effective_score": second_judge.get("effective_score"),
        "completeness": second_judge.get("completeness"),
        "judge_summary": second_judge.get("summary"),
        "scenes": [
            {
                "scene_number": s.get("scene_number"), "slugline": s.get("slugline"),
                "narrative_goal": s.get("narrative_goal"), "dialogue": s.get("dialogue"),
                "speaking_character": s.get("speaking_character"),
            }
            for s in revised_scenes
        ],
    }
    out = Path("docs/screenwriter-recovery/benchmark-report-revised.json")
    out.write_text(json.dumps(report, indent=2, default=str), encoding="utf-8")
    print("=== REVISED ===")
    print(json.dumps({k: v for k, v in report.items() if k not in ("scenes", "judge_feedback_used")}, indent=2)[:3500])
    print(f"report written: {out}")
    return 0


if __name__ == "__main__":
    raise SystemExit(asyncio.run(main()))
