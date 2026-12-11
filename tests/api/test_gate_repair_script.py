"""Tests for backend/scripts/repair_gate_signoffs.py (dry-run default, apply rekeys)."""

import importlib.util
import json
import sqlite3
from pathlib import Path

_SCRIPT_PATH = Path(__file__).resolve().parents[2] / "backend" / "scripts" / "repair_gate_signoffs.py"


def _load_module():
    spec = importlib.util.spec_from_file_location("repair_gate_signoffs", _SCRIPT_PATH)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _make_db(tmp_path: Path) -> str:
    db_path = tmp_path / "repair.db"
    conn = sqlite3.connect(db_path)
    conn.execute(
        "CREATE TABLE projects (id TEXT PRIMARY KEY, title TEXT, operational_stage INTEGER, settings TEXT)"
    )
    ts2 = "2026-12-01T10:00:00+00:00"
    ts4 = "2026-12-01T11:00:00+00:00"
    settings = {
        "gate_signoffs": {
            "S01": {"action": "APPROVE", "stage": 1, "notes": "ok", "timestamp": "2026-12-01T09:00:00+00:00"},
            "S02": {"action": "APPROVE", "stage": 2, "notes": "ok", "timestamp": ts2},
            "S04": {"action": "APPROVE", "stage": 4, "notes": "miskeyed", "timestamp": ts4},
        },
        "gate_history": [
            {"action": "APPROVE", "stage": 2, "notes": "modal approve viewing S01", "timestamp": ts2},
            {"action": "APPROVE", "stage": 4, "notes": "modal approve viewing S03", "timestamp": ts4},
        ],
    }
    conn.execute(
        "INSERT INTO projects (id, title, operational_stage, settings) VALUES (?, ?, ?, ?)",
        ("proj-1", "Air Mata Like", 3, json.dumps(settings)),
    )
    conn.commit()
    conn.close()
    return str(db_path)


def _read_settings(db_path: str) -> dict:
    conn = sqlite3.connect(db_path)
    try:
        row = conn.execute("SELECT settings FROM projects WHERE id = 'proj-1'").fetchone()
        return json.loads(row[0])
    finally:
        conn.close()


def test_repair_script_dry_run_reports_without_writing(tmp_path, capsys):
    module = _load_module()
    db_path = _make_db(tmp_path)

    assert module.main(["--db", db_path]) == 0
    out = capsys.readouterr().out
    assert "S04 -> S03" in out
    assert "DRY-RUN" in out

    settings = _read_settings(db_path)
    assert "S04" in settings["gate_signoffs"]
    assert "S03" not in settings["gate_signoffs"]
    assert len(settings["gate_history"]) == 2


def test_repair_script_apply_rekeys_and_preserves_history(tmp_path, capsys):
    module = _load_module()
    db_path = _make_db(tmp_path)

    assert module.main(["--db", db_path, "--apply"]) == 0
    out = capsys.readouterr().out
    assert "APPLIED: 1" in out
    assert "S04 -> S03" in out

    settings = _read_settings(db_path)
    signoffs = settings["gate_signoffs"]
    assert "S04" not in signoffs
    assert signoffs["S03"]["action"] == "APPROVE"
    assert signoffs["S03"]["stage"] == 3
    assert signoffs["S03"]["timestamp"] == "2026-12-01T11:00:00+00:00"

    history = settings["gate_history"]
    # Original entries preserved verbatim, plus one REPAIR_REKEY correction entry.
    assert history[0]["action"] == "APPROVE" and history[0]["stage"] == 2
    assert history[1]["action"] == "APPROVE" and history[1]["stage"] == 4
    assert history[2]["action"] == "REPAIR_REKEY"
    assert history[2]["stage"] == 3
    assert history[2]["repair_from"]["signoff_key"] == "S04"
