"""Phase 30A (BUG-01) regression tests: staging Python/module/storage isolation and diagnostics."""

from __future__ import annotations

import json
import os
import sqlite3
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

from backend.app.infrastructure import reference_paths as ref_paths
from backend.workers import flow_image_worker as fiw


STAGING_APP = Path("/opt/movieai-staging/app").resolve()
PROD_REPO = Path("/home/ubuntu/MovieAIProducer").resolve()
STAGING_ENV_FILE = Path("/opt/movieai-staging/config/staging.env")


def test_phase30a_worker_script_import_isolation_without_pythonpath():
    """Launching staging worker via script path with CWD=prod and no PYTHONPATH must NOT import prod backend.*."""
    env = os.environ.copy()
    env.pop("PYTHONPATH", None)
    env["FLOW_ENV"] = "staging"
    env["APP_ENV"] = "staging"
    env["PREVIEW_STORAGE_PATH"] = "/opt/movieai-staging/media/previews"
    env["ASSET_STORAGE_PATH"] = "/opt/movieai-staging/data/assets"
    env["DATABASE_PATH"] = "/opt/movieai-staging/data/movieai_staging.db"
    env["FLOW_MEDIA_DIR"] = "/opt/movieai-staging/media/images"

    probe = (
        "import json, sys; "
        f"sys.path.insert(0, {str(STAGING_APP / 'backend' / 'workers')!r}); "
        "import flow_image_worker as fiw; "
        "origins = fiw.validate_module_import_isolation(); "
        "storage = fiw.validate_storage_settings_isolation(); "
        "print(json.dumps({'sys_path': sys.path, 'origins': origins, 'storage': storage}))"
    )
    proc = subprocess.run(
        ["/home/ubuntu/MovieAIProducer/.venv/bin/python", "-c", probe],
        cwd=str(PROD_REPO),
        env=env,
        capture_output=True,
        text=True,
        check=True,
    )
    data = json.loads(proc.stdout.strip().splitlines()[-1])
    assert str(PROD_REPO) not in [str(Path(p).resolve()) for p in data["sys_path"] if p]
    assert data["origins"], "Expected loaded backend.* modules"
    for mod_name, mod_file in data["origins"].items():
        assert Path(mod_file).resolve().is_relative_to(STAGING_APP), f"{mod_name} leaked from {mod_file}"
        assert not Path(mod_file).resolve().is_relative_to(PROD_REPO), f"{mod_name} leaked from prod {mod_file}"
    assert Path(data["storage"]["preview_storage_path"]).resolve() == Path("/opt/movieai-staging/media/previews").resolve()
    assert Path(data["storage"]["asset_storage_path"]).resolve() == Path("/opt/movieai-staging/data/assets").resolve()
    assert Path(data["storage"]["database_path"]).resolve() == Path("/opt/movieai-staging/data/movieai_staging.db").resolve()


def test_phase30a_validate_module_import_isolation_catches_leak(monkeypatch: pytest.MonkeyPatch):
    fake_mod = SimpleNamespace(__file__=str(PROD_REPO / "backend" / "fake_leak.py"))
    monkeypatch.setitem(sys.modules, "backend._phase30a_fake_leak", fake_mod)
    with pytest.raises(RuntimeError, match="production repo leak|expected under"):
        fiw.validate_module_import_isolation(expected_root=STAGING_APP, flow_env="staging")


def test_phase30a_enforce_sys_path_keeps_site_packages_and_strips_prod_repo(monkeypatch: pytest.MonkeyPatch):
    fake_site = "/home/ubuntu/MovieAIProducer/.venv/lib/python3.14/site-packages"
    fake_rollback = "/home/ubuntu/MovieAIProducer-rollback-f85025d"
    monkeypatch.setattr(
        sys,
        "path",
        [str(STAGING_APP / "backend" / "workers"), fake_site, str(PROD_REPO), fake_rollback],
    )
    removed = fiw._enforce_sys_path_isolation(app_root=STAGING_APP, flow_env="staging")
    assert str(PROD_REPO) in removed
    assert fake_rollback in removed
    assert sys.path[0] == str(STAGING_APP)
    assert fake_site in sys.path
    assert str(PROD_REPO) not in sys.path
    assert fake_rollback not in sys.path


def test_phase30a_staging_storage_override_validation_rejects_prod(tmp_path: Path):
    base = {
        "flow_env": "staging",
        "db_path": tmp_path / "data" / "movieai_staging.db",
        "media_dir": tmp_path / "media" / "images",
        "debug_dir": tmp_path / "media" / "debug",
        "lock_file_path": tmp_path / "locks" / "flow_worker.lock",
        "profile_lock_dir": tmp_path / "locks" / "profiles",
        "anchor_cache_dir": tmp_path / "cache" / "anchor_cache",
        "profiles_root": tmp_path / "profiles",
        "display": ":98",
        "PREVIEW_STORAGE_PATH": str(PROD_REPO / "data" / "assets" / "previews"),
    }
    with pytest.raises(RuntimeError, match="PREVIEW_STORAGE_PATH"):
        fiw.validate_staging_isolation(base)


def test_phase30a_reference_paths_no_prod_fallback_in_staging(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    staging_previews = tmp_path / "staging_previews"
    staging_previews.mkdir()
    monkeypatch.setenv("FLOW_ENV", "staging")
    monkeypatch.setenv("APP_ENV", "staging")
    monkeypatch.delenv("FLOW_MEDIA_DIR", raising=False)
    monkeypatch.setattr(
        ref_paths,
        "get_settings",
        lambda: SimpleNamespace(app_env="staging", effective_preview_storage_path=staging_previews),
    )
    assert ref_paths.resolve_url_to_local_path("/media/images/nonexistent_staging_test.jpg") is None
    assert ref_paths.resolve_url_to_local_path("/api/v1/assets/previews/nonexistent_preview.jpg") is None


def test_phase30a_refresh_live_reference_paths_forwards_diagnostics(monkeypatch: pytest.MonkeyPatch):
    conn = sqlite3.connect(":memory:")
    conn.row_factory = sqlite3.Row
    conn.execute("CREATE TABLE scenes (id TEXT PRIMARY KEY, project_id TEXT, slugline TEXT, narrative_goal TEXT, act_number INT, scene_metadata TEXT)")
    conn.execute("CREATE TABLE shots (id TEXT PRIMARY KEY, scene_id TEXT, shot_number INT, created_at TEXT, dialogue TEXT, fg_bg_layers TEXT)")
    conn.execute("INSERT INTO scenes VALUES ('sc1', 'p1', 'INT. ROOM', 'Goal', 1, '{}')")
    conn.execute("INSERT INTO shots VALUES ('sh1', 'sc1', 1, '2026-01-01', '', '{}')")
    conn.commit()

    captured_kwargs: dict = {}
    persisted: dict = {}

    def _fake_resolver(c, **kwargs):
        captured_kwargs.update(kwargs)
        diag = kwargs.get("out_diagnostics")
        if diag is not None:
            diag["ambiguous_characters"] = ["Elowen"]
            diag["reference_diagnostics"] = [
                {"ref": "/opt/movieai-staging/media/previews/a.jpg"},
                {"ref": "/opt/movieai-staging/media/previews/b.jpg"},
                {"ref": "/opt/movieai-staging/media/previews/c.jpg"},
            ]
        return [
            "/opt/movieai-staging/media/previews/a.jpg",
            "/opt/movieai-staging/media/previews/b.jpg",
            "/opt/movieai-staging/media/previews/c.jpg",
        ]

    monkeypatch.setattr(fiw, "resolve_batch_target_reference_paths_sync", _fake_resolver)
    monkeypatch.setattr(fiw, "_persist_anchor_status", lambda c, jid, details: persisted.update({"job_id": jid, "details": details}))

    job = {"scene_id": "sc1", "shot_id": "sh1", "character_id": None, "ignore_existing_preview": 1}
    refs = fiw.refresh_live_reference_paths(conn, job, job_id="j-diag")  # type: ignore[arg-type]
    conn.close()

    assert "out_diagnostics" in captured_kwargs and isinstance(captured_kwargs["out_diagnostics"], dict)
    assert len(refs) == 3
    assert persisted["job_id"] == "j-diag"
    assert len(persisted["details"]) == 3


def test_phase30a_staging_env_has_required_isolated_paths():
    assert STAGING_ENV_FILE.is_file()
    content = STAGING_ENV_FILE.read_text()
    for line in (
        "FLOW_ENV=staging",
        "APP_ENV=staging",
        "PREVIEW_STORAGE_PATH=/opt/movieai-staging/media/previews",
        "ASSET_STORAGE_PATH=/opt/movieai-staging/data/assets",
        "DATABASE_PATH=/opt/movieai-staging/data/movieai_staging.db",
        "FLOW_DB_PATH=/opt/movieai-staging/data/movieai_staging.db",
        "FLOW_MEDIA_DIR=/opt/movieai-staging/media/images",
        "FLOW_PROFILE_LOCK_DIR=/opt/movieai-staging/locks/profiles",
    ):
        assert line in content, f"Missing in staging.env: {line}"
