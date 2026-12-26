"""Phase 30A (BUG-01) regression tests: staging Python & storage isolation."""

from __future__ import annotations

import os
import sqlite3
import subprocess
import sys
import types
from pathlib import Path

import pytest

from backend.app.core.config import get_settings
from backend.app.infrastructure.reference_paths import resolve_url_to_local_path
from backend.workers import flow_image_worker as worker


STAGING_APP_ROOT = Path("/opt/movieai-staging/app").resolve()
PROD_REPO_ROOT = Path("/home/ubuntu/MovieAIProducer").resolve()
VENV_PYTHON = Path("/home/ubuntu/MovieAIProducer/.venv/bin/python")


def test_enforce_sys_path_isolation_strips_prod_and_pins_staging(monkeypatch: pytest.MonkeyPatch) -> None:
    fake_path = [
        "/opt/movieai-staging/app/backend/workers",
        "/usr/lib/python3.14",
        str(PROD_REPO_ROOT),
        "/home/ubuntu/MovieAIProducer-rollback-f85025d",
        "/home/ubuntu/MovieAIProducer/.venv/lib/python3.14/site-packages",
    ]
    monkeypatch.setattr(sys, "path", list(fake_path))
    removed = worker._enforce_sys_path_isolation(app_root=STAGING_APP_ROOT, flow_env="staging")

    assert str(PROD_REPO_ROOT) in removed
    assert "/home/ubuntu/MovieAIProducer-rollback-f85025d" in removed
    assert sys.path[0] == str(STAGING_APP_ROOT)
    assert str(PROD_REPO_ROOT) not in sys.path
    assert "/home/ubuntu/MovieAIProducer/.venv/lib/python3.14/site-packages" in sys.path


def test_validate_module_import_isolation_rejects_prod_module(monkeypatch: pytest.MonkeyPatch) -> None:
    # Current process should pass when staging root is expected
    origins = worker.validate_module_import_isolation(expected_root=STAGING_APP_ROOT, flow_env="staging")
    assert origins
    assert all(not p.startswith(str(PROD_REPO_ROOT) + "/") for p in origins.values())

    # Inject a synthetic leaked module from production repo and expect fail-closed RuntimeError
    fake_mod = types.ModuleType("backend._phase30a_fake_leak")
    fake_mod.__file__ = str(PROD_REPO_ROOT / "backend" / "_phase30a_fake_leak.py")
    monkeypatch.setitem(sys.modules, "backend._phase30a_fake_leak", fake_mod)

    with pytest.raises(RuntimeError, match="Staging import isolation violation"):
        worker.validate_module_import_isolation(expected_root=STAGING_APP_ROOT, flow_env="staging")


def test_validate_storage_settings_isolation_rejects_prod_paths(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    monkeypatch.setenv("APP_ENV", "staging")
    monkeypatch.setenv("FLOW_ENV", "staging")
    monkeypatch.setenv("PREVIEW_STORAGE_PATH", str(tmp_path / "previews"))
    monkeypatch.setenv("ASSET_STORAGE_PATH", str(tmp_path / "assets"))
    monkeypatch.setenv("DATABASE_PATH", str(tmp_path / "staging.db"))
    get_settings.cache_clear()
    try:
        resolved = worker.validate_storage_settings_isolation(flow_env="staging")
        assert resolved["preview_storage_path"] == str((tmp_path / "previews").resolve())

        monkeypatch.setenv("PREVIEW_STORAGE_PATH", str(PROD_REPO_ROOT / "data" / "assets" / "previews"))
        get_settings.cache_clear()
        with pytest.raises(RuntimeError, match="Staging storage settings isolation violation"):
            worker.validate_storage_settings_isolation(flow_env="staging")
    finally:
        get_settings.cache_clear()


def test_reference_paths_no_prod_fallback_in_staging(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    monkeypatch.setenv("FLOW_ENV", "staging")
    monkeypatch.setenv("APP_ENV", "staging")
    monkeypatch.setenv("PREVIEW_STORAGE_PATH", str(tmp_path / "previews"))
    monkeypatch.delenv("FLOW_MEDIA_DIR", raising=False)
    get_settings.cache_clear()
    try:
        # Missing FLOW_MEDIA_DIR in staging must fail closed (None), never fall back to /var/www/producer-media/images
        assert resolve_url_to_local_path("/media/images/sample.png") is None

        media_dir = tmp_path / "media_images"
        media_dir.mkdir()
        img = media_dir / "sample.png"
        img.write_bytes(b"fake-png")
        monkeypatch.setenv("FLOW_MEDIA_DIR", str(media_dir))
        assert resolve_url_to_local_path("/media/images/sample.png") == str(img.resolve())
    finally:
        get_settings.cache_clear()


def test_refresh_live_reference_paths_passes_out_diagnostics(monkeypatch: pytest.MonkeyPatch) -> None:
    conn = sqlite3.connect(":memory:")
    conn.row_factory = sqlite3.Row
    conn.execute("CREATE TABLE scenes (id TEXT PRIMARY KEY, project_id TEXT)")
    conn.execute("CREATE TABLE shots (id TEXT PRIMARY KEY, scene_id TEXT, shot_number INTEGER, created_at TEXT)")
    conn.execute("INSERT INTO scenes (id, project_id) VALUES ('sc1', 'p1')")
    conn.execute("INSERT INTO shots (id, scene_id, shot_number, created_at) VALUES ('sh1', 'sc1', 1, '2026-01-01')")

    captured: dict[str, object] = {}

    def fake_resolver(c, *, scene_row, shot_row, primary_shot_row, ignore_existing_preview, is_primary_or_first_shot=False, out_diagnostics=None):
        assert out_diagnostics is not None
        out_diagnostics["ambiguous_characters"] = ["Aria"]
        out_diagnostics["stale_refs"] = ["old_ref.png"]
        out_diagnostics["reference_diagnostics"] = [{"ref": "/tmp/char1.png", "status": "ok"}]
        captured["diag"] = dict(out_diagnostics)
        return ["/tmp/char1.png", "/tmp/char2.png"]

    persisted: list[tuple[str, list[dict]]] = []
    monkeypatch.setattr(worker, "resolve_batch_target_reference_paths_sync", fake_resolver)
    monkeypatch.setattr(worker, "_persist_anchor_status", lambda c, jid, details: persisted.append((jid, details)))

    job = conn.execute("SELECT 'sc1' AS scene_id, 'sh1' AS shot_id, NULL AS character_id, 1 AS ignore_existing_preview").fetchone()
    refs = worker.refresh_live_reference_paths(conn, job, job_id="job-30a")

    assert refs == ["/tmp/char1.png", "/tmp/char2.png"]
    assert captured["diag"]["ambiguous_characters"] == ["Aria"]
    assert persisted == [("job-30a", [{"ref": "/tmp/char1.png", "status": "ok"}])]


@pytest.mark.skipif(not VENV_PYTHON.exists(), reason="venv python not present")
def test_subprocess_worker_import_without_pythonpath_is_isolated() -> None:
    env = os.environ.copy()
    env.pop("PYTHONPATH", None)
    env["FLOW_ENV"] = "staging"
    env["APP_ENV"] = "staging"
    env["DATABASE_PATH"] = "/opt/movieai-staging/data/movieai_staging.db"
    env["FLOW_DB_PATH"] = "/opt/movieai-staging/data/movieai_staging.db"
    env["PREVIEW_STORAGE_PATH"] = "/opt/movieai-staging/media/previews"
    env["ASSET_STORAGE_PATH"] = "/opt/movieai-staging/data/assets"
    env["FLOW_MEDIA_DIR"] = "/opt/movieai-staging/media/images"

    code = (
        "import sys; sys.path.insert(0, '/opt/movieai-staging/app/backend/workers'); "
        "import flow_image_worker as w; "
        "origins = w.validate_module_import_isolation(); "
        "storage = w.validate_storage_settings_isolation(); "
        "assert all('/home/ubuntu/MovieAIProducer' not in v for v in origins.values()), origins; "
        "assert storage['preview_storage_path'].startswith('/opt/movieai-staging'); "
        "print('OK', len(origins))"
    )
    proc = subprocess.run(
        [str(VENV_PYTHON), "-c", code],
        cwd="/home/ubuntu",
        env=env,
        capture_output=True,
        text=True,
        timeout=30,
    )
    assert proc.returncode == 0, f"stdout={proc.stdout}\nstderr={proc.stderr}"
    assert "OK " in proc.stdout
