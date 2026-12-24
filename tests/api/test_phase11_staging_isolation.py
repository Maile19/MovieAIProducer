"""Phase 11 tests: Google Flow worker path parameterization and staging isolation guards.

Verifies:
- Production defaults remain identical when env vars are unset.
- Staging requires explicit isolated env vars with no silent fallback.
- Staging validation fails closed on every protected production path/display.
- Account profile validation rejects /opt/flow-profiles and paths outside FLOW_PROFILES_ROOT.
- AccountProfileLock honors FLOW_PROFILE_LOCK_DIR without touching /tmp.
- Anchor optimizer honors FLOW_ANCHOR_CACHE_DIR without touching /tmp/flow_anchor_cache.
"""

from __future__ import annotations

import io
from pathlib import Path

from PIL import Image
import pytest

from backend.app.core import anchor_optimizer
from backend.workers import flow_image_worker as fiw


def _make_valid_staging_env(root: Path) -> dict[str, str]:
    return {
        "FLOW_ENV": "staging",
        "FLOW_DB_PATH": str(root / "data" / "movieai_staging.db"),
        "FLOW_MEDIA_DIR": str(root / "media" / "images"),
        "FLOW_DEBUG_DIR": str(root / "media" / "debug"),
        "FLOW_LOCK_FILE_PATH": str(root / "locks" / "flow_worker.lock"),
        "FLOW_PROFILE_LOCK_DIR": str(root / "locks" / "profiles"),
        "FLOW_ANCHOR_CACHE_DIR": str(root / "cache" / "anchor_cache"),
        "FLOW_PROFILES_ROOT": str(root / "profiles"),
        "FLOW_DISPLAY": ":98",
    }


def test_phase11_production_defaults_preserved():
    cfg = fiw.resolve_worker_runtime_config({})
    assert cfg["flow_env"] == "production"
    assert cfg["db_path"] == fiw.PROD_DB_PATH
    assert cfg["media_dir"] == fiw.PROD_MEDIA_DIR
    assert cfg["debug_dir"] == fiw.PROD_DEBUG_DIR
    assert cfg["lock_file_path"] == fiw.PROD_LOCK_FILE_PATH
    assert cfg["profile_lock_dir"] == fiw.PROD_PROFILE_LOCK_DIR
    assert cfg["anchor_cache_dir"] == fiw.PROD_ANCHOR_CACHE_DIR
    assert cfg["display"] == ":99"
    # No error in production mode
    fiw.validate_staging_isolation(cfg)


def test_phase11_staging_valid_isolated_config_passes(tmp_path: Path):
    env = _make_valid_staging_env(tmp_path / "staging")
    cfg = fiw.resolve_worker_runtime_config(env)
    fiw.validate_staging_isolation(cfg)
    assert cfg["display"] == ":98"
    assert cfg["profiles_root"] == (tmp_path / "staging" / "profiles").resolve()


@pytest.mark.parametrize(
    "missing_key",
    [
        "FLOW_DB_PATH",
        "FLOW_MEDIA_DIR",
        "FLOW_DEBUG_DIR",
        "FLOW_LOCK_FILE_PATH",
        "FLOW_PROFILE_LOCK_DIR",
        "FLOW_ANCHOR_CACHE_DIR",
        "FLOW_PROFILES_ROOT",
        "FLOW_DISPLAY",
    ],
)
def test_phase11_staging_missing_env_var_fails_closed(tmp_path: Path, missing_key: str):
    env = _make_valid_staging_env(tmp_path / "staging")
    env.pop(missing_key)
    with pytest.raises(ValueError, match=missing_key):
        fiw.resolve_worker_runtime_config(env)


@pytest.mark.parametrize(
    "override_key,bad_value,expected_match",
    [
        ("FLOW_DB_PATH", str(fiw.PROD_DB_PATH), "FLOW_DB_PATH"),
        ("FLOW_DB_PATH", str(fiw.PROD_DATA_DIR / "other.db"), "FLOW_DB_PATH"),
        ("FLOW_MEDIA_DIR", str(fiw.PROD_MEDIA_DIR), "FLOW_MEDIA_DIR"),
        ("FLOW_MEDIA_DIR", str(fiw.PROD_MEDIA_ROOT / "sub"), "FLOW_MEDIA_DIR"),
        ("FLOW_DEBUG_DIR", str(fiw.PROD_DEBUG_DIR), "FLOW_DEBUG_DIR"),
        ("FLOW_LOCK_FILE_PATH", str(fiw.PROD_LOCK_FILE_PATH), "FLOW_LOCK_FILE_PATH"),
        ("FLOW_LOCK_FILE_PATH", "/tmp/other_staging.lock", "FLOW_LOCK_FILE_PATH"),
        ("FLOW_PROFILE_LOCK_DIR", "/tmp", "FLOW_PROFILE_LOCK_DIR"),
        ("FLOW_ANCHOR_CACHE_DIR", str(fiw.PROD_ANCHOR_CACHE_DIR), "FLOW_ANCHOR_CACHE_DIR"),
        ("FLOW_PROFILES_ROOT", str(fiw.PROD_PROFILES_ROOT), "FLOW_PROFILES_ROOT"),
        ("FLOW_PROFILES_ROOT", str(fiw.PROD_PROFILES_ROOT / "akun_1"), "FLOW_PROFILES_ROOT"),
        ("FLOW_DISPLAY", ":99", "FLOW_DISPLAY"),
    ],
)
def test_phase11_staging_rejects_production_paths(
    tmp_path: Path,
    override_key: str,
    bad_value: str,
    expected_match: str,
):
    env = _make_valid_staging_env(tmp_path / "staging")
    env[override_key] = bad_value
    cfg = fiw.resolve_worker_runtime_config(env)
    with pytest.raises(RuntimeError, match=expected_match):
        fiw.validate_staging_isolation(cfg)


def test_phase11_account_profile_isolation_and_lock_dir(tmp_path: Path):
    staging_root = tmp_path / "staging_profiles"
    staging_root.mkdir()
    ok_prof = staging_root / "akun_1"
    ok_prof.mkdir()

    resolved = fiw.validate_account_profile_isolation(
        str(ok_prof), flow_env="staging", profiles_root=staging_root
    )
    assert resolved == ok_prof.resolve()

    with pytest.raises(RuntimeError, match="production profiles"):
        fiw.validate_account_profile_isolation(
            "/opt/flow-profiles/akun_1", flow_env="staging", profiles_root=staging_root
        )

    with pytest.raises(RuntimeError, match="outside FLOW_PROFILES_ROOT"):
        fiw.validate_account_profile_isolation(
            str(tmp_path / "unrelated_profile"), flow_env="staging", profiles_root=staging_root
        )

    # Lock honors custom lock_dir and does not write into /tmp
    lock_dir = tmp_path / "staging_locks" / "profiles"
    lock = fiw.AccountProfileLock(1, lock_dir=lock_dir)
    assert lock.lock_path.parent == lock_dir
    assert lock.acquire() is True
    try:
        assert lock.lock_path.exists()
        lock2 = fiw.AccountProfileLock(1, lock_dir=lock_dir)
        assert lock2.acquire() is False
    finally:
        lock.release()


def test_phase11_anchor_optimizer_honors_env_override(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    cache_dir = tmp_path / "staging_anchor_cache"
    monkeypatch.setenv("FLOW_ANCHOR_CACHE_DIR", str(cache_dir))

    src = tmp_path / "sample.png"
    buf = io.BytesIO()
    img = Image.effect_noise((512, 512), 64).convert("RGB")
    img.save(buf, format="PNG")
    assert len(buf.getvalue()) > 1024
    src.write_bytes(buf.getvalue())

    out = Path(anchor_optimizer.get_optimized_anchor_path(str(src)))
    assert out.exists()
    assert out.resolve().is_relative_to(cache_dir.resolve())


def test_phase11_staging_rejects_canonical_prod_db_from_alternate_base_dir(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    """Simulate running worker from /opt/movieai-staging/app: must still block prod DB."""
    monkeypatch.setattr(fiw, "BASE_DIR", tmp_path / "staging_app")
    monkeypatch.setattr(fiw, "PROD_DATA_DIR", (tmp_path / "staging_app" / "data").resolve())
    monkeypatch.setattr(fiw, "PROD_DB_PATH", (tmp_path / "staging_app" / "data" / "movieai.db").resolve())

    env = _make_valid_staging_env(tmp_path / "staging")
    env["FLOW_DB_PATH"] = "/home/ubuntu/MovieAIProducer/data/movieai.db"
    cfg = fiw.resolve_worker_runtime_config(env)
    with pytest.raises(RuntimeError, match="FLOW_DB_PATH"):
        fiw.validate_staging_isolation(cfg)


@pytest.mark.parametrize(
    "override_key,bad_value,expected_match",
    [
        ("FLOW_LOCK_FILE_PATH", "/home/ubuntu/MovieAIProducer/data/staging.lock", "FLOW_LOCK_FILE_PATH"),
        ("FLOW_LOCK_FILE_PATH", "/var/www/producer-media/staging.lock", "FLOW_LOCK_FILE_PATH"),
        ("FLOW_LOCK_FILE_PATH", "/opt/flow-profiles/staging.lock", "FLOW_LOCK_FILE_PATH"),
        ("FLOW_PROFILE_LOCK_DIR", "/home/ubuntu/MovieAIProducer/data", "FLOW_PROFILE_LOCK_DIR"),
        ("FLOW_PROFILE_LOCK_DIR", "/var/www/producer-media", "FLOW_PROFILE_LOCK_DIR"),
        ("FLOW_PROFILE_LOCK_DIR", "/opt/flow-profiles", "FLOW_PROFILE_LOCK_DIR"),
    ],
)
def test_phase11_staging_rejects_locks_inside_prod_dirs(
    tmp_path: Path, override_key: str, bad_value: str, expected_match: str
):
    env = _make_valid_staging_env(tmp_path / "staging")
    env[override_key] = bad_value
    cfg = fiw.resolve_worker_runtime_config(env)
    with pytest.raises(RuntimeError, match=expected_match):
        fiw.validate_staging_isolation(cfg)


def test_phase11_staging_rejects_symlinks_to_production(tmp_path: Path):
    """Symlinked staging paths pointing at production resources must be rejected."""
    staging = tmp_path / "staging"
    staging.mkdir()
    db_link = staging / "db_link.db"
    db_link.symlink_to("/home/ubuntu/MovieAIProducer/data/movieai.db")
    media_link = staging / "media_link"
    media_link.symlink_to("/var/www/producer-media/images")
    prof_link = staging / "prof_link"
    prof_link.symlink_to("/opt/flow-profiles")

    for key, path_val in (
        ("FLOW_DB_PATH", str(db_link)),
        ("FLOW_MEDIA_DIR", str(media_link)),
        ("FLOW_PROFILES_ROOT", str(prof_link)),
    ):
        env = _make_valid_staging_env(staging)
        env[key] = path_val
        cfg = fiw.resolve_worker_runtime_config(env)
        with pytest.raises(RuntimeError, match=key):
            fiw.validate_staging_isolation(cfg)


def test_phase11_main_app_profile_root_isolation(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    from backend.app import main as app_main

    # Production default unchanged
    monkeypatch.delenv("FLOW_ENV", raising=False)
    monkeypatch.delenv("APP_ENV", raising=False)
    monkeypatch.delenv("FLOW_PROFILES_ROOT", raising=False)
    assert app_main._get_flow_profiles_root() == Path("/opt/flow-profiles")

    # Staging requires explicit non-production root
    monkeypatch.setenv("FLOW_ENV", "staging")
    with pytest.raises(RuntimeError, match="FLOW_PROFILES_ROOT"):
        app_main._get_flow_profiles_root()

    monkeypatch.setenv("FLOW_PROFILES_ROOT", "/opt/flow-profiles")
    with pytest.raises(RuntimeError, match="overlaps production profiles"):
        app_main._get_flow_profiles_root()

    isolated = tmp_path / "staging_profiles"
    monkeypatch.setenv("FLOW_PROFILES_ROOT", str(isolated))
    assert app_main._get_flow_profiles_root() == isolated.resolve()


def test_phase11_live_staging_env_and_db_isolation_readonly():
    """Read-only verification of /opt/movieai-staging configuration against production."""
    import sqlite3

    env_file = Path("/opt/movieai-staging/config/staging.env")
    if not env_file.exists():
        pytest.skip("/opt/movieai-staging/config/staging.env not present")

    parsed: dict[str, str] = {}
    for line in env_file.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        k, v = line.split("=", 1)
        parsed[k.strip()] = v.strip()

    cfg = fiw.resolve_worker_runtime_config(parsed)
    fiw.validate_staging_isolation(cfg)

    # Confirm explicit staging environment and isolated display
    assert parsed.get("APP_ENV") == "staging"
    assert parsed.get("FLOW_ENV") == "staging"
    assert cfg["flow_env"] == "staging"
    assert cfg["display"] == ":98"
    assert cfg["display"] != ":99"

    # Confirm lock file and profile lock directory are isolated under staging root
    staging_root = Path("/opt/movieai-staging").resolve()
    prod_tmp = Path("/tmp").resolve()
    assert cfg["lock_file_path"].is_relative_to(staging_root)
    assert not cfg["lock_file_path"].is_relative_to(prod_tmp)
    assert cfg["lock_file_path"] != Path("/tmp/flow_worker.lock").resolve()
    assert cfg["profile_lock_dir"].is_relative_to(staging_root)
    assert not cfg["profile_lock_dir"].is_relative_to(prod_tmp)
    if fiw.PROD_LOCK_FILE_PATH.exists():
        assert cfg["lock_file_path"].stat().st_ino != fiw.PROD_LOCK_FILE_PATH.stat().st_ino
    if cfg["profile_lock_dir"].exists() and fiw.PROD_PROFILE_LOCK_DIR.exists():
        assert cfg["profile_lock_dir"].stat().st_ino != fiw.PROD_PROFILE_LOCK_DIR.stat().st_ino

    # Confirm distinct inodes between staging and production
    assert cfg["db_path"].stat().st_ino != fiw.CANONICAL_PROD_DB_PATH.stat().st_ino
    assert cfg["media_dir"].stat().st_ino != fiw.PROD_MEDIA_DIR.stat().st_ino
    assert cfg["debug_dir"].stat().st_ino != fiw.PROD_DEBUG_DIR.stat().st_ino
    assert cfg["profiles_root"].stat().st_ino != fiw.PROD_PROFILES_ROOT.stat().st_ino
    assert cfg["anchor_cache_dir"].stat().st_ino != fiw.PROD_ANCHOR_CACHE_DIR.stat().st_ino

    # Confirm all flow_accounts rows in staging DB point inside staging profiles root
    # with valid lifecycle status aligned to actual staging profile initialization
    allowed_statuses = {"need_relogin", "active", "busy", "cooldown"}
    conn = sqlite3.connect(f"file:{cfg['db_path']}?mode=ro", uri=True)
    try:
        rows = conn.execute("SELECT id, status, profile_dir FROM flow_accounts ORDER BY id").fetchall()
    finally:
        conn.close()
    assert len(rows) == 12
    for acc_id, status, profile_dir in rows:
        raw_profile = Path(profile_dir)
        assert not raw_profile.is_symlink(), f"Staging profile #{acc_id} must not be a symlink: {raw_profile}"
        resolved = fiw.validate_account_profile_isolation(
            profile_dir, flow_env="staging", profiles_root=cfg["profiles_root"]
        )
        assert resolved.is_relative_to(cfg["profiles_root"])
        assert not resolved.is_relative_to(fiw.PROD_PROFILES_ROOT)
        prod_candidate = fiw.PROD_PROFILES_ROOT / f"akun_{acc_id}"
        if resolved.exists() and prod_candidate.exists():
            assert resolved.stat().st_ino != prod_candidate.stat().st_ino, (
                f"Staging profile #{acc_id} shares inode with production profile"
            )
        assert status in allowed_statuses, f"Unexpected staging account status for #{acc_id}: {status}"
        has_initialized_profile = (resolved / "Default").is_dir()
        if status != "need_relogin":
            assert has_initialized_profile, (
                f"Staging account #{acc_id} has status={status} without initialized Default profile dir"
            )
        if not has_initialized_profile:
            assert status == "need_relogin", (
                f"Uninitialized staging account #{acc_id} must remain need_relogin, got {status}"
            )

    # Confirm staging env routes frontend proxy to staging backend port 8091 (not prod 8090/3090)
    assert parsed.get("INTERNAL_API_URL") == "http://127.0.0.1:8091"
    assert parsed.get("STAGING_BACKEND_PORT") == "8091"
    assert parsed.get("STAGING_FRONTEND_PORT") == "3091"
    assert parsed.get("NEXT_PUBLIC_API_URL") == "http://127.0.0.1:8091"
    assert parsed.get("PUBLIC_BASE_URL") == "http://127.0.0.1:3091"

