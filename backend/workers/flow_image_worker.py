"""Google Flow Image Automation Worker Pool for MovieAIProducer.

Automates image generation across a pool of up to 5 Google Flow PRO accounts using Playwright Chromium.
Features:
- Multi-browser concurrency (configurable via MAX_CONCURRENT_FLOW_BROWSERS, default 2)
- Strict per-account profile file locking (/tmp/flow_account_<id>.lock)
- Safe warm browser session reuse (up to 4 jobs per batch) with 75-second idle auto-close
- Zero anchor bleed / leftover prompt isolation between cards
- 88% network payload optimization via high-quality JPEG anchor caching (quality 93, 1024px max)
- 4.0s staggered launch & RAM availability guard (> 1800 MB required for concurrency > 1)
- Structured [FlowTimer] phase logging (browser_init_ms, upload_ms, generate_wait_ms, download_ms)
"""

from __future__ import annotations

import base64
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
import fcntl
import hashlib
import io
import json
import logging
from math import gcd
import os
from pathlib import Path
import random
import re
import signal
import sqlite3
import sys
import tempfile
import threading
import time
from typing import Any
from urllib.parse import urlparse
import uuid
from zoneinfo import ZoneInfo

from PIL import Image, ImageChops, ImageStat
from playwright.sync_api import BrowserContext, Page, sync_playwright

# Phase 30A (BUG-01): Pin staging app root on sys.path and remove production repo
# entries injected by editable-install .pth files BEFORE importing backend.*
_WORKER_APP_ROOT = Path(__file__).resolve().parent.parent.parent
_EARLY_FLOW_ENV = (os.environ.get("FLOW_ENV") or "production").strip().lower()
_CANONICAL_PROD_REPO_ROOT = Path("/home/ubuntu/MovieAIProducer").resolve()


def _enforce_sys_path_isolation(
    *,
    app_root: Path = _WORKER_APP_ROOT,
    flow_env: str | None = None,
) -> list[str]:
    """Ensure app_root precedes site-packages and strip production repo paths in staging."""
    eff_env = (flow_env if flow_env is not None else (os.environ.get("FLOW_ENV") or "production")).strip().lower()
    root_resolved = app_root.resolve()
    root_str = str(root_resolved)
    removed: list[str] = []

    if eff_env == "staging" and root_resolved != _CANONICAL_PROD_REPO_ROOT:
        cleaned: list[str] = []
        for entry in sys.path:
            if not entry:
                cleaned.append(entry)
                continue
            try:
                resolved = Path(entry).resolve()
            except Exception:
                cleaned.append(entry)
                continue
            # Strip exact production/rollback repo roots only (keep .venv/site-packages!).
            if resolved == _CANONICAL_PROD_REPO_ROOT or resolved.name.startswith("MovieAIProducer-rollback-"):
                removed.append(entry)
                continue
            cleaned.append(entry)
        sys.path[:] = cleaned

    if root_str in sys.path:
        sys.path.remove(root_str)
    sys.path.insert(0, root_str)
    return removed


if _EARLY_FLOW_ENV == "staging" or _WORKER_APP_ROOT != _CANONICAL_PROD_REPO_ROOT:
    _enforce_sys_path_isolation(app_root=_WORKER_APP_ROOT, flow_env=_EARLY_FLOW_ENV)

from backend.app.core.anchor_optimizer import get_optimized_anchor_path
from backend.app.core.media_cleanup import safe_delete_old_media_file_sqlite
from backend.app.core.proxy_health import (
    DEFAULT_SOCKS5_URL,
    check_socks5_health,
    get_cached_socks5_health,
    resolve_egress_mode,
)
from backend.app.infrastructure.database.engine import (
    is_sqlite_locked_error,
    run_sqlite_immediate_tx,
)
from backend.app.infrastructure.reference_paths import resolve_url_to_local_path
from backend.app.services.character_bank_sync import sync_character_to_bank_sqlite
from backend.app.services.flow_observability import (
    build_flow_attempt_event,
    emit_flow_attempt_log,
    extract_http_status_from_error,
    extract_source_fields_used,
    record_flow_metric,
    record_generation_duration_ms,
    resolve_job_prompt_hash,
    resolve_job_trace_id,
)
from backend.app.services.scene_batch_orchestrator import (
    compile_and_enqueue_batch_target_sync,
    resolve_batch_target_reference_paths_sync,
)

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] [FlowWorker] %(message)s",
)
logger = logging.getLogger("flow_image_worker")

# Timezone & Directories (env-parameterized; production defaults preserved verbatim)
WIB_TZ = ZoneInfo("Asia/Jakarta")
BASE_DIR = Path(__file__).resolve().parent.parent.parent
PROD_DB_PATH = (BASE_DIR / "data" / "movieai.db").resolve()
PROD_DATA_DIR = (BASE_DIR / "data").resolve()
CANONICAL_PROD_DATA_DIR = Path("/home/ubuntu/MovieAIProducer/data").resolve()
CANONICAL_PROD_DB_PATH = Path("/home/ubuntu/MovieAIProducer/data/movieai.db").resolve()
PROD_MEDIA_ROOT = Path("/var/www/producer-media").resolve()
PROD_MEDIA_DIR = Path("/var/www/producer-media/images").resolve()
PROD_DEBUG_DIR = Path("/var/www/producer-media/debug").resolve()
PROD_LOCK_FILE_PATH = Path("/tmp/flow_worker.lock").resolve()
PROD_PROFILE_LOCK_DIR = Path("/tmp").resolve()
PROD_ANCHOR_CACHE_DIR = Path("/tmp/flow_anchor_cache").resolve()
PROD_PROFILES_ROOT = Path("/opt/flow-profiles").resolve()
PROD_DISPLAY = ":99"

CONFIG_PATH = BASE_DIR / "backend" / "config" / "flow_selectors.json"
FLOW_ENV = (os.environ.get("FLOW_ENV") or "production").strip().lower()
MEDIA_DIR = Path(os.environ.get("FLOW_MEDIA_DIR") or "/var/www/producer-media/images")
DEBUG_DIR = Path(os.environ.get("FLOW_DEBUG_DIR") or "/var/www/producer-media/debug")
DB_PATH = Path(os.environ.get("FLOW_DB_PATH") or str(BASE_DIR / "data" / "movieai.db"))
LOCK_FILE_PATH = Path(os.environ.get("FLOW_LOCK_FILE_PATH") or "/tmp/flow_worker.lock")
PROFILE_LOCK_DIR = Path(os.environ.get("FLOW_PROFILE_LOCK_DIR") or "/tmp")
PROFILES_ROOT: Path | None = (
    Path(os.environ["FLOW_PROFILES_ROOT"])
    if os.environ.get("FLOW_PROFILES_ROOT", "").strip()
    else None
)
WORKER_DISPLAY = (os.environ.get("FLOW_DISPLAY") or os.environ.get("DISPLAY") or ":99").strip()


def _is_same_or_within(candidate: Path, protected: Path) -> bool:
    cand = candidate.resolve()
    prot = protected.resolve()
    return cand == prot or cand.is_relative_to(prot)


def _is_overlapping_path(candidate: Path, protected: Path) -> bool:
    cand = candidate.resolve()
    prot = protected.resolve()
    return cand == prot or cand.is_relative_to(prot) or prot.is_relative_to(cand)


def resolve_worker_runtime_config(env: dict[str, str] | None = None) -> dict[str, Any]:
    """Resolve worker paths from environment without silent fallback in staging mode."""
    src = os.environ if env is None else env
    flow_env = (src.get("FLOW_ENV") or "production").strip().lower()
    if flow_env == "staging":
        required_keys = (
            "FLOW_DB_PATH",
            "FLOW_MEDIA_DIR",
            "FLOW_DEBUG_DIR",
            "FLOW_LOCK_FILE_PATH",
            "FLOW_PROFILE_LOCK_DIR",
            "FLOW_ANCHOR_CACHE_DIR",
            "FLOW_PROFILES_ROOT",
            "FLOW_DISPLAY",
        )
        missing = [k for k in required_keys if not str(src.get(k) or "").strip()]
        if missing:
            raise ValueError(
                f"Staging isolation error: missing required environment variable(s): {', '.join(missing)}"
            )
        return {
            "flow_env": flow_env,
            "db_path": Path(src["FLOW_DB_PATH"]).expanduser().resolve(),
            "media_dir": Path(src["FLOW_MEDIA_DIR"]).expanduser().resolve(),
            "debug_dir": Path(src["FLOW_DEBUG_DIR"]).expanduser().resolve(),
            "lock_file_path": Path(src["FLOW_LOCK_FILE_PATH"]).expanduser().resolve(),
            "profile_lock_dir": Path(src["FLOW_PROFILE_LOCK_DIR"]).expanduser().resolve(),
            "anchor_cache_dir": Path(src["FLOW_ANCHOR_CACHE_DIR"]).expanduser().resolve(),
            "profiles_root": Path(src["FLOW_PROFILES_ROOT"]).expanduser().resolve(),
            "display": src["FLOW_DISPLAY"].strip(),
        }

    return {
        "flow_env": flow_env,
        "db_path": Path(src.get("FLOW_DB_PATH") or str(BASE_DIR / "data" / "movieai.db")).expanduser().resolve(),
        "media_dir": Path(src.get("FLOW_MEDIA_DIR") or "/var/www/producer-media/images").expanduser().resolve(),
        "debug_dir": Path(src.get("FLOW_DEBUG_DIR") or "/var/www/producer-media/debug").expanduser().resolve(),
        "lock_file_path": Path(src.get("FLOW_LOCK_FILE_PATH") or "/tmp/flow_worker.lock").expanduser().resolve(),
        "profile_lock_dir": Path(src.get("FLOW_PROFILE_LOCK_DIR") or "/tmp").expanduser().resolve(),
        "anchor_cache_dir": Path(src.get("FLOW_ANCHOR_CACHE_DIR") or "/tmp/flow_anchor_cache").expanduser().resolve(),
        "profiles_root": (
            Path(src["FLOW_PROFILES_ROOT"]).expanduser().resolve()
            if str(src.get("FLOW_PROFILES_ROOT") or "").strip()
            else None
        ),
        "display": (src.get("FLOW_DISPLAY") or src.get("DISPLAY") or PROD_DISPLAY).strip(),
    }


def validate_staging_isolation(config: dict[str, Any]) -> None:
    """Fail closed if staging configuration overlaps any protected production resource."""
    if (config.get("flow_env") or "").lower() != "staging":
        return

    violations: list[str] = []
    db_path: Path = config["db_path"]
    media_dir: Path = config["media_dir"]
    debug_dir: Path = config["debug_dir"]
    lock_file_path: Path = config["lock_file_path"]
    profile_lock_dir: Path = config["profile_lock_dir"]
    anchor_cache_dir: Path = config["anchor_cache_dir"]
    profiles_root: Path | None = config.get("profiles_root")
    display: str = str(config.get("display") or "").strip()

    if (
        _is_same_or_within(db_path, PROD_DATA_DIR)
        or db_path == PROD_DB_PATH
        or _is_same_or_within(db_path, CANONICAL_PROD_DATA_DIR)
        or db_path == CANONICAL_PROD_DB_PATH
    ):
        violations.append(
            f"FLOW_DB_PATH ({db_path}) overlaps production data dir ({PROD_DATA_DIR} / {CANONICAL_PROD_DATA_DIR})"
        )
    if _is_overlapping_path(media_dir, PROD_MEDIA_ROOT):
        violations.append(f"FLOW_MEDIA_DIR ({media_dir}) overlaps production media root ({PROD_MEDIA_ROOT})")
    if _is_overlapping_path(debug_dir, PROD_MEDIA_ROOT):
        violations.append(f"FLOW_DEBUG_DIR ({debug_dir}) overlaps production media root ({PROD_MEDIA_ROOT})")
    if (
        lock_file_path == PROD_LOCK_FILE_PATH
        or lock_file_path.parent.resolve() == PROD_PROFILE_LOCK_DIR
        or _is_same_or_within(lock_file_path, PROD_DATA_DIR)
        or _is_same_or_within(lock_file_path, CANONICAL_PROD_DATA_DIR)
        or _is_same_or_within(lock_file_path, PROD_MEDIA_ROOT)
        or _is_same_or_within(lock_file_path, PROD_PROFILES_ROOT)
    ):
        violations.append(
            f"FLOW_LOCK_FILE_PATH ({lock_file_path}) uses production lock path/directory ({PROD_LOCK_FILE_PATH})"
        )
    if (
        profile_lock_dir.resolve() == PROD_PROFILE_LOCK_DIR
        or _is_overlapping_path(profile_lock_dir, PROD_DATA_DIR)
        or _is_overlapping_path(profile_lock_dir, CANONICAL_PROD_DATA_DIR)
        or _is_overlapping_path(profile_lock_dir, PROD_MEDIA_ROOT)
        or _is_overlapping_path(profile_lock_dir, PROD_PROFILES_ROOT)
    ):
        violations.append(
            f"FLOW_PROFILE_LOCK_DIR ({profile_lock_dir}) must not be shared production /tmp or production directories"
        )
    if _is_overlapping_path(anchor_cache_dir, PROD_ANCHOR_CACHE_DIR):
        violations.append(
            f"FLOW_ANCHOR_CACHE_DIR ({anchor_cache_dir}) overlaps production cache ({PROD_ANCHOR_CACHE_DIR})"
        )
    if profiles_root is None:
        violations.append("FLOW_PROFILES_ROOT must be explicitly configured in staging")
    elif _is_overlapping_path(profiles_root, PROD_PROFILES_ROOT):
        violations.append(
            f"FLOW_PROFILES_ROOT ({profiles_root}) overlaps production profiles ({PROD_PROFILES_ROOT})"
        )
    if not display or display == PROD_DISPLAY:
        violations.append(f"FLOW_DISPLAY ({display!r}) must be separate from production display ({PROD_DISPLAY!r})")

    # Phase 30A (BUG-01): Validate optional app-level storage path overrides when set.
    for env_key in ("PREVIEW_STORAGE_PATH", "ASSET_STORAGE_PATH", "DATABASE_PATH"):
        raw_val = config.get(env_key) or os.environ.get(env_key)
        if not raw_val:
            continue
        p = Path(str(raw_val)).expanduser().resolve()
        if (
            _is_same_or_within(p, CANONICAL_PROD_DATA_DIR)
            or _is_same_or_within(p, PROD_DATA_DIR)
            or _is_overlapping_path(p, PROD_MEDIA_ROOT)
        ):
            violations.append(f"{env_key} ({p}) overlaps production storage")

    if violations:
        raise RuntimeError("Staging isolation check failed: " + "; ".join(violations))


def validate_module_import_isolation(
    *,
    expected_root: Path = _WORKER_APP_ROOT,
    flow_env: str | None = None,
) -> dict[str, str]:
    """Fail closed if any loaded backend.* module originates from production/rollback repos in staging."""
    eff_env = (flow_env if flow_env is not None else FLOW_ENV).strip().lower()
    expected = expected_root.resolve()
    origins: dict[str, str] = {}
    violations: list[str] = []

    for mod_name, mod in list(sys.modules.items()):
        if mod is None or (mod_name != "backend" and not mod_name.startswith("backend.")):
            continue
        mod_file = getattr(mod, "__file__", None)
        if not mod_file:
            continue
        mod_path = Path(mod_file).resolve()
        origins[mod_name] = str(mod_path)
        if eff_env == "staging" and expected != _CANONICAL_PROD_REPO_ROOT:
            if not mod_path.is_relative_to(expected):
                violations.append(f"{mod_name} -> {mod_path} (expected under {expected})")
            elif mod_path.is_relative_to(_CANONICAL_PROD_REPO_ROOT):
                violations.append(f"{mod_name} -> {mod_path} (production repo leak)")

    if violations:
        raise RuntimeError(
            "Staging import isolation violation detected: " + "; ".join(violations[:10])
        )
    return origins


def validate_storage_settings_isolation(*, flow_env: str | None = None) -> dict[str, str]:
    """Verify backend.app.core.config settings do not point at production storage in staging."""
    eff_env = (flow_env if flow_env is not None else FLOW_ENV).strip().lower()
    from backend.app.core.config import get_settings

    settings = get_settings()
    resolved = {
        "preview_storage_path": str(Path(settings.effective_preview_storage_path).expanduser().resolve()),
        "asset_storage_path": str(Path(settings.asset_storage_path).expanduser().resolve()),
        "database_path": str(Path(settings.database_path).expanduser().resolve()),
    }
    if eff_env == "staging":
        violations: list[str] = []
        for name, val in resolved.items():
            p = Path(val)
            if (
                _is_same_or_within(p, CANONICAL_PROD_DATA_DIR)
                or _is_same_or_within(p, PROD_DATA_DIR)
                or _is_overlapping_path(p, PROD_MEDIA_ROOT)
            ):
                violations.append(f"settings.{name} ({p}) overlaps production storage")
        if violations:
            raise RuntimeError(
                "Staging storage settings isolation violation: " + "; ".join(violations)
            )
    return resolved


def validate_account_profile_isolation(
    profile_dir: str,
    *,
    flow_env: str | None = None,
    profiles_root: Path | None = None,
) -> Path:
    """Reject production Chrome profiles when running in staging mode."""
    eff_env = (flow_env if flow_env is not None else FLOW_ENV).strip().lower()
    eff_root = profiles_root if profiles_root is not None else PROFILES_ROOT
    resolved = Path(profile_dir).expanduser().resolve()
    if eff_env == "staging":
        if _is_overlapping_path(resolved, PROD_PROFILES_ROOT):
            raise RuntimeError(
                f"Staging isolation error: account profile_dir ({resolved}) overlaps production profiles ({PROD_PROFILES_ROOT})"
            )
        if eff_root is None:
            raise RuntimeError("Staging isolation error: FLOW_PROFILES_ROOT is required to validate profile_dir")
        root_resolved = eff_root.expanduser().resolve()
        if not resolved.is_relative_to(root_resolved):
            raise RuntimeError(
                f"Staging isolation error: account profile_dir ({resolved}) is outside FLOW_PROFILES_ROOT ({root_resolved})"
            )
    return resolved


def _apply_runtime_config(config: dict[str, Any]) -> None:
    global FLOW_ENV, DB_PATH, MEDIA_DIR, DEBUG_DIR, LOCK_FILE_PATH, PROFILE_LOCK_DIR, PROFILES_ROOT, WORKER_DISPLAY
    FLOW_ENV = config["flow_env"]
    DB_PATH = config["db_path"]
    MEDIA_DIR = config["media_dir"]
    DEBUG_DIR = config["debug_dir"]
    LOCK_FILE_PATH = config["lock_file_path"]
    PROFILE_LOCK_DIR = config["profile_lock_dir"]
    PROFILES_ROOT = config["profiles_root"]
    WORKER_DISPLAY = config["display"]

# Concurrency & Stagger
DEFAULT_MAX_CONCURRENT_BROWSERS = 2
JOB_OVERALL_DEADLINE_SECONDS = 240
ATTEMPT_HEARTBEAT_STALE_SECONDS = 90
STALE_PROCESSING_THRESHOLD_MINUTES = 2
ALLOWED_IMAGE_FORMATS = frozenset({"JPEG", "PNG", "WEBP"})
ALLOWED_IMAGE_MIME_TYPES = frozenset({"image/jpeg", "image/png", "image/webp"})
_FORMAT_TO_MIME = {"JPEG": "image/jpeg", "PNG": "image/png", "WEBP": "image/webp"}
MIN_ARTIFACT_DIMENSION = 64
MAX_ARTIFACT_DIMENSION = 16384
_LAUNCH_LOCK = threading.Lock()
_LAST_LAUNCH_TIME = 0.0

# Thread-safe per-job failed account tracking (SQLite-backed + in-memory cache for test compatibility)
_FAILED_ACCOUNTS_LOCK = threading.Lock()
_FAILED_ACCOUNTS_BY_JOB: dict[str, set[int]] = {}
_FAILED_ACCOUNT_ORDER_BY_JOB: dict[str, list[int]] = {}
_BATCH_TRANSITION_LOCK = threading.Lock()

# Thread-safe in-process tracking of job IDs actively executing on live worker threads
_ACTIVE_PROCESSING_JOBS_LOCK = threading.Lock()
ACTIVE_PROCESSING_JOB_IDS: set[str] = set()


def register_active_processing_job(job_id: str) -> None:
    """Register job_id as actively executing in-process."""
    with _ACTIVE_PROCESSING_JOBS_LOCK:
        ACTIVE_PROCESSING_JOB_IDS.add(str(job_id))


def unregister_active_processing_job(job_id: str) -> None:
    """Unregister job_id when in-process execution finishes or aborts."""
    with _ACTIVE_PROCESSING_JOBS_LOCK:
        ACTIVE_PROCESSING_JOB_IDS.discard(str(job_id))


def get_active_processing_job_ids() -> set[str]:
    """Return a snapshot of job IDs actively executing in-process."""
    with _ACTIVE_PROCESSING_JOBS_LOCK:
        return set(ACTIVE_PROCESSING_JOB_IDS)


@contextmanager
def track_active_processing_job(job_id: str):
    """Context manager marking job_id as actively processing in-process for the execution block."""
    register_active_processing_job(job_id)
    try:
        yield
    finally:
        unregister_active_processing_job(job_id)


def _table_exists(conn: sqlite3.Connection, table_name: str) -> bool:
    row = conn.execute(
        "SELECT 1 FROM sqlite_master WHERE type='table' AND name=?",
        (table_name,),
    ).fetchone()
    return row is not None


def _get_table_columns(conn: sqlite3.Connection, table_name: str) -> set[str]:
    if not _table_exists(conn, table_name):
        return set()
    return {c[1] for c in conn.execute(f"PRAGMA table_info({table_name})").fetchall()}


def _read_db_failed_accounts(conn: sqlite3.Connection, job_id: str) -> list[int]:
    if "failed_account_ids" not in _get_table_columns(conn, "flow_image_jobs"):
        return []
    row = conn.execute(
        "SELECT failed_account_ids FROM flow_image_jobs WHERE id = ?",
        (str(job_id),),
    ).fetchone()
    if not row:
        return []
    raw = row[0] if not isinstance(row, sqlite3.Row) else row["failed_account_ids"]
    if not raw:
        return []
    try:
        parsed = json.loads(raw) if isinstance(raw, str) else list(raw)
        return [int(x) for x in parsed if x is not None]
    except Exception:
        return []


def record_failed_account_for_job(
    job_id: str,
    account_id: int,
    conn: sqlite3.Connection | None = None,
) -> list[int]:
    """Record an account_id that failed for job_id in SQLite + memory and return ordered tried account IDs."""
    key = str(job_id)
    acc_int = int(account_id)
    with _FAILED_ACCOUNTS_LOCK:
        order_list = list(_FAILED_ACCOUNT_ORDER_BY_JOB.get(key, []))
        if conn is not None:
            for db_acc in _read_db_failed_accounts(conn, key):
                if db_acc not in order_list:
                    order_list.append(db_acc)
        if acc_int not in order_list:
            order_list.append(acc_int)
        _FAILED_ACCOUNT_ORDER_BY_JOB[key] = list(order_list)
        _FAILED_ACCOUNTS_BY_JOB[key] = set(order_list)

    if conn is not None and "failed_account_ids" in _get_table_columns(conn, "flow_image_jobs"):
        try:
            run_sqlite_immediate_tx(
                conn,
                lambda c: c.execute(
                    "UPDATE flow_image_jobs SET failed_account_ids = ? WHERE id = ?",
                    (json.dumps(order_list), key),
                ),
            )
        except Exception as exc:
            logger.warning(f"[Failover] Gagal menyimpan failed_account_ids ke SQLite untuk job {key}: {exc}")

    return list(order_list)


def get_failed_accounts_for_job(
    job_id: str,
    conn: sqlite3.Connection | None = None,
) -> set[int]:
    """Return account IDs that already failed for job_id (merged from SQLite and memory)."""
    key = str(job_id)
    with _FAILED_ACCOUNTS_LOCK:
        result = set(_FAILED_ACCOUNTS_BY_JOB.get(key, ()))
    if conn is not None:
        db_list = _read_db_failed_accounts(conn, key)
        if db_list:
            result.update(db_list)
            with _FAILED_ACCOUNTS_LOCK:
                order_list = list(_FAILED_ACCOUNT_ORDER_BY_JOB.get(key, []))
                for db_acc in db_list:
                    if db_acc not in order_list:
                        order_list.append(db_acc)
                _FAILED_ACCOUNT_ORDER_BY_JOB[key] = order_list
                _FAILED_ACCOUNTS_BY_JOB[key] = set(order_list)
    return result


def get_failed_account_order_for_job(
    job_id: str,
    conn: sqlite3.Connection | None = None,
) -> list[int]:
    """Return ordered list of account IDs that already failed for job_id."""
    key = str(job_id)
    get_failed_accounts_for_job(key, conn=conn)
    with _FAILED_ACCOUNTS_LOCK:
        if key in _FAILED_ACCOUNT_ORDER_BY_JOB:
            return list(_FAILED_ACCOUNT_ORDER_BY_JOB[key])
        return sorted(_FAILED_ACCOUNTS_BY_JOB.get(key, ()))


def clear_failed_accounts_for_job(job_id: str) -> None:
    """Remove per-job in-memory failover tracking entry once job reaches terminal state."""
    key = str(job_id)
    with _FAILED_ACCOUNTS_LOCK:
        _FAILED_ACCOUNTS_BY_JOB.pop(key, None)
        _FAILED_ACCOUNT_ORDER_BY_JOB.pop(key, None)

running = True


def signal_handler(signum, frame):
    global running
    logger.info(f"Signal {signum} diterima, bersiap mematikan worker pool...")
    running = False


signal.signal(signal.SIGINT, signal_handler)
signal.signal(signal.SIGTERM, signal_handler)


def get_available_memory_mb() -> float:
    """Return available system RAM in MB."""
    try:
        with open("/proc/meminfo", "r") as f:
            for line in f:
                if line.startswith("MemAvailable:"):
                    parts = line.split()
                    return float(parts[1]) / 1024.0
    except Exception:
        pass
    return 4000.0


def get_effective_concurrency() -> int:
    """Determine effective concurrency based on env config and available system RAM."""
    try:
        env_val = int(os.environ.get("MAX_CONCURRENT_FLOW_BROWSERS", DEFAULT_MAX_CONCURRENT_BROWSERS))
    except ValueError:
        env_val = DEFAULT_MAX_CONCURRENT_BROWSERS

    avail_mb = get_available_memory_mb()
    if avail_mb < 1800.0 and env_val > 1:
        logger.warning(
            f"[ResourceGuard] Memori tersedia rendah ({avail_mb:.1f} MB < 1800 MB). "
            f"Membatasi concurrency ke 1 browser."
        )
        return 1
    return max(1, min(env_val, 4))


def stagger_browser_launch():
    """Ensure at least 4.0s gap between browser launches to avoid SOCKS5 / tunnel port congestion."""
    global _LAST_LAUNCH_TIME
    with _LAUNCH_LOCK:
        now = time.time()
        elapsed = now - _LAST_LAUNCH_TIME
        if elapsed < 4.0:
            sleep_time = 4.0 - elapsed
            logger.info(f"[LaunchStagger] Menunggu {sleep_time:.2f}s sebelum launch browser berikutnya...")
            time.sleep(sleep_time)
        _LAST_LAUNCH_TIME = time.time()


class AccountProfileLock:
    """Strict per-account profile directory lock to guarantee no two workers touch the same profile."""

    def __init__(self, account_id: int, lock_dir: Path | None = None):
        self.account_id = account_id
        self.lock_dir = Path(lock_dir) if lock_dir is not None else PROFILE_LOCK_DIR
        self.lock_path = self.lock_dir / f"flow_account_{account_id}.lock"
        self._fp = None

    def acquire(self) -> bool:
        try:
            self.lock_dir.mkdir(parents=True, exist_ok=True)
            self._fp = open(self.lock_path, "w")
            fcntl.flock(self._fp, fcntl.LOCK_EX | fcntl.LOCK_NB)
            return True
        except (BlockingIOError, OSError):
            if self._fp:
                try:
                    self._fp.close()
                except Exception:
                    pass
                self._fp = None
            return False

    def release(self):
        if self._fp:
            try:
                fcntl.flock(self._fp, fcntl.LOCK_UN)
                self._fp.close()
            except Exception:
                pass
            self._fp = None


class ProxyOfflineError(Exception):
    """Raised when SOCKS5 Android proxy connection fails or drops."""
    pass


class RateLimitError(Exception):
    """Raised when Google Flow returns a rate-limit / quota indicator."""
    pass


class DeterministicRejectionError(Exception):
    """Raised when Google Flow rejects the prompt itself (safety/policy/400-class).

    These failures are prompt-deterministic: retrying on another account cannot
    succeed, so they must terminate the job instead of failing over.
    """
    pass


class JobCancelledError(Exception):
    """Raised when a Flow job was cancelled by the client/UI while running."""
    pass


class JobDeadlineExceededError(Exception):
    """Raised when a Flow job exceeds the server-side 240s overall deadline."""
    pass


# Substrings that mark a provider-side rejection of the request itself. Matched
# case-insensitively against the sanitized error text.
_DETERMINISTIC_REJECTION_MARKERS = (
    "policy violation",
    "violates our policy",
    "prohibited content",
    "content policy",
    "safety filter",
    "blocked by safety",
    "unsafe content",
    "invalid argument",
    "invalid_argument",
    "bad request",
    "http 400",
    "status 400",
    "prompt rejected",
)


def classify_deterministic_rejection(error_msg: str) -> bool:
    """Classify an error as a prompt-deterministic provider rejection."""
    text = (error_msg or "").lower()
    return any(marker in text for marker in _DETERMINISTIC_REJECTION_MARKERS)


def is_deterministic_snapshot_error(error_msg: str) -> bool:
    """True when the error is a deterministic prompt/snapshot integrity error.

    Such errors are prompt-deterministic: retrying on another account cannot
    succeed, so they must terminate the job without penalizing/cooling
    down the account (no record_account_failure, no consecutive_failures).
    """
    text = (error_msg or "")
    return (
        "Prompt hash does not match immutable snapshot" in text
        or "Stored prompt differs from snapshot final_prompt" in text
        or "Stored canonical prompt hash does not match prompt" in text
        or "Stored snapshot does not match prompt_snapshot_hash" in text
        or "Stored prompt differs from immutable snapshot" in text
        or "differs from immutable snapshot" in text
        or "Embedded snapshot hash does not match" in text
        or "Legacy prompt hash alias does not match" in text
        or "Prompt snapshot exists without prompt_snapshot_hash" in text
        or "Prompt snapshot must be an object" in text
        or "Prompt snapshot is invalid JSON" in text
        or ("Stored envelope field " in text and " is missing" in text)
    )


def compute_retry_backoff_seconds(retry_count: int, *, base: float = 5.0, cap: float = 120.0) -> float:
    """Bounded exponential backoff with jitter for requeued Flow jobs."""
    exp = base * (2 ** max(0, int(retry_count)))
    jittered = exp * (0.75 + random.random() * 0.5)
    return round(min(cap, jittered), 2)


def ensure_worker_sqlite_schema(conn: sqlite3.Connection) -> None:
    """Idempotently ensure batch table and late-added flow_image_jobs columns exist on SQLite."""
    def _migrate(tx_conn: sqlite3.Connection) -> None:
        tx_conn.execute(
            """
            CREATE TABLE IF NOT EXISTS scene_render_batches (
                id CHAR(36) NOT NULL PRIMARY KEY,
                project_id CHAR(36) NOT NULL,
                status VARCHAR(20) NOT NULL DEFAULT 'running',
                provider VARCHAR(32) NOT NULL DEFAULT 'google_flow',
                overwrite BOOLEAN NOT NULL DEFAULT 1,
                delete_old_files BOOLEAN NOT NULL DEFAULT 1,
                total_scenes INTEGER NOT NULL DEFAULT 0,
                completed_scenes INTEGER NOT NULL DEFAULT 0,
                total_shots INTEGER NOT NULL DEFAULT 0,
                completed_shots INTEGER NOT NULL DEFAULT 0,
                failed_shots INTEGER NOT NULL DEFAULT 0,
                current_scene_index INTEGER NOT NULL DEFAULT 0,
                current_scene_id CHAR(36),
                current_scene_number INTEGER,
                current_shot_index INTEGER NOT NULL DEFAULT 0,
                current_shot_id CHAR(36),
                current_shot_number INTEGER,
                active_flow_job_id CHAR(36),
                last_error TEXT,
                created_at DATETIME NOT NULL,
                updated_at DATETIME NOT NULL,
                completed_at DATETIME
            )
            """
        )
        tx_conn.execute(
            "CREATE INDEX IF NOT EXISTS ix_scene_render_batches_project_id ON scene_render_batches (project_id)"
        )
        batch_cols = _get_table_columns(tx_conn, "scene_render_batches")
        if batch_cols and "failed_shots" not in batch_cols:
            tx_conn.execute(
                "ALTER TABLE scene_render_batches ADD COLUMN failed_shots INTEGER NOT NULL DEFAULT 0"
            )
        cols = _get_table_columns(tx_conn, "flow_image_jobs")
        if cols:
            if "failed_account_ids" not in cols:
                tx_conn.execute("ALTER TABLE flow_image_jobs ADD COLUMN failed_account_ids JSON NOT NULL DEFAULT '[]'")
            if "batch_id" not in cols:
                tx_conn.execute("ALTER TABLE flow_image_jobs ADD COLUMN batch_id CHAR(36)")
                tx_conn.execute("CREATE INDEX IF NOT EXISTS ix_flow_image_jobs_batch_id ON flow_image_jobs (batch_id)")
            if "depends_on_job_id" not in cols:
                tx_conn.execute("ALTER TABLE flow_image_jobs ADD COLUMN depends_on_job_id CHAR(36)")
                tx_conn.execute(
                    "CREATE INDEX IF NOT EXISTS ix_flow_image_jobs_depends_on_job_id ON flow_image_jobs (depends_on_job_id)"
                )
            if "ignore_existing_preview" not in cols:
                tx_conn.execute("ALTER TABLE flow_image_jobs ADD COLUMN ignore_existing_preview BOOLEAN NOT NULL DEFAULT 0")
            if "delete_old_file" not in cols:
                tx_conn.execute("ALTER TABLE flow_image_jobs ADD COLUMN delete_old_file BOOLEAN NOT NULL DEFAULT 0")
            if "next_retry_at" not in cols:
                tx_conn.execute("ALTER TABLE flow_image_jobs ADD COLUMN next_retry_at DATETIME")
            if "deadline_at" not in cols:
                tx_conn.execute("ALTER TABLE flow_image_jobs ADD COLUMN deadline_at DATETIME")
            if "attempt_deadline_at" not in cols:
                tx_conn.execute("ALTER TABLE flow_image_jobs ADD COLUMN attempt_deadline_at DATETIME")
            if "heartbeat_at" not in cols:
                tx_conn.execute("ALTER TABLE flow_image_jobs ADD COLUMN heartbeat_at DATETIME")
            if "artifact_checksum" not in cols:
                tx_conn.execute("ALTER TABLE flow_image_jobs ADD COLUMN artifact_checksum VARCHAR(64)")
            if "runtime_anchor_status_json" not in cols:
                tx_conn.execute("ALTER TABLE flow_image_jobs ADD COLUMN runtime_anchor_status_json JSON")

    run_sqlite_immediate_tx(conn, _migrate)


def backfill_prompt_snapshot_alignment(conn: sqlite3.Connection) -> int:
    """Backfill job.prompt from prompt_snapshot.final_prompt for pending legacy rows.

    Only updates active/pending rows (`queued`, `processing`, `waiting_parent`)
    so completed/failed historical rows are never mutated unnecessarily on
    worker restarts. Emits a single summary log instead of per-row noise.
    """
    updated = 0
    rows = conn.execute(
        """
        SELECT id, prompt, prompt_snapshot
        FROM flow_image_jobs
        WHERE prompt_snapshot IS NOT NULL
          AND status IN ('queued', 'processing', 'waiting_parent')
        """
    ).fetchall()
    for row in rows:
        jid = str(row["id"])
        snap_raw = row["prompt_snapshot"]
        try:
            snap = json.loads(snap_raw) if isinstance(snap_raw, str) else snap_raw
        except Exception:
            continue
        if not isinstance(snap, dict):
            continue
        final_prompt = snap.get("final_prompt")
        if not final_prompt or final_prompt == row["prompt"]:
            continue
        cur = conn.execute(
            "UPDATE flow_image_jobs SET prompt = ? WHERE id = ?",
            (final_prompt, jid),
        )
        if cur.rowcount > 0:
            updated += 1
    if updated > 0:
        logger.warning(
            f"[PromptBackfill] {updated} pending job(s) diselaraskan ke snapshot.final_prompt."
        )
    return updated


def get_db_connection() -> sqlite3.Connection:
    conn = sqlite3.connect(str(DB_PATH), timeout=20.0)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode=WAL;")
    conn.execute("PRAGMA synchronous=NORMAL;")
    conn.execute("PRAGMA busy_timeout=15000;")
    return conn


def load_selectors() -> dict[str, Any]:
    if not CONFIG_PATH.exists():
        logger.error(f"Selectors config not found at {CONFIG_PATH}")
        return {}
    with open(CONFIG_PATH, "r", encoding="utf-8") as f:
        return json.load(f)


def get_flow_settings(conn: sqlite3.Connection) -> dict[str, str]:
    cursor = conn.cursor()
    cursor.execute("SELECT key, value FROM flow_settings")
    rows = cursor.fetchall()
    return {row["key"]: row["value"] for row in rows}


def reset_daily_counts_if_needed(conn: sqlite3.Connection):
    today_wib = datetime.now(WIB_TZ).strftime("%Y-%m-%d")
    run_sqlite_immediate_tx(
        conn,
        lambda c: c.execute(
            """
            UPDATE flow_accounts
            SET daily_count = 0, last_reset_date = ?
            WHERE last_reset_date != ?
            """,
            (today_wib, today_wib),
        ),
    )


def auto_recover_cooldown_accounts(conn: sqlite3.Connection):
    now_utc = datetime.now(timezone.utc).isoformat()
    run_sqlite_immediate_tx(
        conn,
        lambda c: c.execute(
            """
            UPDATE flow_accounts
            SET status = 'active', cooldown_until = NULL, consecutive_failures = 0
            WHERE status = 'cooldown'
              AND cooldown_until IS NOT NULL
              AND cooldown_until <= ?
            """,
            (now_utc,),
        ),
    )


def recover_all_busy_accounts_on_startup(conn: sqlite3.Connection):
    """Reset all accounts marked 'busy' to 'active' and account stranded processing jobs on startup."""
    now_utc = datetime.now(timezone.utc)
    now_iso = now_utc.isoformat()

    def _tx(c: sqlite3.Connection) -> tuple[int, int, int]:
        cursor = c.cursor()
        cursor.execute(
            """
            UPDATE flow_accounts
            SET status = 'active', updated_at = ?
            WHERE status = 'busy'
            """,
            (now_iso,),
        )
        acc_cnt = cursor.rowcount

        cols = _get_table_columns(c, "flow_image_jobs")
        has_assigned = "assigned_account_id" in cols
        has_retry = "retry_count" in cols
        has_max_retry = "max_retries" in cols
        has_next_retry = "next_retry_at" in cols

        select_fields = ["id"]
        if has_assigned:
            select_fields.append("assigned_account_id")
        if has_retry:
            select_fields.append("retry_count")
        if has_max_retry:
            select_fields.append("max_retries")

        cursor.execute(f"SELECT {', '.join(select_fields)} FROM flow_image_jobs WHERE status = 'processing'")
        rows = cursor.fetchall()
        requeued_cnt = 0
        failed_cnt = 0
        for row in rows:
            jid = str(row["id"])
            acc_id = row["assigned_account_id"] if has_assigned else None
            if acc_id is not None:
                record_failed_account_for_job(jid, int(acc_id), conn=c)
            current_retry = int(row["retry_count"] or 0) if has_retry else 0
            max_retries = int(row["max_retries"] or 0) if has_max_retry else 3
            if has_max_retry and current_retry >= max_retries:
                final_err = (
                    f"[RETRY_BUDGET_EXHAUSTED] Startup recovery: job {jid} exceeded retry budget "
                    f"({current_retry}/{max_retries})."
                )
                c.execute(
                    """
                    UPDATE flow_image_jobs
                    SET status = 'failed', assigned_account_id = NULL, started_at = NULL,
                        error_message = ?, completed_at = ?
                    WHERE id = ? AND status = 'processing'
                    """,
                    (final_err, now_iso, jid),
                )
                clear_failed_accounts_for_job(jid)
                advance_render_batch_on_job_terminal(c, jid, "failed", final_err)
                failed_cnt += 1
            else:
                set_clauses = ["status = 'queued'"]
                params: list[Any] = []
                if has_assigned:
                    set_clauses.append("assigned_account_id = NULL")
                if "started_at" in cols:
                    set_clauses.append("started_at = NULL")
                if has_retry:
                    set_clauses.append("retry_count = COALESCE(retry_count, 0) + 1")
                if has_next_retry:
                    backoff_s = compute_retry_backoff_seconds(current_retry)
                    set_clauses.append("next_retry_at = ?")
                    params.append((now_utc + timedelta(seconds=backoff_s)).isoformat())
                params.append(jid)
                c.execute(
                    f"UPDATE flow_image_jobs SET {', '.join(set_clauses)} WHERE id = ? AND status = 'processing'",
                    tuple(params),
                )
                requeued_cnt += 1
        return acc_cnt, requeued_cnt, failed_cnt

    acc_count, job_count, failed_count = run_sqlite_immediate_tx(conn, _tx)
    logger.info(
        f"Startup Recovery: {acc_count} akun 'busy' di-reset ke 'active', "
        f"{job_count} job 'processing' dikembalikan ke 'queued', {failed_count} failed (retry exhausted)."
    )


def cleanup_stale_busy_accounts(conn: sqlite3.Connection, stale_threshold_minutes: int = 6):
    """Recover accounts stuck in 'busy' status for longer than threshold without active progress."""
    now_utc = datetime.now(timezone.utc)
    cutoff = (now_utc - timedelta(minutes=stale_threshold_minutes)).isoformat()

    def _tx(c: sqlite3.Connection) -> int:
        cursor = c.cursor()
        cursor.execute(
            """
            UPDATE flow_accounts
            SET status = 'active', updated_at = ?
            WHERE status = 'busy'
              AND updated_at <= ?
            """,
            (now_utc.isoformat(), cutoff),
        )
        return cursor.rowcount

    cleaned = run_sqlite_immediate_tx(conn, _tx)
    if cleaned > 0:
        logger.warning(
            f"Cleanup Stale Busy: Membebaskan {cleaned} akun 'busy' stale (> {stale_threshold_minutes}m)."
        )


def _parse_iso_utc(raw: Any) -> datetime | None:
    if not raw:
        return None
    try:
        dt = datetime.fromisoformat(str(raw).replace("Z", "+00:00"))
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return dt
    except Exception:
        return None


def touch_job_heartbeat(
    conn: sqlite3.Connection,
    job_id: str,
    *,
    now: datetime | None = None,
) -> bool:
    """Refresh per-attempt heartbeat_at for an actively executing 'processing' job."""
    now_iso = (now or datetime.now(timezone.utc)).isoformat()
    cols = _get_table_columns(conn, "flow_image_jobs")
    if "heartbeat_at" not in cols:
        return False

    def _hb_tx(tx_conn: sqlite3.Connection) -> bool:
        cur = tx_conn.execute(
            "UPDATE flow_image_jobs SET heartbeat_at = ? WHERE id = ? AND status = 'processing'",
            (now_iso, str(job_id)),
        )
        return cur.rowcount > 0

    try:
        return bool(run_sqlite_immediate_tx(conn, _hb_tx))
    except Exception:
        return False


def enforce_processing_job_deadlines(
    conn: sqlite3.Connection,
    deadline_seconds: int = JOB_OVERALL_DEADLINE_SECONDS,
    *,
    now: datetime | None = None,
    heartbeat_stale_seconds: int = ATTEMPT_HEARTBEAT_STALE_SECONDS,
) -> int:
    """Transition orphaned 'processing' jobs past their active attempt deadline to terminal 'failed'.

    Phase 30B (BUG-04):
    - Never fails jobs actively executing in-process (jid in active_ids).
    - Never fails jobs with a fresh DB heartbeat_at (protects cross-process active workers).
    - Evaluates per-attempt attempt_deadline_at before legacy deadline_at / started_at.
    - Uses atomic conditional UPDATE so 'completed' / 'cancelled' / active rows cannot be clobbered.
    """
    now_utc = now or datetime.now(timezone.utc)
    now_iso = now_utc.isoformat()
    hb_cutoff_dt = now_utc - timedelta(seconds=heartbeat_stale_seconds)
    hb_cutoff_iso = hb_cutoff_dt.isoformat()

    def _deadline_tx(tx_conn: sqlite3.Connection) -> int:
        cols = _get_table_columns(tx_conn, "flow_image_jobs")
        has_deadline_col = "deadline_at" in cols
        has_attempt_deadline_col = "attempt_deadline_at" in cols
        has_heartbeat_col = "heartbeat_at" in cols
        has_assigned = "assigned_account_id" in cols
        select_fields = ["id", "started_at"]
        if has_deadline_col:
            select_fields.append("deadline_at")
        if has_attempt_deadline_col:
            select_fields.append("attempt_deadline_at")
        if has_heartbeat_col:
            select_fields.append("heartbeat_at")
        if has_assigned:
            select_fields.append("assigned_account_id")

        rows = tx_conn.execute(
            f"SELECT {', '.join(select_fields)} FROM flow_image_jobs WHERE status = 'processing'"
        ).fetchall()
        active_ids = get_active_processing_job_ids()
        expired = 0

        for row in rows:
            jid = str(row["id"])
            if jid in active_ids:
                continue

            if has_heartbeat_col:
                hb_dt = _parse_iso_utc(row["heartbeat_at"])
                if hb_dt is not None and hb_dt > hb_cutoff_dt:
                    continue

            attempt_dl_dt = _parse_iso_utc(row["attempt_deadline_at"]) if has_attempt_deadline_col else None
            deadline_dt = _parse_iso_utc(row["deadline_at"]) if has_deadline_col else None
            started_dt = _parse_iso_utc(row["started_at"])
            effective_dl_dt = attempt_dl_dt or deadline_dt

            is_expired = False
            if effective_dl_dt is not None:
                is_expired = now_utc >= effective_dl_dt
            elif started_dt is not None:
                is_expired = (now_utc - started_dt).total_seconds() >= deadline_seconds

            if not is_expired:
                continue

            err_msg = (
                f"[JOB_DEADLINE_EXCEEDED] Job {jid} melebihi batas waktu server ({deadline_seconds}s) "
                f"saat status processing."
            )
            if has_heartbeat_col:
                cur = tx_conn.execute(
                    """
                    UPDATE flow_image_jobs
                    SET status = 'failed',
                        error_message = ?,
                        completed_at = ?
                    WHERE id = ?
                      AND status = 'processing'
                      AND (heartbeat_at IS NULL OR heartbeat_at <= ?)
                    """,
                    (err_msg, now_iso, jid, hb_cutoff_iso),
                )
            else:
                cur = tx_conn.execute(
                    """
                    UPDATE flow_image_jobs
                    SET status = 'failed',
                        error_message = ?,
                        completed_at = ?
                    WHERE id = ? AND status = 'processing'
                    """,
                    (err_msg, now_iso, jid),
                )
            if cur.rowcount > 0:
                expired += 1
                clear_failed_accounts_for_job(jid)
                advance_render_batch_on_job_terminal(tx_conn, jid, "failed", err_msg)
                acc_id = row["assigned_account_id"] if has_assigned else None
                if acc_id is not None and _table_exists(tx_conn, "flow_accounts"):
                    tx_conn.execute(
                        "UPDATE flow_accounts SET status = 'active', updated_at = ? WHERE id = ? AND status = 'busy'",
                        (now_iso, int(acc_id)),
                    )

        return expired

    timed_out = run_sqlite_immediate_tx(conn, _deadline_tx)
    if timed_out > 0:
        record_flow_metric("jobs_timed_out", timed_out)
        record_flow_metric("jobs_failed", timed_out)
        record_flow_metric("jobs_running", -timed_out)
        logger.error(
            f"[JobDeadline] {timed_out} job 'processing' melewati deadline {deadline_seconds}s -> failed (JOB_DEADLINE_EXCEEDED)."
        )
    return timed_out


def requeue_stale_processing_jobs(
    conn: sqlite3.Connection,
    stale_threshold_minutes: float = STALE_PROCESSING_THRESHOLD_MINUTES,
    *,
    now: datetime | None = None,
) -> int:
    """Atomically requeue stale 'processing' jobs not actively tracked, recording failed account & retry_count."""
    now_utc = now or datetime.now(timezone.utc)
    cutoff_dt = now_utc - timedelta(minutes=stale_threshold_minutes)
    cutoff_iso = cutoff_dt.isoformat()
    now_iso = now_utc.isoformat()

    def _requeue_tx(tx_conn: sqlite3.Connection) -> int:
        active_ids = get_active_processing_job_ids()
        cols = _get_table_columns(tx_conn, "flow_image_jobs")
        has_assigned = "assigned_account_id" in cols
        has_retry = "retry_count" in cols
        has_max_retry = "max_retries" in cols
        has_next_retry = "next_retry_at" in cols

        select_fields = ["id", "started_at"]
        if has_assigned:
            select_fields.append("assigned_account_id")
        if has_retry:
            select_fields.append("retry_count")
        if has_max_retry:
            select_fields.append("max_retries")

        cursor = tx_conn.cursor()
        cursor.execute(
            f"""
            SELECT {', '.join(select_fields)}
            FROM flow_image_jobs
            WHERE status = 'processing'
            """
        )
        stale_rows: list[sqlite3.Row] = []
        for row in cursor.fetchall():
            jid = str(row["id"])
            if jid in active_ids:
                continue
            started_raw = row["started_at"]
            if not started_raw:
                # Stranded processing row with missing started_at and no live worker thread.
                stale_rows.append(row)
                continue
            started_dt = _parse_iso_utc(started_raw)
            is_stale = (started_dt <= cutoff_dt) if started_dt is not None else (str(started_raw) <= cutoff_iso)
            if is_stale:
                stale_rows.append(row)

        if not stale_rows:
            return 0

        requeued_cnt = 0
        for row in stale_rows:
            jid = str(row["id"])
            acc_id = row["assigned_account_id"] if has_assigned else None
            if acc_id is not None:
                record_failed_account_for_job(jid, int(acc_id), conn=tx_conn)

            current_retry = int(row["retry_count"] or 0) if has_retry else 0
            max_retries = int(row["max_retries"] or 0) if has_max_retry else 3
            if has_max_retry and current_retry >= max_retries:
                final_err = (
                    f"[RETRY_BUDGET_EXHAUSTED] Stale processing job {jid} gagal permanen setelah {current_retry} retry "
                    f"(max_retries={max_retries})."
                )
                cursor.execute(
                    """
                    UPDATE flow_image_jobs
                    SET status = 'failed',
                        assigned_account_id = NULL,
                        started_at = NULL,
                        error_message = ?,
                        completed_at = ?
                    WHERE id = ? AND status = 'processing'
                    """,
                    (final_err, now_iso, jid),
                )
                clear_failed_accounts_for_job(jid)
                advance_render_batch_on_job_terminal(tx_conn, jid, "failed", final_err)
                if acc_id is not None and jid not in active_ids and _table_exists(tx_conn, "flow_accounts"):
                    tx_conn.execute(
                        "UPDATE flow_accounts SET status = 'active', updated_at = ? WHERE id = ? AND status = 'busy'",
                        (now_iso, int(acc_id)),
                    )
                continue

            set_clauses = [
                "status = 'queued'",
                "assigned_account_id = NULL",
                "started_at = NULL",
            ]
            params: list[Any] = []
            if has_retry:
                set_clauses.append("retry_count = COALESCE(retry_count, 0) + 1")
            if has_next_retry:
                backoff_s = compute_retry_backoff_seconds(current_retry)
                set_clauses.append("next_retry_at = ?")
                params.append((now_utc + timedelta(seconds=backoff_s)).isoformat())
            params.append(jid)

            cursor.execute(
                f"UPDATE flow_image_jobs SET {', '.join(set_clauses)} WHERE id = ? AND status = 'processing'",
                tuple(params),
            )
            if cursor.rowcount > 0:
                requeued_cnt += 1
        return requeued_cnt

    requeued = run_sqlite_immediate_tx(conn, _requeue_tx)
    if requeued > 0:
        record_flow_metric("lease_recoveries", requeued)
        logger.warning(
            f"Requeue Stale Processing: Mengembalikan {requeued} job 'processing' stale (> {stale_threshold_minutes}m) ke 'queued'."
        )
    return requeued


def touch_account_busy_timestamp(conn: sqlite3.Connection, account_id: int) -> None:
    """Refresh flow_accounts.updated_at between Phase 1 and Phase 2 to prevent stale-busy reclamation."""
    now_iso = datetime.now(timezone.utc).isoformat()
    try:
        run_sqlite_immediate_tx(
            conn,
            lambda c: c.execute(
                """
                UPDATE flow_accounts
                SET updated_at = ?
                WHERE id = ? AND status = 'busy'
                """,
                (now_iso, account_id),
            ),
        )
    except Exception:
        pass


def _finalize_unrecoverable_queued_job(
    conn: sqlite3.Connection,
    job: sqlite3.Row,
    failed_accounts: set[int],
) -> None:
    """Mark a queued retry job as failed if no viable untried active/busy accounts remain."""
    job_id = str(job["id"])
    pref_id = job["preferred_account_id"] if "preferred_account_id" in job.keys() else None
    cursor = conn.cursor()
    cursor.execute("SELECT id FROM flow_accounts WHERE status IN ('active', 'busy')")
    viable_ids = [
        r["id"] for r in cursor.fetchall()
        if r["id"] not in failed_accounts and (not pref_id or r["id"] == pref_id)
    ]
    if viable_ids:
        return

    order_list = get_failed_account_order_for_job(job_id, conn=conn)
    tried_str = ", ".join(f"Akun #{aid}" for aid in order_list) if order_list else "tidak ada akun aktif"
    prev_err = (job["error_message"] if "error_message" in job.keys() else None) or "Tidak ada akun Google Flow aktif yang tersisa."
    final_err = f"Gagal di semua akun Google Flow yang dicoba ({tried_str}): {prev_err}"
    update_job_status(conn, job_id, "failed", error_message=final_err)
    clear_failed_accounts_for_job(job_id)
    advance_render_batch_on_job_terminal(conn, job_id, "failed", final_err)
    logger.error(f"[FailoverExhausted] Job {job_id} tidak memiliki sisa akun aktif; ditandai failed ({tried_str}).")


def _is_job_backoff_pending(job: sqlite3.Row, now_utc: datetime) -> bool:
    """Return True if a queued job has next_retry_at strictly in the future."""
    if "next_retry_at" not in job.keys():
        return False
    next_retry_dt = _parse_iso_utc(job["next_retry_at"])
    return next_retry_dt is not None and next_retry_dt > now_utc


def claim_next_job_and_lock_account(
    conn: sqlite3.Connection,
    *,
    now: datetime | None = None,
    respect_backoff: bool = False,
) -> tuple[sqlite3.Row | None, sqlite3.Row | None, AccountProfileLock | None]:
    """Atomically claim the next queued job and acquire exclusive profile flock for an eligible active account."""
    effective_now = now or datetime.now(timezone.utc)
    cursor = conn.cursor()
    job_cols = _get_table_columns(conn, "flow_image_jobs")
    has_deadline_col = "deadline_at" in job_cols
    has_attempt_deadline_col = "attempt_deadline_at" in job_cols
    has_heartbeat_col = "heartbeat_at" in job_cols
    has_next_retry_col = "next_retry_at" in job_cols

    role_expr = "CASE WHEN (character_id IS NULL AND target_type IS NULL AND asset_slot IS NULL AND state_id IS NULL) THEN 0 ELSE 1 END"
    if has_next_retry_col:
        now_iso_filter = effective_now.isoformat()
        retry_expr = "CASE WHEN (next_retry_at IS NULL OR next_retry_at <= ?) THEN 0 ELSE 1 END"
        cursor.execute(
            f"""
            SELECT * FROM flow_image_jobs
            WHERE status = 'queued'
            ORDER BY
                {retry_expr} ASC,
                {role_expr} ASC,
                created_at ASC
            LIMIT 100
            """,
            (now_iso_filter,),
        )
    else:
        cursor.execute(
            f"""
            SELECT * FROM flow_image_jobs
            WHERE status = 'queued'
            ORDER BY
                {role_expr} ASC,
                created_at ASC
            LIMIT 100
            """,
        )
    jobs = cursor.fetchall()
    if not jobs:
        return None, None, None

    cursor.execute(
        """
        SELECT * FROM flow_accounts
        WHERE status = 'active'
        ORDER BY
            CASE WHEN last_used_at IS NULL THEN 0 ELSE 1 END ASC,
            last_used_at ASC,
            id ASC
        """
    )
    active_accounts = cursor.fetchall()

    for job in jobs:
        if respect_backoff and _is_job_backoff_pending(job, effective_now):
            continue
        job_id = str(job["id"])
        failed_accounts = get_failed_accounts_for_job(job_id, conn=conn)
        pref_id = job["preferred_account_id"] if "preferred_account_id" in job.keys() else None
        candidate_accounts = [
            a for a in active_accounts
            if a["id"] not in failed_accounts and (not pref_id or a["id"] == pref_id)
        ]

        if not candidate_accounts:
            retry_count = int(job["retry_count"] or 0) if "retry_count" in job.keys() else 0
            if failed_accounts or retry_count > 0:
                _finalize_unrecoverable_queued_job(conn, job, failed_accounts)
            continue

        for acc in candidate_accounts:
            acc_id = acc["id"]
            lock = AccountProfileLock(acc_id)
            if not lock.acquire():
                # Profile directory is currently locked by another worker
                continue

            try:
                def _claim_tx(tx_conn: sqlite3.Connection) -> str:
                    tx_cur = tx_conn.cursor()
                    tx_cur.execute("SELECT status FROM flow_accounts WHERE id = ?", (acc_id,))
                    row = tx_cur.fetchone()
                    if not row or row["status"] != "active":
                        return "account_unavailable"

                    claim_dt = now or datetime.now(timezone.utc)
                    now_iso = claim_dt.isoformat()
                    deadline_iso = (claim_dt + timedelta(seconds=JOB_OVERALL_DEADLINE_SECONDS)).isoformat()
                    set_parts = ["status = 'processing'", "assigned_account_id = ?", "started_at = ?"]
                    set_params: list[Any] = [acc_id, now_iso]
                    if has_deadline_col:
                        # Phase 30B (BUG-04): Fresh deadline per attempt (never pinned to attempt #1).
                        set_parts.append("deadline_at = ?")
                        set_params.append(deadline_iso)
                    if has_attempt_deadline_col:
                        set_parts.append("attempt_deadline_at = ?")
                        set_params.append(deadline_iso)
                    if has_heartbeat_col:
                        set_parts.append("heartbeat_at = ?")
                        set_params.append(now_iso)
                    set_params.append(job["id"])
                    tx_cur.execute(
                        f"""
                        UPDATE flow_image_jobs
                        SET {', '.join(set_parts)}
                        WHERE id = ? AND status = 'queued'
                        """,
                        tuple(set_params),
                    )
                    if tx_cur.rowcount == 0:
                        return "job_already_claimed"

                    tx_cur.execute(
                        """
                        UPDATE flow_accounts
                        SET status = 'busy', updated_at = ?
                        WHERE id = ?
                        """,
                        (now_iso, acc_id),
                    )
                    return "claimed"

                outcome = run_sqlite_immediate_tx(conn, _claim_tx)
                if outcome == "account_unavailable":
                    lock.release()
                    continue
                if outcome == "job_already_claimed":
                    lock.release()
                    break

                record_flow_metric("jobs_running", 1)
                logger.info(
                    f"[AtomicClaim] Job {job['id']} assigned to Akun #{acc_id} "
                    f"({acc['label']}) with exclusive profile lock."
                )
                return job, acc, lock

            except Exception as e:
                lock.release()
                logger.warning(f"Atomic claim exception: {e}")
                continue

    return None, None, None


def claim_job_for_specific_account(
    conn: sqlite3.Connection,
    account_id: int,
    character_id: str | None = None,
    *,
    now: datetime | None = None,
    respect_backoff: bool = False,
) -> sqlite3.Row | None:
    """Atomically claim the next queued job eligible for a currently held warm account.
    Enforces strict character isolation and excludes jobs that already failed on account_id.
    """
    effective_now = now or datetime.now(timezone.utc)

    def _warm_claim_tx(tx_conn: sqlite3.Connection) -> sqlite3.Row | None:
        job_cols = _get_table_columns(tx_conn, "flow_image_jobs")
        has_deadline_col = "deadline_at" in job_cols
        has_attempt_deadline_col = "attempt_deadline_at" in job_cols
        has_heartbeat_col = "heartbeat_at" in job_cols
        cursor = tx_conn.cursor()
        if character_id:
            cursor.execute(
                """
                SELECT * FROM flow_image_jobs
                WHERE status = 'queued'
                  AND (preferred_account_id IS NULL OR preferred_account_id = ?)
                  AND character_id = ?
                ORDER BY created_at ASC
                LIMIT 50
                """,
                (account_id, character_id),
            )
        else:
            cursor.execute(
                """
                SELECT * FROM flow_image_jobs
                WHERE status = 'queued'
                  AND (preferred_account_id IS NULL OR preferred_account_id = ?)
                ORDER BY
                    CASE WHEN (character_id IS NULL AND target_type IS NULL AND asset_slot IS NULL AND state_id IS NULL) THEN 0 ELSE 1 END ASC,
                    created_at ASC
                LIMIT 50
                """,
                (account_id,),
            )
        jobs = cursor.fetchall()
        for job in jobs:
            if respect_backoff and _is_job_backoff_pending(job, effective_now):
                continue
            job_id = str(job["id"])
            if account_id in get_failed_accounts_for_job(job_id, conn=tx_conn):
                continue

            claim_dt = now or datetime.now(timezone.utc)
            now_iso = claim_dt.isoformat()
            deadline_iso = (claim_dt + timedelta(seconds=JOB_OVERALL_DEADLINE_SECONDS)).isoformat()
            set_parts = ["status = 'processing'", "assigned_account_id = ?", "started_at = ?"]
            set_params: list[Any] = [account_id, now_iso]
            if has_deadline_col:
                # Phase 30B (BUG-04): Fresh deadline per attempt (never pinned to attempt #1).
                set_parts.append("deadline_at = ?")
                set_params.append(deadline_iso)
            if has_attempt_deadline_col:
                set_parts.append("attempt_deadline_at = ?")
                set_params.append(deadline_iso)
            if has_heartbeat_col:
                set_parts.append("heartbeat_at = ?")
                set_params.append(now_iso)
            set_params.append(job["id"])
            cursor.execute(
                f"""
                UPDATE flow_image_jobs
                SET {', '.join(set_parts)}
                WHERE id = ? AND status = 'queued'
                """,
                tuple(set_params),
            )
            if cursor.rowcount > 0:
                cursor.execute(
                    """
                    UPDATE flow_accounts
                    SET status = 'busy', updated_at = ?
                    WHERE id = ?
                    """,
                    (now_iso, account_id),
                )
                logger.info(
                    f"[WarmClaim] Job {job['id']} (char={job['character_id']}) claimed by warm Akun #{account_id}."
                )
                return job
        return None

    return run_sqlite_immediate_tx(conn, _warm_claim_tx)


def release_unstarted_claimed_job(conn: sqlite3.Connection, job_id: str) -> bool:
    """Release a claimed 'processing' job back to 'queued' if execution did not start."""
    def _release_tx(tx_conn: sqlite3.Connection) -> bool:
        cursor = tx_conn.cursor()
        cursor.execute(
            """
            UPDATE flow_image_jobs
            SET status = 'queued',
                assigned_account_id = NULL,
                started_at = NULL
            WHERE id = ? AND status = 'processing'
            """,
            (str(job_id),),
        )
        return cursor.rowcount > 0

    released = run_sqlite_immediate_tx(conn, _release_tx)
    if released:
        logger.info(f"[ReleaseUnstarted] Job {job_id} dikembalikan dari 'processing' ke 'queued'.")
    return released


def claim_warm_subsequent_job(
    conn: sqlite3.Connection,
    account_id: int,
    *,
    warm_batch_count: int,
    max_batch_size: int,
    character_id: str | None = None,
    now: datetime | None = None,
    respect_backoff: bool = False,
) -> sqlite3.Row | None:
    """Claim a subsequent warm-session job only when warm_batch_count < max_batch_size."""
    if warm_batch_count >= max_batch_size:
        return None
    return claim_job_for_specific_account(
        conn,
        account_id,
        character_id=character_id,
        now=now,
        respect_backoff=respect_backoff,
    )


def has_queued_jobs_for_other_accounts(
    conn: sqlite3.Connection,
    current_account_id: int,
    current_character_id: str | None = None,
) -> bool:
    """Check if queued jobs exist that could run on other accounts, for other characters, or failed on current account."""
    cursor = conn.cursor()
    cursor.execute(
        """
        SELECT id, preferred_account_id, character_id FROM flow_image_jobs
        WHERE status = 'queued'
        LIMIT 100
        """
    )
    for row in cursor.fetchall():
        job_id = str(row["id"])
        pref_id = row["preferred_account_id"]
        job_char = str(row["character_id"]) if row["character_id"] else None
        if pref_id is not None and pref_id != current_account_id:
            return True
        if current_character_id and job_char != current_character_id:
            return True
        if current_account_id in get_failed_accounts_for_job(job_id, conn=conn):
            return True
        if not current_character_id and pref_id is None:
            return True
    return False


def mark_account_status(
    conn: sqlite3.Connection,
    account_id: int,
    status: str,
    last_error: str | None = None,
    cooldown_minutes: int = 15,
):
    now_utc = datetime.now(timezone.utc)
    cooldown_until = None
    if status == "cooldown":
        cooldown_until = (now_utc + timedelta(minutes=cooldown_minutes)).isoformat()

    def _mark_tx(tx_conn: sqlite3.Connection) -> None:
        if status == "cooldown":
            tx_conn.execute(
                """
                UPDATE flow_accounts
                SET status = ?, cooldown_until = ?, last_error = ?, updated_at = ?
                WHERE id = ?
                """,
                (status, cooldown_until, last_error, now_utc.isoformat(), account_id),
            )
        elif status == "need_relogin":
            tx_conn.execute(
                """
                UPDATE flow_accounts
                SET status = ?, last_error = ?, updated_at = ?
                WHERE id = ?
                """,
                (status, last_error, now_utc.isoformat(), account_id),
            )
        else:
            tx_conn.execute(
                """
                UPDATE flow_accounts
                SET status = ?, updated_at = ?
                WHERE id = ?
                """,
                (status, now_utc.isoformat(), account_id),
            )

    run_sqlite_immediate_tx(conn, _mark_tx)


def normalize_asset_slot(slot: str | None) -> str:
    norm = (slot or "closeup").lower().strip()
    if norm in ("closeup", "close_up", "headshot", "portrait", "master_closeup", "slot_1"):
        return "closeup"
    if norm in ("three_quarter", "3/4", "threequarter"):
        return "three_quarter"
    if norm in ("tpose", "sheet_tpose", "t_pose"):
        return "tpose"
    if norm in ("action", "sheet_action"):
        return "action"
    if norm in ("expression", "sheet_expression"):
        return "expression"
    if norm in ("back", "turnaround_back"):
        return "back"
    if norm == "side":
        return "side"
    return "front"


def _resolve_image_disk_path(image_url: str | None) -> Path | None:
    """Resolve /media/images/<file> or local filesystem path to an existing file on disk."""
    if not image_url:
        return None
    clean = image_url.split("?")[0].strip()
    if clean.startswith("/media/images/"):
        rel_name = Path(clean.replace("/media/images/", "", 1)).name
        cand = MEDIA_DIR / rel_name
        if cand.exists() and cand.is_file():
            return cand
    p = Path(clean)
    if p.exists() and p.is_file():
        return p
    return None


def _read_local_image_dimensions(image_url: str | None) -> tuple[int, int] | None:
    """Inspect saved output image dimensions (width, height) via Pillow."""
    disk_path = _resolve_image_disk_path(image_url)
    if not disk_path:
        return None
    try:
        with Image.open(disk_path) as im:
            return im.size
    except Exception:
        return None


def validate_image_bytes(
    raw_image: bytes,
    *,
    allowed_mimes: frozenset[str] = ALLOWED_IMAGE_MIME_TYPES,
    min_width: int = MIN_ARTIFACT_DIMENSION,
    min_height: int = MIN_ARTIFACT_DIMENSION,
    max_width: int = MAX_ARTIFACT_DIMENSION,
    max_height: int = MAX_ARTIFACT_DIMENSION,
) -> dict[str, Any]:
    """Validate image bytes against MIME allowlist, dimension bounds, and Pillow bitstream integrity."""
    if not raw_image:
        raise ValueError("Image artifact payload is empty")

    with Image.open(io.BytesIO(raw_image)) as opened:
        fmt = (opened.format or "").upper()
        mime_type = _FORMAT_TO_MIME.get(fmt)
        if fmt not in ALLOWED_IMAGE_FORMATS or mime_type not in allowed_mimes:
            raise ValueError(f"Disallowed image format/MIME: format={fmt!r}, mime={mime_type!r}")
        width, height = opened.size
        if width < min_width or height < min_height or width > max_width or height > max_height:
            raise ValueError(
                f"Image dimensions {width}x{height} out of allowed bounds "
                f"[{min_width}..{max_width}]x[{min_height}..{max_height}]"
            )

    with Image.open(io.BytesIO(raw_image)) as verifier:
        verifier.verify()
    with Image.open(io.BytesIO(raw_image)) as loader:
        loader.load()

    return {
        "format": fmt,
        "mime_type": mime_type,
        "width": width,
        "height": height,
        "size_bytes": len(raw_image),
    }


def validate_image_artifact_file(
    file_path: Path,
    *,
    expected_checksum: str | None = None,
    allowed_mimes: frozenset[str] = ALLOWED_IMAGE_MIME_TYPES,
    min_width: int = MIN_ARTIFACT_DIMENSION,
    min_height: int = MIN_ARTIFACT_DIMENSION,
) -> dict[str, Any]:
    """Validate an image artifact on disk (MIME, dimensions, integrity, SHA-256 checksum)."""
    if not file_path or not file_path.exists() or not file_path.is_file():
        raise FileNotFoundError(f"Artifact file missing on disk: {file_path}")
    raw_bytes = file_path.read_bytes()
    meta = validate_image_bytes(
        raw_bytes,
        allowed_mimes=allowed_mimes,
        min_width=min_width,
        min_height=min_height,
    )
    checksum = hashlib.sha256(raw_bytes).hexdigest()
    if expected_checksum and checksum != expected_checksum:
        raise ValueError(f"Artifact checksum mismatch for {file_path.name}")
    meta["checksum"] = checksum
    meta["path"] = str(file_path)
    return meta


def save_flow_image_jpeg(raw_image: bytes, dest_path: Path, quality: int = 95) -> tuple[int, int]:
    """Validate image bytes, write JPEG to a temp file, verify integrity, and atomically rename."""
    validate_image_bytes(raw_image)
    dest_path = Path(dest_path)
    dest_path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(
        prefix=f".{dest_path.stem}.",
        suffix=".tmp.jpg",
        dir=str(dest_path.parent),
    )
    os.close(fd)
    tmp_path = Path(tmp_name)
    try:
        with Image.open(io.BytesIO(raw_image)) as opened:
            rgb_img = opened.convert("RGB")
            dims = rgb_img.size
            with open(tmp_path, "wb") as out_f:
                rgb_img.save(out_f, format="JPEG", quality=quality, optimize=True)
                out_f.flush()
                try:
                    os.fsync(out_f.fileno())
                except OSError:
                    pass
        validate_image_artifact_file(tmp_path, allowed_mimes=frozenset({"image/jpeg"}))
        os.chmod(tmp_path, 0o644)
        os.replace(tmp_path, dest_path)
        return dims
    except Exception:
        tmp_path.unlink(missing_ok=True)
        raise


def _maybe_mark_scene_completed_if_all_shots_rendered(conn: sqlite3.Connection, scene_id: str | None) -> None:
    """Update scenes.status = 'COMPLETED' if scenes.status exists and all shots in the scene have preview_url."""
    if not scene_id:
        return
    scene_cols = _get_table_columns(conn, "scenes")
    if "status" not in scene_cols:
        return
    shot_rows = conn.execute(
        "SELECT fg_bg_layers FROM shots WHERE scene_id = ?",
        (scene_id,),
    ).fetchall()
    if not shot_rows:
        return
    for row in shot_rows:
        raw_layers = row[0] if not isinstance(row, sqlite3.Row) else row["fg_bg_layers"]
        layers = {}
        if raw_layers:
            try:
                layers = json.loads(raw_layers) if isinstance(raw_layers, str) else dict(raw_layers)
            except Exception:
                layers = {}
        if not str(layers.get("preview_url") or "").strip():
            return
    conn.execute("UPDATE scenes SET status = 'COMPLETED' WHERE id = ?", (scene_id,))


def _run_deferred_media_cleanups(
    conn: sqlite3.Connection,
    pending_cleanups: list[tuple[str | None, str | None, bool]],
) -> None:
    """Delete overwritten media files AFTER DB transaction commits so rollbacks never lose files."""
    for old_url, new_url, delete_old_file in pending_cleanups:
        try:
            safe_delete_old_media_file_sqlite(
                conn,
                old_url,
                new_url,
                delete_old_file=delete_old_file,
            )
        except Exception as cleanup_exc:
            logger.warning(f"[MediaCleanup] Post-commit cleanup warning: {cleanup_exc}")


def auto_attach_job_result(
    conn: sqlite3.Connection,
    job_id: str,
    image_url: str,
    *,
    defer_cleanup: list[tuple[str | None, str | None, bool]] | None = None,
):
    """Atomically auto-attach completed Google Flow image result to character, state, or scene shot in SQLite."""
    local_cleanups: list[tuple[str | None, str | None, bool]] = []
    cleanup_sink = defer_cleanup if defer_cleanup is not None else local_cleanups

    def _attach_tx(tx_conn: sqlite3.Connection) -> None:
        # Introspect columns to support both full production schema and isolated test schemas
        cols = _get_table_columns(tx_conn, "flow_image_jobs")
        if not cols:
            return
        optional_cols = (
            "character_id",
            "asset_slot",
            "target_type",
            "state_id",
            "prompt",
            "reference_image_paths",
            "aspect_ratio",
            "project_id",
            "scene_id",
            "shot_id",
            "batch_id",
            "delete_old_file",
        )
        select_exprs = [col if col in cols else f"NULL AS {col}" for col in optional_cols]
        row = tx_conn.execute(
            f"SELECT {', '.join(select_exprs)} FROM flow_image_jobs WHERE id = ?",
            (job_id,),
        ).fetchone()

        if not row:
            return

        dims = _read_local_image_dimensions(image_url)
        actual_w, actual_h = dims if dims else (None, None)
        is_2k_flag = bool(actual_w and actual_h and max(actual_w, actual_h) >= 1920)
        now_iso = datetime.now(timezone.utc).isoformat()

        char_id = str(row[0]) if row[0] else None
        asset_slot = row[1]
        target_type = row[2]
        state_id = str(row[3]) if row[3] else None
        prompt = row[4]
        ref_paths_raw = row[5]
        ref_paths = json.loads(ref_paths_raw) if (ref_paths_raw and isinstance(ref_paths_raw, str)) else (ref_paths_raw or [])
        aspect_ratio = row[6] or "16:9"
        job_project_id = str(row[7]) if row[7] else None
        scene_id = str(row[8]) if row[8] else None
        direct_shot_id = str(row[9]) if row[9] else None
        batch_id = str(row[10]) if row[10] else None
        delete_old_file = bool(row[11]) if row[11] is not None else False

        char_has_project_id = "project_id" in _get_table_columns(tx_conn, "characters")
        scene_has_project_id = "project_id" in _get_table_columns(tx_conn, "scenes")

        if batch_id and not delete_old_file and _table_exists(tx_conn, "scene_render_batches"):
            b_row = tx_conn.execute(
                "SELECT delete_old_files FROM scene_render_batches WHERE id = ?",
                (batch_id,),
            ).fetchone()
            if b_row is not None:
                delete_old_file = bool(b_row[0])

        if target_type == "state" and state_id:
            if job_project_id and char_has_project_id:
                owner_row = tx_conn.execute(
                    "SELECT cs.character_id, c.project_id FROM character_states cs "
                    "JOIN characters c ON c.id = cs.character_id WHERE cs.id = ?",
                    (state_id,),
                ).fetchone()
                if not owner_row:
                    logger.warning(f"[AutoAttach] CharacterState {state_id} not found for job {job_id}")
                    return
                if str(owner_row[1]) != job_project_id:
                    logger.warning(
                        f"[AutoAttach] Cross-project attach refused for job {job_id}: "
                        f"job.project_id={job_project_id}, state_owner.project_id={owner_row[1]}"
                    )
                    return
                if char_id and str(owner_row[0]) != char_id:
                    logger.warning(
                        f"[AutoAttach] CharacterState {state_id} not owned by character {char_id} for job {job_id}; refusing cross-character attach"
                    )
                    return
            if char_id:
                cur = tx_conn.execute(
                    "UPDATE character_states SET image_url = ? WHERE id = ? AND character_id = ?",
                    (image_url, state_id, char_id),
                )
                if cur.rowcount == 0:
                    logger.warning(
                        f"[AutoAttach] CharacterState {state_id} not owned by character {char_id} for job {job_id}; refusing cross-character attach"
                    )
                    return
            else:
                cur = tx_conn.execute(
                    "UPDATE character_states SET image_url = ? WHERE id = ?",
                    (image_url, state_id),
                )
            parent_char_id = char_id
            if not parent_char_id:
                try:
                    st_row = tx_conn.execute(
                        "SELECT character_id FROM character_states WHERE id = ?",
                        (state_id,),
                    ).fetchone()
                    if st_row and st_row[0]:
                        parent_char_id = str(st_row[0])
                except Exception:
                    parent_char_id = None

            if parent_char_id:
                try:
                    char_row = tx_conn.execute(
                        "SELECT sheet_metadata, dna_seed FROM characters WHERE id = ?",
                        (parent_char_id,),
                    ).fetchone()
                    if char_row:
                        existing_meta = {}
                        if char_row[0]:
                            try:
                                existing_meta = json.loads(char_row[0]) if isinstance(char_row[0], str) else dict(char_row[0])
                            except Exception:
                                existing_meta = {}
                        existing_meta[f"state_{state_id}"] = {
                            "image_url": image_url,
                            "prompt": prompt,
                            "anchors_used": ref_paths,
                            "provider": "google_flow",
                            "seed": char_row[1],
                            "aspect_ratio": aspect_ratio,
                            "width": actual_w,
                            "height": actual_h,
                            "resolution_width": actual_w,
                            "resolution_height": actual_h,
                            "is_2k": is_2k_flag,
                            "rendered_at": now_iso,
                            "status": "completed",
                        }
                        _state_entry = dict(existing_meta.get(f"state_{state_id}") or {})
                        _state_entry["anchor_stale"] = False
                        existing_meta[f"state_{state_id}"] = _state_entry
                        _remaining_state = any(
                            bool((existing_meta.get(_s) or {}).get("anchor_stale"))
                            for _s in (
                                "front",
                                "side",
                                "three_quarter",
                                "back",
                                "tpose",
                                "action",
                                "expression",
                            )
                        ) or any(
                            bool((v or {}).get("anchor_stale"))
                            for _k, v in existing_meta.items()
                            if _k.startswith("state_")
                        )
                        existing_meta["downstream_anchor_stale"] = _remaining_state
                        tx_conn.execute(
                            "UPDATE characters SET sheet_metadata = ? WHERE id = ?",
                            (json.dumps(existing_meta), parent_char_id),
                        )
                except Exception as meta_exc:
                    if is_sqlite_locked_error(meta_exc):
                        raise
                    logger.warning(f"[AutoAttach] State sheet_metadata merge warning for state={state_id}: {meta_exc}")

            if cur.rowcount > 0:
                logger.info(f"[AutoAttach] Attached {job_id} -> character_state={state_id} (is_2k={is_2k_flag})")
                if parent_char_id:
                    try:
                        sync_character_to_bank_sqlite(tx_conn, parent_char_id)
                    except Exception as bank_exc:
                        if is_sqlite_locked_error(bank_exc):
                            raise
                        logger.warning(f"[AutoAttach] CharacterBank sync warning for char={parent_char_id}: {bank_exc}")
            else:
                logger.warning(f"[AutoAttach] CharacterState {state_id} not found for job {job_id}")
            return

        if char_id and asset_slot:
            slot_key = normalize_asset_slot(asset_slot)
            col_map = {
                "closeup": "closeup_image_url",
                "front": "front_image_url",
                "side": "side_image_url",
                "three_quarter": "three_quarter_image_url",
                "back": "back_image_url",
                "tpose": "tpose_image_url",
                "action": "action_image_url",
                "expression": "expression_image_url",
            }
            target_col = col_map.get(slot_key, "front_image_url")

            if char_has_project_id:
                char_row = tx_conn.execute(
                    "SELECT sheet_metadata, dna_seed, project_id FROM characters WHERE id = ?",
                    (char_id,),
                ).fetchone()
            else:
                char_row = tx_conn.execute(
                    "SELECT sheet_metadata, dna_seed FROM characters WHERE id = ?",
                    (char_id,),
                ).fetchone()

            if not char_row:
                logger.warning(f"[AutoAttach] Character {char_id} not found for job {job_id}")
                return
            if job_project_id and char_has_project_id and char_row[2] and str(char_row[2]) != job_project_id:
                logger.warning(
                    f"[AutoAttach] Cross-project character attach refused for job {job_id}: "
                    f"job.project_id={job_project_id}, char.project_id={char_row[2]}"
                )
                return

            existing_meta = {}
            if char_row[0]:
                try:
                    existing_meta = json.loads(char_row[0]) if isinstance(char_row[0], str) else dict(char_row[0])
                except Exception:
                    existing_meta = {}
            dna_seed = char_row[1]

            existing_meta[slot_key] = {
                "image_url": image_url,
                "prompt": prompt,
                "anchors_used": ref_paths,
                "provider": "google_flow",
                "seed": dna_seed,
                "aspect_ratio": aspect_ratio,
                "width": actual_w,
                "height": actual_h,
                "resolution_width": actual_w,
                "resolution_height": actual_h,
                "is_2k": is_2k_flag,
                "rendered_at": now_iso,
                "status": "completed",
            }
            if slot_key == "closeup":
                # Card 1 master anchor replaced via async Flow: downstream
                # Cards 3-8/states generated against the old Card 1 are stale
                # (parity with bible.py upload/generate/attach paths).
                existing_meta["downstream_anchor_stale"] = True
                _downstream_slots = (
                    "front",
                    "side",
                    "three_quarter",
                    "back",
                    "tpose",
                    "action",
                    "expression",
                )
                for _slot in _downstream_slots:
                    _entry = dict(existing_meta.get(_slot) or {})
                    _entry["anchor_stale"] = True
                    existing_meta[_slot] = _entry
                for _key in list(existing_meta.keys()):
                    if _key.startswith("state_"):
                        _entry = dict(existing_meta.get(_key) or {})
                        _entry["anchor_stale"] = True
                        existing_meta[_key] = _entry
            else:
                _entry = dict(existing_meta.get(slot_key) or {})
                _entry["anchor_stale"] = False
                existing_meta[slot_key] = _entry
                _remaining = any(
                    bool((existing_meta.get(_s) or {}).get("anchor_stale"))
                    for _s in (
                        "front",
                        "side",
                        "three_quarter",
                        "back",
                        "tpose",
                        "action",
                        "expression",
                    )
                ) or any(
                    bool((v or {}).get("anchor_stale"))
                    for _k, v in existing_meta.items()
                    if _k.startswith("state_")
                )
                existing_meta["downstream_anchor_stale"] = _remaining

            cur = tx_conn.execute(
                f"UPDATE characters SET {target_col} = ?, sheet_metadata = ? WHERE id = ?",
                (image_url, json.dumps(existing_meta), char_id),
            )
            if cur.rowcount > 0:
                logger.info(f"[AutoAttach] Attached {job_id} -> character={char_id} slot={slot_key} (col={target_col}, is_2k={is_2k_flag})")
                try:
                    sync_character_to_bank_sqlite(tx_conn, char_id)
                except Exception as bank_exc:
                    if is_sqlite_locked_error(bank_exc):
                        raise
                    logger.warning(f"[AutoAttach] CharacterBank sync warning for char={char_id}: {bank_exc}")
            else:
                logger.warning(f"[AutoAttach] Zero rows updated for character {char_id}")
            return

        if direct_shot_id:
            if char_id or target_type or asset_slot or state_id:
                logger.error(
                    f"SHOT_ASSET_ROLE_MISMATCH job_id={job_id} shot_id={direct_shot_id} "
                    f"char_id={char_id} target_type={target_type} asset_slot={asset_slot}"
                )
                return
            shot_row = tx_conn.execute(
                "SELECT id, scene_id, fg_bg_layers FROM shots WHERE id = ?",
                (direct_shot_id,),
            ).fetchone()
            if shot_row:
                s_id = str(shot_row[0])
                shot_scene_id = str(shot_row[1]) if shot_row[1] else scene_id
                if scene_id and shot_row[1] and str(shot_row[1]) != scene_id:
                    logger.warning(
                        f"[AutoAttach] Cross-scene shot attach refused for job {job_id}: "
                        f"job.scene_id={scene_id}, shot.scene_id={shot_row[1]}"
                    )
                    return
                if job_project_id and shot_scene_id and scene_has_project_id:
                    sc_proj = tx_conn.execute(
                        "SELECT project_id FROM scenes WHERE id = ?",
                        (shot_scene_id,),
                    ).fetchone()
                    if not sc_proj or str(sc_proj[0]) != job_project_id:
                        logger.warning(
                            f"[AutoAttach] Cross-project shot attach refused for job {job_id}: "
                            f"job.project_id={job_project_id}, scene.project_id={sc_proj[0] if sc_proj else None}"
                        )
                        return
                raw_layers = shot_row[2]
                existing_layers = {}
                if raw_layers:
                    try:
                        existing_layers = json.loads(raw_layers) if isinstance(raw_layers, str) else dict(raw_layers)
                    except Exception:
                        existing_layers = {}
                old_preview_url = existing_layers.get("preview_url")
                existing_layers["preview_url"] = image_url
                existing_layers["preview_provider"] = "google_flow"
                existing_layers["job_id"] = job_id
                existing_layers["preview_width"] = actual_w
                existing_layers["preview_height"] = actual_h
                existing_layers["is_2k"] = is_2k_flag
                existing_layers["updated_at"] = now_iso
                tx_conn.execute(
                    "UPDATE shots SET fg_bg_layers = ? WHERE id = ?",
                    (json.dumps(existing_layers), s_id),
                )
                if not batch_id:
                    _maybe_mark_scene_completed_if_all_shots_rendered(tx_conn, shot_scene_id)
                cleanup_sink.append((old_preview_url, image_url, delete_old_file))
                logger.info(f"[AutoAttach] Attached {job_id} -> direct shot={s_id} (is_2k={is_2k_flag})")
                return

        if scene_id:
            if job_project_id and scene_has_project_id:
                sc_proj = tx_conn.execute(
                    "SELECT project_id FROM scenes WHERE id = ?",
                    (scene_id,),
                ).fetchone()
                if not sc_proj or str(sc_proj[0]) != job_project_id:
                    logger.warning(
                        f"[AutoAttach] Cross-project scene attach refused for job {job_id}: "
                        f"job.project_id={job_project_id}, scene.project_id={sc_proj[0] if sc_proj else None}"
                    )
                    return
            shot_row = tx_conn.execute(
                "SELECT id, fg_bg_layers FROM shots WHERE scene_id = ? ORDER BY shot_number ASC LIMIT 1",
                (scene_id,),
            ).fetchone()

            if shot_row:
                shot_id = str(shot_row[0])
                raw_layers = shot_row[1]
                existing_layers = {}
                if raw_layers:
                    try:
                        existing_layers = json.loads(raw_layers) if isinstance(raw_layers, str) else dict(raw_layers)
                    except Exception:
                        existing_layers = {}

                old_preview_url = existing_layers.get("preview_url")
                # Non-destructive JSON merge: retain old keys, only add/update preview fields
                existing_layers["preview_url"] = image_url
                existing_layers["preview_provider"] = "google_flow"
                existing_layers["job_id"] = job_id
                existing_layers["preview_width"] = actual_w
                existing_layers["preview_height"] = actual_h
                existing_layers["is_2k"] = is_2k_flag
                existing_layers["updated_at"] = now_iso

                cur = tx_conn.execute(
                    "UPDATE shots SET fg_bg_layers = ? WHERE id = ?",
                    (json.dumps(existing_layers), shot_id),
                )
                if cur.rowcount > 0:
                    if not batch_id:
                        _maybe_mark_scene_completed_if_all_shots_rendered(tx_conn, scene_id)
                    cleanup_sink.append((old_preview_url, image_url, delete_old_file))
                    logger.info(f"[AutoAttach] Attached {job_id} -> scene={scene_id} shot={shot_id} (is_2k={is_2k_flag})")
                else:
                    logger.warning(f"[AutoAttach] Zero rows updated for shot {shot_id} in scene {scene_id}")
            else:
                # If scene has no shots yet, create shot #1
                s_row = tx_conn.execute("SELECT duration_target FROM scenes WHERE id = ?", (scene_id,)).fetchone()
                dur = min(10.0, float(s_row[0])) if (s_row and s_row[0]) else 10.0
                new_shot_id = str(uuid.uuid4())
                layers = {
                    "preview_url": image_url,
                    "preview_provider": "google_flow",
                    "job_id": job_id,
                    "preview_width": actual_w,
                    "preview_height": actual_h,
                    "is_2k": is_2k_flag,
                    "updated_at": now_iso,
                }
                tx_conn.execute(
                    """
                    INSERT INTO shots (
                        id, scene_id, shot_number, duration_seconds, camera_code, lens_code,
                        comp_code, light_code, act_code, speed_code, fg_bg_layers, status, created_at
                    ) VALUES (?, ?, 1, ?, '#Cam 01', '#Lens 01', '#Comp 01', '#Light 01', '#Act 01', '#Speed 01', ?, 'PLANNED', ?)
                    """,
                    (new_shot_id, scene_id, dur, json.dumps(layers), now_iso),
                )
                if not batch_id:
                    _maybe_mark_scene_completed_if_all_shots_rendered(tx_conn, scene_id)
                logger.info(f"[AutoAttach] Created shot #1 and attached {job_id} -> scene={scene_id} shot={new_shot_id} (is_2k={is_2k_flag})")
            return

        # Project-only jobs (studio concept preview): persist result into
        # projects.settings so the studio preview survives a reload instead
        # of reverting to whatever provider was stored previously.
        if "project_id" in cols:
            _seed_sql = ", seed" if "seed" in cols else ""
            prow = tx_conn.execute(
                f"SELECT project_id{_seed_sql} FROM flow_image_jobs WHERE id = ?",
                (job_id,),
            ).fetchone()
            project_id_val = str(prow[0]) if prow and prow[0] else None
            if project_id_val:
                seed_val = 0
                if "seed" in cols and prow[1] is not None:
                    try:
                        seed_val = int(prow[1])
                    except (TypeError, ValueError):
                        seed_val = 0
                proj_row = tx_conn.execute(
                    "SELECT settings FROM projects WHERE id = ?",
                    (project_id_val,),
                ).fetchone()
                if proj_row:
                    existing_settings = {}
                    if proj_row[0]:
                        try:
                            existing_settings = json.loads(proj_row[0]) if isinstance(proj_row[0], str) else dict(proj_row[0])
                        except Exception:
                            existing_settings = {}
                    existing_settings["preview_url"] = image_url
                    existing_settings["preview_provider"] = "google_flow"
                    existing_settings["preview_seed"] = seed_val
                    existing_settings["preview_model"] = "google_flow"
                    tx_conn.execute(
                        "UPDATE projects SET settings = ? WHERE id = ?",
                        (json.dumps(existing_settings), project_id_val),
                    )
                    logger.info(f"[AutoAttach] Attached {job_id} -> project={project_id_val} settings (is_2k={is_2k_flag})")
                else:
                    logger.warning(f"[AutoAttach] Project {project_id_val} not found for job {job_id}")
            return

    try:
        run_sqlite_immediate_tx(conn, _attach_tx)
    except Exception as exc:
        if is_sqlite_locked_error(exc) or conn.in_transaction:
            raise
        logger.error(f"[AutoAttach] Failed to auto-attach job {job_id}: {exc}", exc_info=True)
        return

    if defer_cleanup is None and local_cleanups and not conn.in_transaction:
        _run_deferred_media_cleanups(conn, local_cleanups)


def _persist_job_asset_record(
    tx_conn: sqlite3.Connection,
    job_id: str,
    image_url: str,
    validated_meta: dict[str, Any] | None,
    now_utc: str,
) -> None:
    """Persist validated Flow output image into the CAS `assets` table without duplicates."""
    if not validated_meta:
        return
    asset_cols = _get_table_columns(tx_conn, "assets")
    if not asset_cols:
        return
    job_cols = _get_table_columns(tx_conn, "flow_image_jobs")
    if "project_id" not in job_cols:
        return
    select_parts = ["project_id"]
    for opt in ("shot_id", "scene_id", "character_id"):
        select_parts.append(opt if opt in job_cols else f"NULL AS {opt}")
    job_row = tx_conn.execute(
        f"SELECT {', '.join(select_parts)} FROM flow_image_jobs WHERE id = ?",
        (job_id,),
    ).fetchone()
    if not job_row or not job_row["project_id"]:
        return

    try:
        project_uuid = str(uuid.UUID(str(job_row["project_id"])))
    except (ValueError, TypeError):
        return

    # Only persist when the referenced project exists (avoids FK errors in isolated unit DBs).
    if _get_table_columns(tx_conn, "projects"):
        proj_exists = tx_conn.execute(
            "SELECT 1 FROM projects WHERE id = ?",
            (project_uuid,),
        ).fetchone()
        if not proj_exists:
            return

    shot_uuid: str | None = None
    if job_row["shot_id"]:
        try:
            shot_uuid = str(uuid.UUID(str(job_row["shot_id"])))
        except (ValueError, TypeError):
            shot_uuid = None

    checksum = str(validated_meta.get("checksum") or "").strip()
    if not checksum:
        raise ValueError(f"Missing SHA-256 checksum for Flow job {job_id}")

    existing = tx_conn.execute(
        "SELECT id, project_id, shot_id FROM assets WHERE sha256_checksum = ?",
        (checksum,),
    ).fetchone()
    if existing:
        existing_project = str(existing["project_id"]) if existing["project_id"] else None
        if shot_uuid and not existing["shot_id"] and existing_project == project_uuid:
            tx_conn.execute(
                "UPDATE assets SET shot_id = ? WHERE id = ? AND project_id = ?",
                (shot_uuid, existing["id"], project_uuid),
            )
        elif existing_project and existing_project != project_uuid:
            logger.warning(
                f"[AssetPersist] Duplicate SHA-256 checksum {checksum[:12]} already belongs to "
                f"project={existing_project}; leaving existing row untouched for job {job_id} (project={project_uuid})."
            )
        return

    if shot_uuid:
        asset_type = "SHOT_PREVIEW"
    elif job_row["scene_id"]:
        asset_type = "SCENE_PREVIEW"
    elif job_row["character_id"]:
        asset_type = "CHARACTER_ASSET"
    else:
        asset_type = "FLOW_IMAGE"

    storage_key = str(validated_meta.get("path") or image_url)[:255]
    file_size = int(validated_meta.get("size_bytes") or 0)
    mime_type = str(validated_meta.get("mime_type") or "image/jpeg")[:64]

    try:
        tx_conn.execute(
            """
            INSERT INTO assets (
                id, project_id, shot_id, asset_type, storage_key,
                sha256_checksum, file_size_bytes, mime_type, duration_seconds, created_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, NULL, ?)
            """,
            (
                str(uuid.uuid4()),
                project_uuid,
                shot_uuid,
                asset_type,
                storage_key,
                checksum,
                file_size,
                mime_type,
                now_utc,
            ),
        )
    except Exception:
        record_flow_metric("asset_persistence_failures", 1)
        raise


def update_job_status(
    conn: sqlite3.Connection,
    job_id: str,
    status: str,
    assigned_account_id: int | None = None,
    output_filename: str | None = None,
    image_url: str | None = None,
    debug_screenshot_url: str | None = None,
    error_message: str | None = None,
    increment_retry: bool = False,
    next_retry_at: str | None = None,
    artifact_checksum: str | None = None,
    require_validated_artifact: bool = False,
    defer_cleanup: list[tuple[str | None, str | None, bool]] | None = None,
):
    now_utc = datetime.now(timezone.utc).isoformat()
    local_cleanups: list[tuple[str | None, str | None, bool]] = []
    cleanup_sink = defer_cleanup if defer_cleanup is not None else local_cleanups

    validated_meta: dict[str, Any] | None = None
    resolved_checksum = artifact_checksum
    if status == "completed":
        if not image_url or not str(image_url).strip():
            raise ValueError(f"Cannot mark Flow job {job_id} completed without image_url")
        disk_path = _resolve_image_disk_path(image_url)
        if disk_path is not None:
            validated_meta = validate_image_artifact_file(disk_path, expected_checksum=artifact_checksum)
            resolved_checksum = validated_meta["checksum"]
        elif require_validated_artifact:
            raise FileNotFoundError(
                f"Cannot mark Flow job {job_id} completed without validated artifact on disk ({image_url})"
            )

    def _update_tx(tx_conn: sqlite3.Connection) -> bool:
        cursor = tx_conn.cursor()
        cursor.execute("SELECT status FROM flow_image_jobs WHERE id = ?", (job_id,))
        curr = cursor.fetchone()
        curr_status = str(curr["status"]) if curr else None
        if curr_status == "cancelled":
            logger.info(f"Job {job_id} already marked 'cancelled'. Skipping status update to '{status}'.")
            return False

        cols = _get_table_columns(tx_conn, "flow_image_jobs")

        if status == "completed":
            if curr_status is not None and curr_status not in ("processing", "queued"):
                logger.error(
                    f"[StateGuard] Rejecting invalid transition '{curr_status}' -> 'completed' for job {job_id}."
                )
                return False
            # Phase 30B (BUG-04): Always clear error_message on completion and require status='processing'.
            set_clauses = [
                "status = ?",
                "output_filename = ?",
                "image_url = ?",
                "completed_at = ?",
            ]
            params: list[Any] = [status, output_filename, image_url, now_utc]
            if "error_message" in cols:
                set_clauses.append("error_message = NULL")
            if "artifact_checksum" in cols and resolved_checksum:
                set_clauses.append("artifact_checksum = ?")
                params.append(resolved_checksum)
            if "heartbeat_at" in cols:
                set_clauses.append("heartbeat_at = NULL")
            if "attempt_deadline_at" in cols:
                set_clauses.append("attempt_deadline_at = NULL")
            params.append(job_id)
            cur = tx_conn.execute(
                f"UPDATE flow_image_jobs SET {', '.join(set_clauses)} WHERE id = ? AND status IN ('processing', 'queued')",
                tuple(params),
            )
            if cur.rowcount == 0:
                logger.error(f"[StateGuard] Concurrent status change blocked completion for job {job_id}.")
                return False
            _persist_job_asset_record(tx_conn, job_id, image_url, validated_meta, now_utc)
            auto_attach_job_result(tx_conn, job_id, image_url, defer_cleanup=cleanup_sink)
            return True
        elif status == "failed":
            if curr_status in ("completed", "cancelled"):
                logger.warning(
                    f"[StateGuard] Rejecting invalid transition '{curr_status}' -> 'failed' for job {job_id}."
                )
                return False
            set_clauses = [
                "status = ?",
                "error_message = ?",
                "debug_screenshot_url = ?",
                "completed_at = ?",
            ]
            params = [status, error_message, debug_screenshot_url, now_utc]
            if "heartbeat_at" in cols:
                set_clauses.append("heartbeat_at = NULL")
            if "attempt_deadline_at" in cols:
                set_clauses.append("attempt_deadline_at = NULL")
            params.append(job_id)
            cur = tx_conn.execute(
                f"UPDATE flow_image_jobs SET {', '.join(set_clauses)} WHERE id = ? AND status NOT IN ('completed', 'cancelled')",
                tuple(params),
            )
            return cur.rowcount > 0
        elif status == "processing":
            if curr_status in ("completed", "cancelled", "failed"):
                logger.warning(
                    f"[StateGuard] Rejecting invalid transition '{curr_status}' -> 'processing' for job {job_id}."
                )
                return False
            set_clauses = ["status = ?", "assigned_account_id = ?", "started_at = ?"]
            params = [status, assigned_account_id, now_utc]
            if "heartbeat_at" in cols:
                set_clauses.append("heartbeat_at = ?")
                params.append(now_utc)
            params.append(job_id)
            cur = tx_conn.execute(
                f"UPDATE flow_image_jobs SET {', '.join(set_clauses)} WHERE id = ? AND status IN ('queued', 'processing')",
                tuple(params),
            )
            return cur.rowcount > 0
        elif status == "queued" and increment_retry:
            if curr_status in ("completed", "cancelled", "failed"):
                logger.warning(
                    f"[StateGuard] Rejecting invalid retry requeue '{curr_status}' -> 'queued' for job {job_id}."
                )
                return False
            set_clauses = [
                "status = 'queued'",
                "assigned_account_id = NULL",
                "started_at = NULL",
                "retry_count = retry_count + 1",
                "error_message = ?",
                "debug_screenshot_url = ?",
            ]
            params = [error_message, debug_screenshot_url]
            if "next_retry_at" in cols:
                set_clauses.append("next_retry_at = ?")
                params.append(next_retry_at)
            if "deadline_at" in cols:
                set_clauses.append("deadline_at = NULL")
            if "attempt_deadline_at" in cols:
                set_clauses.append("attempt_deadline_at = NULL")
            if "heartbeat_at" in cols:
                set_clauses.append("heartbeat_at = NULL")
            params.append(job_id)
            cur = tx_conn.execute(
                f"UPDATE flow_image_jobs SET {', '.join(set_clauses)} WHERE id = ? AND status IN ('processing', 'queued')",
                tuple(params),
            )
            return cur.rowcount > 0
        return False

    updated = bool(run_sqlite_immediate_tx(conn, _update_tx))
    if defer_cleanup is None and local_cleanups and not conn.in_transaction:
        _run_deferred_media_cleanups(conn, local_cleanups)
    return updated


def record_account_success(conn: sqlite3.Connection, account_id: int):
    now_utc = datetime.now(timezone.utc).isoformat()
    run_sqlite_immediate_tx(
        conn,
        lambda tx_conn: tx_conn.execute(
            """
            UPDATE flow_accounts
            SET status = 'active',
                daily_count = daily_count + 1,
                total_count = total_count + 1,
                consecutive_failures = 0,
                last_used_at = ?,
                updated_at = ?
            WHERE id = ?
            """,
            (now_utc, now_utc, account_id),
        ),
    )


def record_account_failure(
    conn: sqlite3.Connection,
    account_id: int,
    error_msg: str,
    cooldown_minutes: int = 15,
):
    now_utc = datetime.now(timezone.utc).isoformat()

    def _fail_acc_tx(tx_conn: sqlite3.Connection) -> None:
        cursor = tx_conn.cursor()
        cursor.execute("SELECT consecutive_failures FROM flow_accounts WHERE id = ?", (account_id,))
        row = cursor.fetchone()
        if row is not None:
            fails = (row["consecutive_failures"] if isinstance(row, sqlite3.Row) else row[0]) + 1
        else:
            fails = 1

        if fails >= 3:
            # P0 Fix: Jika gagal 3x, pindahkan ke status cooldown atau need_relogin. 
            # Jangan reset ke 'active' agar tidak berputar di pool.
            cooldown_until = (datetime.now(timezone.utc) + timedelta(minutes=cooldown_minutes)).isoformat()
            cursor.execute(
                """
                UPDATE flow_accounts
                SET status = 'cooldown', cooldown_until = ?, consecutive_failures = ?, last_error = ?, last_used_at = ?, updated_at = ?
                WHERE id = ?
                """,
                (cooldown_until, fails, error_msg, now_utc, now_utc, account_id),
            )
            logger.warning(f"Akun #{account_id} gagal 3x berturut-turut. Status: 'cooldown'.")
        else:
            # P0 Fix: Jika gagal < 3x, kembalikan akun ke 'active' dengan hitungan kegagalan increment
            # sehingga akun kembali ke pool aktif (LRU) dan masih bisa dipilih untuk job lain.
            # Hanya gagal >= 3x yang dipenalkan ke cooldown. Ini mencegah akun macet permanen di 'busy'.
            cursor.execute(
                """
                UPDATE flow_accounts
                SET status = 'active', consecutive_failures = ?, last_error = ?, last_used_at = ?, updated_at = ?
                WHERE id = ?
                """,
                (fails, error_msg, now_utc, now_utc, account_id),
            )
            logger.info(f"Akun #{account_id} gagal ke-{fails}. Status dikembalikan ke 'active' (retry tersisa).")

    run_sqlite_immediate_tx(conn, _fail_acc_tx)


def handle_job_failure_and_failover(
    conn: sqlite3.Connection,
    job_id: str,
    account_id: int,
    error_msg: str,
    *,
    is_permission_error: bool = False,
    is_proxy_offline: bool = False,
    is_rate_limit: bool = False,
    is_prompt_rejected: bool = False,
    is_cancelled: bool = False,
    is_deadline_exceeded: bool = False,
    debug_screenshot_url: str | None = None,
    cooldown_minutes: int = 15,
    now: datetime | None = None,
) -> str:
    """Update account state and either requeue job with backoff or mark terminal failed/cancelled."""
    effective_now = now or datetime.now(timezone.utc)
    now_iso = effective_now.isoformat()

    def _failover_tx(tx_conn: sqlite3.Connection) -> str:
        cursor = tx_conn.cursor()
        cursor.execute(
            "SELECT status, retry_count, max_retries, preferred_account_id FROM flow_image_jobs WHERE id = ?",
            (job_id,),
        )
        job_row = cursor.fetchone()
        if is_cancelled or not job_row or job_row["status"] == "cancelled":
            # Client-initiated cancellation must NEVER penalize or strike the account.
            tx_conn.execute(
                "UPDATE flow_accounts SET status = 'active', updated_at = ? WHERE id = ? AND status = 'busy'",
                (now_iso, account_id),
            )
            clear_failed_accounts_for_job(job_id)
            advance_render_batch_on_job_terminal(tx_conn, job_id, "cancelled", "Job cancelled")
            record_flow_metric("jobs_running", -1)
            logger.info(f"[ClientCancelled] Job {job_id} dibatalkan; Akun #{account_id} dibebaskan tanpa penalti.")
            return "cancelled"

        if is_proxy_offline or "SOCKS5_PROXY_OFFLINE" in error_msg:
            mark_account_status(tx_conn, account_id, "active")
            update_job_status(tx_conn, job_id, "failed", error_message="SOCKS5_PROXY_OFFLINE")
            clear_failed_accounts_for_job(job_id)
            advance_render_batch_on_job_terminal(tx_conn, job_id, "failed", "SOCKS5_PROXY_OFFLINE")
            return "failed"

        if is_deadline_exceeded or "JOB_DEADLINE_EXCEEDED" in error_msg:
            mark_account_status(tx_conn, account_id, "active")
            final_err = error_msg if "JOB_DEADLINE_EXCEEDED" in error_msg else f"[JOB_DEADLINE_EXCEEDED] {error_msg}"
            update_job_status(
                tx_conn,
                job_id,
                "failed",
                error_message=final_err,
                debug_screenshot_url=debug_screenshot_url,
            )
            clear_failed_accounts_for_job(job_id)
            advance_render_batch_on_job_terminal(tx_conn, job_id, "failed", final_err)
            return "failed"

        if is_prompt_rejected or "PROMPT_REJECTED" in error_msg or classify_deterministic_rejection(error_msg) or is_deterministic_snapshot_error(error_msg):
            # Prompt-deterministic rejection: zero failover and zero account penalty.
            mark_account_status(tx_conn, account_id, "active")
            final_err = error_msg if "PROMPT_REJECTED" in error_msg else f"[PROMPT_REJECTED] {error_msg}"
            update_job_status(
                tx_conn,
                job_id,
                "failed",
                error_message=final_err,
                debug_screenshot_url=debug_screenshot_url,
            )
            clear_failed_accounts_for_job(job_id)
            advance_render_batch_on_job_terminal(tx_conn, job_id, "failed", final_err)
            logger.warning(
                f"[PromptRejected] Job {job_id} -> failed tanpa failover (PROMPT_REJECTED); Akun #{account_id} tidak dipenalti."
            )
            return "failed"

        if is_permission_error:
            mark_account_status(tx_conn, account_id, "need_relogin", last_error=error_msg)
            logger.warning(f"[AuthExpired] Akun #{account_id} butuh relogin -> status diubah ke 'need_relogin'.")
        elif is_rate_limit:
            record_flow_metric("account_cooldowns", 1)
            mark_account_status(
                tx_conn,
                account_id,
                "cooldown",
                last_error=error_msg,
                cooldown_minutes=cooldown_minutes,
            )
            logger.warning(
                f"[RateLimit] Akun #{account_id} terkena rate limit -> langsung masuk cooldown {cooldown_minutes}m."
            )
        else:
            record_account_failure(tx_conn, account_id, error_msg, cooldown_minutes=cooldown_minutes)

        tried_accounts = record_failed_account_for_job(job_id, account_id, conn=tx_conn)
        failed_set = set(tried_accounts)

        current_retry = int(job_row["retry_count"] or 0)
        max_retries = int(job_row["max_retries"] or 0)
        pref_id = job_row["preferred_account_id"]

        if current_retry >= max_retries:
            final_err = (
                f"[RETRY_BUDGET_EXHAUSTED] Job {job_id} gagal permanen setelah {current_retry} retry "
                f"(max_retries={max_retries}): {error_msg}"
            )
            update_job_status(
                tx_conn,
                job_id,
                "failed",
                error_message=final_err,
                debug_screenshot_url=debug_screenshot_url,
            )
            clear_failed_accounts_for_job(job_id)
            advance_render_batch_on_job_terminal(tx_conn, job_id, "failed", final_err)
            logger.error(
                f"[RetryBudgetExhausted] Job {job_id} -> failed "
                f"(RETRY_BUDGET_EXHAUSTED; retry={current_retry}/{max_retries})."
            )
            return "failed"

        cursor.execute("SELECT id FROM flow_accounts WHERE status = 'active' ORDER BY id ASC")
        remaining_active_ids = [
            r["id"] for r in cursor.fetchall()
            if r["id"] not in failed_set and (not pref_id or r["id"] == pref_id)
        ]

        if remaining_active_ids:
            # Fail over quickly to another untried active account instead of stalling the job.
            backoff_s = compute_retry_backoff_seconds(current_retry, base=2.0, cap=20.0)
            next_retry_iso = (effective_now + timedelta(seconds=backoff_s)).isoformat()
            update_job_status(
                tx_conn,
                job_id,
                "queued",
                debug_screenshot_url=debug_screenshot_url,
                error_message=error_msg,
                increment_retry=True,
                next_retry_at=next_retry_iso,
            )
            record_flow_metric("retry_attempts", 1)
            record_flow_metric("account_failovers", 1)
            record_flow_metric("jobs_running", -1)
            if any(tok in error_msg.lower() for tok in ("timeout", "deadline", "90 detik")):
                record_flow_metric("jobs_timed_out", 1)
            logger.warning(
                f"[Failover] Job {job_id} gagal di Akun #{account_id} ({error_msg}) -> "
                f"requeued ke antrean dengan backoff {backoff_s:.2f}s "
                f"(retry {current_retry + 1}; remaining_active={remaining_active_ids}; tried={tried_accounts})"
            )
            return "requeued"

        tried_str = ", ".join(f"Akun #{aid}" for aid in tried_accounts)
        final_err = f"Gagal di semua akun Google Flow yang dicoba ({tried_str}): {error_msg}"
        update_job_status(
            tx_conn,
            job_id,
            "failed",
            error_message=final_err,
            debug_screenshot_url=debug_screenshot_url,
        )
        clear_failed_accounts_for_job(job_id)
        advance_render_batch_on_job_terminal(tx_conn, job_id, "failed", final_err)
        logger.error(f"[FailoverExhausted] Job {job_id} gagal permanen setelah mencoba [{tried_str}]: {error_msg}")
        return "failed"

    outcome = run_sqlite_immediate_tx(conn, _failover_tx)
    if outcome == "failed":
        record_flow_metric("jobs_failed", 1)
        record_flow_metric("jobs_running", -1)
        if any(tok in error_msg.lower() for tok in ("timeout", "deadline", "90 detik")):
            record_flow_metric("jobs_timed_out", 1)
    return outcome


def _compute_batch_rollups_sqlite(conn: sqlite3.Connection, batch_id: str) -> dict[str, int]:
    """Compute authoritative COUNT(*) rollups for a batch inside the active transaction."""
    row = conn.execute(
        """
        SELECT
            COUNT(*) AS total_jobs,
            COALESCE(SUM(CASE WHEN status = 'completed' THEN 1 ELSE 0 END), 0) AS completed_shots,
            COALESCE(SUM(CASE WHEN status IN ('failed', 'cancelled') THEN 1 ELSE 0 END), 0) AS failed_shots,
            COALESCE(SUM(CASE WHEN status IN ('queued', 'processing', 'waiting_parent', 'muse_queued') THEN 1 ELSE 0 END), 0) AS remaining_jobs
        FROM flow_image_jobs
        WHERE batch_id = ?
        """,
        (batch_id,),
    ).fetchone()
    sc_row = conn.execute(
        """
        SELECT COUNT(*) FROM (
            SELECT scene_id
            FROM flow_image_jobs
            WHERE batch_id = ? AND scene_id IS NOT NULL
            GROUP BY scene_id
            HAVING COUNT(*) > 0
               AND SUM(CASE WHEN status = 'completed' THEN 1 ELSE 0 END) = COUNT(*)
        )
        """,
        (batch_id,),
    ).fetchone()
    return {
        "total_jobs": int(row[0]) if row else 0,
        "completed_shots": int(row[1]) if row else 0,
        "failed_shots": int(row[2]) if row else 0,
        "remaining_jobs": int(row[3]) if row else 0,
        "completed_scenes": int(sc_row[0]) if sc_row else 0,
    }


def _is_parallel_batch_sqlite(
    conn: sqlite3.Connection,
    batch_row: sqlite3.Row,
    job_cols: set[str],
) -> bool:
    """Return True if batch uses pre-enqueued parallel jobs with parent dependencies."""
    batch_id = str(batch_row["id"])
    total_jobs_row = conn.execute(
        "SELECT COUNT(*) FROM flow_image_jobs WHERE batch_id = ?",
        (batch_id,),
    ).fetchone()
    total_jobs = int(total_jobs_row[0]) if total_jobs_row else 0
    if "depends_on_job_id" in job_cols:
        dep_row = conn.execute(
            "SELECT 1 FROM flow_image_jobs WHERE batch_id = ? AND (depends_on_job_id IS NOT NULL OR status = 'waiting_parent') LIMIT 1",
            (batch_id,),
        ).fetchone()
        if dep_row is not None:
            return True
    total_shots = int(batch_row["total_shots"] or 0)
    return total_shots > 0 and total_jobs >= total_shots


def _unlock_dependent_jobs_for_parent_tx(
    conn: sqlite3.Connection,
    parent_job_id: str,
    batch_id: str,
) -> int:
    """Atomically unlock waiting_parent Shot #2..N jobs after Shot #1 commits preview_url."""
    job_cols = _get_table_columns(conn, "flow_image_jobs")
    if "depends_on_job_id" not in job_cols:
        return 0
    has_ignore_col = "ignore_existing_preview" in job_cols
    select_cols = "id, scene_id, shot_id" + (", ignore_existing_preview" if has_ignore_col else "")
    deps = conn.execute(
        f"""
        SELECT {select_cols} FROM flow_image_jobs
        WHERE batch_id = ? AND depends_on_job_id = ? AND status = 'waiting_parent'
        ORDER BY created_at ASC
        """,
        (batch_id, str(parent_job_id)),
    ).fetchall()
    if not deps:
        return 0

    has_scenes_tbl = _table_exists(conn, "scenes")
    has_shots_tbl = _table_exists(conn, "shots")
    unlocked = 0
    for dep in deps:
        dep_id = str(dep["id"])
        dep_scene_id = str(dep["scene_id"]) if dep["scene_id"] else None
        dep_shot_id = str(dep["shot_id"]) if dep["shot_id"] else None
        ignore_prev = bool(dep["ignore_existing_preview"]) if has_ignore_col else True

        scene_row = (
            conn.execute("SELECT * FROM scenes WHERE id = ?", (dep_scene_id,)).fetchone()
            if (has_scenes_tbl and dep_scene_id)
            else None
        )
        shot_row = (
            conn.execute("SELECT * FROM shots WHERE id = ?", (dep_shot_id,)).fetchone()
            if (has_shots_tbl and dep_shot_id)
            else None
        )
        primary_shot_row = (
            conn.execute(
                "SELECT * FROM shots WHERE scene_id = ? ORDER BY shot_number ASC, created_at ASC LIMIT 1",
                (dep_scene_id,),
            ).fetchone()
            if (has_shots_tbl and dep_scene_id)
            else None
        )
        validated_refs = resolve_batch_target_reference_paths_sync(
            conn,
            scene_row=scene_row,
            shot_row=shot_row,
            primary_shot_row=primary_shot_row,
            ignore_existing_preview=ignore_prev,
            is_primary_or_first_shot=False,
        )
        ref_json = json.dumps(validated_refs) if validated_refs else None
        cur = conn.execute(
            """
            UPDATE flow_image_jobs
            SET status = 'queued', reference_image_paths = ?
            WHERE id = ? AND status = 'waiting_parent'
            """,
            (ref_json, dep_id),
        )
        if cur.rowcount > 0:
            unlocked += 1
            logger.info(
                f"[BatchOrchestrator] Unlocked dependent job {dep_id} (parent={parent_job_id}, refs={validated_refs})"
            )
    return unlocked


def refresh_live_reference_paths(conn: sqlite3.Connection, job: sqlite3.Row, *, job_id: str | None = None) -> list[str]:
    """Re-resolve visual anchors from current DB state right before a job executes.

    Snapshots stored in flow_image_jobs.reference_image_paths become stale when the user
    replaces a character anchor after the batch was enqueued. Scene/shot jobs reuse the
    canonical batch resolver; character-sheet jobs read the live character row directly.
    """
    keys = job.keys()
    scene_id = str(job["scene_id"]) if "scene_id" in keys and job["scene_id"] else None
    shot_id = str(job["shot_id"]) if "shot_id" in keys and job["shot_id"] else None
    character_id = str(job["character_id"]) if "character_id" in keys and job["character_id"] else None

    if scene_id and _table_exists(conn, "scenes"):
        scene_row = conn.execute("SELECT * FROM scenes WHERE id = ?", (scene_id,)).fetchone()
        if not scene_row:
            raise LookupError(f"anchor scene not found: {scene_id}")
        shot_row = conn.execute("SELECT * FROM shots WHERE id = ?", (shot_id,)).fetchone() if shot_id and _table_exists(conn, "shots") else None
        if shot_id and (not shot_row or str(shot_row["scene_id"]) != scene_id):
            raise LookupError(f"anchor shot does not belong to scene: {shot_id}")
        primary_shot_row = conn.execute(
            "SELECT * FROM shots WHERE scene_id = ? ORDER BY shot_number ASC, created_at ASC LIMIT 1", (scene_id,)
        ).fetchone() if _table_exists(conn, "shots") else None
        ignore_prev = bool(job["ignore_existing_preview"]) if "ignore_existing_preview" in keys else True
        diag: dict[str, Any] = {}
        refs = resolve_batch_target_reference_paths_sync(
            conn, scene_row=scene_row, shot_row=shot_row, primary_shot_row=primary_shot_row,
            ignore_existing_preview=ignore_prev,
            is_primary_or_first_shot=shot_row is None or shot_id == str(primary_shot_row["id"]) if primary_shot_row else True,
            out_diagnostics=diag,
        )
        if diag.get("ambiguous_characters"):
            logger.warning(f"[{job_id}] Ambiguous character match in live anchor refresh: {diag['ambiguous_characters']}")
        if diag.get("stale_refs"):
            logger.warning(f"[{job_id}] Stale refs skipped in live anchor refresh: {diag['stale_refs']}")
        if job_id:
            details = list(diag.get("reference_diagnostics") or [{"ref": p} for p in refs])
            _persist_anchor_status(conn, job_id, details)
        return refs

    if character_id and _table_exists(conn, "characters"):
        row = conn.execute("SELECT closeup_image_url, front_image_url, sheet_metadata FROM characters WHERE id = ?", (character_id,)).fetchone()
        if not row:
            raise LookupError(f"anchor character not found: {character_id}")
        try:
            meta = json.loads(row["sheet_metadata"]) if isinstance(row["sheet_metadata"], str) else (row["sheet_metadata"] or {})
        except Exception as exc:
            raise ValueError("invalid character sheet_metadata for anchor resolution") from exc
        stale = bool(meta.get("downstream_anchor_stale"))
        front_url = row["front_image_url"]
        front_stale = stale and bool((meta.get("front") or {}).get("anchor_stale", True))
        front = front_url if not stale else None
        refs: list[str] = []
        details: list[dict[str, str]] = []
        for label, url, is_stale in (("closeup", row["closeup_image_url"], False), ("front", front_url, front_stale)):
            if not url:
                details.append({"anchor": label, "ref": "", "reason": "missing"})
                continue
            local = resolve_url_to_local_path(url)
            if is_stale:
                details.append({"anchor": label, "ref": local or str(url), "reason": "stale"})
            elif not local or not Path(local).is_file():
                details.append({"anchor": label, "ref": local or str(url), "reason": "missing"})
            elif Path(local).stat().st_size < 2048:
                details.append({"anchor": label, "ref": local, "reason": "size_filtered"})
            else:
                refs.append(local)
                details.append({"anchor": label, "ref": local})
        if job_id:
            _persist_anchor_status(conn, job_id, details)
        return refs

    if scene_id or character_id:
        raise RuntimeError("anchor source table unavailable")
    return []


def _should_preserve_immutable_anchor_status(conn: sqlite3.Connection, job_id: str, new_status: str) -> bool:
    """Return True if writing new_status to anchor_status_json would mutate an immutable snapshot.

    CB-BUG-01 fix: when prompt_snapshot exists, anchor_status_json is part of the
    immutable compiled envelope (compiler writes the status string there) and must
    NEVER be overwritten by worker runtime/refresh telemetry. Runtime upload
    telemetry belongs exclusively in runtime_anchor_status_json. Legacy jobs
    without a snapshot keep the previous behaviour (allow the write).
    """
    cols = _get_table_columns(conn, "flow_image_jobs")
    if "prompt_snapshot" not in cols:
        return False
    row = conn.execute(
        "SELECT prompt_snapshot FROM flow_image_jobs WHERE id = ?",
        (job_id,),
    ).fetchone()
    if not row:
        return False
    raw_snap = row["prompt_snapshot"] if isinstance(row, sqlite3.Row) else row[0]
    if not raw_snap:
        return False
    try:
        snap = json.loads(raw_snap) if isinstance(raw_snap, str) else raw_snap
    except (json.JSONDecodeError, TypeError, ValueError):
        return True
    if not isinstance(snap, dict):
        return True
    # Snapshot present (valid dict) => anchor_status_json is immutable. This covers
    # both the compiler's status-string form ('"present"') and the object form.
    return True


def _persist_anchor_refresh_error(conn: sqlite3.Connection, job_id: str, exc: Exception) -> None:
    """Persist visible degraded anchor state without mutating an immutable snapshot envelope."""
    cols = _get_table_columns(conn, "flow_image_jobs")
    payload = json.dumps({"status": "anchor_degraded", "reasons": [f"refresh_error: {type(exc).__name__}: {exc}"]})
    if "runtime_anchor_status_json" in cols:
        conn.execute("UPDATE flow_image_jobs SET runtime_anchor_status_json = ? WHERE id = ?", (payload, job_id))
    if "anchor_status_json" in cols and not _should_preserve_immutable_anchor_status(conn, job_id, "anchor_degraded"):
        conn.execute("UPDATE flow_image_jobs SET anchor_status_json = ? WHERE id = ?", (payload, job_id))


def _compute_anchor_telemetry(
    references: list[dict[str, Any]],
    *,
    batches: list[dict[str, Any]] | None = None,
) -> tuple[dict[str, Any], dict[str, Any]]:
    """Build (snapshot_compatible_status, rich_runtime_telemetry) from per-reference entries."""
    expected_count = len(references)
    uploaded_count = sum(1 for r in references if r.get("uploaded") is True or r.get("status") == "uploaded")
    failed_count = sum(1 for r in references if r.get("status") == "failed")
    skipped_count = sum(1 for r in references if r.get("status") == "skipped")
    pending_count = sum(1 for r in references if r.get("status") == "pending")
    has_degradation = any(
        r.get("reason") or r.get("status") in ("failed", "skipped")
        for r in references
    )
    overall_status = "anchor_degraded" if has_degradation else "present"
    if expected_count == 0:
        upload_status = "skipped"
    elif pending_count > 0 and uploaded_count == 0 and failed_count == 0:
        upload_status = "pending"
    elif uploaded_count == expected_count and failed_count == 0 and skipped_count == 0:
        upload_status = "all_uploaded"
    elif uploaded_count > 0:
        upload_status = "partial_upload"
    elif failed_count > 0:
        upload_status = "upload_failed"
    else:
        upload_status = "skipped"
    snapshot_payload = {
        "status": overall_status,
        "references": references,
    }
    runtime_payload = {
        "status": overall_status,
        "upload_status": upload_status,
        "expected_count": expected_count,
        "valid_count": expected_count - skipped_count,
        "uploaded_count": uploaded_count,
        "failed_count": failed_count,
        "skipped_count": skipped_count,
        "pending_count": pending_count,
        "batches": list(batches) if batches is not None else [],
        "references": references,
        "updated_at": datetime.now(timezone.utc).isoformat(),
    }
    return snapshot_payload, runtime_payload


def _persist_anchor_status(
    conn: sqlite3.Connection,
    job_id: str,
    references: list[dict[str, Any]],
    *,
    batches: list[dict[str, Any]] | None = None,
) -> dict[str, Any]:
    """Store ordered per-reference telemetry in runtime_anchor_status_json without mutating immutable snapshots."""
    snapshot_status, runtime_status = _compute_anchor_telemetry(references, batches=batches)
    cols = _get_table_columns(conn, "flow_image_jobs")
    if "runtime_anchor_status_json" in cols:
        conn.execute(
            "UPDATE flow_image_jobs SET runtime_anchor_status_json = ? WHERE id = ?",
            (json.dumps(runtime_status), job_id),
        )
    if "anchor_status_json" in cols and not _should_preserve_immutable_anchor_status(conn, job_id, snapshot_status["status"]):
        conn.execute(
            "UPDATE flow_image_jobs SET anchor_status_json = ? WHERE id = ?",
            (json.dumps(snapshot_status), job_id),
        )
    return snapshot_status


def _persist_refreshed_reference_paths(conn: sqlite3.Connection, job_id: str, refs: list[str] | None) -> None:
    if refs is None:
        return
    payload = json.dumps(refs)

    def _tx(tx_conn: sqlite3.Connection) -> None:
        tx_conn.execute(
            "UPDATE flow_image_jobs SET reference_image_paths = ? WHERE id = ?",
            (payload, job_id),
        )

    run_sqlite_immediate_tx(conn, _tx)


def _cancel_dependent_jobs_for_parent_tx(
    conn: sqlite3.Connection,
    parent_job_id: str,
    batch_id: str,
    scene_id: str | None,
    error_message: str | None,
    now_iso: str,
) -> int:
    """Cancel waiting_parent jobs in the same scene when their parent job fails terminally."""
    job_cols = _get_table_columns(conn, "flow_image_jobs")
    if "depends_on_job_id" not in job_cols:
        return 0
    if scene_id:
        deps = conn.execute(
            """
            SELECT id, shot_id FROM flow_image_jobs
            WHERE batch_id = ? AND status = 'waiting_parent'
              AND (depends_on_job_id = ? OR scene_id = ?)
            """,
            (batch_id, str(parent_job_id), scene_id),
        ).fetchall()
    else:
        deps = conn.execute(
            """
            SELECT id, shot_id FROM flow_image_jobs
            WHERE batch_id = ? AND status = 'waiting_parent' AND depends_on_job_id = ?
            """,
            (batch_id, str(parent_job_id)),
        ).fetchall()

    if not deps:
        return 0

    cancel_reason = f"Dibatalkan karena Shot #1 gagal: {error_message or 'failed'}"
    shot_cols = _get_table_columns(conn, "shots")
    cancelled_cnt = 0
    for dep in deps:
        cur = conn.execute(
            """
            UPDATE flow_image_jobs
            SET status = 'cancelled', error_message = ?, completed_at = ?
            WHERE id = ? AND status = 'waiting_parent'
            """,
            (cancel_reason, now_iso, str(dep["id"])),
        )
        if cur.rowcount > 0:
            cancelled_cnt += 1
        if dep["shot_id"] and "status" in shot_cols:
            conn.execute(
                "UPDATE shots SET status = 'CANCELLED' WHERE id = ?",
                (str(dep["shot_id"]),),
            )
    return cancelled_cnt


def _sync_parallel_batch_progress_tx(
    conn: sqlite3.Connection,
    batch_row: sqlite3.Row,
    *,
    last_error: str | None = None,
    preserve_existing_error: bool = True,
) -> None:
    """Recompute authoritative COUNT(*) rollups and update/finalize scene_render_batches."""
    batch_id = str(batch_row["id"])
    now_iso = datetime.now(timezone.utc).isoformat()
    rollups = _compute_batch_rollups_sqlite(conn, batch_id)
    completed_shots = rollups["completed_shots"]
    failed_shots = rollups["failed_shots"]
    remaining_jobs = rollups["remaining_jobs"]
    completed_scenes = rollups["completed_scenes"]

    batch_cols = _get_table_columns(conn, "scene_render_batches")
    has_failed_shots_col = "failed_shots" in batch_cols

    eff_error = last_error if last_error is not None else (batch_row["last_error"] if preserve_existing_error else None)

    if remaining_jobs == 0:
        if completed_shots == 0 and failed_shots > 0:
            final_status = "failed"
        elif failed_shots > 0 and completed_shots > 0:
            final_status = "partial_success"
        else:
            final_status = "completed"
        completed_at_val = now_iso if final_status in ("completed", "partial_success") else None
        if final_status == "completed":
            eff_error = None
        elif final_status == "partial_success" and not eff_error:
            eff_error = f"{failed_shots} shot gagal; {completed_scenes}/{batch_row['total_scenes']} scene selesai."

        set_parts = [
            "status = ?",
            "completed_shots = ?",
            "completed_scenes = ?",
            "active_flow_job_id = NULL",
            "last_error = ?",
            "completed_at = ?",
            "updated_at = ?",
        ]
        params: list[Any] = [
            final_status,
            completed_shots,
            completed_scenes,
            eff_error,
            completed_at_val,
            now_iso,
        ]
        if has_failed_shots_col:
            set_parts.append("failed_shots = ?")
            params.append(failed_shots)
        params.append(batch_id)

        conn.execute(
            f"UPDATE scene_render_batches SET {', '.join(set_parts)} WHERE id = ? AND status = 'running'",
            tuple(params),
        )
        logger.info(
            f"[BatchOrchestrator] Batch {batch_id} selesai ({final_status}): "
            f"{completed_scenes}/{batch_row['total_scenes']} scenes, "
            f"{completed_shots}/{batch_row['total_shots']} shots, failed={failed_shots}."
        )
        return

    rep_job = conn.execute(
        """
        SELECT id, scene_id, shot_id FROM flow_image_jobs
        WHERE batch_id = ? AND status IN ('processing', 'queued', 'muse_queued')
        ORDER BY CASE WHEN status = 'processing' THEN 0 ELSE 1 END ASC, created_at ASC
        LIMIT 1
        """,
        (batch_id,),
    ).fetchone()

    rep_job_id = str(rep_job["id"]) if rep_job else None
    rep_scene_id = str(rep_job["scene_id"]) if (rep_job and rep_job["scene_id"]) else batch_row["current_scene_id"]
    rep_shot_id = str(rep_job["shot_id"]) if (rep_job and rep_job["shot_id"]) else batch_row["current_shot_id"]
    rep_scene_num = batch_row["current_scene_number"]
    rep_shot_num = batch_row["current_shot_number"]

    if rep_scene_id and _table_exists(conn, "scenes"):
        sc_num_row = conn.execute("SELECT scene_number FROM scenes WHERE id = ?", (str(rep_scene_id),)).fetchone()
        if sc_num_row is not None:
            rep_scene_num = int(sc_num_row[0])
    if rep_shot_id and _table_exists(conn, "shots"):
        sh_num_row = conn.execute("SELECT shot_number FROM shots WHERE id = ?", (str(rep_shot_id),)).fetchone()
        if sh_num_row is not None:
            rep_shot_num = int(sh_num_row[0])

    set_parts = [
        "completed_shots = ?",
        "completed_scenes = ?",
        "current_scene_id = ?",
        "current_scene_number = ?",
        "current_shot_id = ?",
        "current_shot_number = ?",
        "active_flow_job_id = ?",
        "last_error = ?",
        "updated_at = ?",
    ]
    params = [
        completed_shots,
        completed_scenes,
        str(rep_scene_id) if rep_scene_id else None,
        rep_scene_num,
        str(rep_shot_id) if rep_shot_id else None,
        rep_shot_num,
        rep_job_id,
        eff_error,
        now_iso,
    ]
    if has_failed_shots_col:
        set_parts.append("failed_shots = ?")
        params.append(failed_shots)
    params.append(batch_id)

    conn.execute(
        f"UPDATE scene_render_batches SET {', '.join(set_parts)} WHERE id = ? AND status = 'running'",
        tuple(params),
    )


def advance_render_batch_on_job_terminal(
    conn: sqlite3.Connection,
    job_id: str,
    terminal_status: str,
    error_message: str | None = None,
) -> None:
    """Persistently advance, unlock dependents, or finalize a scene_render_batches run."""
    if not _table_exists(conn, "scene_render_batches"):
        return
    job_cols = _get_table_columns(conn, "flow_image_jobs")
    if "batch_id" not in job_cols:
        return

    with _BATCH_TRANSITION_LOCK:
        def _advance_tx(tx_conn: sqlite3.Connection) -> None:
            select_job_cols = "id, batch_id"
            if "scene_id" in job_cols:
                select_job_cols += ", scene_id"
            if "shot_id" in job_cols:
                select_job_cols += ", shot_id"
            job_row = tx_conn.execute(
                f"SELECT {select_job_cols} FROM flow_image_jobs WHERE id = ?",
                (str(job_id),),
            ).fetchone()
            if not job_row or not job_row["batch_id"]:
                return
            batch_id = str(job_row["batch_id"])

            batch = tx_conn.execute(
                "SELECT * FROM scene_render_batches WHERE id = ?",
                (batch_id,),
            ).fetchone()
            if not batch or batch["status"] != "running":
                return

            now_iso = datetime.now(timezone.utc).isoformat()
            is_parallel = _is_parallel_batch_sqlite(tx_conn, batch, job_cols)

            if is_parallel:
                job_scene_id = str(job_row["scene_id"]) if ("scene_id" in job_row.keys() and job_row["scene_id"]) else None
                job_shot_id = str(job_row["shot_id"]) if ("shot_id" in job_row.keys() and job_row["shot_id"]) else None
                shot_cols = _get_table_columns(tx_conn, "shots")
                scene_cols = _get_table_columns(tx_conn, "scenes")

                if terminal_status == "completed":
                    if job_shot_id and "status" in shot_cols:
                        tx_conn.execute(
                            "UPDATE shots SET status = 'COMPLETED' WHERE id = ?",
                            (job_shot_id,),
                        )
                    _unlock_dependent_jobs_for_parent_tx(tx_conn, str(job_id), batch_id)
                    if job_scene_id and "status" in scene_cols:
                        sc_counts = tx_conn.execute(
                            """
                            SELECT COUNT(*), COALESCE(SUM(CASE WHEN status = 'completed' THEN 1 ELSE 0 END), 0)
                            FROM flow_image_jobs
                            WHERE batch_id = ? AND scene_id = ?
                            """,
                            (batch_id, job_scene_id),
                        ).fetchone()
                        if sc_counts and int(sc_counts[0]) > 0 and int(sc_counts[0]) == int(sc_counts[1]):
                            tx_conn.execute(
                                "UPDATE scenes SET status = 'COMPLETED' WHERE id = ?",
                                (job_scene_id,),
                            )
                    _sync_parallel_batch_progress_tx(tx_conn, batch)
                    return

                if terminal_status == "failed":
                    if job_shot_id and "status" in shot_cols:
                        tx_conn.execute(
                            "UPDATE shots SET status = 'FAILED' WHERE id = ?",
                            (job_shot_id,),
                        )
                    if job_scene_id and "status" in scene_cols:
                        tx_conn.execute(
                            "UPDATE scenes SET status = 'FAILED' WHERE id = ?",
                            (job_scene_id,),
                        )
                    cancelled_deps = _cancel_dependent_jobs_for_parent_tx(
                        tx_conn,
                        str(job_id),
                        batch_id,
                        job_scene_id,
                        error_message,
                        now_iso,
                    )
                    logger.error(
                        f"[BatchOrchestrator] Job {job_id} (scene={job_scene_id}) gagal; "
                        f"cancelled {cancelled_deps} dependent shots in scene without halting batch {batch_id}: {error_message}"
                    )
                    _sync_parallel_batch_progress_tx(
                        tx_conn,
                        batch,
                        last_error=error_message or "Job Google Flow gagal.",
                    )
                    return

                if terminal_status == "cancelled":
                    _cancel_dependent_jobs_for_parent_tx(
                        tx_conn,
                        str(job_id),
                        batch_id,
                        job_scene_id,
                        error_message or "Job cancelled",
                        now_iso,
                    )
                    _sync_parallel_batch_progress_tx(
                        tx_conn,
                        batch,
                        last_error=error_message,
                    )
                    return
                return

            # Legacy sequential single-cursor fallback (when jobs were not pre-enqueued up front)
            active_job_id = str(batch["active_flow_job_id"]) if batch["active_flow_job_id"] else None
            if active_job_id and active_job_id != str(job_id):
                return

            if terminal_status == "failed":
                tx_conn.execute(
                    """
                    UPDATE scene_render_batches
                    SET status = 'failed', last_error = ?, active_flow_job_id = NULL, updated_at = ?
                    WHERE id = ? AND status = 'running'
                    """,
                    (error_message or "Job Google Flow gagal.", now_iso, batch_id),
                )
                logger.error(f"[BatchOrchestrator] Batch {batch_id} dihentikan (failed) pada job {job_id}: {error_message}")
                return

            if terminal_status == "cancelled":
                tx_conn.execute(
                    """
                    UPDATE scene_render_batches
                    SET status = 'cancelled', last_error = ?, active_flow_job_id = NULL, updated_at = ?
                    WHERE id = ? AND status = 'running'
                    """,
                    (error_message or "Dibatalkan.", now_iso, batch_id),
                )
                logger.info(f"[BatchOrchestrator] Batch {batch_id} ditandai cancelled.")
                return

            if terminal_status != "completed":
                return

            project_id = str(batch["project_id"])
            scenes = tx_conn.execute(
                "SELECT * FROM scenes WHERE project_id = ? ORDER BY scene_number ASC, created_at ASC",
                (project_id,),
            ).fetchall()
            if not scenes:
                tx_conn.execute(
                    """
                    UPDATE scene_render_batches
                    SET status = 'completed', active_flow_job_id = NULL, completed_at = ?, updated_at = ?
                    WHERE id = ? AND status = 'running'
                    """,
                    (now_iso, now_iso, batch_id),
                )
                return

            curr_scene_id = str(batch["current_scene_id"]) if batch["current_scene_id"] else None
            curr_scene_idx = int(batch["current_scene_index"] or 0)
            if curr_scene_id:
                for idx, sc in enumerate(scenes):
                    if str(sc["id"]) == curr_scene_id:
                        curr_scene_idx = idx
                        break
            curr_scene_idx = max(0, min(curr_scene_idx, len(scenes) - 1))
            curr_scene = scenes[curr_scene_idx]

            scene_shots = tx_conn.execute(
                "SELECT * FROM shots WHERE scene_id = ? ORDER BY shot_number ASC, created_at ASC",
                (str(curr_scene["id"]),),
            ).fetchall()
            curr_shot_id = str(batch["current_shot_id"]) if batch["current_shot_id"] else None
            curr_shot_idx = int(batch["current_shot_index"] or 0)
            if curr_shot_id and scene_shots:
                for idx, sh in enumerate(scene_shots):
                    if str(sh["id"]) == curr_shot_id:
                        curr_shot_idx = idx
                        break
            curr_shot_idx = max(0, curr_shot_idx)

            rollups = _compute_batch_rollups_sqlite(tx_conn, batch_id)
            new_completed_shots = rollups["completed_shots"]

            if curr_shot_idx + 1 < len(scene_shots):
                next_scene_idx = curr_scene_idx
                next_scene = curr_scene
                next_shot_idx = curr_shot_idx + 1
                next_shot = scene_shots[next_shot_idx]
                next_primary_shot = scene_shots[0]
                completed_sc_row = tx_conn.execute(
                    "SELECT COUNT(*) FROM scenes WHERE project_id = ? AND status = 'COMPLETED'",
                    (project_id,),
                ).fetchone()
                new_completed_scenes = int(completed_sc_row[0]) if completed_sc_row else int(batch["completed_scenes"] or 0)
            else:
                tx_conn.execute(
                    "UPDATE scenes SET status = 'COMPLETED' WHERE id = ?",
                    (str(curr_scene["id"]),),
                )
                completed_sc_row = tx_conn.execute(
                    "SELECT COUNT(*) FROM scenes WHERE project_id = ? AND status = 'COMPLETED'",
                    (project_id,),
                ).fetchone()
                new_completed_scenes = int(completed_sc_row[0]) if completed_sc_row else (int(batch["completed_scenes"] or 0) + 1)
                if curr_scene_idx + 1 < len(scenes):
                    next_scene_idx = curr_scene_idx + 1
                    next_scene = scenes[next_scene_idx]
                    next_shots = tx_conn.execute(
                        "SELECT * FROM shots WHERE scene_id = ? ORDER BY shot_number ASC, created_at ASC",
                        (str(next_scene["id"]),),
                    ).fetchall()
                    next_shot_idx = 0
                    next_shot = next_shots[0] if next_shots else None
                    next_primary_shot = next_shot
                else:
                    tx_conn.execute(
                        """
                        UPDATE scene_render_batches
                        SET status = 'completed',
                            completed_shots = ?,
                            completed_scenes = ?,
                            active_flow_job_id = NULL,
                            last_error = NULL,
                            completed_at = ?,
                            updated_at = ?
                        WHERE id = ? AND status = 'running'
                        """,
                        (
                            new_completed_shots,
                            new_completed_scenes,
                            now_iso,
                            now_iso,
                            batch_id,
                        ),
                    )
                    logger.info(
                        f"[BatchOrchestrator] Batch {batch_id} SELESAI 100%! "
                        f"({new_completed_scenes}/{batch['total_scenes']} scenes, {new_completed_shots}/{batch['total_shots']} shots)"
                    )
                    return

            try:
                new_job_id = compile_and_enqueue_batch_target_sync(
                    tx_conn,
                    batch_id=batch_id,
                    scene_row=next_scene,
                    shot_row=next_shot,
                    primary_shot_row=next_primary_shot,
                    ignore_existing_preview=bool(batch["overwrite"]),
                    delete_old_file=bool(batch["delete_old_files"]),
                )
            except Exception as enq_exc:
                err_msg = f"Gagal enqueue target berikutnya: {enq_exc}"
                tx_conn.execute(
                    """
                    UPDATE scene_render_batches
                    SET status = 'failed', last_error = ?, active_flow_job_id = NULL, updated_at = ?
                    WHERE id = ? AND status = 'running'
                    """,
                    (err_msg, now_iso, batch_id),
                )
                logger.error(f"[BatchOrchestrator] {err_msg}", exc_info=True)
                return

            next_shot_id_val = str(next_shot["id"]) if next_shot else None
            next_shot_num_val = int(next_shot["shot_number"]) if next_shot else 1
            tx_conn.execute(
                """
                UPDATE scene_render_batches
                SET completed_shots = ?,
                    completed_scenes = ?,
                    current_scene_index = ?,
                    current_scene_id = ?,
                    current_scene_number = ?,
                    current_shot_index = ?,
                    current_shot_id = ?,
                    current_shot_number = ?,
                    active_flow_job_id = ?,
                    updated_at = ?
                WHERE id = ? AND status = 'running'
                """,
                (
                    new_completed_shots,
                    new_completed_scenes,
                    next_scene_idx,
                    str(next_scene["id"]),
                    int(next_scene["scene_number"]),
                    next_shot_idx,
                    next_shot_id_val,
                    next_shot_num_val,
                    new_job_id,
                    now_iso,
                    batch_id,
                ),
            )
            logger.info(
                f"[BatchOrchestrator] Batch {batch_id} lanjut ke Scene #{next_scene['scene_number']} "
                f"Shot #{next_shot_num_val} (job={new_job_id}, progress={new_completed_shots}/{batch['total_shots']})."
            )

        run_sqlite_immediate_tx(conn, _advance_tx)


def reconcile_running_render_batches(conn: sqlite3.Connection) -> None:
    """Lightweight watchdog: reconcile parallel dependency unlocks/rollups and legacy cursor gaps."""
    if not _table_exists(conn, "scene_render_batches"):
        return

    job_cols = _get_table_columns(conn, "flow_image_jobs")
    batches = conn.execute(
        "SELECT * FROM scene_render_batches WHERE status = 'running'"
    ).fetchall()
    for batch in batches:
        batch_id = str(batch["id"])

        if _is_parallel_batch_sqlite(conn, batch, job_cols):
            with _BATCH_TRANSITION_LOCK:
                def _reconcile_parallel_tx(tx_conn: sqlite3.Connection) -> None:
                    fresh_batch = tx_conn.execute(
                        "SELECT * FROM scene_render_batches WHERE id = ? AND status = 'running'",
                        (batch_id,),
                    ).fetchone()
                    if not fresh_batch:
                        return
                    now_iso = datetime.now(timezone.utc).isoformat()
                    if "depends_on_job_id" in job_cols:
                        done_parents = tx_conn.execute(
                            """
                            SELECT DISTINCT p.id, p.status, p.scene_id, p.error_message
                            FROM flow_image_jobs p
                            JOIN flow_image_jobs c ON c.depends_on_job_id = p.id
                            WHERE p.batch_id = ?
                              AND c.batch_id = ?
                              AND c.status = 'waiting_parent'
                              AND p.status IN ('completed', 'failed', 'cancelled')
                            """,
                            (batch_id, batch_id),
                        ).fetchall()
                        for p_row in done_parents:
                            if p_row["status"] == "completed":
                                _unlock_dependent_jobs_for_parent_tx(tx_conn, str(p_row["id"]), batch_id)
                            else:
                                _cancel_dependent_jobs_for_parent_tx(
                                    tx_conn,
                                    str(p_row["id"]),
                                    batch_id,
                                    str(p_row["scene_id"]) if p_row["scene_id"] else None,
                                    p_row["error_message"],
                                    now_iso,
                                )

                    scene_cols = _get_table_columns(tx_conn, "scenes")
                    if "status" in scene_cols:
                        done_scene_rows = tx_conn.execute(
                            """
                            SELECT scene_id
                            FROM flow_image_jobs
                            WHERE batch_id = ? AND scene_id IS NOT NULL
                            GROUP BY scene_id
                            HAVING COUNT(*) > 0
                               AND SUM(CASE WHEN status = 'completed' THEN 1 ELSE 0 END) = COUNT(*)
                            """,
                            (batch_id,),
                        ).fetchall()
                        for sc_r in done_scene_rows:
                            tx_conn.execute(
                                "UPDATE scenes SET status = 'COMPLETED' WHERE id = ? AND status != 'COMPLETED'",
                                (str(sc_r[0]),),
                            )

                    _sync_parallel_batch_progress_tx(tx_conn, fresh_batch)

                run_sqlite_immediate_tx(conn, _reconcile_parallel_tx)
            continue

        active_job_id = str(batch["active_flow_job_id"]) if batch["active_flow_job_id"] else None
        if active_job_id:
            job_row = conn.execute(
                "SELECT status, error_message FROM flow_image_jobs WHERE id = ?",
                (active_job_id,),
            ).fetchone()
            if job_row:
                j_status = job_row["status"]
                if j_status in ("queued", "processing"):
                    continue
                if j_status in ("completed", "failed", "cancelled"):
                    advance_render_batch_on_job_terminal(
                        conn,
                        active_job_id,
                        j_status,
                        job_row["error_message"],
                    )
                    continue

        # active_flow_job_id is NULL or missing row -> re-enqueue current target (legacy sequential mode)
        with _BATCH_TRANSITION_LOCK:
            def _reconcile_legacy_tx(tx_conn: sqlite3.Connection) -> None:
                fresh_batch = tx_conn.execute(
                    "SELECT * FROM scene_render_batches WHERE id = ? AND status = 'running'",
                    (batch_id,),
                ).fetchone()
                if not fresh_batch or fresh_batch["active_flow_job_id"]:
                    return

                project_id = str(fresh_batch["project_id"])
                scenes = tx_conn.execute(
                    "SELECT * FROM scenes WHERE project_id = ? ORDER BY scene_number ASC, created_at ASC",
                    (project_id,),
                ).fetchall()
                if not scenes:
                    return
                curr_scene_id = str(fresh_batch["current_scene_id"]) if fresh_batch["current_scene_id"] else None
                curr_scene_idx = int(fresh_batch["current_scene_index"] or 0)
                target_scene = None
                if curr_scene_id:
                    target_scene = next((s for s in scenes if str(s["id"]) == curr_scene_id), None)
                if target_scene is None and 0 <= curr_scene_idx < len(scenes):
                    target_scene = scenes[curr_scene_idx]
                if target_scene is None:
                    return

                shots = tx_conn.execute(
                    "SELECT * FROM shots WHERE scene_id = ? ORDER BY shot_number ASC, created_at ASC",
                    (str(target_scene["id"]),),
                ).fetchall()
                curr_shot_id = str(fresh_batch["current_shot_id"]) if fresh_batch["current_shot_id"] else None
                curr_shot_idx = int(fresh_batch["current_shot_index"] or 0)
                target_shot = None
                if curr_shot_id and shots:
                    target_shot = next((sh for sh in shots if str(sh["id"]) == curr_shot_id), None)
                if target_shot is None and shots and 0 <= curr_shot_idx < len(shots):
                    target_shot = shots[curr_shot_idx]
                primary_shot = shots[0] if shots else None

                new_job_id = compile_and_enqueue_batch_target_sync(
                    tx_conn,
                    batch_id=batch_id,
                    scene_row=target_scene,
                    shot_row=target_shot,
                    primary_shot_row=primary_shot,
                    ignore_existing_preview=bool(fresh_batch["overwrite"]),
                    delete_old_file=bool(fresh_batch["delete_old_files"]),
                )
                tx_conn.execute(
                    "UPDATE scene_render_batches SET active_flow_job_id = ?, updated_at = ? WHERE id = ? AND status = 'running'",
                    (new_job_id, datetime.now(timezone.utc).isoformat(), batch_id),
                )
                logger.info(
                    f"[BatchWatchdog] Resumed stalled batch {batch_id} at Scene #{target_scene['scene_number']} "
                    f"Shot #{target_shot['shot_number'] if target_shot else 1} (job={new_job_id})."
                )

            try:
                run_sqlite_immediate_tx(conn, _reconcile_legacy_tx)
            except Exception as wd_exc:
                logger.warning(f"[BatchWatchdog] Gagal recovery batch {batch_id}: {wd_exc}")


def find_matching_locator(page: Page, selectors: list[str], timeout_ms: int = 3000):
    """Return first visible locator matching any selector, polling up to timeout_ms.

    Playwright's Locator.is_visible() ignores timeout and checks instantaneously;
    we poll until deadline so dynamic UI controls (settings trigger, upload modal,
    add-to-prompt button, prompt input) are reliably awaited.
    """
    if not selectors:
        return None
    deadline = time.monotonic() + max(0.0, timeout_ms / 1000.0)
    while True:
        for sel in selectors:
            try:
                loc = page.locator(sel).first
                if loc.is_visible():
                    return loc
            except Exception:
                continue
        if time.monotonic() >= deadline:
            return None
        page.wait_for_timeout(150)


def resolve_job_asset_role(job: Any) -> str:
    """Classify a Flow job's mutually exclusive asset role."""
    keys = set(job.keys()) if hasattr(job, "keys") else set()
    char_id = job["character_id"] if "character_id" in keys else None
    target_type = job["target_type"] if "target_type" in keys else None
    asset_slot = job["asset_slot"] if "asset_slot" in keys else None
    state_id = job["state_id"] if "state_id" in keys else None
    if char_id or target_type or asset_slot or state_id:
        return "character_sheet"
    scene_id = job["scene_id"] if "scene_id" in keys else None
    shot_id = job["shot_id"] if "shot_id" in keys else None
    if scene_id or shot_id:
        return "scene_keyframe"
    return "project_preview"


def _is_character_sheet_ref_path(path: str | None) -> bool:
    """Return True if a local reference path is a character/bank sheet asset."""
    if not path:
        return False
    name = os.path.basename(str(path)).lower()
    return name.startswith(("char_", "bank_"))


_REF_SIGNATURE_CACHE_LOCK = threading.Lock()
_REF_SIGNATURE_CACHE: dict[tuple[str, int, int], tuple[str, Image.Image | None]] = {}
_REF_SIGNATURE_CACHE_MAX = 256


def _get_cached_ref_signature(path: str) -> tuple[str, Image.Image | None] | None:
    """Return (sha256_hex, 64x64_RGB_thumb) for a reference image, cached by (path, mtime_ns, size)."""
    if not path:
        return None
    try:
        st = os.stat(path)
    except OSError:
        return None
    if st.st_size <= 1024:
        return None

    cache_key = (path, st.st_mtime_ns, st.st_size)
    with _REF_SIGNATURE_CACHE_LOCK:
        cached = _REF_SIGNATURE_CACHE.get(cache_key)
        if cached is not None:
            return cached

    try:
        with open(path, "rb") as rf:
            ref_bytes = rf.read()
        ref_sha256 = hashlib.sha256(ref_bytes).hexdigest()
        ref_thumb: Image.Image | None = None
        try:
            with Image.open(io.BytesIO(ref_bytes)) as ref_im:
                ref_thumb = ref_im.convert("RGB").resize((64, 64), Image.Resampling.BILINEAR)
        except Exception:
            ref_thumb = None
    except Exception:
        return None

    with _REF_SIGNATURE_CACHE_LOCK:
        if len(_REF_SIGNATURE_CACHE) >= _REF_SIGNATURE_CACHE_MAX:
            # Evict oldest inserted entry to keep memory bounded
            _REF_SIGNATURE_CACHE.pop(next(iter(_REF_SIGNATURE_CACHE)))
        _REF_SIGNATURE_CACHE[cache_key] = (ref_sha256, ref_thumb)
    return ref_sha256, ref_thumb


def _is_perceptual_clone_of_refs(
    raw_bytes: bytes,
    candidate_paths: list[str],
    *,
    candidate_src: str | None = None,
    pre_submit_srcs: set[str] | None = None,
    known_output_hashes: set[str] | None = None,
    enforce_perceptual_paths: set[str] | None = None,
) -> bool:
    """Detect exact clones of references/outputs, and perceptual clones of pre-submit URLs.

    Phase 30D (BUG-03):
    - Exact byte/SHA-256 match against any reference image is always rejected.
    - Exact SHA-256 match against known_output_hashes is always rejected (duplicate output).
    - Perceptual similarity (mean_diff < 4.5) against a reference rejects when the
      candidate URL was already present before submit (or no URL context was supplied),
      AND always rejects for character-sheet references (`enforce_perceptual_paths` or
      `char_*`/`bank_*` filenames) so uploaded character sheets re-encoded by Flow
      can never leak into a scene_keyframe shot slot.
    """
    if not raw_bytes:
        return False

    cand_hash = hashlib.sha256(raw_bytes).hexdigest()
    if known_output_hashes and cand_hash in known_output_hashes:
        return True

    if not candidate_paths:
        return False

    is_new_post_submit_url = (
        pre_submit_srcs is not None
        and bool(candidate_src)
        and candidate_src not in pre_submit_srcs
    )
    enforced_set = enforce_perceptual_paths or set()
    has_enforced_paths = any((rp in enforced_set) or _is_character_sheet_ref_path(rp) for rp in candidate_paths)

    ref_entries: list[tuple[str, str, Image.Image | None]] = []
    for rp in candidate_paths:
        sig = _get_cached_ref_signature(rp)
        if sig is None:
            continue
        ref_sha256, ref_thumb = sig
        if cand_hash == ref_sha256:
            return True
        ref_entries.append((rp, ref_sha256, ref_thumb))

    if not ref_entries:
        return False

    need_perceptual = (not is_new_post_submit_url) or has_enforced_paths
    if not need_perceptual:
        return False

    cand_thumb: Image.Image | None = None
    try:
        with Image.open(io.BytesIO(raw_bytes)) as cand_im:
            cand_thumb = cand_im.convert("RGB").resize((64, 64), Image.Resampling.BILINEAR)
    except Exception:
        return False

    for rp, _ref_sha256, ref_thumb in ref_entries:
        is_enforced_ref = (rp in enforced_set) or _is_character_sheet_ref_path(rp)
        if (is_new_post_submit_url and not is_enforced_ref) or ref_thumb is None:
            continue
        try:
            diff = ImageChops.difference(cand_thumb, ref_thumb)
            mean_diff = sum(ImageStat.Stat(diff).mean) / 3.0
            if mean_diff < 4.5:
                return True
        except Exception:
            continue
    return False


def get_full_resolution_url(src: str) -> str:
    """Normalize Google Flow asset URL to ensure 100% uncompressed native full-resolution download (=s0)."""
    if not src:
        return src
    if "flow.google.com/asb/" in src or "googleusercontent.com" in src or "/asb/" in src:
        base_url = re.sub(r"=[^/]+$", "", src)
        return f"{base_url}=s0"
    return src


def download_image_from_src(page: Page, src: str) -> bytes | None:
    """Unduh data biner gambar resolusi penuh asli dari src."""
    if not src:
        return None

    if src.startswith("/"):
        try:
            src = page.evaluate("(s) => new URL(s, window.location.href).href", src)
        except Exception:
            pass

    # 1. Base64 Data URL
    if src.startswith("data:image"):
        try:
            _, b64_data = src.split(",", 1)
            return base64.b64decode(b64_data)
        except Exception as e:
            logger.warning(f"Gagal decode base64 data URL: {e}")
            return None

    # 2. HTTP / HTTPS URL - Download full-res via page.request (=s0)
    if src.startswith("http://") or src.startswith("https://"):
        full_res_url = get_full_resolution_url(src)
        try:
            logger.info(f"Mengunduh gambar resolusi penuh dari: {full_res_url[:100]}...")
            resp = page.request.get(full_res_url, timeout=30000)
            if resp.ok:
                body = resp.body()
                if body and len(body) > 50000:
                    return body
        except Exception as e:
            logger.debug(f"Direct request ke full_res_url gagal ({e}), mencoba fallback...")

        # Fallback via in-page fetch()
        try:
            b64_res = page.evaluate("""async (url) => {
                const response = await fetch(url);
                const blob = await response.blob();
                return new Promise((resolve, reject) => {
                    const reader = new FileReader();
                    reader.onloadend = () => resolve(reader.result);
                    reader.onerror = reject;
                    reader.readAsDataURL(blob);
                });
            }""", full_res_url)
            if b64_res and "," in b64_res:
                _, data = b64_res.split(",", 1)
                b = base64.b64decode(data)
                if len(b) > 50000:
                    return b
        except Exception as fe:
            logger.debug(f"In-page fetch fallback ke full_res_url gagal ({fe})...")

        # Fallback ke src original
        try:
            resp = page.request.get(src, timeout=20000)
            if resp.ok:
                body = resp.body()
                if body and len(body) > 50000:
                    return body
        except Exception:
            pass

        try:
            b64_orig = page.evaluate("""async (url) => {
                const response = await fetch(url);
                const blob = await response.blob();
                return new Promise((resolve, reject) => {
                    const reader = new FileReader();
                    reader.onloadend = () => resolve(reader.result);
                    reader.onerror = reject;
                    reader.readAsDataURL(blob);
                });
            }""", src)
            if b64_orig and "," in b64_orig:
                _, data = b64_orig.split(",", 1)
                b = base64.b64decode(data)
                if len(b) > 50000:
                    return b
        except Exception as e:
            logger.warning(f"Gagal mengunduh gambar via in-page fetch fallback: {e}")

    return None


def normalize_target_resolution(value: str | None) -> str:
    """Normalize target resolution setting ('1k', '2k', or '4k'), defaulting to '2k'."""
    norm = (value or "2k").strip().lower()
    return norm if norm in ("1k", "2k", "4k") else "2k"


def _dismiss_cdk_overlays(page: Page) -> None:
    """Dismiss any open Angular Material overlay panes so warm sessions remain clean."""
    for _ in range(2):
        try:
            pane = page.locator(".cdk-overlay-pane").first
            if not pane.is_visible():
                break
            page.keyboard.press("Escape")
            page.wait_for_timeout(200)
        except Exception:
            break


def _dismiss_cookie_bars(page: Page) -> bool:
    """Dismiss Glue cookie notification bars that intercept pointer events.

    The bars (e.g. #glue-cookie-notification-bar-1) overlay the canvas and
    make Playwright's actionability checks time out on unrelated clicks.
    Click the bar's accept/close button when present; if the bar stays
    visible afterwards, hide it via inline styles. Returns True when a
    visible cookie bar was found (and acted on)."""
    present = False
    for sel in ("#glue-cookie-notification-bar-1", "[id^='glue-cookie-notification-bar']"):
        try:
            bar = page.locator(sel).first
            if bar.count() == 0 or not bar.is_visible():
                continue
        except Exception:
            continue
        present = True
        try:
            btn = page.locator(f"{sel} button").first
            if btn.count() > 0 and btn.is_visible():
                btn.click(timeout=1500, force=True)
                page.wait_for_timeout(300)
        except Exception:
            pass
        try:
            if bar.is_visible():
                page.evaluate(
                    """(s) => { document.querySelectorAll(s).forEach((el) => {
                        el.style.setProperty('display', 'none', 'important');
                        el.style.setProperty('pointer-events', 'none', 'important');
                    }); }""",
                    sel,
                )
        except Exception:
            pass
    return present


def _safe_click(page: Page, loc, card_label: str = "", what: str = "click") -> bool:
    """Click with bounded cookie-bar interception recovery.

    Attempt 1: normal click (5s). Attempt 2: dismiss cookie bars, normal
    click (5s). Attempt 3: force click (pattern used elsewhere in this
    worker for overlay-prone buttons). Returns False only when loc is
    None; a failing force click propagates to the caller.
    """
    if loc is None:
        return False
    try:
        loc.click(timeout=5000)
        return True
    except Exception as exc:
        first_line = str(exc).splitlines()[0] if str(exc) else "click failed"
        logger.warning(
            f"[{card_label}] {what} intercepted/timed out ({first_line}); "
            "dismissing cookie bars and retrying once..."
        )
    _dismiss_cookie_bars(page)
    try:
        loc.click(timeout=5000)
        return True
    except Exception as exc:
        first_line = str(exc).splitlines()[0] if str(exc) else "click failed"
        logger.warning(
            f"[{card_label}] {what} retry failed ({first_line}); force-click fallback..."
        )
    loc.click(force=True)
    return True


def _click_generate_button(page: Page, gen_loc, card_label: str = "") -> bool:
    """Click the Flow generate button with bounded interception recovery."""
    return _safe_click(page, gen_loc, card_label, "Generate click")


def _is_locator_disabled(loc) -> bool:
    """Check whether a menu item locator is disabled or locked."""
    try:
        if loc.is_disabled():
            return True
    except Exception:
        pass
    try:
        if (loc.get_attribute("aria-disabled") or "").lower() == "true":
            return True
        cls = (loc.get_attribute("class") or "").lower()
        if "disabled" in cls:
            return True
    except Exception:
        pass
    return False


def _find_matching_in_scope(scope, selectors: list[str], timeout_ms: int = 3000):
    """Poll selectors inside a Playwright Locator scope until one is visible."""
    if not selectors:
        return None
    deadline = time.monotonic() + max(0.0, timeout_ms / 1000.0)
    while True:
        for sel in selectors:
            try:
                loc = scope.locator(sel).first
                if loc.is_visible():
                    return loc
            except Exception:
                continue
        if time.monotonic() >= deadline:
            return None
        time.sleep(0.15)


def _tag_target_tile(page: Page, cand_src: str, tile_selectors: list[str]) -> bool:
    """Mark the closest tile container owning cand_src with data-flow-target-tile='1'."""
    base_src = re.sub(r"=[^/]+$", "", cand_src or "")
    try:
        return bool(
            page.evaluate(
                """(data) => {
                    for (const old of document.querySelectorAll('[data-flow-target-tile]')) {
                        old.removeAttribute('data-flow-target-tile');
                    }
                    const candSrc = data.candSrc || '';
                    const baseSrc = data.baseSrc || '';
                    const tileSels = data.tileSels || [];
                    const imgs = Array.from(document.querySelectorAll('img'));
                    const match = imgs.find(img => {
                        const s = img.currentSrc || img.src || '';
                        return (candSrc && s === candSrc) || (baseSrc && s.startsWith(baseSrc));
                    });
                    if (!match) return false;
                    let target = null;
                    for (const sel of tileSels) {
                        const found = match.closest(sel);
                        if (found) { target = found; break; }
                    }
                    if (!target) {
                        let cur = match.parentElement;
                        for (let d = 0; d < 6 && cur; d++) {
                            const btns = cur.querySelectorAll('button');
                            if (btns.length >= 1 && btns.length <= 6) {
                                target = cur;
                                break;
                            }
                            cur = cur.parentElement;
                        }
                    }
                    if (!target) target = match.parentElement;
                    if (!target) return false;
                    target.setAttribute('data-flow-target-tile', '1');
                    return true;
                }""",
                {"candSrc": cand_src, "baseSrc": base_src, "tileSels": tile_selectors},
            )
        )
    except Exception:
        return False


def _clear_target_tile_tag(page: Page) -> None:
    try:
        page.evaluate(
            """() => {
                for (const el of document.querySelectorAll('[data-flow-target-tile]')) {
                    el.removeAttribute('data-flow-target-tile');
                }
            }"""
        )
    except Exception:
        pass


def _download_upscaled_from_tile(
    page: Page,
    selectors: dict[str, Any],
    cand_src: str,
    target_resolution: str,
    timeout_ms: int = 75000,
) -> tuple[bytes | None, str]:
    """Trigger Google Flow's post-generation 2K/4K export with 4K->2K->1K cascade."""
    eff_res = normalize_target_resolution(target_resolution)
    if eff_res == "1k" or not cand_src:
        return None, "1k"

    tiers = ["4k", "2k"] if eff_res == "4k" else ["2k"]
    tile_selectors = selectors.get("tile_container_selectors") or [
        "flow-image-tile",
        "flow-tile-container",
        "flow-grid-tile-container",
    ]
    more_selectors = selectors.get("tile_more_options_button") or [
        "button[aria-label*='Opsi lainnya' i]",
        "button[aria-label*='More options' i]",
        "button.mat-mdc-menu-trigger:has(mat-icon:has-text('more_vert'))",
    ]
    dl_menu_selectors = selectors.get("menu_download_item") or [
        ".cdk-overlay-pane button[role='menuitem']:has-text('Download')",
        ".cdk-overlay-pane button[role='menuitem']:has-text('Unduh')",
        ".cdk-overlay-pane [role='menuitem']:has(mat-icon:has-text('download'))",
    ]
    res_map = selectors.get("download_resolution_items") or {}

    for tier in tiers:
        min_long_edge = 3840 if tier == "4k" else 1920
        tier_selectors = res_map.get(tier) or [
            f".cdk-overlay-pane button[role='menuitem']:has-text('{tier.upper()}')",
            f".cdk-overlay-pane [role='menuitem']:has-text('{tier.upper()}')",
        ]

        for attempt in range(2):
            try:
                _dismiss_cdk_overlays(page)
                if not _tag_target_tile(page, cand_src, tile_selectors):
                    raise RuntimeError("Tile container untuk kandidat gambar tidak ditemukan.")

                tile = page.locator("[data-flow-target-tile='1']").first
                tile.scroll_into_view_if_needed()
                tile.hover()
                page.wait_for_timeout(250)

                more_btn = _find_matching_in_scope(tile, more_selectors, timeout_ms=2500)
                if not more_btn:
                    raise RuntimeError("Tombol 'Opsi lainnya' pada tile tidak ditemukan.")
                more_btn.click(force=True)
                page.wait_for_timeout(450)

                dl_item = find_matching_locator(page, dl_menu_selectors, timeout_ms=3000)
                if not dl_item:
                    raise RuntimeError("Menu item 'Download' tidak ditemukan di overlay.")

                dl_item.hover()
                page.wait_for_timeout(550)
                res_btn = find_matching_locator(page, tier_selectors, timeout_ms=1200)
                if not res_btn:
                    dl_item.click(force=True)
                    page.wait_for_timeout(550)
                    res_btn = find_matching_locator(page, tier_selectors, timeout_ms=2000)

                if not res_btn:
                    logger.info(f"[Cascade] Opsi resolusi {tier.upper()} tidak ditemukan di submenu.")
                    break

                if _is_locator_disabled(res_btn):
                    logger.info(f"[Cascade] Opsi resolusi {tier.upper()} terkunci/disabled (butuh Upgrade), cascade ke tier berikutnya...")
                    break

                logger.info(f"[Phase2] Memicu download native {tier.upper()} dari Google Flow (timeout={timeout_ms // 1000}s)...")
                with page.expect_download(timeout=timeout_ms) as dl_info:
                    res_btn.click()
                dl = dl_info.value
                dl_path = dl.path()
                if not dl_path or not os.path.exists(dl_path):
                    raise RuntimeError(f"File hasil download {tier.upper()} tidak ditemukan.")

                raw_bytes = Path(dl_path).read_bytes()
                with Image.open(io.BytesIO(raw_bytes)) as im:
                    w, h = im.size
                if max(w, h) < min_long_edge:
                    raise RuntimeError(
                        f"Dimensi download {tier.upper()} ({w}x{h}) di bawah ambang {min_long_edge}px."
                    )
                logger.info(
                    f"[Phase2] Download {tier.upper()} SUKSES: {w}x{h}, {len(raw_bytes) / 1024.0:.1f} KB"
                )
                return raw_bytes, tier

            except Exception as exc:
                logger.warning(f"[Phase2] Percobaan {attempt + 1}/2 untuk {tier.upper()} gagal: {exc}")
                if attempt == 0:
                    page.wait_for_timeout(500)
            finally:
                _dismiss_cdk_overlays(page)
                _clear_target_tile_tag(page)

    return None, "1k_fallback"


def dismiss_onboarding_dialogs(page: Page, max_attempts: int = 4) -> None:
    """Otomatis mendeteksi dan menyelesaikan onboarding terms, modal dialog, dan banner pengumuman."""
    for attempt in range(max_attempts):
        try:
            dialog = page.locator("mat-dialog-container, [role='dialog'], .mat-mdc-dialog-container").first
            if not dialog.is_visible(timeout=500):
                break

            logger.info(f"[Onboarding] Modal dialog terdeteksi (tahap {attempt + 1}), memproses penutupan otomatis...")

            # 1. Centang seluruh checkbox persetujuan yang belum aktif
            checkboxes = page.locator(
                "mat-dialog-container input[type='checkbox'], [role='dialog'] input[type='checkbox']"
            ).all()
            for cb in checkboxes:
                try:
                    if not cb.is_checked():
                        cb.click(force=True)
                        page.wait_for_timeout(300)
                except Exception:
                    pass

            # 2. Klik tombol 'Berikutnya' / 'Next' jika ada
            next_btn = page.locator(
                "mat-dialog-container button:has-text('Berikutnya'), "
                "[role='dialog'] button:has-text('Berikutnya'), "
                "button:has-text('Berikutnya'), "
                "button:has-text('Next')"
            ).first
            if next_btn.is_visible(timeout=600):
                next_btn.click(force=True)
                page.wait_for_timeout(1500)

            # 3. Scroll seluruh kontainer scrollable ke paling bawah
            page.evaluate("""() => {
                const targets = [
                    '.privacy-content',
                    '.terms-body-content',
                    '.mat-mdc-dialog-content',
                    '[mat-dialog-content]',
                    '.dialog-content'
                ];
                for (const sel of targets) {
                    const el = document.querySelector(sel);
                    if (el && el.scrollHeight > el.clientHeight) {
                        el.scrollTop = el.scrollHeight;
                        el.dispatchEvent(new Event('scroll'));
                    }
                }
            }""")
            page.wait_for_timeout(600)

            # 4. Klik tombol 'Saya setuju' / 'Lanjutkan' / 'Setuju' / 'Agree' / 'Got it'
            continue_btn = page.locator(
                "mat-dialog-container button:has-text('Saya setuju'), "
                "[role='dialog'] button:has-text('Saya setuju'), "
                "button:has-text('Saya setuju'), "
                "mat-dialog-container button:has-text('Lanjutkan'), "
                "[role='dialog'] button:has-text('Lanjutkan'), "
                "button:has-text('Lanjutkan'), "
                "button:has-text('Setuju'), "
                "button:has-text('Agree'), "
                "button:has-text('Got it'), "
                "button:has-text('Selesai')"
            ).first
            if continue_btn.is_visible(timeout=800) and not continue_btn.is_disabled():
                continue_btn.click(force=True)
                page.wait_for_timeout(1500)
            else:
                page.keyboard.press("Escape")
                page.wait_for_timeout(400)
                close_btn = page.locator(
                    "button:has-text('close'), button[aria-label*='Tutup' i], button[aria-label*='Close' i]"
                ).first
                if close_btn.is_visible(timeout=500):
                    close_btn.click(force=True)
                    page.wait_for_timeout(400)
        except Exception as e:
            logger.debug(f"[Onboarding] Pengecualian saat dismiss dialog: {e}")
            break

    try:
        if page.locator(".cdk-overlay-backdrop").is_visible(timeout=400):
            page.keyboard.press("Escape")
            page.wait_for_timeout(400)
    except Exception:
        pass


def _execution_prompt_from_job(job: Any) -> str:
    """Validate and return the immutable canonical prompt stored on a Flow job.

    Legacy rows without an envelope retain their historical stored-prompt behavior.
    New rows fail closed if any execution-relevant field diverges from the envelope.
    """
    prompt = job["prompt"]
    keys = set(job.keys()) if hasattr(job, "keys") else set()
    if "prompt_snapshot" not in keys or not job["prompt_snapshot"]:
        return prompt
    raw_snapshot = job["prompt_snapshot"]
    if not isinstance(prompt, str):
        raise ValueError("Stored prompt differs from snapshot final_prompt")
    try:
        snapshot = json.loads(raw_snapshot) if isinstance(raw_snapshot, str) else raw_snapshot
    except (json.JSONDecodeError, TypeError) as exc:
        raise ValueError(f"Prompt snapshot is invalid JSON: {exc}") from exc
    if not isinstance(snapshot, dict):
        raise ValueError("Prompt snapshot must be an object")

    canonical_hash = snapshot.get("final_prompt_sha256")
    stored_canonical_hash = None
    if "final_prompt_sha256" in keys:
        stored_canonical_hash = job["final_prompt_sha256"]
    if not stored_canonical_hash and "prompt_final_sha256" in keys:
        stored_canonical_hash = job["prompt_final_sha256"]  # legacy alias
    actual_prompt_hash = hashlib.sha256(prompt.encode("utf-8")).hexdigest()
    if canonical_hash != actual_prompt_hash:
        raise ValueError("Prompt hash does not match immutable snapshot")
    if stored_canonical_hash and stored_canonical_hash != actual_prompt_hash:
        raise ValueError("Stored canonical prompt hash does not match prompt")
    if "prompt_final_sha256" in keys and job["prompt_final_sha256"] and job["prompt_final_sha256"] != actual_prompt_hash:
        raise ValueError("Legacy prompt hash alias does not match canonical prompt hash")
    if snapshot.get("final_prompt") != prompt:
        raise ValueError("Stored prompt differs from snapshot final_prompt")

    expected_snapshot_hash = job["prompt_snapshot_hash"] if "prompt_snapshot_hash" in keys else None
    if not expected_snapshot_hash:
        raise ValueError("Prompt snapshot exists without prompt_snapshot_hash")
    hash_payload = dict(snapshot)
    stored_embedded_hash = hash_payload.pop("snapshot_hash", None)
    actual_snapshot_hash = hashlib.sha256(
        json.dumps(hash_payload, sort_keys=True, separators=(",", ":"), default=str).encode("utf-8")
    ).hexdigest()
    if stored_embedded_hash and stored_embedded_hash != expected_snapshot_hash:
        raise ValueError("Embedded snapshot hash does not match persisted snapshot hash")
    if actual_snapshot_hash != expected_snapshot_hash:
        raise ValueError("Stored snapshot does not match prompt_snapshot_hash")

    def _check(snapshot_key: str, *row_keys: str) -> None:
        for row_key in row_keys:
            if row_key in keys:
                row_value = job[row_key]
                if row_value is None:
                    continue
                if isinstance(row_value, str):
                    try:
                        row_value = json.loads(row_value)
                    except (json.JSONDecodeError, ValueError):
                        pass
                expected_value = snapshot.get(snapshot_key)
                if snapshot_key == "anchor_status" and isinstance(row_value, dict):
                    row_value = row_value.get("status")
                if row_value != expected_value:
                    raise ValueError(f"Stored {row_key} differs from immutable snapshot {snapshot_key}")
                return
        raise ValueError(f"Stored envelope field {snapshot_key} is missing")

    _check("negative_prompt", "negative_prompt", "negative_prompt_snapshot")
    _check("seed", "seed", "prompt_seed")
    _check("aspect_ratio", "aspect_ratio", "prompt_aspect_ratio")
    _check("anchor_refs", "anchor_refs_json", "prompt_anchor_refs")
    _check("anchor_status", "anchor_status_json", "prompt_anchor_status")
    _check("compiler_version", "compiler_version", "prompt_compiler_version")
    return prompt


def compute_dom_attachment_verification(
    before_state: dict[str, Any],
    after_state: dict[str, Any],
    expected_count: int,
    *,
    expected_filenames: list[str] | None = None,
) -> dict[str, Any]:
    """Phase 30C (BUG-02): Verify prompt-bar chip attachment strictly from chip DOM state.

    Separates Library upload (img_delta in all_imgs) from prompt-bar chip attachment
    (chip_count / chip_srcs). Never treats library-only image increases as attached chips,
    and deduplicates chip_srcs so duplicate chips are not over-counted.
    """
    before_chips = int(before_state.get("chip_count") or 0)
    after_chips = int(after_state.get("chip_count") or 0)
    raw_chip_delta = max(0, after_chips - before_chips)

    before_srcs = set(before_state.get("chip_srcs") or [])
    after_srcs_list = [str(s) for s in (after_state.get("chip_srcs") or []) if s]
    new_unique_srcs = set(after_srcs_list) - before_srcs

    if after_srcs_list:
        effective_chip_delta = min(raw_chip_delta, len(new_unique_srcs))
        duplicate_detected = (raw_chip_delta > len(new_unique_srcs)) or (
            len(after_srcs_list) > len(set(after_srcs_list))
        )
    else:
        effective_chip_delta = raw_chip_delta
        duplicate_detected = False

    before_imgs = set(before_state.get("all_imgs") or [])
    after_imgs = set(after_state.get("all_imgs") or [])
    img_delta = len(after_imgs - before_imgs)

    missing_filenames: list[str] = []
    chip_labels = [
        str(lbl).lower()
        for lbl in (after_state.get("chip_labels") or [])
        if lbl and (
            "." in str(lbl)
            or "_" in str(lbl)
            or any(os.path.splitext(str(fn).lower())[0] in str(lbl).lower() for fn in (expected_filenames or []) if fn)
        )
    ]
    if expected_filenames and chip_labels:
        for fn in expected_filenames:
            fn_low = str(fn).lower()
            stem_low = os.path.splitext(fn_low)[0]
            if not any(fn_low in lbl or (stem_low and stem_low in lbl) for lbl in chip_labels):
                missing_filenames.append(str(fn))

    accepted = min(max(0, int(expected_count)), effective_chip_delta)
    return {
        "accepted": accepted,
        "chip_delta": effective_chip_delta,
        "raw_chip_delta": raw_chip_delta,
        "img_delta": img_delta,
        "library_uploaded": img_delta > 0,
        "prompt_attached": accepted > 0,
        "fully_attached": expected_count > 0 and accepted >= expected_count and not missing_filenames,
        "duplicate_detected": duplicate_detected,
        "missing_filenames": missing_filenames,
    }


def execute_flow_generation(
    page: Page,
    selectors: dict[str, Any],
    job: sqlite3.Row,
    account: sqlite3.Row,
    is_warm: bool = False,
    target_resolution: str | None = None,
    live_ref_paths: list[str] | None = None,
) -> bytes:
    """Execute single Google Flow image generation job with warm session reuse & telemetry."""
    t_start = time.perf_counter()
    browser_init_ms = 0.0
    upload_ms = 0.0
    generate_wait_ms = 0.0
    download_ms = 0.0

    job_id = str(job["id"])
    prompt = _execution_prompt_from_job(job)
    if not prompt or not " ".join(prompt.split()):
        raise DeterministicRejectionError("PROMPT_REJECTED: Prompt kosong tidak dapat dikirim ke Google Flow.")
    aspect_ratio = job["aspect_ratio"] or "16:9"
    ref_paths = (
        live_ref_paths
        if live_ref_paths is not None
        else (json.loads(job["reference_image_paths"]) if job["reference_image_paths"] else [])
    )

    # Identifikasi jenis Card untuk logging diagnostik
    card_label = "Universal Asset"
    prompt_upper = prompt.upper()
    if "[DYNAMIC STATE PROGRESSION:" in prompt_upper:
        m = re.search(r"\[DYNAMIC STATE PROGRESSION:\s*([^\]]+)\]", prompt, re.IGNORECASE)
        if m:
            card_label = m.group(1).strip()
    elif "SIDE PROFILE" in prompt_upper or "90-DEGREE LATERAL" in prompt_upper or "LATERAL SIDE-PROFILE" in prompt_upper or "CARD 4" in prompt_upper or "SIDE-PROFILE" in prompt_upper:
        card_label = "Card 4: Side Profile 90°"
    elif "3/4 HERO ANGLE" in prompt_upper or "THREE-QUARTER" in prompt_upper or "OBLIQUE STANDING" in prompt_upper or "CARD 5" in prompt_upper:
        card_label = "Card 5: 3/4 Hero Angle"
    elif "BACK VIEW" in prompt_upper or "REAR TURNAROUND" in prompt_upper or "180-DEGREE REAR" in prompt_upper or "CARD 6" in prompt_upper:
        card_label = "Card 6: Back View 180°"
    elif "T-POSE" in prompt_upper or "RIGGING SHEET" in prompt_upper or "RIGGING BASELINE" in prompt_upper or "CARD 7" in prompt_upper:
        card_label = "Card 7: T-Pose / Rigging Sheet"
    elif "DYNAMIC ACTION" in prompt_upper or "KINETIC MOTION" in prompt_upper or "OPERATIONAL STANCE" in prompt_upper or "CARD 8" in prompt_upper:
        card_label = "Card 8: Dynamic Action Pose"
    elif "EXPRESSION" in prompt_upper and ("3X2" in prompt_upper or "GRID" in prompt_upper or "MICRO-EXPRESSIONS" in prompt_upper):
        card_label = "Card 2: Expression Sheet 3x2"
    elif "FRONT VIEW" in prompt_upper or "ORTHOGONAL 0" in prompt_upper or "FRONTAL STANDING" in prompt_upper or "PRIMARY BODY ANCHOR" in prompt_upper or "CARD 3" in prompt_upper:
        card_label = "Card 3: Full Body Front"
    elif "CLOSEUP" in prompt_upper or "CLOSE-UP" in prompt_upper or "MASTER ANCHOR" in prompt_upper or ("PORTRAIT" in prompt_upper and "EXPRESSION" not in prompt_upper):
        card_label = "Card 1: Character Close-Up (Master Anchor)"

    logger.info(
        f"Memulai proses generate job {job_id} [{card_label}] pada Akun #{account['id']} "
        f"({account['label']}, is_warm={is_warm})..."
    )

    t_init_start = time.perf_counter()
    entry_url = selectors.get("entry_url", "https://flow.google.com/")

    # 1. Navigasi / Reset Proyek Bersih (selalu mulai dari entry_url agar warm session bebas leftover anchor & aspect ratio)
    if is_warm:
        logger.info(f"[{card_label}] Sesi warm aktif. Reset navigasi ke kanvas baru agar bebas anchor & rasio lama...")
    try:
        page.goto(entry_url, wait_until="domcontentloaded", timeout=30000)
    except Exception as ne:
        err_str = str(ne)
        if any(term in err_str for term in [
            "ERR_PROXY_CONNECTION_FAILED",
            "ERR_SOCKS_CONNECTION_FAILED",
            "ERR_TUNNEL_CONNECTION_FAILED",
            "ERR_CONNECTION_RESET",
            "ERR_CONNECTION_REFUSED",
            "ERR_NAME_NOT_RESOLVED",
        ]):
            raise ProxyOfflineError(f"SOCKS5_PROXY_OFFLINE: {ne}")
        logger.info(f"Navigasi goto({entry_url}) warning: {ne}")

    if page.url.startswith("chrome-error://"):
        raise ProxyOfflineError(f"SOCKS5_PROXY_OFFLINE: Chrome navigasi ke {page.url}")

    page.wait_for_timeout(700 if is_warm else 1200)
    dismiss_onboarding_dialogs(page)

    # Deteksi URL Login Google
    current_url = page.url
    login_cfg = selectors.get("login_detectors") or {}
    url_keywords = login_cfg.get("url_keywords", [
        "accounts.google.com/v3/signin",
        "accounts.google.com/signin",
        "accounts.google.com/ServiceLogin",
    ])
    for kw in url_keywords:
        if kw in current_url and "SignOutOptions" not in current_url:
            raise PermissionError(f"Akun #{account['id']} terlempar ke URL login Google: {current_url}")

    # Deteksi rate limit
    body_text = page.locator("body").inner_text()
    for rl_msg in selectors.get("rate_limit_indicators", []):
        if rl_msg.lower() in body_text.lower():
            raise RateLimitError(f"Rate limit terdeteksi pada Akun #{account['id']}: {rl_msg}")

    # Buka Project Canvas jika belum (Home Page -> tab Project/Projects -> New project)
    if "/project/" not in page.url:
        dismiss_onboarding_dialogs(page)
        new_proj_loc = find_matching_locator(page, selectors.get("new_project_button", []), timeout_ms=3000)
        if new_proj_loc is None:
            proj_tab = find_matching_locator(page, selectors.get("projects_tab_button", [
                "button[role='tab']:has-text('Projects')",
                "button[role='tab']:has-text('Project')",
                "button:has-text('Projects')",
                "button:has-text('Project')",
            ]), timeout_ms=3000)
            if proj_tab is not None:
                try:
                    proj_tab.click(timeout=5000, force=True)
                    page.wait_for_timeout(1500)
                except Exception as e:
                    logger.info(f"Tombol Projects tab click notice: {e}")
            new_proj_loc = find_matching_locator(page, selectors.get("new_project_button", []), timeout_ms=4000)
        if new_proj_loc:
            try:
                new_proj_loc.click(timeout=8000, force=True)
                page.wait_for_timeout(2000)
            except Exception as e:
                logger.info(f"Tombol new project click notice: {e}")

        if "/project/" not in page.url:
            try:
                page.wait_for_url("**/project/**", timeout=12000)
                page.wait_for_timeout(1500)
            except Exception:
                pass

    # Tutup panel kanan jika terbuka
    try:
        dismiss_onboarding_dialogs(page)
        close_panel = find_matching_locator(page, selectors.get("agent_panel_close", [
            ".agent-panel-header button:has-text('right_panel_close')",
            "button:has-text('right_panel_close')",
            "button[aria-label*='Tutup' i]",
            "button[aria-label*='Close' i]",
        ]), timeout_ms=500)
        if close_panel:
            close_panel.click(force=True)
            page.wait_for_timeout(250)
    except Exception:
        pass

    # Pastikan mode Image & Aspect Ratio sesuai
    settings_btn = find_matching_locator(page, selectors.get("settings_trigger_button", [
        "button[aria-label*='Pemicu setelan']",
        ".settings-trigger-button",
        "button.settings-trigger-button",
        "button[aria-label*='Settings']",
    ]), timeout_ms=3000)

    if settings_btn:
        _dismiss_cookie_bars(page)
        try:
            btn_txt = settings_btn.inner_text().strip().replace("\n", " ")
            logger.info(f"[{card_label}] Pemicu setelan ditemukan ('{btn_txt}'). Target Aspect Ratio: '{aspect_ratio}'.")
            _safe_click(page, settings_btn, card_label, "Settings/aspect-ratio click")
            try:
                page.wait_for_selector(".cdk-overlay-pane", timeout=2500)
            except Exception:
                page.wait_for_timeout(800)

            # Switch mode Gambar
            img_toggle = find_matching_locator(page, selectors.get("image_mode_switcher", [
                ".cdk-overlay-pane mat-button-toggle:has-text('Gambar')",
                ".cdk-overlay-pane mat-button-toggle:has-text('Image')",
                ".cdk-overlay-pane button:has-text('Gambar')",
                ".cdk-overlay-pane button:has-text('Image')",
            ]), timeout_ms=1500)
            if img_toggle:
                is_checked = page.evaluate("""(el) => {
                    return el.classList.contains('mat-button-toggle-checked') ||
                           el.getAttribute('aria-checked') === 'true';
                }""", img_toggle.element_handle())
                if not is_checked:
                    img_toggle.click(force=True)
                    page.wait_for_timeout(500)

            # Klik aspect ratio
            aspect_map = selectors.get("aspect_ratio", {})
            extra_aspect_sels = []
            if aspect_ratio == "3:4":
                extra_aspect_sels = [
                    ".cdk-overlay-pane mat-button-toggle:has-text('crop_portrait')",
                    ".cdk-overlay-pane button:has-text('crop_portrait')",
                    ".cdk-overlay-pane button[aria-label*='3:4']",
                ]
            elif aspect_ratio == "16:9":
                extra_aspect_sels = [
                    ".cdk-overlay-pane mat-button-toggle:has-text('crop_16_9')",
                    ".cdk-overlay-pane button:has-text('crop_16_9')",
                    ".cdk-overlay-pane button[aria-label*='16:9']",
                ]

            target_aspect_sels = (aspect_map.get(aspect_ratio) or []) + extra_aspect_sels + [
                f".cdk-overlay-pane mat-button-toggle:has-text('{aspect_ratio}')",
                f".cdk-overlay-pane button:has-text('{aspect_ratio}')",
            ]

            ar_btn = find_matching_locator(page, target_aspect_sels, timeout_ms=2500)
            if ar_btn:
                ar_btn.click(force=True)
                page.wait_for_timeout(250)

            page.keyboard.press("Escape")
            page.wait_for_timeout(250)

        except Exception as e:
            logger.warning(f"[{card_label}] Pengaturan aspect ratio notice: {e}")

    browser_init_ms = round((time.perf_counter() - t_init_start) * 1000, 2)

    # Bersihkan sisa media-chip lama SEBELUM upload anchor baru (jangan pernah dijalankan setelah upload!)
    try:
        page.evaluate("""() => {
            const chips = document.querySelectorAll('.media-chip, .reference-chip, [role="button"][aria-label*="delete" i], [role="button"][aria-label*="remove" i], .attachment-chip, button.media-chip-remove');
            for (const c of chips) {
                try { c.click(); } catch(e) {}
            }
        }""")
    except Exception:
        pass

    # Snapshot awal elemen <img> sebelum upload / prompt untuk mencegah false claim
    blacklisted_ref_srcs: set[str] = set()
    try:
        blacklisted_ref_srcs = set(page.evaluate("""() => {
            return Array.from(document.querySelectorAll('img'))
                .map(i => i.currentSrc || i.src || '')
                .filter(Boolean);
        }"""))
    except Exception:
        pass

    # 6. Upload Reference Images (Optimized JPEG 1024px quality 93)
    # Supports both direct native multi-file chooser (current flow.google.com UI where
    # button[aria-label='Upload'] opens chooser directly and disables after provider cap)
    # and legacy menu-based Flow UI ("Upload media" -> "Add to prompt").
    # Never silently truncates or claims uploaded=True before DOM verification.
    t_upload_start = time.perf_counter()
    valid_paths: list[str] = []
    optimized_paths: list[str] = []
    if ref_paths:
        try:
            upload_batch_size = max(1, int(os.environ.get("FLOW_UPLOAD_BATCH_SIZE", "4")))
        except ValueError:
            upload_batch_size = 4

        anchor_details: list[dict[str, Any]] = []
        valid_entries: list[tuple[int, str, str]] = []  # (anchor_details idx, src_path, opt_path)
        for path in ref_paths:
            item: dict[str, Any] = {"ref": str(path), "uploaded": False}
            if not os.path.isfile(path):
                item["status"] = "skipped"
                item["reason"] = "missing"
            elif os.path.getsize(path) < 2048:
                item["status"] = "skipped"
                item["reason"] = "size_filtered"
            elif "mock_" in os.path.basename(path):
                item["status"] = "skipped"
                item["reason"] = "size_filtered"
            else:
                try:
                    with Image.open(path) as _chk_img:
                        _chk_img.verify()
                except Exception:
                    item["status"] = "skipped"
                    item["reason"] = "corrupt"
                else:
                    try:
                        optimized = get_optimized_anchor_path(path)
                        item["optimized"] = os.path.basename(optimized)
                        item["status"] = "pending"
                        valid_entries.append((len(anchor_details), str(path), str(optimized)))
                        valid_paths.append(str(path))
                        optimized_paths.append(str(optimized))
                    except Exception as exc:
                        item["status"] = "skipped"
                        item["reason"] = f"optimization_error: {type(exc).__name__}"
            anchor_details.append(item)

        skipped_items = [it for it in anchor_details if it.get("status") == "skipped"]
        if skipped_items:
            logger.warning(
                f"[{card_label}] Anchor validation skipped {len(skipped_items)}/{len(ref_paths)} "
                f"(valid={len(valid_entries)}): "
                f"{[(os.path.basename(it['ref']), it.get('reason')) for it in skipped_items]}"
            )

        batches_telemetry: list[dict[str, Any]] = []

        def _read_upload_dom_state() -> dict[str, Any]:
            try:
                raw = page.evaluate("""() => {
                    const excludeSel = '.cdk-overlay-pane, flow-image-tile, flow-tile-container, flow-grid-tile-container, [role="option"], [role="listbox"], .output-container, [data-testid*="generated-image"], .agent-panel, .library-container';
                    const promptRoots = Array.from(
                        document.querySelectorAll('flow-prompt-box, [data-testid*="prompt"], .prompt-box')
                    ).filter(r => {
                        const cs = getComputedStyle(r);
                        const rect = r.getBoundingClientRect();
                        return cs.display !== 'none' && cs.visibility !== 'hidden' && rect.width > 0 && rect.height > 0;
                    });
                    const scopeRoots = promptRoots.length > 0 ? promptRoots : [document];
                    const chipEls = [];
                    for (const root of scopeRoots) {
                        chipEls.push(...Array.from(
                            root.querySelectorAll(
                                'img.chip-image, .media-chip img, .reference-chip img, .attachment-chip img, [data-testid*="chip"] img, img[class*="chip"]'
                            )
                        ));
                    }
                    const filteredChipEls = chipEls.filter(i => !i.closest(excludeSel));
                    const seenEls = new Set();
                    const chipImgs = [];
                    const chipLabels = [];
                    for (const el of filteredChipEls) {
                        if (seenEls.has(el)) continue;
                        seenEls.add(el);
                        const src = el.currentSrc || el.src || '';
                        if (src) chipImgs.push(src);
                        const chipContainer = el.closest('.media-chip, .reference-chip, .attachment-chip, [data-testid*="chip"]');
                        const lbl = (
                            el.getAttribute('alt')
                            || el.getAttribute('title')
                            || el.getAttribute('data-filename')
                            || (chipContainer ? (chipContainer.getAttribute('aria-label') || chipContainer.innerText || '') : '')
                        ).trim();
                        if (lbl) chipLabels.push(lbl);
                    }
                    const allImgs = Array.from(document.querySelectorAll('img'))
                        .map(i => i.currentSrc || i.src || '')
                        .filter(Boolean);
                    const btn = document.querySelector("button[aria-label='Upload']");
                    return {
                        chip_count: chipImgs.length,
                        chip_srcs: chipImgs,
                        chip_labels: chipLabels,
                        all_imgs: allImgs,
                        upload_disabled: btn ? Boolean(btn.disabled || btn.getAttribute('aria-disabled') === 'true') : false,
                    };
                }""")
                if isinstance(raw, dict):
                    return {
                        "chip_count": int(raw.get("chip_count") or 0),
                        "chip_srcs": list(raw.get("chip_srcs") or []),
                        "chip_labels": list(raw.get("chip_labels") or []),
                        "all_imgs": set(raw.get("all_imgs") or []),
                        "upload_disabled": bool(raw.get("upload_disabled")),
                    }
                if isinstance(raw, list):
                    return {"chip_count": 0, "chip_srcs": [], "chip_labels": [], "all_imgs": set(raw), "upload_disabled": False}
            except Exception:
                pass
            return {"chip_count": 0, "chip_srcs": [], "chip_labels": [], "all_imgs": set(), "upload_disabled": False}

        def _flush_runtime_anchor_telemetry() -> None:
            try:
                status_conn = get_db_connection()
                try:
                    _persist_anchor_status(status_conn, job_id, anchor_details, batches=batches_telemetry)
                    status_conn.commit()
                finally:
                    status_conn.close()
            except Exception as exc:
                logger.warning(f"[{job_id}] Could not persist runtime anchor telemetry: {exc}")

        # Persist initial pending/skipped status (never claim uploaded=True before upload completes).
        _flush_runtime_anchor_telemetry()

        if valid_entries:
            _panel_threshold_plan = int(os.environ.get("FLOW_PANEL_FROM_REF", "4"))
            if len(valid_entries) > _panel_threshold_plan:
                # Strategi B physical plan: first direct batch capped at threshold,
                # then one panel batch per remaining reference.
                total_batches = 1 + (len(valid_entries) - _panel_threshold_plan)
            else:
                total_batches = (len(valid_entries) + upload_batch_size - 1) // upload_batch_size
            logger.info(
                f"[{card_label}] Mengunggah {len(valid_entries)} anchor gambar (JPEG Q93 cache) "
                f"ke Flow dalam {total_batches} batch (batch_size={upload_batch_size}): "
                f"{[f'Image {i + 1}={os.path.basename(src)}->{os.path.basename(opt)}({os.path.getsize(opt) // 1024}KB)' for i, (_, src, opt) in enumerate(valid_entries)]}"
            )

            provider_cap_reached = False

            def _finalize_batch(batch_rec, batch_entries, batch_idx, accepted_count, batch_error, cap_reached=False):
                """Always finalize exactly one batch record + per-ref statuses + DB flush.

                CB-BUG-01: no break/continue may skip this. Every control path in the
                batch loop ends by calling _finalize_batch exactly once. The caller
                passes cap_reached explicitly: reading the loop variable
                provider_cap_reached here would mislabel batch 1 once a later
                batch flips it (closure late-binding trap).
                """
                batch_rec["accepted_count"] = accepted_count
                if cap_reached:
                    if accepted_count == len(batch_entries):
                        batch_rec["status"] = "uploaded"
                    elif accepted_count > 0:
                        batch_rec["status"] = "partial_upload"
                        batch_rec["error"] = "provider_max_ingredients_reached"
                    else:
                        batch_rec["status"] = "skipped"
                        batch_rec["error"] = "provider_max_ingredients_reached"
                elif accepted_count == len(batch_entries):
                    batch_rec["status"] = "uploaded"
                elif accepted_count > 0:
                    batch_rec["status"] = "partial_upload"
                    batch_rec["error"] = batch_error or "partial_dom_attachment"
                else:
                    batch_rec["status"] = "failed"
                    batch_rec["error"] = batch_error or "upload_failed"
                batches_telemetry.append(batch_rec)
                for pos, (detail_idx, _, _) in enumerate(batch_entries):
                    anchor_details[detail_idx]["batch_index"] = batch_idx + 1
                    if pos < accepted_count:
                        anchor_details[detail_idx]["status"] = "uploaded"
                        anchor_details[detail_idx]["uploaded"] = True
                        anchor_details[detail_idx].pop("reason", None)
                    elif accepted_count > 0 and cap_reached:
                        anchor_details[detail_idx]["status"] = "skipped"
                        anchor_details[detail_idx]["uploaded"] = False
                        anchor_details[detail_idx]["reason"] = "provider_max_ingredients_reached"
                    elif batch_rec["status"] == "skipped":
                        anchor_details[detail_idx]["status"] = "skipped"
                        anchor_details[detail_idx]["uploaded"] = False
                        anchor_details[detail_idx]["reason"] = "provider_max_ingredients_reached"
                    else:
                        anchor_details[detail_idx]["status"] = "failed"
                        anchor_details[detail_idx]["uploaded"] = False
                        anchor_details[detail_idx]["reason"] = batch_error or "upload_failed"
                _flush_runtime_anchor_telemetry()
                logger.info(
                    f"[{card_label}] Upload batch {batch_idx + 1}/{total_batches} finalized: "
                    f"status={batch_rec['status']} accepted={accepted_count}/{len(batch_entries)} "
                    f"method={batch_rec.get('method')} error={batch_rec.get('error')} "
                    f"dom_new={batch_rec.get('dom_new_img_count')}"
                )

            def _verify_dom_after_upload(before_state, batch_entries):
                """Poll DOM up to 10s; return (accepted_count, after_state, chip_delta, img_delta).

                Phase 30C (BUG-02): Only prompt-bar chips count toward accepted_count.
                Library-only image uploads (img_delta > 0, chip_delta == 0) never count as attached.
                """
                expected_names = [os.path.basename(opt_p) for _, _, opt_p in batch_entries]
                poll_deadline = time.monotonic() + 10.0
                after_state = _read_upload_dom_state()
                ver = compute_dom_attachment_verification(
                    before_state, after_state, len(batch_entries), expected_filenames=expected_names
                )
                while time.monotonic() < poll_deadline:
                    if ver["fully_attached"] and not ver["duplicate_detected"]:
                        break
                    if ver["chip_delta"] > 0 and after_state["upload_disabled"]:
                        break
                    page.wait_for_timeout(250)
                    after_state = _read_upload_dom_state()
                    ver = compute_dom_attachment_verification(
                        before_state, after_state, len(batch_entries), expected_filenames=expected_names
                    )
                if ver["duplicate_detected"]:
                    logger.warning(
                        f"[{card_label}] Duplicate prompt chip detected: raw_delta={ver['raw_chip_delta']}, "
                        f"unique_delta={ver['chip_delta']}"
                    )
                if ver["missing_filenames"]:
                    logger.warning(
                        f"[{card_label}] Prompt chip identity mismatch; missing={ver['missing_filenames']}"
                    )
                if ver["img_delta"] > 0 and ver["chip_delta"] == 0:
                    logger.warning(
                        f"[{card_label}] Library uploaded {ver['img_delta']} image(s), "
                        f"but prompt chip count is still 0 (not attached to prompt)."
                    )
                return ver["accepted"], after_state, ver["chip_delta"], ver["img_delta"]

            def _handle_consent_and_record(after_state, batch_rec, before_state, batch_entries):
                page.wait_for_timeout(1500)
                agree_btn = find_matching_locator(page, [
                    "button:has-text('Saya setuju')",
                    "button:has-text('Setuju')",
                    "button:has-text('I agree')",
                    "button:has-text('Agree')",
                ], timeout_ms=2000)
                if agree_btn:
                    logger.info(f"[{card_label}] Modal persetujuan hak cipta gambar ('Saya setuju') terdeteksi, mengklik...")
                    agree_btn.click(force=True)
                    page.wait_for_timeout(1200)
                accepted, after_state2, chip_delta, img_delta = _verify_dom_after_upload(before_state, batch_entries)
                batch_rec["dom_chip_count_after"] = after_state2["chip_count"]
                batch_rec["dom_new_img_count"] = chip_delta
                batch_rec["prompt_chip_delta"] = chip_delta
                batch_rec["library_img_delta"] = img_delta
                batch_rec["attachment_verified"] = accepted == len(batch_entries)
                batch_rec["upload_disabled_after"] = after_state2["upload_disabled"]
                blacklisted_ref_srcs.update(after_state2["all_imgs"])
                return accepted, after_state2, chip_delta

            def _is_ingredient_panel_open() -> bool:
                try:
                    return bool(page.evaluate("""() => {
                        const panes = Array.from(document.querySelectorAll('.cdk-overlay-pane'));
                        return panes.some(p => {
                            if (p.matches('.mat-mdc-tooltip-panel') || p.querySelector('[role="tooltip"]')) {
                                return false;
                            }
                            const r = p.getBoundingClientRect();
                            if (r.width <= 0 || r.height <= 0) return false;
                            return Boolean(
                                p.querySelector('input[placeholder*="Search" i], [role="listbox"], [role="option"]')
                                || Array.from(p.querySelectorAll('button')).some(
                                    b => /add to prompt|tambahkan ke perintah|upload media/i.test(b.innerText || '')
                                )
                            );
                        });
                    }"""))
                except Exception:
                    return False

            def _ensure_ingredient_panel_open(timeout_ms: int = 8000) -> bool:
                if _is_ingredient_panel_open():
                    return True
                panel_btn = find_matching_locator(page, selectors.get("ingredient_panel_button", [
                    "button[aria-label='Add ingredients to the prompt box']",
                    "button[aria-label*='Add ingredients to the prompt' i]",
                    "button[aria-label*='Tambahkan bahan' i]",
                    "button.add-menu-trigger",
                    ".add-menu-trigger",
                ]), timeout_ms=timeout_ms)
                if panel_btn is None:
                    return False
                for _attempt in range(2):
                    try:
                        panel_btn.click(force=True)
                    except Exception:
                        return False
                    _open_deadline = time.monotonic() + 3.0
                    while time.monotonic() < _open_deadline:
                        if _is_ingredient_panel_open():
                            return True
                        page.wait_for_timeout(200)
                    # Clear stale menu/tooltip overlay and retry once.
                    try:
                        page.keyboard.press("Escape")
                        page.wait_for_timeout(300)
                    except Exception:
                        pass
                return _is_ingredient_panel_open()

            def _click_panel_tile_for_file(fname: str) -> tuple[bool, str]:
                stem = os.path.splitext(fname)[0]
                prefix = stem[:16] if len(stem) > 20 else ""
                tile_selectors = [
                    f".cdk-overlay-pane [role='option']:has-text('{fname}')",
                    f".cdk-overlay-pane button:has-text('{fname}')",
                    f".cdk-overlay-pane [title*='{fname}']",
                    f".cdk-overlay-pane [aria-label*='{fname}']",
                    f"[role='option']:has-text('{fname}')",
                    f"button:has-text('{fname}')",
                ]
                if stem and stem != fname:
                    tile_selectors.extend([
                        f".cdk-overlay-pane [role='option']:has-text('{stem}')",
                        f".cdk-overlay-pane button:has-text('{stem}')",
                        f".cdk-overlay-pane [title*='{stem}']",
                        f".cdk-overlay-pane [aria-label*='{stem}']",
                    ])
                if prefix:
                    tile_selectors.extend([
                        f".cdk-overlay-pane [role='option']:has-text('{prefix}')",
                        f".cdk-overlay-pane button:has-text('{prefix}')",
                    ])

                def _try_find_and_click() -> tuple[bool, str]:
                    for _tile_sel in tile_selectors:
                        try:
                            _tile = page.locator(_tile_sel).first
                            if _tile.count() and _tile.is_visible():
                                _tile.scroll_into_view_if_needed()
                                _tile.click(force=True)
                                return True, _tile_sel
                        except Exception:
                            continue
                    return False, ""

                for _ in range(6):
                    clicked, used_sel = _try_find_and_click()
                    if clicked:
                        return True, used_sel
                    page.wait_for_timeout(300)

                # Virtualized / long library list fallback: filter via Search assets input.
                search_inp = find_matching_locator(page, [
                    ".cdk-overlay-pane input[placeholder*='Search' i]",
                    ".cdk-overlay-pane input[type='search']",
                    ".cdk-overlay-pane input",
                ], timeout_ms=1500)
                if search_inp is not None:
                    for query in [q for q in (stem or fname, prefix) if q]:
                        try:
                            search_inp.fill("")
                            search_inp.fill(query)
                            page.wait_for_timeout(450)
                            clicked, used_sel = _try_find_and_click()
                            if clicked:
                                return True, f"search+{used_sel}"
                        except Exception:
                            pass
                return False, ""

            def _panel_attach_one(opt_path, before_chip_count):
                """Strategi B panel (Phase 31 hardened): upload satu file ke library
                lalu attach dari panel ingredient tanpa men-toggle panel tertutup.
                Return (library_ok, accepted_delta). Tidak pernah menghapus chip."""
                fname = os.path.basename(opt_path)
                before_dom = _read_upload_dom_state()
                uploaded_to_lib = False

                # 1A) Upload to library via dedicated Add media menu (never .add-menu-trigger).
                trigger = find_matching_locator(page, selectors.get("add_media_button", [
                    "button[aria-label='Add media menu']",
                    "button[aria-label*='Add media menu' i]",
                    "button[aria-label*='Tambahkan media' i]",
                ]), timeout_ms=3000)
                if trigger is not None:
                    try:
                        trigger.click(force=True)
                        page.wait_for_timeout(600)
                        item = find_matching_locator(page, [
                            ".cdk-overlay-pane button:has-text('Upload')",
                            ".cdk-overlay-pane [role='menuitem']:has-text('Upload')",
                        ], timeout_ms=3000)
                        if item is not None:
                            try:
                                with page.expect_file_chooser(timeout=8000) as fc_panel:
                                    item.click(force=True)
                                fc_panel.value.set_files([opt_path])
                                uploaded_to_lib = True
                            except Exception as _fc_exc:
                                raise RuntimeError(f"{type(_fc_exc).__name__}: {_fc_exc}") from _fc_exc
                    except RuntimeError:
                        raise
                    except Exception:
                        pass

                # 1B) Hybrid/Panel fallback: open Ingredient Panel and use its Upload media button.
                if not uploaded_to_lib and _ensure_ingredient_panel_open(timeout_ms=4000):
                    panel_upload_btn = find_matching_locator(page, [
                        ".cdk-overlay-pane button:has-text('Upload media')",
                        ".cdk-overlay-pane button:has-text('Upload')",
                    ], timeout_ms=2500)
                    if panel_upload_btn is not None:
                        try:
                            with page.expect_file_chooser(timeout=8000) as fc_panel2:
                                panel_upload_btn.click(force=True)
                            fc_panel2.value.set_files([opt_path])
                            uploaded_to_lib = True
                        except Exception as _fc_exc2:
                            raise RuntimeError(f"{type(_fc_exc2).__name__}: {_fc_exc2}") from _fc_exc2

                # 1C) Direct Upload button fallback if still enabled.
                if not uploaded_to_lib:
                    direct_btn = find_matching_locator(page, selectors.get("direct_upload_button", [
                        "button[aria-label='Upload']",
                    ]), timeout_ms=1500)
                    if direct_btn is not None:
                        try:
                            if not direct_btn.is_disabled():
                                with page.expect_file_chooser(timeout=8000) as fc_direct:
                                    direct_btn.click(force=True)
                                fc_direct.value.set_files([opt_path])
                                uploaded_to_lib = True
                        except Exception as _fc_exc3:
                            raise RuntimeError(f"{type(_fc_exc3).__name__}: {_fc_exc3}") from _fc_exc3

                if not uploaded_to_lib:
                    logger.warning(f"[{card_label}] Panel upload gagal untuk {fname}: tidak ada tombol upload yang tersedia.")
                    return False, 0

                page.wait_for_timeout(1200)
                # Consent dialog may appear after upload (same pattern as direct path).
                try:
                    agree_btn = find_matching_locator(page, [
                        "button:has-text('Saya setuju')",
                        "button:has-text('Setuju')",
                        "button:has-text('I agree')",
                        "button:has-text('Agree')",
                    ], timeout_ms=1000)
                    if agree_btn:
                        agree_btn.click(force=True)
                        page.wait_for_timeout(800)
                except Exception:
                    pass

                # If direct upload already attached the chip, verify without toggling panel.
                mid_dom = _read_upload_dom_state()
                mid_ver = compute_dom_attachment_verification(
                    before_dom, mid_dom, 1, expected_filenames=[fname]
                )
                if mid_ver["accepted"] >= 1 and not mid_ver["duplicate_detected"]:
                    return True, 1

                # 2) Ensure ingredient panel is open (without toggling it closed) and attach by filename tile.
                if not _ensure_ingredient_panel_open(timeout_ms=6000):
                    logger.warning(f"[{card_label}] Ingredient panel gagal dibuka untuk {fname}")
                    return True, 0

                tile_clicked, _tile_sel_used = _click_panel_tile_for_file(fname)
                if not tile_clicked:
                    try:
                        _ov_txt = (
                            page.evaluate(
                                "() => Array.from(document.querySelectorAll('.cdk-overlay-pane'))"
                                ".map(p => (p.innerText||'').replace(/\\s+/g,' ').trim().slice(0,400)).join(' | ')"
                            )
                            or ""
                        )[:600]
                    except Exception:
                        _ov_txt = ""
                    logger.warning(
                        f"[{card_label}] Panel tile tidak ditemukan untuk {fname}; "
                        f"overlay_text={_ov_txt!r}"
                    )
                    return True, 0

                # Poll chip count & uniqueness: must increase by exactly one unique chip.
                after = _read_upload_dom_state()
                ver = compute_dom_attachment_verification(
                    before_dom, after, 1, expected_filenames=[fname]
                )
                _poll_deadline = time.monotonic() + 10.0
                while ver["chip_delta"] < 1 and time.monotonic() < _poll_deadline:
                    page.wait_for_timeout(350)
                    after = _read_upload_dom_state()
                    ver = compute_dom_attachment_verification(
                        before_dom, after, 1, expected_filenames=[fname]
                    )
                logger.info(
                    f"[{card_label}] Panel attach {fname}: clicked={tile_clicked} via={_tile_sel_used} "
                    f"chips {before_chip_count}->{after['chip_count']} unique_delta={ver['chip_delta']}"
                )
                # Tile click attaches directly (PoC B3). If panel is still open
                # and no chip appeared, fall back to Add to prompt button.
                if ver["chip_delta"] < 1:
                    atp = find_matching_locator(page, selectors.get("add_to_prompt_button", [
                        "button:has-text('Add to prompt')",
                        "button:has-text('Tambahkan ke perintah')",
                    ]), timeout_ms=2500)
                    if atp:
                        try:
                            atp.click(force=True)
                        except Exception:
                            pass
                        page.wait_for_timeout(1200)
                        after = _read_upload_dom_state()
                        ver = compute_dom_attachment_verification(
                            before_dom, after, 1, expected_filenames=[fname]
                        )
                if ver["duplicate_detected"] or ver["missing_filenames"]:
                    logger.warning(
                        f"[{card_label}] Panel attach {fname} rejected: "
                        f"duplicate={ver['duplicate_detected']} missing={ver['missing_filenames']}"
                    )
                    return True, 0
                return True, min(1, ver["accepted"])

            for batch_idx in range(total_batches):
                # Strategi B panel for batches beyond the direct-chooser cap of 4:
                # attach one reference at a time from the ingredient panel.
                # Batches 1..threshold keep the legacy direct chooser path.
                _panel_batch_size = 1
                _panel_threshold = int(os.environ.get("FLOW_PANEL_FROM_REF", "4"))
                if len(valid_entries) > _panel_threshold:
                    if batch_idx == 0:
                        batch_entries = valid_entries[:_panel_threshold]
                        _panel_mode = False
                    else:
                        _p_start = _panel_threshold + (batch_idx - 1) * _panel_batch_size
                        batch_entries = valid_entries[_p_start:_p_start + _panel_batch_size]
                        _panel_mode = True
                else:
                    batch_entries = valid_entries[batch_idx * upload_batch_size:(batch_idx + 1) * upload_batch_size]
                    _panel_mode = False
                batch_opt_paths = [opt for _, _, opt in batch_entries]
                batch_rec: dict[str, Any] = {
                    "batch_index": batch_idx + 1,
                    "total_batches": total_batches,
                    "file_count": len(batch_entries),
                    "refs": [src for _, src, _ in batch_entries],
                    "accepted_count": 0,
                    "status": "pending",
                    "method": None,
                    "dom_new_img_count": 0,
                    "dom_chip_count_before": 0,
                    "dom_chip_count_after": 0,
                    "upload_disabled_after": False,
                    "error": None,
                }

                if provider_cap_reached and not _panel_mode:
                    _finalize_batch(batch_rec, batch_entries, batch_idx, 0, "provider_max_ingredients_reached", cap_reached=True)
                    continue

                accepted_count = 0
                batch_error: str | None = None
                before_state = _read_upload_dom_state()
                batch_rec["dom_chip_count_before"] = before_state["chip_count"]

                if _panel_mode:
                    # Strategi B: one-by-one panel attach. Stop loudly on failure;
                    # accepted_count reflects only chips actually attached.
                    _panel_accepted = 0
                    for _p_idx, _p_opt in enumerate(batch_opt_paths):
                        _cur = _read_upload_dom_state()
                        try:
                            _lib_ok, _delta = _panel_attach_one(_p_opt, _cur["chip_count"])
                        except Exception as _panel_exc:
                            # Surface the underlying reason (e.g. simulated chooser
                            # failure in tests) instead of swallowing it.
                            _lib_ok, _delta = False, 0
                            batch_error = f"panel_attach_error: {type(_panel_exc).__name__}: {_panel_exc}"
                        batch_rec["library_upload_ok"] = bool(_lib_ok)
                        batch_rec["panel_attach_delta"] = int(_delta)
                        if _delta > 0:
                            _panel_accepted += 1
                        else:
                            if batch_error is None:
                                batch_error = "panel_attach_failed_no_chip_delta"
                            break
                    accepted_count = _panel_accepted
                    batch_rec["method"] = "ingredient_panel" if accepted_count else None
                    _after_panel = _read_upload_dom_state()
                    batch_rec["dom_chip_count_after"] = _after_panel["chip_count"]
                    batch_rec["dom_new_img_count"] = max(0, _after_panel["chip_count"] - before_state["chip_count"])
                    batch_rec["upload_disabled_after"] = bool(_after_panel["upload_disabled"])
                    blacklisted_ref_srcs.update(_after_panel["all_imgs"])
                    _finalize_batch(batch_rec, batch_entries, batch_idx, accepted_count, batch_error, cap_reached=False)
                    if batch_error is not None:
                        # Panel failed loudly: finalize every remaining reference
                        # as failed with the same reason. Nothing is dropped and
                        # nothing is left in pending state.
                        _fail_reason = batch_error
                        _remain_start = _panel_threshold + batch_idx
                        if batch_idx == 0:
                            _remain_start = _panel_threshold
                        else:
                            _remain_start = _panel_threshold + batch_idx
                        for _rem_idx in range(batch_idx + 1, total_batches):
                            if _rem_idx == 0:
                                _rem_entries = valid_entries[:_panel_threshold]
                            else:
                                _rs = _panel_threshold + (_rem_idx - 1)
                                _rem_entries = valid_entries[_rs:_rs + 1]
                            if not _rem_entries:
                                continue
                            _rem_rec: dict[str, Any] = {
                                "batch_index": _rem_idx + 1,
                                "total_batches": total_batches,
                                "file_count": len(_rem_entries),
                                "refs": [src for _, src, _ in _rem_entries],
                                "accepted_count": 0,
                                "status": "pending",
                                "method": None,
                                "dom_new_img_count": 0,
                                "dom_chip_count_before": 0,
                                "dom_chip_count_after": 0,
                                "upload_disabled_after": False,
                                "error": None,
                            }
                            _finalize_batch(_rem_rec, _rem_entries, _rem_idx, 0, _fail_reason, cap_reached=False)
                        break
                    continue

                if before_state["upload_disabled"]:
                    provider_cap_reached = True
                    batch_rec["upload_disabled_after"] = True
                    _finalize_batch(batch_rec, batch_entries, batch_idx, 0, "provider_max_ingredients_reached", cap_reached=True)
                    continue

                # --- Strategy 1 (proven legacy): click add-menu trigger, then click
                # the "Upload media" menu item, which opens the native chooser. ---
                menu_trigger = find_matching_locator(page, selectors.get("add_media_button", [
                    ".add-menu-trigger",
                    "button[aria-label*='Tambahkan bahan' i]",
                    "button:has-text('add')",
                ]), timeout_ms=4000)
                menu_trigger_disabled = False
                if menu_trigger is not None:
                    try:
                        menu_trigger_disabled = bool(menu_trigger.is_disabled())
                    except Exception:
                        menu_trigger_disabled = False
                if menu_trigger is not None and menu_trigger_disabled:
                    provider_cap_reached = True
                    batch_rec["upload_disabled_after"] = True
                    _finalize_batch(batch_rec, batch_entries, batch_idx, 0, "provider_max_ingredients_reached", cap_reached=True)
                    continue

                chooser_proven = False
                set_files_ok = False
                menu_clicked = False
                if menu_trigger is not None:
                    try:
                        menu_trigger.click()
                        menu_clicked = True
                        page.wait_for_timeout(600)
                    except Exception as click_exc:
                        logger.info(f"[{card_label}] Upload batch {batch_idx + 1}: menu trigger click failed: {type(click_exc).__name__}: {click_exc}")
                        menu_trigger = None

                if menu_trigger is not None:
                    upload_btn = find_matching_locator(page, selectors.get("upload_media_menu_item", [
                        ".cdk-overlay-pane button:has-text('Upload media')",
                        ".cdk-overlay-pane [role='menuitem']:has-text('Upload media')",
                        ".cdk-overlay-pane button:has-text('Upload')",
                        ".cdk-overlay-pane [role='menuitem']:has-text('Upload')",
                    ]), timeout_ms=4000)
                    if upload_btn is not None:
                        try:
                            with page.expect_file_chooser(timeout=8000) as fc_info:
                                upload_btn.click()
                            chooser_proven = True
                        except Exception as fc_exc:
                            logger.info(
                                f"[{card_label}] Upload batch {batch_idx + 1}: menu chooser NOT proven open: "
                                f"{type(fc_exc).__name__}: {fc_exc}"
                            )
                            chooser_proven = False
                        if chooser_proven:
                            try:
                                fc_info.value.set_files(batch_opt_paths)
                                set_files_ok = True
                                batch_rec["method"] = "menu_file_chooser"
                            except Exception as sf_exc:
                                batch_error = f"set_files_failed: {type(sf_exc).__name__}: {sf_exc}"
                                logger.info(f"[{card_label}] Upload batch {batch_idx + 1}: set_files failed: {batch_error}")
                    else:
                        logger.info(f"[{card_label}] Upload batch {batch_idx + 1}: 'Upload media' menu item not found after trigger click")

                if chooser_proven and set_files_ok:
                    page.wait_for_timeout(2000)
                    accepted_count, after_state, chip_delta = _handle_consent_and_record(before_state, batch_rec, before_state, batch_entries)
                    # Ensure all files uploaded via file chooser are explicitly clicked / added to prompt if chip_delta is less than batch size
                    if chip_delta < len(batch_entries):
                        for _, _, opt_p in batch_entries:
                            fname = os.path.basename(opt_p)
                            pre_tile_dom = _read_upload_dom_state()
                            if _ensure_ingredient_panel_open(timeout_ms=6000):
                                clicked_b1, _ = _click_panel_tile_for_file(fname)
                                if clicked_b1:
                                    page.wait_for_timeout(500)
                                    post_tile_dom = _read_upload_dom_state()
                                    tile_ver = compute_dom_attachment_verification(
                                        pre_tile_dom, post_tile_dom, 1, expected_filenames=[fname]
                                    )
                                    if tile_ver["chip_delta"] < 1 and _is_ingredient_panel_open():
                                        atp = find_matching_locator(page, selectors.get("add_to_prompt_button", [
                                            "button:has-text('Add to prompt')",
                                            "button:has-text('Tambahkan ke perintah')",
                                        ]), timeout_ms=2000)
                                        if atp:
                                            try:
                                                atp.click(force=True)
                                            except Exception:
                                                pass
                                            page.wait_for_timeout(600)
                        accepted_count, after_state, chip_delta, _ = _verify_dom_after_upload(before_state, batch_entries)
                        batch_rec["dom_chip_count_after"] = after_state["chip_count"]
                        batch_rec["dom_new_img_count"] = chip_delta
                        batch_rec["prompt_chip_delta"] = chip_delta
                        batch_rec["attachment_verified"] = accepted_count == len(batch_entries)
                        if accepted_count == 0 and batch_error is None:
                            batch_error = "panel_attach_failed_no_chip_delta"
                    
                    batch_rec["accepted_count"] = accepted_count
                    batch_rec["method"] = "menu_file_chooser_chip_verified" if accepted_count > 0 else "menu_file_chooser"
                else:
                    # --- Strategy 2 (current Flow UI): direct Upload button opens
                    # the native chooser directly. Prove chooser + set_files. ---
                    direct_btn = find_matching_locator(page, selectors.get("direct_upload_button", [
                        "button[aria-label='Upload']",
                    ]), timeout_ms=4000)
                    direct_disabled = False
                    if direct_btn is not None:
                        try:
                            direct_disabled = bool(direct_btn.is_disabled())
                        except Exception:
                            direct_disabled = False
                    if direct_btn is not None and direct_disabled:
                        provider_cap_reached = True
                        batch_rec["upload_disabled_after"] = True
                        _finalize_batch(batch_rec, batch_entries, batch_idx, 0, "provider_max_ingredients_reached", cap_reached=True)
                        continue
                    if direct_btn is not None:
                        direct_opened = False
                        try:
                            with page.expect_file_chooser(timeout=8000) as fc_info2:
                                direct_btn.click(force=True)
                            direct_opened = True
                        except Exception as fc_exc:
                            logger.info(
                                f"[{card_label}] Upload batch {batch_idx + 1}: direct chooser NOT proven open: "
                                f"{type(fc_exc).__name__}: {fc_exc}"
                            )
                            if batch_error is None:
                                batch_error = f"direct_chooser_not_opened: {type(fc_exc).__name__}"
                        if direct_opened:
                            try:
                                fc_info2.value.set_files(batch_opt_paths)
                                batch_rec["method"] = "direct_file_chooser"
                                accepted_count, after_state, chip_delta = _handle_consent_and_record(before_state, batch_rec, before_state, batch_entries)
                                if after_state["upload_disabled"] or (0 < chip_delta < len(batch_entries)):
                                    provider_cap_reached = True
                                if accepted_count == 0 and batch_error is None:
                                    batch_error = "no_dom_attachment_after_direct_file_chooser"
                            except Exception as sf_exc:
                                batch_error = f"direct_set_files_failed: {type(sf_exc).__name__}: {sf_exc}"
                                logger.info(f"[{card_label}] Upload batch {batch_idx + 1}: direct set_files failed: {batch_error}")
                    else:
                        logger.info(f"[{card_label}] Upload batch {batch_idx + 1}: direct Upload button not found")

                if accepted_count == 0 and batch_error is None:
                    # Last resort: hidden file input attached to the prompt box.
                    # Only counts when DOM verification proves attachment.
                    ref_input_loc = find_matching_locator(page, selectors.get("reference_image_input", [
                        "input[type='file'][accept*='image']",
                        "input[type='file']",
                    ]), timeout_ms=3000)
                    if ref_input_loc:
                        try:
                            ref_input_loc.set_input_files(batch_opt_paths)
                            page.wait_for_timeout(2000)
                            accepted_count, after_state, chip_delta, img_delta = _verify_dom_after_upload(before_state, batch_entries)
                            batch_rec["dom_chip_count_after"] = after_state["chip_count"]
                            batch_rec["dom_new_img_count"] = chip_delta
                            batch_rec["prompt_chip_delta"] = chip_delta
                            batch_rec["library_img_delta"] = img_delta
                            batch_rec["attachment_verified"] = accepted_count == len(batch_entries)
                            batch_rec["upload_disabled_after"] = after_state["upload_disabled"]
                            if accepted_count > 0:
                                batch_rec["method"] = "file_input_fallback"
                            else:
                                batch_error = "no_dom_attachment_after_file_input_fallback"
                            if after_state["upload_disabled"]:
                                provider_cap_reached = True
                            blacklisted_ref_srcs.update(after_state["all_imgs"])
                        except Exception as fi_exc:
                            batch_error = f"file_input_failed: {type(fi_exc).__name__}: {fi_exc}"
                    else:
                        batch_error = "upload_controls_not_found"

                _finalize_batch(batch_rec, batch_entries, batch_idx, accepted_count, batch_error, cap_reached=provider_cap_reached)
                if len(valid_entries) > int(os.environ.get("FLOW_PANEL_FROM_REF", "4")) and accepted_count == len(batch_entries) and batch_idx == 0:
                    # Direct chooser cap (4) reached as planned; panel batches
                    # continue via ingredient panel (PoC B3 proven).
                    provider_cap_reached = False
                    batch_rec["direct_cap_expected_for_panel_plan"] = True

                if accepted_count > 0 and batch_idx + 1 < total_batches:
                    page.wait_for_timeout(800)

            up_ok = sum(1 for it in anchor_details if it.get("uploaded") is True)
            up_fail = sum(1 for it in anchor_details if it.get("status") == "failed")
            up_skip = sum(1 for it in anchor_details if it.get("status") == "skipped")
            logger.info(
                f"[{card_label}] Upload telemetry finalized: expected={len(ref_paths)}, "
                f"uploaded={up_ok}, failed={up_fail}, skipped={up_skip}, "
                f"provider_cap_reached={provider_cap_reached}, batches={len(batches_telemetry)}"
            )
    upload_ms = round((time.perf_counter() - t_upload_start) * 1000, 2)

    # CB-BUG-01 / Phase 30C (BUG-02) guard: if references were expected but actual
    # attached prompt-bar chips are fewer (or duplicate), abort BEFORE prompt entry/generation.
    _expected_refs = len(ref_paths) if ref_paths else 0
    if _expected_refs > 0:
        _dom_state = _read_upload_dom_state()
        _actual_chips = int(_dom_state.get("chip_count") or 0)
        _chip_srcs = [s for s in (_dom_state.get("chip_srcs") or []) if s]
        _unique_chips = len(set(_chip_srcs)) if _chip_srcs else _actual_chips
        _expected_names = [os.path.basename(opt) for _, _, opt in valid_entries] if valid_entries else None
        _final_ver = compute_dom_attachment_verification(
            {"chip_count": 0, "chip_srcs": [], "all_imgs": set()},
            _dom_state,
            _expected_refs,
            expected_filenames=_expected_names,
        )
        if (
            _actual_chips < _expected_refs
            or _unique_chips < _expected_refs
            or _final_ver["duplicate_detected"]
            or _final_ver["missing_filenames"]
        ):
            logger.error(
                f"[{card_label}] CB-BUG-01: attached chips={_actual_chips} (unique={_unique_chips}) "
                f"< expected={_expected_refs} (missing={_final_ver['missing_filenames']}); generation aborted (no submit)."
            )
            raise RuntimeError(
                f"CB-BUG-01 attach incomplete: chips={_actual_chips}/{_expected_refs} (unique={_unique_chips})"
            )

    # 7. Masukkan Prompt
    try:
        if page.locator(".cdk-overlay-backdrop").is_visible():
            page.keyboard.press("Escape")
            page.wait_for_timeout(400)
    except Exception:
        pass

    prompt_loc = find_matching_locator(page, selectors.get("prompt_input", []), timeout_ms=10000)
    if not prompt_loc:
        raise RuntimeError(f"[{card_label}] Input prompt Google Flow tidak ditemukan.")

    prompt_loc.scroll_into_view_if_needed()
    prompt_loc.click(force=True)
    page.wait_for_timeout(200)

    # Bersihkan prompt: normalisasi whitespace & hilangkan newline mentah
    clean_prompt = " ".join(prompt.split())

    # Bersihkan teks prompt input (tanpa menyentuh media-chip anchor yang baru di-upload!)
    try:
        page.evaluate("""(el) => {
            el.focus();
            const sel = window.getSelection();
            const range = document.createRange();
            range.selectNodeContents(el);
            sel.removeAllRanges();
            sel.addRange(range);
            document.execCommand('delete', false, null);
        }""", prompt_loc.element_handle())
        page.keyboard.press("Backspace")
        page.wait_for_timeout(100)
    except Exception:
        pass

    # Masukkan prompt ke ProseMirror
    exec_ok = False
    try:
        exec_ok = page.evaluate("""(data) => {
            const el = data.el;
            const text = data.text;
            el.focus();
            const sel = window.getSelection();
            const range = document.createRange();
            range.selectNodeContents(el);
            sel.removeAllRanges();
            sel.addRange(range);
            const ok = document.execCommand('insertText', false, text);
            el.dispatchEvent(new Event('input', { bubbles: true }));
            el.dispatchEvent(new Event('change', { bubbles: true }));
            return ok && (el.innerText || '').trim().length > 0;
        }""", {"el": prompt_loc.element_handle(), "text": clean_prompt})
    except Exception:
        pass

    val = (prompt_loc.inner_text() or "").strip()
    if not val:
        prompt_loc.press_sequentially(clean_prompt, delay=random.randint(4, 10))

    try:
        prompt_loc.focus()
        page.keyboard.press("Space")
        page.keyboard.press("Backspace")
        page.evaluate("""(el) => {
            el.dispatchEvent(new Event('input', { bubbles: true }));
            el.dispatchEvent(new Event('change', { bubbles: true }));
        }""", prompt_loc.element_handle())
    except Exception:
        pass
    page.wait_for_timeout(600)

    # Karantina ulang semua <img> yang sudah ada tepat sebelum klik Generate agar upload thumbnail async tidak ter-claim sebagai hasil!
    try:
        pre_gen_imgs = set(page.evaluate("""() => {
            return Array.from(document.querySelectorAll('img'))
                .map(i => i.currentSrc || i.src || '')
                .filter(Boolean);
        }"""))
        blacklisted_ref_srcs.update(pre_gen_imgs)
    except Exception:
        pass

    # 8. Klik Generate
    _dismiss_cookie_bars(page)
    gen_loc = find_matching_locator(page, selectors.get("generate_button", []), timeout_ms=5000)
    if gen_loc:
        try:
            if gen_loc.is_disabled():
                prompt_loc.focus()
                page.keyboard.press("Space")
                page.keyboard.press("Backspace")
                page.wait_for_timeout(600)
        except Exception:
            pass
        if _click_generate_button(page, gen_loc, card_label):
            logger.info(f"[{card_label}] Tombol Generate berhasil diklik. Menunggu hasil gambar final...")

    page.wait_for_timeout(2000)

    # 10. Polling dan tangkap hasil gambar final (Timeout 90s)
    t_gen_start = time.perf_counter()
    start_wait = time.time()
    last_heartbeat_ts = start_wait
    result_bytes: bytes | None = None
    accepted_cand_src: str | None = None
    accepted_dims: tuple[int, int] = (0, 0)
    pre_submit_srcs = set(blacklisted_ref_srcs)
    seen_output_hashes: set[str] = set()
    saw_candidate_urls = False
    saw_loading_only = False
    last_download_error: str | None = None

    while time.time() - start_wait < 90:
        elapsed = time.time() - start_wait
        if time.time() - last_heartbeat_ts >= 15.0:
            last_heartbeat_ts = time.time()
            try:
                hb_conn = get_db_connection()
                try:
                    touch_job_heartbeat(hb_conn, job_id)
                finally:
                    hb_conn.close()
            except Exception:
                pass
        if (time.perf_counter() - t_start) >= JOB_OVERALL_DEADLINE_SECONDS:
            raise JobDeadlineExceededError(
                f"[JOB_DEADLINE_EXCEEDED] Job {job_id} melebihi batas waktu {JOB_OVERALL_DEADLINE_SECONDS}s."
            )

        # Cek apakah job dibatalkan oleh klien / timeout
        try:
            c_conn = get_db_connection()
            try:
                c_cur = c_conn.cursor()
                c_cur.execute("SELECT status FROM flow_image_jobs WHERE id = ?", (job_id,))
                c_row = c_cur.fetchone()
                if c_row and c_row["status"] == "cancelled":
                    logger.info(f"[{card_label}] Job {job_id} dibatalkan oleh klien/timeout. Menghentikan render...")
                    raise JobCancelledError(f"Job {job_id} dibatalkan oleh klien/timeout.")
            finally:
                c_conn.close()
        except JobCancelledError:
            raise
        except Exception:
            pass

        page_text = page.locator("body").inner_text()
        for rl_msg in selectors.get("rate_limit_indicators", []):
            if rl_msg.lower() in page_text.lower():
                raise RateLimitError(f"Rate limit terdeteksi setelah generate: {rl_msg}")

        # Check non-prompt alert/toast/error containers for deterministic prompt rejection
        for rej_msg in selectors.get("prompt_rejection_indicators", []):
            if rej_msg.lower() in page_text.lower():
                raise DeterministicRejectionError(f"PROMPT_REJECTED: {rej_msg}")
        try:
            alert_text = page.evaluate("""() => {
                const sels = ["[role='alert']", "mat-snack-bar-container", ".error-message", ".error-banner"];
                const texts = [];
                for (const sel of sels) {
                    for (const el of document.querySelectorAll(sel)) {
                        const t = (el.innerText || '').trim();
                        if (t) texts.push(t);
                    }
                }
                return texts.join(' | ');
            }""")
            if alert_text and classify_deterministic_rejection(alert_text):
                raise DeterministicRejectionError(f"PROMPT_REJECTED: {alert_text}")
        except DeterministicRejectionError:
            raise
        except Exception:
            pass

        # Guard awal: 4.0s (diturunkan dari 8.0s untuk memangkas latency)
        if elapsed < 4.0:
            logger.info(f"[{card_label}] Menunggu inisiasi render Google Flow [{elapsed:.1f}s/90s]...")
            page.wait_for_timeout(1000)
            continue

        eval_result = page.evaluate("""(data) => {
            const blacklistedSet = new Set((data && data.blacklistedSrcs) || []);

            const loadingSelectors = [
                "[role='progressbar']", "progress", ".spinner", ".loading",
                "[aria-busy='true']", "mat-progress-spinner", "mat-progress-bar",
                ".circular-progress", "svg.animate-spin"
            ];
            for (const sel of loadingSelectors) {
                const els = document.querySelectorAll(sel);
                for (const el of els) {
                    const rect = el.getBoundingClientRect();
                    const style = window.getComputedStyle(el);
                    if (rect.width > 0 && rect.height > 0 && style.display !== 'none' && style.visibility !== 'hidden') {
                        return { is_loading: true, reason: `Spinner aktif (${sel})`, candidates: [] };
                    }
                }
            }

            const images = Array.from(document.querySelectorAll('img'));
            const candidates = [];

            for (let i = 0; i < images.length; i++) {
                const img = images[i];
                const src = img.currentSrc || img.src || '';
                if (!src || blacklistedSet.has(src) || img.complete !== true) continue;

                let inPrompt = false;
                let cur = img;
                for (let d = 0; d < 8 && cur; d++) {
                    const cls = (cur.className || '').toString().toLowerCase();
                    const tag = (cur.tagName || '').toLowerCase();
                    const aria = ((cur.getAttribute && cur.getAttribute('aria-label')) || '').toLowerCase();
                    const tid = ((cur.getAttribute && cur.getAttribute('data-testid')) || '').toLowerCase();
                    if (
                        tag === 'flow-prompt-box' ||
                        cls.includes('prompt') ||
                        cls.includes('media-chip') ||
                        cls.includes('reference') ||
                        cls.includes('attachment') ||
                        cls.includes('cdk-overlay') ||
                        aria.includes('reference') ||
                        aria.includes('bahan') ||
                        tid.includes('reference')
                    ) {
                        inPrompt = true; break;
                    }
                    cur = cur.parentElement;
                }
                if (inPrompt) continue;

                const rect = img.getBoundingClientRect();
                const style = window.getComputedStyle(img);
                if (rect.width <= 30 || rect.height <= 30 || style.display === 'none' || style.visibility === 'hidden') continue;

                const nw = img.naturalWidth || 0;
                const nh = img.naturalHeight || 0;
                if (nw < 300 || nh < 300) continue;

                candidates.push({
                    src: src,
                    naturalWidth: nw,
                    naturalHeight: nh,
                    isNew: true
                });
            }

            candidates.sort((a, b) => (b.naturalWidth * b.naturalHeight) - (a.naturalWidth * a.naturalHeight));
            return { is_loading: false, reason: null, candidates: candidates };
        }""", {"blacklistedSrcs": list(blacklisted_ref_srcs)})

        is_loading = eval_result.get("is_loading", False)
        loading_reason = eval_result.get("reason")
        candidates = eval_result.get("candidates", [])

        if is_loading:
            saw_loading_only = True
            logger.info(f"Menunggu render selesai ({loading_reason}) [{elapsed:.1f}s/90s]...")
            page.wait_for_timeout(1000)
            continue

        if not candidates:
            page.wait_for_timeout(800 if elapsed > 10.0 else 1000)
            continue

        saw_candidate_urls = True
        candidate_accepted = False
        for cand in candidates:
            cand_src = cand["src"]
            nw = cand["naturalWidth"]
            nh = cand["naturalHeight"]

            logger.info(f"Mengevaluasi kandidat <img> ({nw}x{nh}). Mengunduh dari src...")
            t_dl_start = time.perf_counter()
            raw_bytes = download_image_from_src(page, cand_src)
            download_ms = round((time.perf_counter() - t_dl_start) * 1000, 2)

            if not raw_bytes:
                last_download_error = f"download_empty_for_{cand_src[:64]}"
                continue
            if len(raw_bytes) <= 50_000:
                last_download_error = f"download_too_small_{len(raw_bytes)}B"
                continue

            try:
                with Image.open(io.BytesIO(raw_bytes)) as pil_img:
                    pil_w, pil_h = pil_img.size
                valid_pil = (pil_w >= 500 and pil_h >= 500) or (min(pil_w, pil_h) >= 400 and max(pil_w, pil_h) >= 700)
                if not valid_pil:
                    last_download_error = f"invalid_dimensions_{pil_w}x{pil_h}"
                    continue

                # Cek clone eksak maupun perseptual (hanya pre-submit URLs untuk perceptual,
                # namun SELALU aktif untuk character-sheet references agar tidak bocor ke shot slot)
                all_clone_candidates = list(dict.fromkeys([*(ref_paths or []), *(optimized_paths or [])]))
                enforced_char_refs = {
                    p for p in all_clone_candidates if _is_character_sheet_ref_path(p)
                }
                if resolve_job_asset_role(job) == "scene_keyframe" and ref_paths:
                    # Also enforce perceptual check for any optimized cache file paired with a char sheet
                    for idx, src_p in enumerate(ref_paths):
                        if _is_character_sheet_ref_path(src_p) and idx < len(optimized_paths):
                            enforced_char_refs.add(optimized_paths[idx])
                if _is_perceptual_clone_of_refs(
                    raw_bytes,
                    all_clone_candidates,
                    candidate_src=cand_src,
                    pre_submit_srcs=pre_submit_srcs,
                    known_output_hashes=seen_output_hashes,
                    enforce_perceptual_paths=enforced_char_refs,
                ):
                    logger.warning(f"[{card_label}] Kandidat <img> terdeteksi sebagai clone anchor/duplikat ({cand_src[:80]}...), mengabaikan dan melanjutkan polling...")
                    blacklisted_ref_srcs.add(cand_src)
                    continue

            except Exception as img_exc:
                last_download_error = f"image_decode_error_{type(img_exc).__name__}"
                continue

            seen_output_hashes.add(hashlib.sha256(raw_bytes).hexdigest())
            file_size_kb = len(raw_bytes) / 1024.0
            logger.info(
                f"[DIAGNOSTIK] Gambar base 1K berhasil ditangkap: "
                f"PIL={pil_w}x{pil_h}, Ukuran={file_size_kb:.2f} KB ({len(raw_bytes)} bytes)"
            )
            result_bytes = raw_bytes
            accepted_cand_src = cand_src
            accepted_dims = (pil_w, pil_h)
            candidate_accepted = True
            break

        if candidate_accepted and result_bytes:
            break

        page.wait_for_timeout(800)

    if not result_bytes:
        if last_download_error and saw_candidate_urls:
            raise RuntimeError(f"OUTPUT_DOWNLOAD_FAILED: {last_download_error}")
        if saw_loading_only and not saw_candidate_urls:
            raise RuntimeError("PROVIDER_GENERATION_TIMEOUT: Google Flow masih loading dalam 90 detik.")
        raise RuntimeError("BROWSER_CAPTURE_FAILED: Tidak ada kandidat gambar valid yang tertangkap di DOM dalam 90 detik.")

    generate_wait_ms = round((time.perf_counter() - t_gen_start - (download_ms / 1000.0)) * 1000, 2)

    # Phase 2: Post-generation native 2K/4K download with guaranteed 1K fallback
    eff_target_res = normalize_target_resolution(target_resolution or selectors.get("target_resolution"))
    phase2_download_ms = 0.0
    captured_tier = "1k"
    cap_w, cap_h = accepted_dims

    if eff_target_res in ("2k", "4k") and accepted_cand_src:
        try:
            touch_conn = get_db_connection()
            try:
                touch_account_busy_timestamp(touch_conn, account["id"])
            finally:
                touch_conn.close()
        except Exception:
            pass

        t_p2_start = time.perf_counter()
        p2_timeout_ms = 120000 if eff_target_res == "4k" else 75000
        try:
            upscaled_bytes, resolved_tier = _download_upscaled_from_tile(
                page,
                selectors,
                accepted_cand_src,
                eff_target_res,
                timeout_ms=p2_timeout_ms,
            )
            if upscaled_bytes:
                with Image.open(io.BytesIO(upscaled_bytes)) as up_im:
                    cap_w, cap_h = up_im.size
                result_bytes = upscaled_bytes
                captured_tier = resolved_tier
            else:
                logger.warning(
                    f"[Fallback1K] [{card_label}] Download {eff_target_res.upper()} gagal/terkunci; "
                    f"menyimpan gambar 1K ({cap_w}x{cap_h}) tanpa failover akun."
                )
        except Exception as p2_exc:
            logger.warning(
                f"[Fallback1K] [{card_label}] Phase 2 error ({p2_exc}); "
                f"menyimpan gambar 1K ({cap_w}x{cap_h}) tanpa failover akun."
            )
        phase2_download_ms = round((time.perf_counter() - t_p2_start) * 1000, 2)

    total_ms = round((time.perf_counter() - t_start) * 1000, 2)

    logger.info(
        f"[FlowTimer] [{job_id}] [{card_label}] "
        f"browser_init_ms={browser_init_ms:.0f} "
        f"upload_ms={upload_ms:.0f} "
        f"generate_wait_ms={generate_wait_ms:.0f} "
        f"download_ms={download_ms:.0f} "
        f"phase2_download_ms={phase2_download_ms:.0f} "
        f"captured_dims={cap_w}x{cap_h} "
        f"tier={captured_tier} "
        f"total_ms={total_ms:.0f}"
    )

    return result_bytes


def _complete_job_and_advance_tx(
    conn: sqlite3.Connection,
    job_id: str,
    account_id: int,
    img_filename: str,
    image_url: str,
    *,
    artifact_checksum: str | None = None,
) -> dict[str, Any]:
    """Validate artifact on disk, atomically mark job completed, attach preview, credit account, and run post-commit cleanup."""
    disk_path = _resolve_image_disk_path(image_url) or (MEDIA_DIR / Path(img_filename).name)
    validated_meta = validate_image_artifact_file(disk_path, expected_checksum=artifact_checksum)
    pending_cleanups: list[tuple[str | None, str | None, bool]] = []

    def _tx(tx_conn: sqlite3.Connection) -> bool:
        updated = update_job_status(
            tx_conn,
            job_id,
            "completed",
            output_filename=img_filename,
            image_url=image_url,
            artifact_checksum=validated_meta["checksum"],
            require_validated_artifact=True,
            defer_cleanup=pending_cleanups,
        )
        if not updated:
            return False
        record_account_success(tx_conn, account_id)
        advance_render_batch_on_job_terminal(tx_conn, job_id, "completed")
        return True

    updated = bool(run_sqlite_immediate_tx(conn, _tx))
    if updated:
        record_flow_metric("jobs_completed", 1)
    record_flow_metric("jobs_running", -1)
    if pending_cleanups:
        _run_deferred_media_cleanups(conn, pending_cleanups)
    return validated_meta


def _classify_attempt_error(exc: Exception, err_str: str) -> tuple[str, int | None, dict[str, bool]]:
    """Classify worker exception into error_code, http_status, and failover flags."""
    if isinstance(exc, JobCancelledError):
        return "CANCELLED", 499, {"is_cancelled": True}
    if isinstance(exc, ProxyOfflineError) or "SOCKS5_PROXY_OFFLINE" in err_str:
        return "SOCKS5_PROXY_OFFLINE", 503, {"is_proxy_offline": True}
    if isinstance(exc, JobDeadlineExceededError) or "JOB_DEADLINE_EXCEEDED" in err_str:
        return "JOB_DEADLINE_EXCEEDED", 504, {"is_deadline_exceeded": True}
    if is_deterministic_snapshot_error(err_str):
        return "SNAPSHOT_MISMATCH", 400, {"is_prompt_rejected": True}
    if isinstance(exc, DeterministicRejectionError) or "PROMPT_REJECTED" in err_str or classify_deterministic_rejection(err_str):
        return "PROMPT_REJECTED", extract_http_status_from_error(err_str, default_status=400), {"is_prompt_rejected": True}
    if isinstance(exc, PermissionError):
        return "AUTH_EXPIRED", extract_http_status_from_error(err_str, default_status=401), {"is_permission_error": True}
    if isinstance(exc, RateLimitError):
        return "RATE_LIMITED", extract_http_status_from_error(err_str, default_status=429), {"is_rate_limit": True}
    low = err_str.lower()
    if any(tok in low for tok in ("disallowed image format", "image artifact payload is empty", "out of allowed bounds", "checksum mismatch", "cannot identify image", "artifact file missing")):
        return "INVALID_IMAGE", 422, {}
    if "provider_generation_timeout" in low:
        return "PROVIDER_TIMEOUT", extract_http_status_from_error(err_str, default_status=504), {}
    if "browser_capture_failed" in low:
        return "BROWSER_CAPTURE_FAILED", extract_http_status_from_error(err_str, default_status=None), {}
    if "output_download_failed" in low:
        return "OUTPUT_DOWNLOAD_FAILED", extract_http_status_from_error(err_str, default_status=None), {}
    if any(tok in low for tok in ("gagal menangkap gambar", "output download", "download failed", "gagal mengunduh")):
        return "OUTPUT_DOWNLOAD_FAILED", extract_http_status_from_error(err_str, default_status=502), {}
    if any(tok in low for tok in ("missing sha-256 checksum", "insert into assets", "asset persistence")):
        return "ASSET_PERSISTENCE_FAILED", 500, {}
    default_http = 504 if "timeout" in low or "90 detik" in low else 500
    return "RENDER_ERROR", extract_http_status_from_error(err_str, default_status=default_http), {}


def _emit_job_attempt_telemetry(
    job: sqlite3.Row,
    *,
    egress_mode: str,
    http_status: int | None,
    provider_error_code: str | None,
    provider_error_message: str | None,
    duration_ms: float,
    level: str = "info",
) -> None:
    keys = set(job.keys()) if hasattr(job, "keys") else set()
    prompt = (job["prompt"] if "prompt" in keys else "") or ""
    retry_cnt = int(job["retry_count"] or 0) if "retry_count" in keys else 0
    event = build_flow_attempt_event(
        trace_id=resolve_job_trace_id(job),
        job_id=str(job["id"]),
        scene_id=str(job["scene_id"]) if ("scene_id" in keys and job["scene_id"]) else None,
        shot_id=str(job["shot_id"]) if ("shot_id" in keys and job["shot_id"]) else None,
        attempt=retry_cnt + 1,
        provider="google_flow",
        prompt=prompt,
        prompt_hash=resolve_job_prompt_hash(job, prompt),
        source_fields_used=extract_source_fields_used(job),
        egress_mode=egress_mode,
        http_status=http_status,
        provider_error_code=provider_error_code,
        provider_error_message=provider_error_message,
        duration_ms=duration_ms,
    )
    record_generation_duration_ms(duration_ms)
    emit_flow_attempt_log(logger, event, level=level)


def _sleep_respecting_test_mock(seconds: float) -> float:
    """Sleep for seconds; returns virtual advance seconds if time.sleep is mocked to no-op."""
    if seconds <= 0:
        return 0.0
    t0 = time.monotonic()
    time.sleep(seconds)
    elapsed = time.monotonic() - t0
    if elapsed < min(0.05, seconds * 0.25):
        return seconds
    return 0.0


def _compute_next_backoff_wait(conn: sqlite3.Connection, job_id: str, now_utc: datetime) -> float:
    """Read persisted next_retry_at delta for a requeued job, or 0.0 if already eligible."""
    if "next_retry_at" not in _get_table_columns(conn, "flow_image_jobs"):
        return 0.0
    row = conn.execute("SELECT next_retry_at FROM flow_image_jobs WHERE id = ?", (job_id,)).fetchone()
    if not row:
        return 0.0
    dt = _parse_iso_utc(row["next_retry_at"])
    if dt is None or dt <= now_utc:
        return 0.0
    return max(0.0, (dt - now_utc).total_seconds())


def _save_and_complete_job_attempt(
    job_id: str,
    account_id: int,
    raw_image: bytes,
) -> tuple[str, dict[str, Any]]:
    """Atomically write JPEG artifact, validate it, and commit completed DB state with unlink rollback."""
    img_filename = f"{job_id}.jpg"
    img_disk_path = MEDIA_DIR / img_filename
    image_url = f"/media/images/{img_filename}"
    save_flow_image_jpeg(raw_image, img_disk_path, quality=95)
    artifact_meta = validate_image_artifact_file(img_disk_path)
    conn = get_db_connection()
    try:
        _complete_job_and_advance_tx(
            conn,
            job_id,
            account_id,
            img_filename,
            image_url,
            artifact_checksum=artifact_meta["checksum"],
        )
    except Exception:
        img_disk_path.unlink(missing_ok=True)
        raise
    finally:
        conn.close()
    clear_failed_accounts_for_job(job_id)
    return image_url, artifact_meta


def worker_thread_loop(worker_slot_id: int):
    """Independent worker thread loop managing warm Chromium context with idle auto-close and atomic claims."""
    logger.info(f"=== Worker Slot #{worker_slot_id} aktif ===")
    MEDIA_DIR.mkdir(parents=True, exist_ok=True)
    DEBUG_DIR.mkdir(parents=True, exist_ok=True)
    virtual_now_offset_s = 0.0

    def _effective_utc_now() -> datetime:
        return datetime.now(timezone.utc) + timedelta(seconds=virtual_now_offset_s)

    with sync_playwright() as pw:
        warm_context: BrowserContext | None = None
        warm_page: Page | None = None
        warm_account: sqlite3.Row | None = None
        warm_lock: AccountProfileLock | None = None
        warm_batch_count: int = 0
        warm_character_id: str | None = None
        last_activity_time: float = time.time()

        def close_warm_context(reset_status_to_active: bool = True):
            nonlocal warm_context, warm_page, warm_account, warm_lock, warm_batch_count, warm_character_id
            if warm_context:
                try:
                    warm_context.close()
                except Exception:
                    pass
                warm_context = None
                warm_page = None

            if warm_account and warm_lock:
                if reset_status_to_active:
                    conn = get_db_connection()
                    try:
                        mark_account_status(conn, warm_account["id"], "active")
                    finally:
                        conn.close()
                warm_lock.release()
                logger.info(f"[WorkerSlot-{worker_slot_id}] Profil Akun #{warm_account['id']} ditutup & lock dilepas.")

            warm_account = None
            warm_lock = None
            warm_batch_count = 0
            warm_character_id = None

        def _handle_attempt_exception(
            exc: Exception,
            *,
            job: sqlite3.Row,
            account_id: int,
            egress_mode: str,
            attempt_t0: float,
            cooldown_minutes: int,
            page: Page | None,
            context: BrowserContext | None,
            is_warm: bool,
            profile_lock: AccountProfileLock | None,
        ) -> None:
            nonlocal virtual_now_offset_s
            job_id = str(job["id"])
            err_str = str(exc)
            duration_ms = (time.perf_counter() - attempt_t0) * 1000.0
            err_code, http_status, flags = _classify_attempt_error(exc, err_str)

            debug_url = None
            if not flags.get("is_cancelled") and not flags.get("is_prompt_rejected") and page is not None:
                debug_fn = f"{job_id}_err.png"
                debug_path = DEBUG_DIR / debug_fn
                try:
                    page.screenshot(path=str(debug_path), full_page=True)
                    debug_url = f"/media/debug/{debug_fn}"
                except Exception:
                    debug_url = None

            if is_warm:
                close_warm_context(reset_status_to_active=bool(flags.get("is_cancelled") or flags.get("is_prompt_rejected")))
            else:
                if context:
                    try:
                        context.close()
                    except Exception:
                        pass

            conn = get_db_connection()
            try:
                outcome = handle_job_failure_and_failover(
                    conn,
                    job_id,
                    account_id,
                    err_str,
                    debug_screenshot_url=debug_url,
                    cooldown_minutes=cooldown_minutes,
                    now=_effective_utc_now(),
                    **flags,
                )
                wait_s = _compute_next_backoff_wait(conn, job_id, _effective_utc_now()) if outcome == "requeued" else 0.0
            finally:
                conn.close()

            if not is_warm and profile_lock is not None:
                profile_lock.release()

            final_err_code = "RETRY_BUDGET_EXHAUSTED" if outcome == "failed" and err_code == "RENDER_ERROR" and (
                int(job["retry_count"] or 0) >= int(job["max_retries"] or 0)
            ) else err_code
            _emit_job_attempt_telemetry(
                job,
                egress_mode=egress_mode,
                http_status=http_status,
                provider_error_code=final_err_code,
                provider_error_message=err_str,
                duration_ms=duration_ms,
                level="info" if outcome == "cancelled" else "warning",
            )

            if outcome == "requeued" and wait_s > 0:
                slept_advance = _sleep_respecting_test_mock(min(wait_s, 2.0))
                if slept_advance > 0:
                    # If sleep is mocked in unit tests, advance past full backoff window so failover isn't stalled.
                    virtual_now_offset_s += wait_s + 0.05
            elif outcome != "cancelled":
                virtual_now_offset_s += _sleep_respecting_test_mock(1.5 if flags.get("is_permission_error") else 2.0)

        while running:
            # 1. Resource Guard: Jika RAM < 1800MB dan slot > 0, throttle slot sekunder
            if worker_slot_id >= get_effective_concurrency():
                if warm_context:
                    close_warm_context()
                time.sleep(3.0)
                continue

            conn = get_db_connection()
            try:
                settings = get_flow_settings(conn)
            finally:
                conn.close()

            worker_enabled = settings.get("worker_enabled", "true").lower() == "true"
            if not worker_enabled:
                if warm_context:
                    close_warm_context()
                time.sleep(5.0)
                continue

            raw_socks5 = (settings.get("socks5_proxy") or "").strip()
            # Phase15 direct-staging authorization: FLOW_EGRESS_MODE=direct in
            # staging.env disables SOCKS for staging only (empty DB socks5_proxy).
            # Production keeps the SOCKS pre-flight unchanged.
            if os.environ.get("FLOW_EGRESS_MODE", "").strip().lower() == "direct" and not raw_socks5:
                socks5_proxy = ""
                egress_mode = "direct"
                proxy_health = {"healthy": True, "status": "direct"}
            else:
                socks5_proxy = raw_socks5 or DEFAULT_SOCKS5_URL
                egress_mode = resolve_egress_mode(socks5_proxy)
                # SOCKS5 Pre-Flight Check (with 5s in-memory TTL cache)
                proxy_health = get_cached_socks5_health(socks5_proxy, ttl_seconds=5.0)
                if not proxy_health["healthy"]:
                    time.sleep(3.5)
                    continue
            max_batch_size = 4
            cooldown_minutes = int(settings.get("cooldown_minutes", 15))
            target_resolution = normalize_target_resolution(settings.get("target_resolution"))

            # 2. Case A: Worker sudah memiliki browser warm yang aktif
            if warm_context and warm_account and warm_lock:
                idle_duration = time.time() - last_activity_time

                if warm_batch_count >= max_batch_size:
                    logger.info(
                        f"[WorkerSlot-{worker_slot_id}] Menutup sesi warm Akun #{warm_account['id']} "
                        f"(idle={idle_duration:.1f}s, batch={warm_batch_count}, max_batch={max_batch_size}). RAM dibebaskan."
                    )
                    close_warm_context()
                    continue

                conn = get_db_connection()
                try:
                    subsequent_job = claim_warm_subsequent_job(
                        conn,
                        warm_account["id"],
                        warm_batch_count=warm_batch_count,
                        max_batch_size=max_batch_size,
                        character_id=warm_character_id,
                        now=_effective_utc_now(),
                        respect_backoff=True,
                    )
                    other_queued = has_queued_jobs_for_other_accounts(conn, warm_account["id"], current_character_id=warm_character_id)
                finally:
                    conn.close()

                if subsequent_job:
                    job_id = str(subsequent_job["id"])
                    if warm_batch_count >= max_batch_size or not running or not warm_page:
                        conn = get_db_connection()
                        try:
                            release_unstarted_claimed_job(conn, job_id)
                        finally:
                            conn.close()
                        logger.warning(
                            f"[WorkerSlot-{worker_slot_id}] Melepas Job {job_id} kembali ke 'queued' "
                            f"sebelum eksekusi warm (batch={warm_batch_count}/{max_batch_size}, running={running})."
                        )
                        close_warm_context()
                        continue

                    # Jalankan job berikutnya dalam sesi warm
                    logger.info(
                        f"[WorkerSlot-{worker_slot_id}] Menjalankan Job {job_id} dalam sesi warm "
                        f"Akun #{warm_account['id']} (Batch: {warm_batch_count + 1}/{max_batch_size})..."
                    )
                    selectors = load_selectors()
                    selectors["target_resolution"] = target_resolution
                    live_refs = None
                    conn = get_db_connection()
                    try:
                        live_refs = refresh_live_reference_paths(conn, subsequent_job, job_id=job_id)
                        _persist_refreshed_reference_paths(conn, job_id, live_refs)
                        conn.commit()
                    except Exception as exc:
                        logger.exception(f"[{job_id}] Live anchor refresh failed: {exc}")
                        _persist_anchor_refresh_error(conn, job_id, exc)
                        conn.commit()
                        live_refs = []
                    finally:
                        conn.close()
                    attempt_t0 = time.perf_counter()
                    with track_active_processing_job(job_id):
                        try:
                            raw_image = execute_flow_generation(
                                warm_page, selectors, subsequent_job, warm_account,
                                is_warm=True, live_ref_paths=live_refs,
                            )
                            image_url, _ = _save_and_complete_job_attempt(
                                job_id, warm_account["id"], raw_image
                            )
                            _emit_job_attempt_telemetry(
                                subsequent_job,
                                egress_mode=egress_mode,
                                http_status=200,
                                provider_error_code=None,
                                provider_error_message=None,
                                duration_ms=(time.perf_counter() - attempt_t0) * 1000.0,
                            )

                            warm_batch_count += 1
                            last_activity_time = time.time()
                            logger.info(f"[WorkerSlot-{worker_slot_id}] Job {job_id} SUKSES! ({image_url})")
                            continue

                        except Exception as e:
                            _handle_attempt_exception(
                                e,
                                job=subsequent_job,
                                account_id=warm_account["id"],
                                egress_mode=egress_mode,
                                attempt_t0=attempt_t0,
                                cooldown_minutes=cooldown_minutes,
                                page=warm_page,
                                context=warm_context,
                                is_warm=True,
                                profile_lock=warm_lock,
                            )
                            continue

                # Tidak ada job langsung untuk akun ini: cek idle timeout 75s atau antrean akun lain
                if idle_duration >= 75.0 or (other_queued and idle_duration >= 4.0) or warm_batch_count >= max_batch_size:
                    logger.info(
                        f"[WorkerSlot-{worker_slot_id}] Menutup sesi warm Akun #{warm_account['id']} "
                        f"(idle={idle_duration:.1f}s, batch={warm_batch_count}, other_queued={other_queued}). RAM dibebaskan."
                    )
                    close_warm_context()
                    continue

                virtual_now_offset_s += _sleep_respecting_test_mock(1.0)
                continue

            # 3. Case B: Worker tidak memiliki browser warm (klaim job baru + akun aktif)
            conn = get_db_connection()
            try:
                job, account, profile_lock = claim_next_job_and_lock_account(
                    conn,
                    now=_effective_utc_now(),
                    respect_backoff=True,
                )
            finally:
                conn.close()

            if not job or not account or not profile_lock:
                virtual_now_offset_s += _sleep_respecting_test_mock(1.0)
                continue

            account_id = account["id"]
            job_id = str(job["id"])

            if not running:
                conn = get_db_connection()
                try:
                    release_unstarted_claimed_job(conn, job_id)
                    mark_account_status(conn, account_id, "active")
                finally:
                    conn.close()
                profile_lock.release()
                break

            profile_dir = str(
                validate_account_profile_isolation(
                    account["profile_dir"],
                    flow_env=FLOW_ENV,
                    profiles_root=PROFILES_ROOT,
                )
            )
            os.makedirs(profile_dir, exist_ok=True)

            logger.info(
                f"[WorkerSlot-{worker_slot_id}] Menyiapkan browser baru untuk Akun #{account_id} "
                f"({account['label']}) -> Job {job_id}..."
            )

            with track_active_processing_job(job_id):
                # Stagger launch minimal 4.0s
                stagger_browser_launch()

                chrome_args = [
                    "--disable-blink-features=AutomationControlled",
                    "--no-first-run",
                    "--no-default-browser-check",
                    "--window-size=1920,1080",
                    "--disable-dev-shm-usage",
                    "--no-sandbox",
                    "--disk-cache-size=52428800",
                ]
                if socks5_proxy:
                    chrome_args.append(f"--proxy-server={socks5_proxy}")

                os.environ["DISPLAY"] = WORKER_DISPLAY
                selectors = load_selectors()
                selectors["target_resolution"] = target_resolution
                context = None
                page = None
                attempt_t0 = time.perf_counter()

                try:
                    context = pw.chromium.launch_persistent_context(
                        user_data_dir=profile_dir,
                        executable_path="/usr/bin/google-chrome-stable",
                        headless=False,
                        args=chrome_args,
                        viewport={"width": 1920, "height": 1080},
                        accept_downloads=True,
                    )
                    page = context.pages[0] if context.pages else context.new_page()

                    live_refs = None
                    conn = get_db_connection()
                    try:
                        live_refs = refresh_live_reference_paths(conn, job, job_id=job_id)
                        _persist_refreshed_reference_paths(conn, job_id, live_refs)
                        conn.commit()
                    except Exception as exc:
                        logger.exception(f"[{job_id}] Live anchor refresh failed: {exc}")
                        _persist_anchor_refresh_error(conn, job_id, exc)
                        conn.commit()
                        live_refs = []
                    finally:
                        conn.close()
                    raw_image = execute_flow_generation(
                        page, selectors, job, account, is_warm=False, live_ref_paths=live_refs
                    )

                    image_url, _ = _save_and_complete_job_attempt(
                        job_id, account_id, raw_image
                    )
                    _emit_job_attempt_telemetry(
                        job,
                        egress_mode=egress_mode,
                        http_status=200,
                        provider_error_code=None,
                        provider_error_message=None,
                        duration_ms=(time.perf_counter() - attempt_t0) * 1000.0,
                    )

                    # Simpan context sebagai warm session
                    warm_context = context
                    warm_page = page
                    warm_account = account
                    warm_lock = profile_lock
                    warm_batch_count = 1
                    warm_character_id = str(job["character_id"]) if job["character_id"] else None
                    last_activity_time = time.time()
                    logger.info(
                        f"[WorkerSlot-{worker_slot_id}] Job {job_id} SUKSES! Browser tetap warm untuk job berikutnya (char={warm_character_id})."
                    )

                except Exception as e:
                    _handle_attempt_exception(
                        e,
                        job=job,
                        account_id=account_id,
                        egress_mode=egress_mode,
                        attempt_t0=attempt_t0,
                        cooldown_minutes=cooldown_minutes,
                        page=page,
                        context=context,
                        is_warm=False,
                        profile_lock=profile_lock,
                    )
                    warm_context = None
                    warm_page = None
                    warm_account = None
                    warm_lock = None
                    warm_batch_count = 0
                    warm_character_id = None

        # On shutdown
        close_warm_context()
        logger.info(f"=== Worker Slot #{worker_slot_id} berhenti ===")


def main():
    runtime_cfg = resolve_worker_runtime_config()
    validate_staging_isolation(runtime_cfg)
    _apply_runtime_config(runtime_cfg)
    if FLOW_ENV == "staging":
        _enforce_sys_path_isolation(app_root=_WORKER_APP_ROOT, flow_env=FLOW_ENV)
        origins = validate_module_import_isolation(expected_root=_WORKER_APP_ROOT, flow_env=FLOW_ENV)
        storage_paths = validate_storage_settings_isolation(flow_env=FLOW_ENV)
        logger.info(
            f"[StagingIsolation] Verified {len(origins)} backend.* module origins under {_WORKER_APP_ROOT}; "
            f"storage={storage_paths}"
        )

    logger.info(
        f"=== Flow Image Worker Pool dimulai (env={FLOW_ENV}, db={DB_PATH}, "
        f"media={MEDIA_DIR}, lock={LOCK_FILE_PATH}, display={WORKER_DISPLAY}) ==="
    )
    if FLOW_ENV == "staging" and not DB_PATH.exists():
        raise FileNotFoundError(
            f"Staging isolation error: FLOW_DB_PATH does not exist ({DB_PATH}); refusing to create empty staging DB"
        )
    MEDIA_DIR.mkdir(parents=True, exist_ok=True)
    DEBUG_DIR.mkdir(parents=True, exist_ok=True)
    LOCK_FILE_PATH.parent.mkdir(parents=True, exist_ok=True)
    PROFILE_LOCK_DIR.mkdir(parents=True, exist_ok=True)

    # Single Master Service Guarantee
    lock_file = open(LOCK_FILE_PATH, "w")
    try:
        fcntl.flock(lock_file, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        logger.error(f"Instance worker lain sedang berjalan (lock {LOCK_FILE_PATH} aktif). Keluar.")
        sys.exit(0)

    try:
        startup_conn = get_db_connection()
        try:
            if FLOW_ENV == "staging" and _table_exists(startup_conn, "flow_accounts"):
                for row in startup_conn.execute("SELECT id, profile_dir FROM flow_accounts").fetchall():
                    if row["profile_dir"]:
                        validate_account_profile_isolation(
                            row["profile_dir"],
                            flow_env=FLOW_ENV,
                            profiles_root=PROFILES_ROOT,
                        )
            ensure_worker_sqlite_schema(startup_conn)
            backfill_prompt_snapshot_alignment(startup_conn)
            recover_all_busy_accounts_on_startup(startup_conn)
            reconcile_running_render_batches(startup_conn)
        finally:
            startup_conn.close()

        num_workers = get_effective_concurrency()
        logger.info(f"[WorkerPool] Memulai {num_workers} thread worker konkuren...")

        threads: list[threading.Thread] = []
        for slot in range(num_workers):
            t = threading.Thread(target=worker_thread_loop, args=(slot,), name=f"FlowWorkerSlot-{slot}")
            t.daemon = True
            t.start()
            threads.append(t)

        while running:
            # Maintenance berkala setiap 10 detik
            time.sleep(10)
            conn = get_db_connection()
            try:
                reset_daily_counts_if_needed(conn)
                auto_recover_cooldown_accounts(conn)
                cleanup_stale_busy_accounts(conn, stale_threshold_minutes=6)
                enforce_processing_job_deadlines(conn, deadline_seconds=JOB_OVERALL_DEADLINE_SECONDS)
                requeue_stale_processing_jobs(conn, stale_threshold_minutes=STALE_PROCESSING_THRESHOLD_MINUTES)
                reconcile_running_render_batches(conn)
            finally:
                conn.close()

        for t in threads:
            t.join(timeout=10.0)

    finally:
        try:
            fcntl.flock(lock_file, fcntl.LOCK_UN)
            lock_file.close()
        except Exception:
            pass
        logger.info("=== Flow Image Worker Pool berhenti ===")


if __name__ == "__main__":
    main()
