"""Repair miskeyed modal gate signoffs (legacy off-by-one target_stage bug).

Historical modal approvals sent ``target_stage = viewing_stage + 1`` and
the old backend treated that value as the stage being signed off, so
signoffs were recorded under the wrong key (e.g. S04 signed while S03 is
missing) and the pipeline pointer could never advance past the genuinely
unsigned stage.

This script rekeys a signoff only when the evidence is unambiguous: a
gate_history APPROVE entry and the signoff under the recorded stage carry
the exact same timestamp (they were written by the same request), and no
APPROVE signoff exists for the previous stage.

Dry-run by default: prints a per-project summary and changes nothing.
Pass ``--apply`` to write repairs. Original gate_history entries are
never removed or altered; each repair appends a REPAIR_REKEY entry.

Usage:
    python -m backend.scripts.repair_gate_signoffs            # dry-run
    python -m backend.scripts.repair_gate_signoffs --apply    # write
"""

from __future__ import annotations

import argparse
import copy
import json
import sqlite3
import sys
from collections import defaultdict
from datetime import datetime, timezone
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

from backend.app.core.config import get_settings  # noqa: E402


def _is_approve_signoff(value) -> bool:
    return isinstance(value, dict) and value.get("action") == "APPROVE"


def find_candidates(conn: sqlite3.Connection) -> list[dict]:
    """Find suspected miskeyed signoffs across all projects."""
    candidates: list[dict] = []
    seen: set[tuple[str, str, str]] = set()
    rows = conn.execute(
        "SELECT id, title, operational_stage, settings FROM projects"
    ).fetchall()
    for row in rows:
        project_id, title, operational_stage, raw_settings = row[0], row[1], row[2], row[3]
        try:
            settings = json.loads(raw_settings or "{}")
        except (TypeError, ValueError):
            continue
        if not isinstance(settings, dict):
            continue
        signoffs = settings.get("gate_signoffs") or {}
        history = settings.get("gate_history") or []
        if not isinstance(signoffs, dict) or not isinstance(history, list):
            continue
        for entry in history:
            if not isinstance(entry, dict) or entry.get("action") != "APPROVE":
                continue
            stage_x = entry.get("stage")
            ts = entry.get("timestamp")
            if not isinstance(stage_x, int) or not (2 <= stage_x <= 16) or not ts:
                continue
            from_key = f"S{stage_x:02d}"
            to_key = f"S{stage_x - 1:02d}"
            dedupe_key = (str(project_id), from_key, str(ts))
            if dedupe_key in seen:
                continue
            signoff = signoffs.get(from_key)
            if not _is_approve_signoff(signoff):
                continue
            if signoff.get("timestamp") != ts:
                continue
            if _is_approve_signoff(signoffs.get(to_key)):
                continue
            seen.add(dedupe_key)
            candidates.append(
                {
                    "project_id": str(project_id),
                    "title": title,
                    "operational_stage": operational_stage,
                    "from_key": from_key,
                    "to_key": to_key,
                    "from_stage": stage_x,
                    "to_stage": stage_x - 1,
                    "timestamp": ts,
                }
            )
    return candidates


def apply_repairs(conn: sqlite3.Connection, candidates: list[dict]) -> dict[str, list[dict]]:
    """Rekey candidate signoffs in place. Returns per-project applied repairs."""
    by_project: dict[str, list[dict]] = defaultdict(list)
    for cand in candidates:
        by_project[cand["project_id"]].append(cand)

    now = datetime.now(timezone.utc).isoformat()
    summaries: dict[str, list[dict]] = {}
    for project_id, items in by_project.items():
        row = conn.execute(
            "SELECT settings FROM projects WHERE id = ?", (project_id,)
        ).fetchone()
        if row is None:
            continue
        try:
            settings = json.loads(row[0] or "{}")
        except (TypeError, ValueError):
            continue
        if not isinstance(settings, dict):
            continue
        signoffs = dict(settings.get("gate_signoffs") or {})
        history = list(settings.get("gate_history") or [])
        applied: list[dict] = []
        for cand in sorted(items, key=lambda c: c["from_stage"]):
            signoff = signoffs.get(cand["from_key"])
            if not _is_approve_signoff(signoff):
                continue
            if _is_approve_signoff(signoffs.get(cand["to_key"])):
                continue
            moved = copy.deepcopy(signoff)
            moved["stage"] = cand["to_stage"]
            signoffs[cand["to_key"]] = moved
            del signoffs[cand["from_key"]]
            history.append(
                {
                    "action": "REPAIR_REKEY",
                    "stage": cand["to_stage"],
                    "notes": (
                        f"Miskeyed signoff {cand['from_key']} rekeyed to {cand['to_key']} "
                        "(legacy modal target_stage off-by-one)"
                    ),
                    "timestamp": now,
                    "repair_from": {
                        "signoff_key": cand["from_key"],
                        "original_timestamp": cand["timestamp"],
                    },
                }
            )
            applied.append(cand)
        if applied:
            settings["gate_signoffs"] = signoffs
            settings["gate_history"] = history
            conn.execute(
                "UPDATE projects SET settings = ? WHERE id = ?",
                (json.dumps(settings), project_id),
            )
        summaries[project_id] = applied
    conn.commit()
    return summaries


def print_summary(candidates: list[dict], applied: dict[str, list[dict]] | None = None) -> None:
    by_project: dict[str, list[dict]] = defaultdict(list)
    for cand in candidates:
        by_project[cand["project_id"]].append(cand)
    if not by_project:
        print("No suspected miskeyed signoffs found.")
        return
    for project_id, items in by_project.items():
        first = items[0]
        moves = ", ".join(f"{c['from_key']} -> {c['to_key']}" for c in items)
        print(
            f"Project {first['title']!r} ({project_id}) operational_stage={first['operational_stage']}: "
            f"{len(items)} suspected miskey(s): {moves}"
        )
        if applied is not None:
            done = len(applied.get(project_id, []))
            print(f"  applied: {done}/{len(items)}")


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--apply",
        action="store_true",
        help="Write repairs (default is dry-run: print summary only)",
    )
    parser.add_argument("--db", default=None, help="Override SQLite database path")
    args = parser.parse_args(argv)

    db_path = args.db or str(get_settings().database_path)
    conn = sqlite3.connect(db_path)
    try:
        candidates = find_candidates(conn)
        if not args.apply:
            print_summary(candidates)
            print(
                f"DRY-RUN: {len(candidates)} suspected miskey(s) found. "
                "No changes written. Re-run with --apply to rekey."
            )
            return 0
        summaries = apply_repairs(conn, candidates)
        print_summary(candidates, applied=summaries)
        total_applied = sum(len(v) for v in summaries.values())
        print(f"APPLIED: {total_applied} signoff(s) rekeyed.")
        return 0
    finally:
        conn.close()


if __name__ == "__main__":
    raise SystemExit(main())
