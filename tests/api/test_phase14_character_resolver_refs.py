"""Phase 14 regression & integration tests for character resolution and reference integrity."""
from __future__ import annotations

from contextlib import contextmanager
import hashlib
import json
import sqlite3
from pathlib import Path

from PIL import Image
import pytest

from backend.app.domain.character_prompt_compiler import resolve_scene_cast
from backend.app.infrastructure.reference_paths import (
    build_cast_reference_paths_with_diagnostics,
    validate_reference_image_paths,
    validate_reference_image_paths_with_diagnostics,
)
from backend.app.services.scene_batch_orchestrator import (
    _load_lead_character_refs_sqlite,
    _select_lead_character_and_state,
    resolve_batch_target_reference_paths_sync,
)
from backend.workers import flow_image_worker as fiw


def _make_img(path: Path, size: tuple[int, int] = (256, 256), color=(40, 90, 140), fmt: str = "JPEG") -> Path:
    import os
    img = Image.frombytes("RGB", size, os.urandom(size[0] * size[1] * 3))
    img.save(path, format=fmt, quality=95)
    return path


def _char(cid: str, name: str, close: str | None = None, front: str | None = None, meta: dict | None = None) -> dict:
    return {
        "id": cid,
        "name": name,
        "base_prompt": f"{name} visual DNA",
        "closeup_image_url": close,
        "front_image_url": front,
        "sheet_metadata": meta or {},
    }


def _seed_sqlite_project(conn: sqlite3.Connection, tmp_path: Path) -> dict[str, Path]:
    conn.row_factory = sqlite3.Row
    conn.execute(
        "CREATE TABLE scenes (id TEXT PRIMARY KEY, project_id TEXT, act_number INTEGER, slugline TEXT, narrative_goal TEXT, scene_metadata TEXT)"
    )
    conn.execute(
        "CREATE TABLE shots (id TEXT PRIMARY KEY, scene_id TEXT, shot_number INTEGER, dialogue TEXT, fg_bg_layers TEXT, created_at TEXT)"
    )
    conn.execute(
        "CREATE TABLE characters (id TEXT PRIMARY KEY, project_id TEXT, name TEXT, base_prompt TEXT, "
        "closeup_image_url TEXT, front_image_url TEXT, dna_seed INTEGER, sheet_metadata TEXT, created_at TEXT)"
    )
    conn.execute(
        "CREATE TABLE character_states (id TEXT PRIMARY KEY, character_id TEXT, scene_id TEXT, state_code TEXT, "
        "wardrobe TEXT, injuries_and_wear TEXT, expression_anchor TEXT)"
    )
    bg = _make_img(tmp_path / "bg.jpg", color=(20, 20, 20))
    ignis_c = _make_img(tmp_path / "ignis_c.jpg", color=(255, 0, 0))
    ignis_f = _make_img(tmp_path / "ignis_f.jpg", color=(200, 0, 0))
    elowen_c = _make_img(tmp_path / "elowen_c.jpg", color=(0, 255, 0))
    elowen_f = _make_img(tmp_path / "elowen_f.jpg", color=(0, 200, 0))

    conn.execute(
        "INSERT INTO characters VALUES ('c-ignis', 'p1', 'ignis', 'fire spirit', ?, ?, 111, ?, '2026-01-01')",
        (str(ignis_c), str(ignis_f), json.dumps({"downstream_anchor_stale": True})),
    )
    conn.execute(
        "INSERT INTO characters VALUES ('c-elowen-1', 'p1', 'Elowen Vane-Sojourner', 'explorer', ?, ?, 222, '{}', '2026-01-02')",
        (str(tmp_path / "missing_elowen1_c.png"), str(tmp_path / "missing_elowen1_f.png")),
    )
    conn.execute(
        "INSERT INTO characters VALUES ('c-elowen-2', 'p1', 'Elowen Vance', 'analyst', ?, ?, 333, '{}', '2026-01-03')",
        (str(elowen_c), str(elowen_f)),
    )
    conn.execute(
        "INSERT INTO characters VALUES ('c-jora', 'p1', 'Jora the Scout', 'scout', ?, ?, 444, '{}', '2026-01-04')",
        (str(tmp_path / "missing_jora_c.png"), str(tmp_path / "missing_jora_f.png")),
    )
    conn.commit()
    return {
        "bg": bg,
        "ignis_c": ignis_c,
        "ignis_f": ignis_f,
        "elowen_c": elowen_c,
        "elowen_f": elowen_f,
    }


def test_single_character_first_name_and_full_name_matching():
    chars = [_char("1", "Ignis"), _char("2", "Raka Pratama")]
    # First-name match selects Raka, not first DB row Ignis.
    r_first = resolve_scene_cast(characters=chars, narrative_goal="Raka checks the map")
    assert [e["character"]["id"] for e in r_first["cast"]] == ["2"]
    assert r_first["fallback_first_char"] is False
    # Full-name match selects Raka.
    r_full = resolve_scene_cast(characters=chars, narrative_goal="Raka Pratama opens the door")
    assert [e["character"]["id"] for e in r_full["cast"]] == ["2"]
    assert r_full["fallback_first_char"] is False


def test_stopword_does_not_spuriously_match_jora_the_scout():
    chars = [_char("1", "Ignis"), _char("2", "Jora the Scout"), _char("3", "Elowen Vance")]
    res = resolve_scene_cast(
        characters=chars,
        narrative_goal="Elowen uncovers the genesis of the city broadcast",
    )
    assert [e["character"]["id"] for e in res["cast"]] == ["3"]


def test_shared_first_name_reports_ambiguity_instead_of_guessing():
    chars = [
        _char("1", "Ignis"),
        _char("2", "Elowen Vane-Sojourner"),
        _char("3", "Elowen Vance"),
    ]
    res = resolve_scene_cast(
        characters=chars,
        narrative_goal="Elowen uncovers the signal",
    )
    assert res["cast"] == []
    assert res["unmatched"] is True
    assert res["fallback_first_char"] is False
    assert len(res["ambiguous_characters"]) == 1
    amb = res["ambiguous_characters"][0]
    assert amb["token"] == "elowen"
    assert amb["reason"] == "ambiguous_first_name"
    assert {c["character_id"] for c in amb["candidates"]} == {"2", "3"}


def test_shared_first_name_disambiguated_by_dialogue_metadata_or_cast_bindings():
    chars = [
        _char("1", "Ignis"),
        _char("2", "Elowen Vane-Sojourner"),
        _char("3", "Elowen Vance"),
    ]
    # Full-name mixed-case slash-separated dialogue disambiguates cleanly.
    res_dlg = resolve_scene_cast(
        characters=chars,
        narrative_goal="Elowen uncovers the signal",
        dialogues=["Elowen Vance: Override. / High-Inquisitor Vaelin: Locked."],
    )
    assert [e["character"]["id"] for e in res_dlg["cast"]] == ["3"]
    assert res_dlg["ambiguous_characters"] == []

    # Explicit cast_bindings win and secondary evidence orders speaking character first.
    res_bind = resolve_scene_cast(
        characters=chars,
        narrative_goal="Elowen uncovers the signal",
        dialogues=["Elowen Vance: Override."],
        shot_layers={"cast_bindings": [{"character_id": "2"}, {"character_id": "3"}]},
    )
    assert [e["character"]["id"] for e in res_bind["cast"]] == ["3", "2"]
    assert res_bind["cast"][0]["match_source"] == "shot_cast_hint"


def test_character_not_found_never_picks_first_db_row():
    chars = [_char("1", "Ignis"), _char("2", "Elowen Vance")]
    res = resolve_scene_cast(
        characters=chars,
        narrative_goal="A mysterious key glows on the desk",
        slugline="INT. DESK - NIGHT",
    )
    assert res["cast"] == []
    assert res["unmatched"] is True
    assert res["fallback_first_char"] is False

    lead_char, lead_state = _select_lead_character_and_state(
        chars, {}, "A mysterious key glows on the desk", 1
    )
    assert lead_char is None and lead_state is None


def test_missing_and_corrupt_reference_images_rejected_with_diagnostics(tmp_path: Path):
    good = _make_img(tmp_path / "good.jpg")
    corrupt = tmp_path / "corrupt.jpg"
    corrupt.write_bytes(b"NOT_A_REAL_IMAGE_PAYLOAD" * 200)
    empty = tmp_path / "empty.jpg"
    empty.write_bytes(b"")
    missing = tmp_path / "does_not_exist.jpg"

    valid, diags = validate_reference_image_paths_with_diagnostics(
        background_path=str(good),
        char_face_path=str(corrupt),
        char_front_path=str(empty),
        additional_paths=[str(missing)],
    )
    assert valid == [str(good.resolve())]
    reasons = {Path(d["ref"]).name: d.get("reason") for d in diags}
    assert reasons["good.jpg"] is None
    assert reasons["corrupt.jpg"] == "corrupt"
    assert reasons["empty.jpg"] == "size_filtered"
    assert reasons["does_not_exist.jpg"] == "missing"
    assert validate_reference_image_paths(str(corrupt), str(empty), str(missing)) == []


def test_multi_character_refs_and_sqlite_resolver_never_select_ignis(tmp_path: Path):
    conn = sqlite3.connect(":memory:")
    files = _seed_sqlite_project(conn, tmp_path)
    conn.execute(
        "INSERT INTO scenes VALUES ('sc1', 'p1', 1, 'INT. TERMINAL - NIGHT', 'Elowen uncovers the genesis of the broadcast', ?)",
        (json.dumps({"speaking_character": "Elowen Vance"}),),
    )
    conn.execute(
        "INSERT INTO shots VALUES ('sh1', 'sc1', 1, 'Elowen Vance: Override.', ?, '2026-01-01')",
        (json.dumps({
            "preview_url": str(files["bg"]),
            "cast_bindings": [{"character_id": "c-elowen-1"}, {"character_id": "c-elowen-2"}],
        }),),
    )
    conn.commit()
    sc = conn.execute("SELECT * FROM scenes WHERE id = 'sc1'").fetchone()
    sh = conn.execute("SELECT * FROM shots WHERE id = 'sh1'").fetchone()

    diag: dict = {}
    refs = resolve_batch_target_reference_paths_sync(
        conn, scene_row=sc, shot_row=sh, primary_shot_row=sh,
        ignore_existing_preview=False, is_primary_or_first_shot=True, out_diagnostics=diag,
    )
    assert diag["resolved_character_ids"][0] == "c-elowen-2"
    assert "c-ignis" not in diag["resolved_character_ids"]
    assert refs == [str(files["bg"].resolve()), str(files["elowen_c"].resolve()), str(files["elowen_f"].resolve())]
    assert str(files["ignis_c"].resolve()) not in refs
    assert str(files["ignis_f"].resolve()) not in refs
    # Backwards-compat helper honors dialogue/scene_metadata/cast_bindings too.
    lead_face, lead_front = _load_lead_character_refs_sqlite(
        conn,
        project_id="p1",
        narrative_goal="Elowen uncovers the genesis of the broadcast",
        act_number=1,
        dialogues=["Elowen Vance: Override."],
        shot_layers={"cast_bindings": [{"character_id": "c-elowen-1"}, {"character_id": "c-elowen-2"}]},
        scene_id="sc1",
        scene_metadata={"speaking_character": "Elowen Vance"},
    )
    assert (lead_face, lead_front) == (str(files["elowen_c"]), str(files["elowen_f"]))
    conn.close()


def test_integration_worker_uploads_exact_selected_refs_and_persists_anchor_status(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    """Integration test: resolved Elowen + BG refs actually reach file_chooser.set_files and anchor_status_json."""
    db_path = tmp_path / "phase14_int.db"
    conn = sqlite3.connect(str(db_path))
    files = _seed_sqlite_project(conn, tmp_path)
    conn.execute(
        "CREATE TABLE flow_image_jobs ("
        "id TEXT PRIMARY KEY, project_id TEXT, scene_id TEXT, shot_id TEXT, character_id TEXT, "
        "prompt TEXT, aspect_ratio TEXT, reference_image_paths TEXT, ignore_existing_preview INTEGER DEFAULT 0, "
        "prompt_snapshot TEXT, prompt_snapshot_hash TEXT, final_prompt_sha256 TEXT, prompt_final_sha256 TEXT, "
        "negative_prompt TEXT, negative_prompt_snapshot TEXT, seed INTEGER, prompt_seed INTEGER, "
        "prompt_aspect_ratio TEXT, anchor_refs_json TEXT, anchor_status_json TEXT, runtime_anchor_status_json TEXT, "
        "compiler_version TEXT, prompt_compiler_version TEXT)"
    )
    conn.execute(
        "INSERT INTO scenes VALUES ('sc1', 'p1', 1, 'INT. TERMINAL - NIGHT', 'Elowen uncovers the broadcast', ?)",
        (json.dumps({"speaking_character": "Elowen Vance"}),),
    )
    conn.execute(
        "INSERT INTO shots VALUES ('sh1', 'sc1', 1, 'Elowen Vance: Override.', ?, '2026-01-01')",
        (json.dumps({
            "preview_url": str(files["bg"]),
            "cast_bindings": [{"character_id": "c-elowen-2"}],
        }),),
    )
    prompt = "INT. TERMINAL - NIGHT Elowen Vance overrides the terminal --seed: 333"
    expected_refs = [str(files["bg"].resolve()), str(files["elowen_c"].resolve()), str(files["elowen_f"].resolve())]
    snap = {
        "final_prompt": prompt,
        "final_prompt_sha256": hashlib.sha256(prompt.encode("utf-8")).hexdigest(),
        "negative_prompt": "",
        "seed": 333,
        "aspect_ratio": "16:9",
        "anchor_refs": expected_refs,
        "anchor_status": "present",
        "compiler_version": "flow-image-v2",
    }
    snap_hash = hashlib.sha256(json.dumps(snap, sort_keys=True, separators=(",", ":")).encode("utf-8")).hexdigest()
    conn.execute(
        "INSERT INTO flow_image_jobs (id, project_id, scene_id, shot_id, prompt, aspect_ratio, reference_image_paths, "
        "ignore_existing_preview, prompt_snapshot, prompt_snapshot_hash, final_prompt_sha256, prompt_final_sha256, "
        "negative_prompt, negative_prompt_snapshot, seed, prompt_seed, prompt_aspect_ratio, anchor_refs_json, "
        "anchor_status_json, compiler_version, prompt_compiler_version) "
        "VALUES ('job-int', 'p1', 'sc1', 'sh1', ?, '16:9', ?, 0, ?, ?, ?, ?, '', '', 333, 333, '16:9', ?, 'present', 'flow-image-v2', 'flow-image-v2')",
        (prompt, json.dumps(expected_refs), json.dumps(snap), snap_hash, snap["final_prompt_sha256"], snap["final_prompt_sha256"], json.dumps(expected_refs)),
    )
    conn.commit()

    monkeypatch.setattr(fiw, "DB_PATH", db_path)
    monkeypatch.setattr(fiw, "ANCHOR_CACHE_DIR", tmp_path / "anchor_cache", raising=False)
    monkeypatch.setenv("FLOW_ANCHOR_CACHE_DIR", str(tmp_path / "anchor_cache"))

    job = conn.execute("SELECT * FROM flow_image_jobs WHERE id = 'job-int'").fetchone()
    live_refs = fiw.refresh_live_reference_paths(conn, job, job_id="job-int")
    fiw._persist_refreshed_reference_paths(conn, "job-int", live_refs)
    conn.commit()
    assert live_refs == expected_refs

    uploaded_files: list[str] = []
    dom_imgs: list[str] = []

    class _FakeFC:
        def set_files(self, paths):
            uploaded_files.extend(paths)
            dom_imgs.extend(f"blob:int-{len(dom_imgs) + idx}" for idx in range(len(paths)))

    class _FakeLocator:
        def __init__(self, text=""):
            self._text = text
        def click(self, *a, **kw):
            return None
        def inner_text(self, *a, **kw):
            return self._text
        def count(self):
            return 1
        def is_disabled(self):
            return False
        def set_input_files(self, paths):
            uploaded_files.extend(paths)
            dom_imgs.extend(f"blob:int-input-{len(dom_imgs) + idx}" for idx in range(len(paths)))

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
            return list(dom_imgs)
        def locator(self, *a, **kw):
            return _FakeLocator("")
        def expect_file_chooser(self, timeout=8000):
            return _fake_fc_ctx(timeout=timeout)

    monkeypatch.setattr(fiw, "dismiss_onboarding_dialogs", lambda page: None)
    monkeypatch.setattr(fiw, "_dismiss_cookie_bars", lambda page: None)
    monkeypatch.setattr(fiw, "find_matching_locator", lambda page, sels, timeout_ms=3000: (
        _FakeLocator() if any("add" in str(s).lower() or "upload" in str(s).lower() or "input[type" in str(s).lower() for s in (sels or [])) else None
    ))
    monkeypatch.setattr(fiw, "wait_for_rendered_image", lambda *a, **kw: None, raising=False)
    # Stop right after upload stage so this test asserts exact upload payloads without live network.
    def _stop_after_upload(*a, **kw):
        raise RuntimeError("UPLOAD_STAGE_REACHED")
    monkeypatch.setattr(fiw, "fill_prompt_and_submit", _stop_after_upload, raising=False)

    try:
        fiw.execute_flow_generation(
            _FakePage(), {"entry_url": "https://flow.google.com/"}, job,
            {"id": 1, "label": "Test"}, live_ref_paths=live_refs,
        )
    except Exception:
        pass

    assert len(uploaded_files) == 3, f"Expected 3 uploaded anchors (bg + Elowen closeup + Elowen front), got: {uploaded_files}"
    for up in uploaded_files:
        assert Path(up).is_file()
        with Image.open(up) as im:
            im.verify()

    status_row = conn.execute("SELECT anchor_status_json, runtime_anchor_status_json FROM flow_image_jobs WHERE id = 'job-int'").fetchone()
    runtime_status = json.loads(status_row["runtime_anchor_status_json"])
    assert runtime_status["status"] == "present"
    assert [r["ref"] for r in runtime_status["references"]] == expected_refs
    assert all(r.get("uploaded") is True for r in runtime_status["references"])
    # Immutable snapshot field anchor_status_json stays exactly as written at
    # job creation. This fixture seeds the raw status string 'present'; the
    # worker must NOT rewrite it into a runtime object (CB-BUG-01). The
    # compiler-written form in live DBs is the JSON string '"present"';
    # either way the invariant is byte-identical preservation.
    assert status_row["anchor_status_json"] == "present"
    conn.close()
