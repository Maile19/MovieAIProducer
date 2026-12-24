"""Phase 8 regression tests: 12-check certification reconciliation, subset vs
full-movie export certification tiers, character-specific ElevenLabs voice
routing, screenplay beat-payload honesty, and perceptual QC inference readiness.
"""

from __future__ import annotations

import asyncio
from datetime import datetime, timezone
import json
from pathlib import Path
import sqlite3
import subprocess
import uuid
from unittest.mock import AsyncMock, MagicMock, patch

from fastapi.testclient import TestClient
from mutagen.mp3 import MP3
import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import Session

from backend.app.core.config import Settings
from backend.app.domain.dramatic_integrity import evaluate_screenplay_completeness
from backend.app.infrastructure.database.models.character import CharacterModel
from backend.app.infrastructure.database.models.story import SceneModel
from backend.app.services import elevenlabs_service as el
from backend.app.services import qc_inference as qi
from backend.app.services import video_orchestrator as vo


def _make_tiny_mp4(path: Path, duration: float = 0.5) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    subprocess.run(
        [
            "ffmpeg", "-y", "-loglevel", "error",
            "-f", "lavfi", "-i", f"color=c=black:s=160x120:d={duration}",
            "-c:v", "libx264", "-pix_fmt", "yuv420p", str(path),
        ],
        check=True,
    )


def _setup_export_dbs(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    main_db = tmp_path / "main.db"
    video_db = tmp_path / "video.db"
    export_root = tmp_path / "exports"
    export_root.mkdir(parents=True, exist_ok=True)

    mconn = sqlite3.connect(main_db)
    mconn.execute("CREATE TABLE scenes (id TEXT PRIMARY KEY, project_id TEXT, scene_number INTEGER)")
    mconn.execute("CREATE TABLE qc_reports (id TEXT PRIMARY KEY, scene_id TEXT, status TEXT, metrics_json TEXT, created_at TEXT)")
    mconn.commit()
    mconn.close()

    vconn = sqlite3.connect(video_db)
    vconn.execute(
        """CREATE TABLE scene_video_jobs (
            id INTEGER PRIMARY KEY AUTOINCREMENT, project_id TEXT, scene_id TEXT, engine TEXT,
            provider_key TEXT, status TEXT, progress REAL, config_json TEXT, compiled_prompt TEXT,
            audio_path TEXT, video_path TEXT, cloud_job_id TEXT, error_message TEXT,
            created_at TEXT, updated_at TEXT
        )"""
    )
    vconn.execute(
        """CREATE TABLE full_movie_exports (
            export_id TEXT PRIMARY KEY, project_id TEXT, status TEXT, progress REAL,
            scene_count INTEGER, video_path TEXT, error_message TEXT,
            created_at TEXT, updated_at TEXT
        )"""
    )
    vconn.commit()
    vconn.close()

    monkeypatch.setattr(vo, "MAIN_DB_PATH", str(main_db))
    monkeypatch.setattr(vo, "DB_PATH", str(video_db))
    monkeypatch.setattr(vo, "EXPORT_OUTPUT_ROOT", str(export_root))
    return main_db, video_db, export_root


def test_phase8_1_certification_gate_accounts_for_all_12_checks(
    client: TestClient,
    auth_headers: dict[str, str],
):
    proj_resp = client.post(
        "/api/v1/projects",
        json={"title": f"P8Cert12 {uuid.uuid4().hex[:6]}", "aspect_ratio": "16:9", "target_style_code": "#Style 01"},
        headers=auth_headers,
    )
    assert proj_resp.status_code == 201
    pid = proj_resp.json()["data"]["id"]

    resp = client.get(f"/api/v1/projects/{pid}/certification-status", headers=auth_headers)
    assert resp.status_code == 200
    data = resp.json()["data"]
    expected_keys = {
        "screenplay_completeness",
        "scene_completeness",
        "character_roster_integrity",
        "character_visual_state_coverage",
        "extras_completeness",
        "environment_and_props_integrity",
        "shot_video_asset_integrity",
        "dialogue_audio_readiness",
        "provider_readiness",
        "qc_calibration_and_pass",
        "final_video_export_integrity",
        "final_package_integrity",
    }
    assert set(data["checks"].keys()) == expected_keys
    summary = data["summary"]
    assert summary["total_checks"] == 12
    assert summary["checks_accounted"] == 12
    assert summary["passed_checks"] + summary["blocking_checks"] == 12
    assert len(data["blocking_reasons"]) == summary["blocking_checks"]
    assert data["certified"] is False
    assert data["export_certification_tier"] == "NONE"


def test_phase8_2_subset_vs_full_movie_export_and_order_guards(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
):
    main_db, video_db, _ = _setup_export_dbs(tmp_path, monkeypatch)
    pid = "proj-p8"
    other_sid = "scene-other"
    scene_ids = [f"sc-{i:02d}" for i in range(1, 51)]
    clip = tmp_path / "tiny.mp4"
    _make_tiny_mp4(clip, 0.5)

    mconn = sqlite3.connect(main_db)
    vconn = sqlite3.connect(video_db)
    for idx, sid in enumerate(scene_ids, start=1):
        mconn.execute("INSERT INTO scenes VALUES (?, ?, ?)", (sid, pid, idx))
        mconn.execute(
            "INSERT INTO qc_reports VALUES (?, ?, 'PASS', ?, '2026-12-22T00:00:00Z')",
            (f"q-{idx}", sid, json.dumps({"calibration_status": "CALIBRATED"})),
        )
        vconn.execute(
            "INSERT INTO scene_video_jobs (project_id, scene_id, status, video_path) VALUES (?, ?, 'completed', ?)",
            (pid, sid, str(clip)),
        )
    mconn.execute("INSERT INTO scenes VALUES (?, 'other-proj', 1)", (other_sid,))
    mconn.commit()
    mconn.close()
    vconn.commit()
    vconn.close()

    # Duplicate scene rejected
    with pytest.raises(vo.VideoPipelineError) as exc_dup:
        vo.start_full_movie_export(pid, subset_scene_ids=[scene_ids[0], scene_ids[0]])
    assert exc_dup.value.status_code == 422

    # Wrong scene order rejected
    with pytest.raises(vo.VideoPipelineError) as exc_ord:
        vo.start_full_movie_export(pid, subset_scene_ids=[scene_ids[1], scene_ids[0]])
    assert exc_ord.value.status_code == 422

    # Cross-project scene rejected
    with pytest.raises(vo.VideoPipelineError) as exc_cross:
        vo.start_full_movie_export(pid, subset_scene_ids=[scene_ids[0], other_sid])
    assert exc_cross.value.status_code == 422

    # 4-scene subset export from 50-scene project -> SUBSET_VALIDATED, NOT certified!
    subset = scene_ids[:4]
    sub_res = vo.start_full_movie_export(pid, subset_scene_ids=subset)
    assert sub_res["status"] == "subset_validated"
    assert sub_res["certified"] is False
    assert sub_res["export_scope"] == "SUBSET"
    assert sub_res["certification_tier"] == "SUBSET_VALIDATED"
    assert sub_res["scene_count"] == 4
    assert sub_res["expected_scene_count"] == 50
    assert sub_res["scene_ids"] == subset

    sub_status = vo.get_export_status(pid, sub_res["export_id"])
    assert sub_status["export_scope"] == "SUBSET"
    assert sub_status["certification_tier"] == "SUBSET_VALIDATED"
    assert sub_status["scene_ids"] == subset

    # Complete 50-scene export -> FULL_MOVIE_VALIDATED
    full_res = vo.start_full_movie_export(pid)
    assert full_res["status"] == "completed"
    assert full_res["export_scope"] == "FULL_MOVIE"
    assert full_res["certification_tier"] == "FULL_MOVIE_VALIDATED"
    assert full_res["scene_count"] == 50


def test_phase8_3_character_specific_elevenlabs_voice_routing():
    char_a = {"name": "Elena", "sheet_metadata": {"voice_id": "voice_Elena_01"}}
    char_b = {"name": "Marcus", "sheet_metadata": {"elevenlabs_voice_id": "voice_Marcus_02"}}
    char_bad = {"name": "Corrupt", "sheet_metadata": {"voice_id": "../../etc/passwd"}}

    assert el.resolve_elevenlabs_voice_id(character=char_a) == ("voice_Elena_01", "character")
    assert el.resolve_elevenlabs_voice_id(character=char_b) == ("voice_Marcus_02", "character")
    # Priority: explicit > character > project_default > provider_default > legacy_default
    assert el.resolve_elevenlabs_voice_id(voice_id="explicit_99", character=char_a) == ("explicit_99", "explicit")
    assert el.resolve_elevenlabs_voice_id(project_default_voice_id="proj_def_1") == ("proj_def_1", "project_default")
    assert el.resolve_elevenlabs_voice_id(extra_config={"default_voice_id": "prov_def_2"}) == ("prov_def_2", "provider_default")
    assert el.resolve_elevenlabs_voice_id(character=char_bad) == (el.DEFAULT_VOICE_ID, "legacy_default")
    assert el.resolve_elevenlabs_voice_id() == (el.DEFAULT_VOICE_ID, "legacy_default")

    # Backward-compatible generate_elevenlabs_audio call routes distinct voices without live network
    captured_urls: list[str] = []
    fake_resp = MagicMock(status_code=200, content=b"ID3-fake")
    fake_resp.raise_for_status = MagicMock()

    async def _fake_post(url, **kwargs):
        captured_urls.append(url)
        return fake_resp

    fake_client = MagicMock()
    fake_client.post = AsyncMock(side_effect=_fake_post)
    fake_ctx = MagicMock()
    fake_ctx.__aenter__ = AsyncMock(return_value=fake_client)
    fake_ctx.__aexit__ = AsyncMock(return_value=None)

    with patch.object(el, "get_provider_credential", return_value={"api_key": "sk_test", "extra_config_json": "{}"}):
        with patch.object(el.httpx, "AsyncClient", return_value=fake_ctx):
            with patch.object(el, "extract_audio_metadata", return_value={"duration_seconds": 1.2}):
                asyncio.run(el.generate_elevenlabs_audio("Hi", "p_test", 1, character=char_a))
                asyncio.run(el.generate_elevenlabs_audio("Hello", "p_test", 2, character=char_b))
                asyncio.run(el.generate_elevenlabs_audio("Legacy", "p_test", 3))

    assert captured_urls[0].endswith("/text-to-speech/voice_Elena_01")
    assert captured_urls[1].endswith("/text-to-speech/voice_Marcus_02")
    assert captured_urls[2].endswith(f"/text-to-speech/{el.DEFAULT_VOICE_ID}")


def test_phase8_5_screenplay_completeness_empty_vs_present_beats():
    treatment_empty = {"total_scenes": 2, "structure_type": "4_act", "acts": [], "plant_and_payoff_map": []}
    scenes = [
        {"scene_number": 1, "act_number": 1, "slugline": "INT. A - NIGHT", "narrative_goal": "Elena enters the vault."},
        {"scene_number": 2, "act_number": 1, "slugline": "EXT. B - DAWN", "narrative_goal": "Elena leaves with the key."},
    ]
    res_empty = evaluate_screenplay_completeness(treatment_empty, scenes, beats=None, cast_names=["Elena"])
    assert res_empty["status"] != "COMPLETE"


def test_phase8_6_perceptual_qc_inference_readiness(client: TestClient, auth_headers: dict[str, str]):
    resp = client.get("/api/v1/qc/inference-readiness", headers=auth_headers)
    assert resp.status_code == 200
    data = resp.json()["data"]
    assert set(data["engines"].keys()) == {"insightface", "clip", "laion_aesthetic", "optical_flow"}
    assert data["all_ready"] is False

    # Fail-closed inference runner never fabricates scores
    out = qi.run_perceptual_inference(qi.PerceptualInferenceRequest(engine="insightface", media_path="/nonexistent.png"))
    assert out.status == "UNAVAILABLE"
    assert out.score is None
    assert out.certification_eligible is False
    assert out.calibration_status == "UNCALIBRATED"


def test_phase8_1b_cert_gate_rejects_missing_manifest_cross_project_and_db_error(
    client: TestClient,
    auth_headers: dict[str, str],
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
):
    from sqlalchemy.ext.asyncio import AsyncSession
    from backend.app.infrastructure.database.engine import create_database_engine
    from backend.app.services import certification_gate as cg

    main_db, video_db, export_root = _setup_export_dbs(tmp_path, monkeypatch)
    # Create project via API so we have a real SQLAlchemy project row & scenes
    proj_resp = client.post(
        "/api/v1/projects",
        json={
            "title": f"P8Manifest {uuid.uuid4().hex[:6]}",
            "aspect_ratio": "16:9",
            "target_style_code": "#Style 01",
            "settings": {"treatment": {"total_scenes": 2, "acts": [{"act_number": 1, "start_scene": 1, "end_scene": 2}]}},
        },
        headers=auth_headers,
    )
    assert proj_resp.status_code == 201
    pid = proj_resp.json()["data"]["id"]

    exp_mp4 = export_root / "final.mp4"
    _make_tiny_mp4(exp_mp4, 1.0)

    # Case A: Completed export WITHOUT manifest sidecar -> must NOT pass
    vconn = sqlite3.connect(video_db)
    vconn.execute(
        "INSERT INTO full_movie_exports VALUES ('e1', ?, 'completed', 100.0, 2, ?, NULL, '2026-12-22T00:00:00Z', '2026-12-22T00:00:00Z')",
        (pid, str(exp_mp4)),
    )
    vconn.commit()
    vconn.close()

    r1 = client.get(f"/api/v1/projects/{pid}/certification-status", headers=auth_headers).json()["data"]
    assert r1["checks"]["final_video_export_integrity"]["passed"] is False
    assert "manifest sidecar missing" in r1["checks"]["final_video_export_integrity"]["reason"]
    assert r1["export_certification_tier"] == "NONE"

    # Case B: Cross-project manifest -> must NOT pass
    Path(f"{exp_mp4}.manifest.json").write_text(
        json.dumps({"project_id": "other-project", "export_scope": "FULL_MOVIE", "scene_ids": ["a", "b"]}),
        encoding="utf-8",
    )
    r2 = client.get(f"/api/v1/projects/{pid}/certification-status", headers=auth_headers).json()["data"]
    assert r2["checks"]["final_video_export_integrity"]["passed"] is False
    assert "cross-project" in r2["checks"]["final_video_export_integrity"]["reason"]

    # Case C: Subset export cannot certify a 50-scene film
    Path(f"{exp_mp4}.manifest.json").write_text(
        json.dumps({"project_id": pid, "export_scope": "SUBSET", "scene_ids": ["a"]}),
        encoding="utf-8",
    )
    vconn = sqlite3.connect(video_db)
    vconn.execute("UPDATE full_movie_exports SET status='subset_validated', scene_count=1 WHERE export_id='e1'")
    vconn.commit()
    vconn.close()
    r3 = client.get(f"/api/v1/projects/{pid}/certification-status", headers=auth_headers).json()["data"]
    assert r3["checks"]["final_video_export_integrity"]["passed"] is False
    assert r3["export_certification_tier"] == "SUBSET_VALIDATED"
    assert r3["certified"] is False

    # Case D: SQLite exception in video DB -> fail closed, never PASS
    class _BrokenConn:
        def execute(self, *a, **kw):
            raise sqlite3.OperationalError("simulated db failure")
        def close(self):
            pass

    monkeypatch.setattr(cg, "_connect_video_db", lambda: _BrokenConn())
    r4 = client.get(f"/api/v1/projects/{pid}/certification-status", headers=auth_headers).json()["data"]
    assert r4["checks"]["shot_video_asset_integrity"]["passed"] is False
    assert r4["checks"]["final_video_export_integrity"]["passed"] is False
    assert r4["summary"]["total_checks"] == 12
    assert r4["summary"]["checks_accounted"] == 12


def test_phase8_2b_subset_empty_and_missing_scene_rejected_and_full_certified_distinction(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
):
    main_db, video_db, _ = _setup_export_dbs(tmp_path, monkeypatch)
    pid = "proj-p8b"
    scene_ids = [f"sc-{i:02d}" for i in range(1, 51)]
    clip = tmp_path / "tiny.mp4"
    _make_tiny_mp4(clip, 0.5)

    mconn = sqlite3.connect(main_db)
    vconn = sqlite3.connect(video_db)
    for idx, sid in enumerate(scene_ids, start=1):
        mconn.execute("INSERT INTO scenes VALUES (?, ?, ?)", (sid, pid, idx))
        mconn.execute(
            "INSERT INTO qc_reports VALUES (?, ?, 'PASS', ?, '2026-12-22T00:00:00Z')",
            (f"q-{idx}", sid, json.dumps({"calibration_status": "CALIBRATED"})),
        )
        if idx <= 49:  # scene 50 intentionally missing!
            vconn.execute(
                "INSERT INTO scene_video_jobs (project_id, scene_id, status, video_path) VALUES (?, ?, 'completed', ?)",
                (pid, sid, str(clip)),
            )
    mconn.commit()
    mconn.close()
    vconn.commit()
    vconn.close()

    # Empty subset rejected
    with pytest.raises(vo.VideoPipelineError) as exc_empty:
        vo.start_full_movie_export(pid, subset_scene_ids=[])
    assert exc_empty.value.status_code == 422

    # Missing scene in full movie export rejected
    with pytest.raises(vo.VideoPipelineError) as exc_miss:
        vo.start_full_movie_export(pid)
    assert exc_miss.value.status_code == 409

    # Add scene 50 -> FULL_MOVIE_VALIDATED (never FULL_MOVIE_CERTIFIED directly from export)
    vconn = sqlite3.connect(video_db)
    vconn.execute(
        "INSERT INTO scene_video_jobs (project_id, scene_id, status, video_path) VALUES (?, ?, 'completed', ?)",
        (pid, scene_ids[49], str(clip)),
    )
    vconn.commit()
    vconn.close()
    full_res = vo.start_full_movie_export(pid)
    assert full_res["certification_tier"] == "FULL_MOVIE_VALIDATED"
    assert full_res["full_movie_certified"] is False
    st = vo.get_export_status(pid, full_res["export_id"])
    assert st["certification_tier"] == "FULL_MOVIE_VALIDATED"
    assert st["full_movie_certified"] is False


def test_phase8_3b_elevenlabs_orm_character_invalid_fallback_and_no_secret_leak(caplog):
    c_a = CharacterModel(id=uuid.uuid4(), project_id=uuid.uuid4(), name="A", role="PROTAGONIST", base_prompt="x", sheet_metadata={"voice_id": "voiceAlpha11"})
    c_b = CharacterModel(id=uuid.uuid4(), project_id=uuid.uuid4(), name="B", role="ANTAGONIST", base_prompt="y", sheet_metadata=json.dumps({"elevenlabs_voice_id": "voiceBeta22"}))
    assert el.resolve_elevenlabs_voice_id(character=c_a) == ("voiceAlpha11", "character")
    assert el.resolve_elevenlabs_voice_id(character=c_b) == ("voiceBeta22", "character")
    # Invalid explicit falls back to valid character voice
    assert el.resolve_elevenlabs_voice_id(voice_id="bad/path/../x", character=c_a) == ("voiceAlpha11", "character")
    # Missing mapping falls back cleanly to project default -> legacy default
    c_empty = CharacterModel(id=uuid.uuid4(), project_id=uuid.uuid4(), name="C", role="ALLY", base_prompt="z", sheet_metadata={})
    assert el.resolve_elevenlabs_voice_id(character=c_empty, project_default_voice_id="projVoice99") == ("projVoice99", "project_default")
    assert el.resolve_elevenlabs_voice_id(character=c_empty) == (el.DEFAULT_VOICE_ID, "legacy_default")

    # Secret must never appear in logs
    secret = "xi_super_secret_token_999"
    with caplog.at_level("INFO", logger=el.__name__):
        with patch.object(el, "get_provider_credential", return_value={"api_key": secret, "extra_config_json": "{}"}):
            with patch.object(el.httpx, "AsyncClient") as mock_cli:
                mock_inst = mock_cli.return_value.__aenter__.return_value
                mock_inst.post = AsyncMock(side_effect=el.httpx.ConnectError(f"failed with {secret}"))
                with patch.object(el.asyncio, "sleep", new_callable=AsyncMock):
                    with pytest.raises(el.httpx.ConnectError):
                        asyncio.run(el.generate_elevenlabs_audio("Line", "p_sec", 1, character=c_a))
    assert secret not in caplog.text


def test_phase8_4_character_state_generation_plan_and_cross_character_guard(
    client: TestClient,
    auth_headers: dict[str, str],
    tmp_path: Path,
):
    from backend.app.domain.catalog import CHARACTER_STATE_CODES
    from backend.app.services.character_asset_integrity import build_character_state_generation_plan
    import backend.app.services.character_asset_integrity as cai
    from PIL import Image

    valid_png = tmp_path / "ok.png"
    Image.new("RGB", (32, 32), color=(50, 60, 70)).save(valid_png, format="PNG")

    class _C:
        def __init__(self, cid, pid, name, role):
            self.id, self.project_id, self.name, self.role = cid, pid, name, role

    class _S:
        def __init__(self, code, url):
            self.state_code, self.image_url = code, url

    pid = "p-plan"
    chars = [_C(f"c{i}", pid, f"Char {i}", "PROTAGONIST") for i in range(1, 7)]
    orig_root = cai.ASSETS_ROOT
    cai.ASSETS_ROOT = tmp_path
    try:
        states_by_char = {
            "c1": [
                _S(CHARACTER_STATE_CODES[0], "/api/v1/assets/ok.png"),
                _S(CHARACTER_STATE_CODES[1], None),
                _S(CHARACTER_STATE_CODES[2], None),
                _S(CHARACTER_STATE_CODES[3], None),
                _S(CHARACTER_STATE_CODES[4], None),
            ]
        }
        for i in range(2, 7):
            states_by_char[f"c{i}"] = [_S(code, None) for code in CHARACTER_STATE_CODES]
        plan = build_character_state_generation_plan(pid, chars, states_by_char)
    finally:
        cai.ASSETS_ROOT = orig_root

    assert plan["dry_run"] is True
    assert plan["characters_count"] == 6
    assert plan["total_expected_states"] == 30
    assert plan["verified_count"] == 1
    assert plan["skipped_verified_count"] == 1
    assert plan["estimated_image_requests"] == 29
    assert plan["expected_state_codes"] == list(CHARACTER_STATE_CODES)

    # Cross-character state_id must be rejected (404)
    proj = client.post(
        "/api/v1/projects",
        json={"title": f"P8StateGuard {uuid.uuid4().hex[:6]}", "aspect_ratio": "16:9", "target_style_code": "#Style 01"},
        headers=auth_headers,
    ).json()["data"]
    ca = client.post(f"/api/v1/projects/{proj['id']}/characters", json={"name": "Alpha", "role": "PROTAGONIST", "base_prompt": "Hero A"}, headers=auth_headers).json()["data"]
    cb = client.post(f"/api/v1/projects/{proj['id']}/characters", json={"name": "Beta", "role": "ANTAGONIST", "base_prompt": "Hero B"}, headers=auth_headers).json()["data"]
    st_b = client.post(f"/api/v1/characters/{cb['id']}/states", json={"state_code": "#State 01", "state_label": "Base", "wardrobe": "Coat"}, headers=auth_headers).json()["data"]
    bad = client.post(
        f"/api/v1/characters/{ca['id']}/generate-asset",
        json={"target_type": "state", "state_id": st_b["id"], "provider": "ag_gemini_flash"},
        headers=auth_headers,
    )
    assert bad.status_code == 404


def test_phase8_5b_screenplay_empty_beat_payload_and_valid_complete_payload():
    from backend.app.domain.scene_beat_sheet import SceneBeat

    treatment_empty = {
        "total_scenes": 2,
        "structure_type": "4_act",
        "acts": [{"act_number": 1, "start_scene": 1, "end_scene": 2}],
        "plant_and_payoff_map": [],
    }
    scenes = [
        {"scene_number": 1, "act_number": 1, "slugline": "INT. A - NIGHT", "narrative_goal": "Elena enters the vault with the bronze key."},
        {"scene_number": 2, "act_number": 1, "slugline": "EXT. B - DAWN", "narrative_goal": "Elena escapes with the ledger and warns Marcus."},
    ]
    # Explicit empty beat list [] must block COMPLETE with explicit failure reason
    res_empty_list = evaluate_screenplay_completeness(treatment_empty, scenes, beats=[], cast_names=["Elena"])
    assert res_empty_list["complete"] is False
    assert res_empty_list["status"] == "PARTIAL_DRAFT"
    assert "beats_payload_empty" in res_empty_list["failure_reasons"]

    # Valid complete screenplay payload with matching beats
    valid_beats = [
        SceneBeat(scene_number=1, act_number=1, slugline="INT. A - NIGHT", narrative_goal="Enter vault"),
        SceneBeat(scene_number=2, act_number=1, slugline="EXT. B - DAWN", narrative_goal="Escape"),
    ]
    res_valid = evaluate_screenplay_completeness(treatment_empty, scenes, beats=valid_beats, cast_names=["Elena"])
    assert res_valid["complete"] is True
    assert res_valid["status"] == "COMPLETE"
    assert res_valid["failure_reasons"] == []


def test_phase8_6b_qc_inference_readiness_states_errors_and_calibrated_contract(monkeypatch: pytest.MonkeyPatch):
    # Installed but unconfigured -> INSTALLED_UNCONFIGURED
    monkeypatch.setattr(qi.importlib.util, "find_spec", lambda name: object() if name == "insightface" else None)
    monkeypatch.delenv("INSIGHTFACE_MODEL_PATH", raising=False)
    assert qi.get_inference_engine_readiness("insightface")["status"] == qi.InferenceReadinessStatus.INSTALLED_UNCONFIGURED.value

    # Installed + configured but not validated -> CONFIGURED_UNVALIDATED
    monkeypatch.setenv("INSIGHTFACE_MODEL_PATH", "/models/insightface")
    assert qi.get_inference_engine_readiness("insightface")["status"] == qi.InferenceReadinessStatus.CONFIGURED_UNVALIDATED.value

    # Installed + configured + validated -> READY
    ready_set = frozenset({"insightface"})
    assert qi.get_inference_engine_readiness("insightface", validated_engines=ready_set)["status"] == qi.InferenceReadinessStatus.READY.value

    # Runner error -> ERROR, score=None, certification_eligible=False
    def _boom(_req):
        raise RuntimeError("model crash")

    err_out = qi.run_perceptual_inference(
        qi.PerceptualInferenceRequest(engine="insightface", media_path="/x.png"),
        validated_engines=ready_set,
        runner=_boom,
    )
    assert err_out.status == "ERROR"
    assert err_out.score is None
    assert err_out.certification_eligible is False
    ok_err, _ = qi.validate_calibrated_inference_result(err_out)
    assert ok_err is False

    # Valid calibrated result passes contract check
    def _ok(_req):
        return qi.PerceptualInferenceResult(
            engine="insightface",
            status="OK",
            calibration_status="CALIBRATED",
            score=0.87,
            certification_eligible=True,
        )

    ok_out = qi.run_perceptual_inference(
        qi.PerceptualInferenceRequest(engine="insightface", media_path="/x.png"),
        validated_engines=ready_set,
        runner=_ok,
    )
    valid_ok, err_reason = qi.validate_calibrated_inference_result(ok_out)
    assert valid_ok is True
    assert err_reason is None
