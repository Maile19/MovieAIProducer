from contextlib import asynccontextmanager
from datetime import datetime, timezone
from pathlib import Path
import os
import sqlite3

import structlog
from fastapi import FastAPI, HTTPException, Request
from fastapi.responses import FileResponse, JSONResponse
from sqlalchemy import inspect as sa_inspect
from sqlalchemy import text
from starlette.middleware.trustedhost import TrustedHostMiddleware

from backend.app.api.deps import delete_session_cookie
from backend.app.domain.common.exceptions import DomainException
from backend.app.api.flow import router as flow_router
from backend.app.api.health import router as health_router
from backend.app.api.v1 import v1_router
from backend.app.core.config import get_settings
from backend.app.core.logging import configure_logging
from backend.app.core.middleware import RequestIDMiddleware
from backend.app.infrastructure.database import (
    create_database_engine,
    create_session_factory,
    dispose_database_engine,
)
from backend.app.infrastructure.database.base import Base
from backend.app.services.isolated_training_store import IsolatedTrainingStore
import backend.app.infrastructure.database.models  # noqa: F401  (register ORM metadata)


def _get_flow_media_dir() -> Path:
    raw = (os.environ.get("FLOW_MEDIA_DIR") or "/var/www/producer-media/images").strip()
    return Path(raw)


def _get_flow_profiles_root() -> Path:
    flow_env = (os.environ.get("FLOW_ENV") or os.environ.get("APP_ENV") or "production").strip().lower()
    raw = (os.environ.get("FLOW_PROFILES_ROOT") or "").strip()
    if flow_env == "staging":
        if not raw:
            raise RuntimeError("Staging isolation error: FLOW_PROFILES_ROOT must be explicitly set in staging")
        resolved = Path(raw).expanduser().resolve()
        prod_root = Path("/opt/flow-profiles").resolve()
        if resolved == prod_root or resolved.is_relative_to(prod_root) or prod_root.is_relative_to(resolved):
            raise RuntimeError(
                f"Staging isolation error: FLOW_PROFILES_ROOT ({resolved}) overlaps production profiles ({prod_root})"
            )
        return resolved
    return Path(raw or "/opt/flow-profiles").expanduser()


FLOW_MEDIA_DIR = _get_flow_media_dir()


def _has_google_flow_auth_cookies(profile_dir: Path) -> bool:
    """Return True if Chrome profile has Google authentication cookies (read-only check)."""
    cookies_path = profile_dir / "Default" / "Cookies"
    if not cookies_path.exists() or cookies_path.stat().st_size == 0:
        return False
    try:
        conn = sqlite3.connect(f"file:{cookies_path}?mode=ro", uri=True, timeout=1.0)
        try:
            row = conn.execute(
                "SELECT COUNT(*) FROM cookies "
                "WHERE host_key LIKE '%google%' "
                "AND name IN ('SID', 'SSID', 'HSID', 'SAPISID', '__Secure-1PSID')"
            ).fetchone()
            return bool(row and row[0] > 0)
        finally:
            conn.close()
    except Exception:
        return False


def _seed_flow_pool_if_empty(connection) -> None:
    """Idempotently seed Google Flow 12-account registry & default worker settings without touching existing rows."""
    inspector = sa_inspect(connection)
    tables = set(inspector.get_table_names())
    if "flow_accounts" in tables:
        existing_ids = {
            row[0]
            for row in connection.execute(text("SELECT id FROM flow_accounts")).fetchall()
        }
        now_dt = datetime.now(timezone.utc)
        today_str = now_dt.strftime("%Y-%m-%d")
        profiles_root = _get_flow_profiles_root()
        has_profiles_root = profiles_root.exists() and profiles_root.is_dir()
        for acc_id in range(1, 13):
            if acc_id in existing_ids:
                continue
            profile_dir = str(profiles_root / f"akun_{acc_id}")
            if has_profiles_root:
                is_logged_in = _has_google_flow_auth_cookies(Path(profile_dir))
                acc_status = "active" if is_logged_in else "need_relogin"
                last_err = (
                    None
                    if acc_status == "active"
                    else f"Profil belum login Google Flow. Jalankan ./scripts/login_flow_profile.sh {acc_id} untuk login."
                )
            else:
                acc_status = "active"
                last_err = None
            connection.execute(
                text(
                    "INSERT INTO flow_accounts "
                    "(id, label, profile_dir, status, daily_count, last_reset_date, total_count, consecutive_failures, last_error, updated_at) "
                    "VALUES (:id, :label, :profile_dir, :status, 0, :last_reset_date, 0, 0, :last_error, :updated_at)"
                ),
                {
                    "id": acc_id,
                    "label": f"Akun Pro {acc_id}",
                    "profile_dir": profile_dir,
                    "status": acc_status,
                    "last_reset_date": today_str,
                    "last_error": last_err,
                    "updated_at": now_dt,
                },
            )

    if "flow_settings" in tables:
        defaults = {
            "socks5_proxy": "socks5://127.0.0.1:10808",
            "batch_size_per_account": "4",
            "min_delay_sec": "5",
            "max_delay_sec": "12",
            "cooldown_minutes": "15",
            "worker_enabled": "true",
        }
        for k, v in defaults.items():
            connection.execute(
                text("INSERT OR IGNORE INTO flow_settings (key, value) VALUES (:k, :v)"),
                {"k": k, "v": v},
            )


def _ensure_sqlite_schema_sync(connection) -> None:
    """Create missing tables and idempotently add late-added columns on existing SQLite DBs.

    This guard is strictly additive: it never drops or truncates tables/data. It protects
    older production databases from ORM failures when a new mapped column (e.g.
    ``CharacterModel.sheet_overrides``) was added without a prior migration.
    """
    Base.metadata.create_all(connection)
    
    # Enable WAL mode for high concurrency
    connection.execute(text("PRAGMA journal_mode=WAL;"))
    connection.execute(text("PRAGMA busy_timeout=5000;"))
    connection.execute(text("PRAGMA foreign_keys=ON;"))

    # Phase 1: Worker Pool Tables
    connection.execute(text("""
        CREATE TABLE IF NOT EXISTS worker_accounts (
            worker_id TEXT PRIMARY KEY,
            provider TEXT NOT NULL,
            proxy_url TEXT,
            status TEXT DEFAULT 'IDLE',
            cooldown_until TIMESTAMP,
            daily_quota_used INTEGER DEFAULT 0,
            last_used_at TIMESTAMP,
            updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
        );
    """))

    connection.execute(text("""
        CREATE TABLE IF NOT EXISTS continuous_chains (
            chain_id TEXT PRIMARY KEY,
            project_id TEXT NOT NULL,
            placement TEXT DEFAULT 'PRE_SCENE_1',
            mode TEXT DEFAULT 'SEQUENTIAL',
            total_segments INTEGER NOT NULL,
            audio_track_path TEXT,
            final_video_path TEXT,
            status TEXT DEFAULT 'PENDING',
            prompt_strategy TEXT DEFAULT 'SEAMLESS_TEMPLATE',
            created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
            updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
        );
    """))

    connection.execute(text("""
        CREATE TABLE IF NOT EXISTS chain_segments (
            segment_id TEXT PRIMARY KEY,
            chain_id TEXT NOT NULL,
            segment_index INTEGER NOT NULL,
            assigned_worker_id TEXT,
            provider_used TEXT,
            compiled_prompt TEXT NOT NULL,
            negative_prompt TEXT NOT NULL,
            start_frame_path TEXT,
            end_frame_path TEXT,
            custom_bg_path TEXT,
            dna_anchor_refs TEXT,
            audio_start_sec REAL DEFAULT 0.0,
            audio_end_sec REAL DEFAULT 10.0,
            output_video_path TEXT,
            last_frame_extracted_path TEXT,
            trim_start_frames INTEGER DEFAULT 2,
            qc_passed INTEGER DEFAULT 0,
            retry_count INTEGER DEFAULT 0,
            max_retries INTEGER DEFAULT 2,
            lease_expires_at TIMESTAMP,
            status TEXT DEFAULT 'PENDING',
            error_log TEXT,
            FOREIGN KEY(chain_id) REFERENCES continuous_chains(chain_id)
        );
    """))

    # Seed initial 5 workers
    connection.execute(text("""
        INSERT OR IGNORE INTO worker_accounts (worker_id, provider, status)
        VALUES 
            ('flow_acc_01', 'google_flow', 'IDLE'),
            ('flow_acc_02', 'google_flow', 'IDLE'),
            ('flow_acc_03', 'google_flow', 'IDLE'),
            ('flow_acc_04', 'google_flow', 'IDLE'),
            ('flow_acc_05', 'google_flow', 'IDLE');
    """))

    inspector = sa_inspect(connection)
    tables = set(inspector.get_table_names())
    
    if "continuous_chains" in tables:
        columns = {col["name"] for col in inspector.get_columns("continuous_chains")}
        if "prompt_strategy" not in columns:
            connection.execute(text("ALTER TABLE continuous_chains ADD COLUMN prompt_strategy TEXT DEFAULT 'SEAMLESS_TEMPLATE'"))

    if "characters" in tables:
        columns = {col["name"] for col in inspector.get_columns("characters")}
        if "sheet_overrides" not in columns:
            connection.execute(
                text(
                    "ALTER TABLE characters "
                    "ADD COLUMN sheet_overrides JSON NOT NULL DEFAULT '{}'"
                )
            )
        if "imported_from_bank_id" not in columns:
            connection.execute(
                text(
                    "ALTER TABLE characters "
                    "ADD COLUMN imported_from_bank_id CHAR(36)"
                )
            )

    if "projects" in tables:
        project_columns = {col["name"] for col in inspector.get_columns("projects")}
        if "special_genre_slug" not in project_columns:
            connection.execute(
                text(
                    "ALTER TABLE projects "
                    "ADD COLUMN special_genre_slug VARCHAR(32)"
                )
            )
        if "visual_style_mode" not in project_columns:
            connection.execute(
                text(
                    "ALTER TABLE projects "
                    "ADD COLUMN visual_style_mode VARCHAR(32) NOT NULL DEFAULT 'hollywood_style'"
                )
            )

    if "flow_image_jobs" in tables:
        flow_job_cols = {col["name"] for col in inspector.get_columns("flow_image_jobs")}
        if "failed_account_ids" not in flow_job_cols:
            connection.execute(
                text(
                    "ALTER TABLE flow_image_jobs "
                    "ADD COLUMN failed_account_ids JSON NOT NULL DEFAULT '[]'"
                )
            )
        if "batch_id" not in flow_job_cols:
            connection.execute(
                text(
                    "ALTER TABLE flow_image_jobs "
                    "ADD COLUMN batch_id CHAR(36)"
                )
            )
            connection.execute(
                text(
                    "CREATE INDEX IF NOT EXISTS ix_flow_image_jobs_batch_id "
                    "ON flow_image_jobs (batch_id)"
                )
            )
        if "ignore_existing_preview" not in flow_job_cols:
            connection.execute(
                text(
                    "ALTER TABLE flow_image_jobs "
                    "ADD COLUMN ignore_existing_preview BOOLEAN NOT NULL DEFAULT 0"
                )
            )
        if "delete_old_file" not in flow_job_cols:
            connection.execute(
                text(
                    "ALTER TABLE flow_image_jobs "
                    "ADD COLUMN delete_old_file BOOLEAN NOT NULL DEFAULT 0"
                )
            )
        if "depends_on_job_id" not in flow_job_cols:
            connection.execute(
                text(
                    "ALTER TABLE flow_image_jobs "
                    "ADD COLUMN depends_on_job_id CHAR(36)"
                )
            )
            connection.execute(
                text(
                    "CREATE INDEX IF NOT EXISTS ix_flow_image_jobs_depends_on_job_id "
                    "ON flow_image_jobs (depends_on_job_id)"
                )
            )
        if "next_retry_at" not in flow_job_cols:
            connection.execute(
                text(
                    "ALTER TABLE flow_image_jobs "
                    "ADD COLUMN next_retry_at DATETIME"
                )
            )
        if "deadline_at" not in flow_job_cols:
            connection.execute(
                text(
                    "ALTER TABLE flow_image_jobs "
                    "ADD COLUMN deadline_at DATETIME"
                )
            )
        if "artifact_checksum" not in flow_job_cols:
            connection.execute(
                text(
                    "ALTER TABLE flow_image_jobs "
                    "ADD COLUMN artifact_checksum VARCHAR(64)"
                )
            )
        if "runtime_anchor_status_json" not in flow_job_cols:
            connection.execute(
                text(
                    "ALTER TABLE flow_image_jobs "
                    "ADD COLUMN runtime_anchor_status_json JSON"
                )
            )

    if "scene_render_batches" in tables:
        batch_cols = {col["name"] for col in inspector.get_columns("scene_render_batches")}
        if "failed_shots" not in batch_cols:
            connection.execute(
                text(
                    "ALTER TABLE scene_render_batches "
                    "ADD COLUMN failed_shots INTEGER NOT NULL DEFAULT 0"
                )
            )

    # MPB revision lifecycle (ADR-0004 / CDA-0003): additive + backfill only,
    # never drops or rewrites existing version rows / snapshots.
    if "master_production_bibles" in tables:
        mpb_cols = {col["name"] for col in inspector.get_columns("master_production_bibles")}
        if "revision_status" not in mpb_cols:
            connection.execute(
                text(
                    "ALTER TABLE master_production_bibles "
                    "ADD COLUMN revision_status VARCHAR(32) NOT NULL DEFAULT 'draft'"
                )
            )
        if "supersedes_version" not in mpb_cols:
            connection.execute(
                text(
                    "ALTER TABLE master_production_bibles "
                    "ADD COLUMN supersedes_version INTEGER"
                )
            )
        connection.execute(
            text(
                "UPDATE master_production_bibles "
                "SET revision_status = CASE "
                "WHEN revision_status IS NULL OR revision_status = '' "
                "THEN (CASE WHEN is_locked = 1 THEN 'approved' ELSE 'draft' END) "
                "ELSE revision_status END"
            )
        )

    _seed_flow_pool_if_empty(connection)
    if "production_presets" in inspector.get_table_names():
        from backend.app.infrastructure.database.blueprint_preset_seeder import seed_master_blueprint_presets_sync
        seed_master_blueprint_presets_sync(connection)
    if "screenwriter_blueprints" in inspector.get_table_names():
        from backend.app.infrastructure.database.blueprint_preset_seeder import seed_screenwriter_blueprints_sync
        seed_screenwriter_blueprints_sync(connection)


def create_app() -> FastAPI:
    settings = get_settings()
    configure_logging(settings.log_level)

    logger = structlog.get_logger(__name__)

    @asynccontextmanager
    async def lifespan(app: FastAPI):
        if "sqlite" in settings.async_database_url:
            settings.database_path.parent.mkdir(
                parents=True,
                exist_ok=True,
            )
        settings.asset_storage_path.mkdir(
            parents=True,
            exist_ok=True,
        )
        settings.preview_storage_path.mkdir(
            parents=True,
            exist_ok=True,
        )

        db_engine = create_database_engine(settings.async_database_url)
        app.state.db_engine = db_engine
        app.state.session_factory = create_session_factory(db_engine)

        # Bootstrap and verify database connectivity using active engine
        async with db_engine.connect() as connection:
            await connection.execute(text("SELECT 1"))

        # Additive schema guard for existing SQLite databases (never wipes data).
        if "sqlite" in settings.async_database_url:
            async with db_engine.begin() as connection:
                await connection.run_sync(_ensure_sqlite_schema_sync)
        
        # Reap stuck workers
        IsolatedTrainingStore().reap_stuck_workers()

        logger.info(
            "application_started",
            service=settings.service_name,
            environment=settings.app_env,
        )

        yield

        await dispose_database_engine(db_engine)
        logger.info("application_stopped")

    app = FastAPI(
        title=settings.app_name,
        version="0.1.0",
        debug=settings.debug,
        lifespan=lifespan,
    )

    app.state.settings = settings

    app.add_middleware(
        TrustedHostMiddleware,
        allowed_hosts=settings.allowed_host_list,
    )

    app.add_middleware(RequestIDMiddleware)

    @app.exception_handler(HTTPException)
    async def http_exception_handler(
        request: Request,
        exc: HTTPException,
    ):
        request_id = getattr(request.state, "request_id", None)
        headers = dict(exc.headers or {})
        if request_id:
            headers["X-Request-ID"] = request_id

        if isinstance(exc.detail, dict):
            error_code = (
                exc.detail.get("error_code")
                or exc.detail.get("code")
                or ("unauthorized" if exc.status_code == 401 else "http_error")
            )
            raw_msg = exc.detail.get("message") or exc.detail.get("detail")
            if isinstance(raw_msg, str):
                message = raw_msg
            elif isinstance(raw_msg, dict):
                message = raw_msg.get("message") or raw_msg.get("detail") or str(raw_msg)
            elif raw_msg is not None:
                message = str(raw_msg)
            else:
                message = str(exc.detail)

            error_payload = {
                "code": error_code,
                "message": message,
                "request_id": request_id,
            }
            for k, v in exc.detail.items():
                if k not in ("message", "code"):
                    error_payload[k] = v
        else:
            error_payload = {
                "code": "unauthorized" if exc.status_code == 401 else "http_error",
                "message": str(exc.detail) if exc.detail is not None else "An error occurred",
                "request_id": request_id,
            }

        response = JSONResponse(
            status_code=exc.status_code,
            content={"error": error_payload},
            headers=headers,
        )

        # Anti-loop guarantee: automatically clear session cookie on any 401 response
        if exc.status_code == 401:
            delete_session_cookie(response, settings)

        return response

    @app.exception_handler(DomainException)
    async def domain_exception_handler(
        request: Request,
        exc: DomainException,
    ):
        """Map domain failures to CDA-0005 HTTP statuses.

        Domain rejections are expected business outcomes (4xx), not crashes.
        Provider failures become 502 so callers can retry elsewhere.
        """
        status_map = {
            "authn": 401,
            "authz": 403,
            "resource": 404,
            "conflict": 409,
            "provider": 502,
            "tech_infra": 503,
            "validation": 422,
            "business_rule": 422,
            "quality_production": 422,
            "internal_app": 500,
        }
        status_code = status_map.get(exc.category, 422)
        request_id = getattr(request.state, "request_id", None)
        headers = {"X-Request-ID": request_id} if request_id else {}
        content = {
            "error": {
                "code": exc.code,
                "message": exc.message,
                "request_id": request_id,
                "category": exc.category,
                "details": exc.details,
            }
        }
        response = JSONResponse(
            status_code=status_code, content=content, headers=headers
        )
        if status_code == 401:
            delete_session_cookie(response, settings)
        return response

    @app.exception_handler(Exception)
    async def unexpected_exception(
        request: Request,
        exc: Exception,
    ):
        request_id = getattr(request.state, "request_id", None)

        logger.error(
            "unhandled_exception",
            exception_type=type(exc).__name__,
            path=request.url.path,
            request_id=request_id,
        )

        headers = {}
        if request_id:
            headers["X-Request-ID"] = request_id

        return JSONResponse(
            status_code=500,
            content={
                "error": {
                    "code": "internal_server_error",
                    "message": "An unexpected error occurred.",
                }
            },
            headers=headers,
        )

    app.include_router(health_router)
    app.include_router(v1_router)
    app.include_router(flow_router)

    @app.get("/media/images/{filename}")
    async def serve_flow_media_image(filename: str):
        """Serve Google Flow worker output images by bare filename only."""
        safe_name = Path(filename).name
        if not safe_name or safe_name in (".", "..") or safe_name != filename:
            raise HTTPException(status_code=404, detail="Media file not found.")
        env_media_dir = (os.environ.get("FLOW_MEDIA_DIR") or "").strip()
        media_root = Path(env_media_dir).resolve() if env_media_dir else FLOW_MEDIA_DIR.resolve()
        target = (media_root / safe_name).resolve()
        if target.parent != media_root or not target.is_file():
            raise HTTPException(status_code=404, detail="Media file not found.")
        return FileResponse(target)

    return app

app = create_app()
