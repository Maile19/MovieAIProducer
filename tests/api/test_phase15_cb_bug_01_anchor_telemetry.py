"""Phase 15 CB-BUG-01 regression tests: >4 ref batched uploads & persistent runtime telemetry."""

from __future__ import annotations

import hashlib
import json
import sqlite3
from contextlib import contextmanager
from pathlib import Path

import pytest
from PIL import Image

from backend.workers import flow_image_worker as fiw


def _make_img(path: Path, color: tuple[int, int, int], size: tuple[int, int] = (512, 512)) -> Path:
    img = Image.new("RGB", size, color)
    px = img.load()
    for y in range(0, size[1], 4):
        for x in range(0, size[0], 4):
            px[x, y] = ((color[0] + x) % 256, (color[1] + y) % 256, (color[2] + x + y) % 256)
    img.save(path, format="JPEG", quality=92)
    assert path.stat().st_size >= 2048
    return path


def _create_job_db(db_path: Path, job_id: str, ref_paths: list[str], *, snapshot_anchor_status: str = "present") -> tuple[sqlite3.Connection, dict]:
    conn = sqlite3.connect(str(db_path))
    conn.row_factory = sqlite3.Row
    conn.execute(
        "CREATE TABLE flow_image_jobs ("
        "id TEXT PRIMARY KEY, project_id TEXT, scene_id TEXT, shot_id TEXT, character_id TEXT, "
        "prompt TEXT, aspect_ratio TEXT, reference_image_paths TEXT, ignore_existing_preview INTEGER DEFAULT 0, "
        "prompt_snapshot TEXT, prompt_snapshot_hash TEXT, final_prompt_sha256 TEXT, prompt_final_sha256 TEXT, "
        "negative_prompt TEXT, negative_prompt_snapshot TEXT, seed INTEGER, prompt_seed INTEGER, "
        "prompt_aspect_ratio TEXT, anchor_refs_json TEXT, anchor_status_json TEXT, runtime_anchor_status_json TEXT, "
        "compiler_version TEXT, prompt_compiler_version TEXT, "
        "retry_count INTEGER DEFAULT 0, max_retries INTEGER DEFAULT 4, failed_account_ids JSON DEFAULT '[]', "
        "assigned_account_id INTEGER, status TEXT DEFAULT 'processing', error_message TEXT)"
    )
    prompt = "INT. COMMAND ATRIUM - NIGHT Elowen Vance meets allies --seed: 444429"
    prompt_sha = hashlib.sha256(prompt.encode("utf-8")).hexdigest()
    snap = {
        "final_prompt": prompt,
        "final_prompt_sha256": prompt_sha,
        "negative_prompt": "",
        "seed": 444429,
        "aspect_ratio": "16:9",
        "anchor_refs": ref_paths,
        "anchor_status": snapshot_anchor_status,
        "compiler_version": "flow-image-v2",
    }
    snap_hash = hashlib.sha256(json.dumps(snap, sort_keys=True, separators=(",", ":")).encode("utf-8")).hexdigest()
    immutable_anchor_status = json.dumps({
        "status": snapshot_anchor_status,
        "references": [{"ref": p} for p in ref_paths],
    })
    conn.execute(
        "INSERT INTO flow_image_jobs (id, project_id, scene_id, shot_id, prompt, aspect_ratio, "
        "reference_image_paths, prompt_snapshot, prompt_snapshot_hash, final_prompt_sha256, "
        "prompt_final_sha256, negative_prompt, negative_prompt_snapshot, seed, prompt_seed, "
        "prompt_aspect_ratio, anchor_refs_json, anchor_status_json, compiler_version, prompt_compiler_version) "
        "VALUES (?, 'p1', 'sc1', 'sh1', ?, '16:9', ?, ?, ?, ?, ?, '', '', 444429, 444429, '16:9', ?, ?, 'flow-image-v2', 'flow-image-v2')",
        (job_id, prompt, json.dumps(ref_paths), json.dumps(snap), snap_hash, prompt_sha, prompt_sha, json.dumps(ref_paths), immutable_anchor_status),
    )
    conn.commit()
    return conn, {"snap_hash": snap_hash, "prompt_sha": prompt_sha, "immutable_anchor_status": immutable_anchor_status}


def _run_upload_stage(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    db_path: Path,
    job_id: str,
    ref_paths: list[str],
    *,
    fail_on_batch: int | None = None,
    missing_upload_controls_on_batch: int | None = None,
    batch_size: int = 4,
    snapshot_anchor_status: str = "present",
    existing_conn: sqlite3.Connection | None = None,
    account_id: int = 1,
) -> tuple[list[list[str]], dict, sqlite3.Row]:
    if existing_conn is None:
        conn, meta = _create_job_db(db_path, job_id, ref_paths, snapshot_anchor_status=snapshot_anchor_status)
        owns_conn = True
    else:
        conn = existing_conn
        row0 = conn.execute("SELECT prompt_snapshot_hash, final_prompt_sha256, anchor_status_json FROM flow_image_jobs WHERE id=?", (job_id,)).fetchone()
        meta = {"snap_hash": row0["prompt_snapshot_hash"], "prompt_sha": row0["final_prompt_sha256"], "immutable_anchor_status": row0["anchor_status_json"]}
        owns_conn = False

    monkeypatch.setattr(fiw, "DB_PATH", db_path)
    monkeypatch.setattr(fiw, "ANCHOR_CACHE_DIR", tmp_path / "anchor_cache", raising=False)
    monkeypatch.setenv("FLOW_ANCHOR_CACHE_DIR", str(tmp_path / "anchor_cache"))
    monkeypatch.setenv("FLOW_UPLOAD_BATCH_SIZE", str(batch_size))

    job = conn.execute("SELECT * FROM flow_image_jobs WHERE id=?", (job_id,)).fetchone()

    batches_sent: list[list[str]] = []
    call_counter = {"n": 0}
    dom_imgs: list[str] = []

    def _maybe_fail_batch():
        # Batch ordinal = successful sends + 1. Every strategy attempt within
        # the same batch shares this ordinal, so fail_on_batch=N fails the
        # whole batch N regardless of which strategy the worker tries first.
        ordinal = len(batches_sent) + 1
        if fail_on_batch is not None and ordinal == fail_on_batch:
            raise RuntimeError("FLOW_SIMULATED_BATCH_FAILURE")

    class _FakeFC:
        def set_files(self, paths):
            _maybe_fail_batch()
            batches_sent.append(list(paths))
            for idx in range(len(paths)):
                dom_imgs.append(f"blob:ref-{len(batches_sent)}-{idx}")

    class _FakeLocator:
        @property
        def first(self):
            return self

        def is_visible(self):
            return True

        def click(self, *a, **kw):
            return None

        def inner_text(self, *a, **kw):
            return ""

        def count(self):
            return 1

        def is_disabled(self):
            return False

        def set_input_files(self, paths):
            # Harness: file-input fallback shares the batch-ordinal failure
            # with the chooser strategies (see _maybe_fail_batch).
            _maybe_fail_batch()
            batches_sent.append(list(paths))
            for idx in range(len(paths)):
                dom_imgs.append(f"blob:input-{len(batches_sent)}-{idx}")

    @contextmanager
    def _fake_fc_ctx(timeout=8000):
        class _Info:
            value = _FakeFC()
        yield _Info()

    class _FakePage:
        url = "https://flow.google.com/project/demo"

        def goto(self, *a, **kw):
            return None

        def wait_for_timeout(self, *a, **kw):
            return None

        def evaluate(self, *a, **kw):
            # Harness sync (Strategi B): report DOM as the worker's
            # _read_upload_dom_state expects: chip_count mirrors dom_imgs so
            # panel one-by-one attach sees a real +1 delta per tile click.
            class _FakeElement:
                def __init__(self, src):
                    self.currentSrc = src
                    self.src = src
            chips = [_FakeElement(src) for src in dom_imgs]
            kw2 = {"document": object()}
            return {
                "chip_count": len(chips),
                "chip_srcs": [c.currentSrc for c in chips],
                "all_imgs": list(dom_imgs),
                "upload_disabled": False,
            }

        def locator(self, *a, **kw):
            return _FakeLocator()

        def expect_file_chooser(self, timeout=8000):
            return _fake_fc_ctx(timeout=timeout)

    monkeypatch.setattr(fiw, "dismiss_onboarding_dialogs", lambda page: None)
    monkeypatch.setattr(fiw, "_dismiss_cookie_bars", lambda page: None)

    def _find_loc(page, sels, timeout_ms=3000):
        joined = " ".join(str(s).lower() for s in (sels or []))
        if missing_upload_controls_on_batch is not None:
            # Next batch index is len(batches_sent) + 1
            if (len(batches_sent) + 1) == missing_upload_controls_on_batch:
                return None
        # CB-BUG-01 harness sync: worker now tries (1) add-menu trigger,
        # (2) direct Upload button, (3) file input. The fake must answer the
        # file-input lookup too, otherwise a successful menu upload that
        # needs DOM verification would fall through to "controls not found".
        if "add" in joined or "upload" in joined or "input[type" in joined:
            return _FakeLocator()
        return None

    monkeypatch.setattr(fiw, "find_matching_locator", _find_loc)
    try:
        fiw.execute_flow_generation(
            _FakePage(),
            {"entry_url": "https://flow.google.com/"},
            job,
            {"id": account_id, "label": f"Akun #{account_id}"},
            live_ref_paths=ref_paths,
        )
    except Exception:
        pass

    if owns_conn:
        conn.close()

    # Re-open fresh connection to prove DB persistence across reconnect/restart.
    ro = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True)
    ro.row_factory = sqlite3.Row
    after = ro.execute("SELECT * FROM flow_image_jobs WHERE id=?", (job_id,)).fetchone()
    ro.close()
    return batches_sent, meta, after


@pytest.mark.parametrize("ref_count,expected_batches", [
    (2, [2]),
    (4, [4]),
    (6, [4, 1, 1]),
    (8, [4, 1, 1, 1, 1]),
])
def test_batched_upload_all_references_persisted(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, ref_count: int, expected_batches: list[int]):
    refs = [str(_make_img(tmp_path / f"ref_{i}.jpg", (20 * i, 40, 120)).resolve()) for i in range(ref_count)]
    db_path = tmp_path / f"cb_{ref_count}.db"
    batches, meta, row = _run_upload_stage(monkeypatch, tmp_path, db_path, f"job-{ref_count}", refs)

    assert [len(b) for b in batches] == expected_batches
    flat_sent = [p for b in batches for p in b]
    assert len(flat_sent) == ref_count
    rt = json.loads(row["runtime_anchor_status_json"])
    assert rt["status"] == "present"
    assert rt["upload_status"] == "all_uploaded"
    assert rt["expected_count"] == ref_count
    assert rt["valid_count"] == ref_count
    assert rt["uploaded_count"] == ref_count
    assert rt["failed_count"] == 0
    assert rt["skipped_count"] == 0
    assert len(rt["batches"]) == len(expected_batches)
    assert all(r["uploaded"] is True and r["status"] == "uploaded" for r in rt["references"])
    assert [r["ref"] for r in rt["references"]] == refs
    # Immutable snapshot untouched
    assert row["prompt_snapshot_hash"] == meta["snap_hash"]
    assert row["final_prompt_sha256"] == meta["prompt_sha"]
    assert row["anchor_status_json"] == meta["immutable_anchor_status"]


def test_missing_and_corrupt_files_skipped_with_clear_reasons_and_immutable_snapshot_preserved(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    good = [_make_img(tmp_path / f"good_{i}.jpg", (50 * i, 100, 150)).resolve() for i in range(5)]
    missing = tmp_path / "does_not_exist.jpg"
    corrupt = tmp_path / "corrupt.jpg"
    corrupt.write_bytes(b"not-a-valid-jpeg" * 300)
    refs = [str(good[0]), str(missing), str(good[1]), str(corrupt), str(good[2]), str(good[3]), str(good[4])]

    db_path = tmp_path / "cb_missing_corrupt.db"
    batches, meta, row = _run_upload_stage(monkeypatch, tmp_path, db_path, "job-mc", refs)

    assert [len(b) for b in batches] == [4, 1]
    rt = json.loads(row["runtime_anchor_status_json"])
    assert rt["status"] == "anchor_degraded"
    assert rt["upload_status"] == "partial_upload"
    assert rt["expected_count"] == 7
    assert rt["valid_count"] == 5
    assert rt["uploaded_count"] == 5
    assert rt["failed_count"] == 0
    assert rt["skipped_count"] == 2
    by_ref = {r["ref"]: r for r in rt["references"]}
    assert by_ref[str(missing)]["status"] == "skipped"
    assert by_ref[str(missing)]["reason"] == "missing"
    assert by_ref[str(missing)]["uploaded"] is False
    assert by_ref[str(corrupt)]["status"] == "skipped"
    assert by_ref[str(corrupt)]["reason"] == "corrupt"
    assert by_ref[str(corrupt)]["uploaded"] is False
    # Immutable snapshot must NOT be overwritten even though runtime status is anchor_degraded
    assert row["anchor_status_json"] == meta["immutable_anchor_status"]
    assert json.loads(row["anchor_status_json"])["status"] == "present"


def test_partial_upload_failure_records_batch1_uploaded_and_batch2_failed(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    refs = [str(_make_img(tmp_path / f"pf_{i}.jpg", (30 * i, 60, 90)).resolve()) for i in range(6)]
    db_path = tmp_path / "cb_partial_fail.db"
    batches, meta, row = _run_upload_stage(monkeypatch, tmp_path, db_path, "job-pf", refs, fail_on_batch=2)

    assert [len(b) for b in batches] == [4]
    rt = json.loads(row["runtime_anchor_status_json"])
    assert rt["status"] == "anchor_degraded"
    assert rt["upload_status"] == "partial_upload"
    assert rt["expected_count"] == 6
    assert rt["uploaded_count"] == 4
    assert rt["failed_count"] == 2
    assert rt["skipped_count"] == 0
    for i in range(4):
        assert rt["references"][i]["status"] == "uploaded"
        assert rt["references"][i]["uploaded"] is True
    for i in range(4, 6):
        assert rt["references"][i]["status"] == "failed"
        assert rt["references"][i]["uploaded"] is False
        assert "FLOW_SIMULATED_BATCH_FAILURE" in rt["references"][i]["reason"]
    assert row["anchor_status_json"] == meta["immutable_anchor_status"]


def test_missing_upload_controls_never_claims_uploaded_from_local_file_existence(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    refs = [str(_make_img(tmp_path / f"nc_{i}.jpg", (40 * i, 80, 120)).resolve()) for i in range(2)]
    db_path = tmp_path / "cb_nocontrols.db"
    batches, meta, row = _run_upload_stage(
        monkeypatch, tmp_path, db_path, "job-nc", refs, missing_upload_controls_on_batch=1
    )
    assert batches == []
    rt = json.loads(row["runtime_anchor_status_json"])
    assert rt["status"] == "anchor_degraded"
    assert rt["upload_status"] == "upload_failed"
    assert rt["uploaded_count"] == 0
    assert rt["failed_count"] == 2
    assert all(r["uploaded"] is False and r["reason"] == "upload_controls_not_found" for r in rt["references"])
    assert row["anchor_status_json"] == meta["immutable_anchor_status"]


def test_retry_and_account_failover_updates_runtime_telemetry_without_mutating_snapshot(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    refs = [str(_make_img(tmp_path / f"rf_{i}.jpg", (25 * i, 90, 140)).resolve()) for i in range(6)]
    db_path = tmp_path / "cb_retry.db"
    conn, meta = _create_job_db(db_path, "job-retry", refs)

    # Attempt 1 on Account #1: batch 2 fails
    _, _, row1 = _run_upload_stage(
        monkeypatch, tmp_path, db_path, "job-retry", refs,
        fail_on_batch=2, existing_conn=conn, account_id=1,
    )
    rt1 = json.loads(row1["runtime_anchor_status_json"])
    assert rt1["upload_status"] == "partial_upload"
    assert rt1["uploaded_count"] == 4 and rt1["failed_count"] == 2

    # Simulate retry/failover to Account #2
    conn.execute("UPDATE flow_image_jobs SET retry_count = 1, assigned_account_id = 2, failed_account_ids = '[1]' WHERE id = 'job-retry'")
    conn.commit()

    # Attempt 2 on Account #2: all 6 upload cleanly
    batches2, _, row2 = _run_upload_stage(
        monkeypatch, tmp_path, db_path, "job-retry", refs,
        fail_on_batch=None, existing_conn=conn, account_id=2,
    )
    conn.close()
    assert [len(b) for b in batches2] == [4, 1, 1]
    rt2 = json.loads(row2["runtime_anchor_status_json"])
    assert rt2["status"] == "present"
    assert rt2["upload_status"] == "all_uploaded"
    assert rt2["uploaded_count"] == 6 and rt2["failed_count"] == 0
    assert row2["retry_count"] == 1
    assert row2["assigned_account_id"] == 2
    assert row2["anchor_status_json"] == meta["immutable_anchor_status"]
    assert row2["prompt_snapshot_hash"] == meta["snap_hash"]


def test_schema_migration_adds_column_idempotently(tmp_path: Path):
    db_path = tmp_path / "mig.db"
    conn = sqlite3.connect(str(db_path))
    conn.row_factory = sqlite3.Row
    conn.execute("CREATE TABLE flow_image_jobs (id TEXT PRIMARY KEY, anchor_status_json TEXT)")
    conn.execute("INSERT INTO flow_image_jobs VALUES ('j1', '{\"status\":\"present\"}')")
    conn.commit()
    fiw.ensure_worker_sqlite_schema(conn)
    fiw.ensure_worker_sqlite_schema(conn)  # idempotent second call
    cols = [r[1] for r in conn.execute("PRAGMA table_info(flow_image_jobs)")]
    assert "runtime_anchor_status_json" in cols
    assert conn.execute("SELECT anchor_status_json FROM flow_image_jobs WHERE id='j1'").fetchone()[0] == '{"status":"present"}'
    conn.close()


def test_character_sheet_refresh_does_not_truncate_refs_at_four(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    db = sqlite3.connect(":memory:")
    db.row_factory = sqlite3.Row
    f1 = tmp_path / "c1.jpg"
    f2 = tmp_path / "c2.jpg"
    f1.write_bytes(b"x" * 3000)
    f2.write_bytes(b"y" * 3000)
    db.execute("CREATE TABLE characters (id TEXT, closeup_image_url TEXT, front_image_url TEXT, sheet_metadata TEXT)")
    db.execute("CREATE TABLE flow_image_jobs (id TEXT PRIMARY KEY, anchor_status_json TEXT, runtime_anchor_status_json TEXT)")
    db.execute("INSERT INTO flow_image_jobs (id) VALUES ('jc')")
    db.execute("INSERT INTO characters VALUES ('c', ?, ?, '{}')", (str(f1), str(f2)))
    monkeypatch.setattr(fiw, "resolve_url_to_local_path", lambda v: v)
    refs = fiw.refresh_live_reference_paths(db, {"id": "jc", "character_id": "c"}, job_id="jc")
    assert refs == [str(f1), str(f2)]
    rt = json.loads(db.execute("SELECT runtime_anchor_status_json FROM flow_image_jobs WHERE id='jc'").fetchone()[0])
    assert rt["expected_count"] == 2
    db.close()
