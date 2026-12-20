import json
import sqlite3

from backend.workers.flow_image_worker import _persist_anchor_status, refresh_live_reference_paths


def test_anchor_status_preserves_order_and_records_missing_stale_small_and_optimized(tmp_path):
    db = sqlite3.connect(":memory:")
    db.row_factory = sqlite3.Row
    db.execute("CREATE TABLE flow_image_jobs (id TEXT PRIMARY KEY, anchor_status_json TEXT)")
    db.execute("INSERT INTO flow_image_jobs (id) VALUES ('j')")
    status = _persist_anchor_status(db, "j", [
        {"ref": "/missing/bg.png", "reason": "missing"},
        {"ref": "/tmp/stale.png", "reason": "stale"},
        {"ref": "/tmp/tiny.png", "reason": "size_filtered"},
        {"ref": "/tmp/front.png", "optimized": "/cache/front.jpg"},
    ])
    assert status == {"status": "anchor_degraded", "references": [
        {"ref": "/missing/bg.png", "reason": "missing"},
        {"ref": "/tmp/stale.png", "reason": "stale"},
        {"ref": "/tmp/tiny.png", "reason": "size_filtered"},
        {"ref": "/tmp/front.png", "optimized": "/cache/front.jpg"},
    ]}
    assert json.loads(db.execute("SELECT anchor_status_json FROM flow_image_jobs WHERE id='j'").fetchone()[0]) == status


def test_refresh_character_anchor_reports_missing_stale_and_size_filtered_in_order(tmp_path, monkeypatch):
    from backend.workers import flow_image_worker as worker

    tiny = tmp_path / "tiny.png"
    tiny.write_bytes(b"x" * 2047)
    fresh = tmp_path / "fresh.png"
    fresh.write_bytes(b"x" * 2048)
    db = sqlite3.connect(":memory:")
    db.row_factory = sqlite3.Row
    db.execute("CREATE TABLE characters (id TEXT, closeup_image_url TEXT, front_image_url TEXT, sheet_metadata TEXT)")
    db.execute("CREATE TABLE flow_image_jobs (id TEXT PRIMARY KEY, anchor_status_json TEXT)")
    db.execute("INSERT INTO flow_image_jobs (id) VALUES ('j')")
    db.execute("INSERT INTO characters VALUES ('c', ?, ?, ?)", (str(tiny), str(fresh), json.dumps({"downstream_anchor_stale": True})))
    monkeypatch.setattr(worker, "resolve_url_to_local_path", lambda value: value)
    refs = refresh_live_reference_paths(db, {"id": "j", "character_id": "c"}, job_id="j")
    assert refs == []
    status = json.loads(db.execute("SELECT anchor_status_json FROM flow_image_jobs WHERE id='j'").fetchone()[0])
    assert [item["reason"] for item in status["references"]] == ["size_filtered", "stale"]
    assert [item["anchor"] for item in status["references"]] == ["closeup", "front"]
