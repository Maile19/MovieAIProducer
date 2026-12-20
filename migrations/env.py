import asyncio
import os
from logging.config import fileConfig

from alembic import context
from sqlalchemy import pool
from sqlalchemy.engine import Connection
from sqlalchemy.ext.asyncio import async_engine_from_config

from backend.app.core.config import get_settings
from backend.app.infrastructure.database.base import Base
# Import all models to ensure they are registered on Base.metadata
import backend.app.infrastructure.database.models  # noqa: F401

config = context.config

if config.config_file_name is not None:
    # disable_existing_loggers=False: alembic.ini only configures
    # root/sqlalchemy/alembic loggers; the default True would disabled=True
    # every application logger (backend.*, polya.*) for the whole process.
    fileConfig(config.config_file_name, disable_existing_loggers=False)

target_metadata = Base.metadata

settings = get_settings()
# Explicit target overrides must win over alembic.ini for safe copied-DB tests.
# Precedence: `-x db_url=...` > DATABASE_URL > configured URL > app settings.
x_args = context.get_x_argument(as_dictionary=True)
explicit_url = x_args.get("db_url") or os.getenv("DATABASE_URL")
current_url = config.get_main_option("sqlalchemy.url")
if explicit_url:
    config.set_main_option("sqlalchemy.url", explicit_url)
elif not current_url or "driver://user:pass" in current_url:
    config.set_main_option("sqlalchemy.url", settings.async_database_url)
# Convert SQLite URLs to the async driver required by async_engine_from_config.
resolved_url = config.get_main_option("sqlalchemy.url")
if resolved_url.startswith("sqlite:///") and not resolved_url.startswith("sqlite+aiosqlite:///"):
    config.set_main_option("sqlalchemy.url", resolved_url.replace("sqlite:///", "sqlite+aiosqlite:///", 1))


def _migration_database_url() -> str:
    """Expose the resolved target URL for offline migrations and diagnostics."""
    return config.get_main_option("sqlalchemy.url")



def run_migrations_offline() -> None:
    """Run migrations in 'offline' mode."""
    url = config.get_main_option("sqlalchemy.url")
    context.configure(
        url=url,
        target_metadata=target_metadata,
        literal_binds=True,
        dialect_opts={"paramstyle": "named"},
        render_as_batch=True,
    )

    with context.begin_transaction():
        context.run_migrations()


def do_run_migrations(connection: Connection) -> None:
    # Enable foreign keys on SQLite sync connection
    if connection.dialect.name == "sqlite":
        connection.exec_driver_sql("PRAGMA foreign_keys = ON;")
        connection.exec_driver_sql("PRAGMA journal_mode = WAL;")

    context.configure(
        connection=connection,
        target_metadata=target_metadata,
        render_as_batch=True,
    )

    with context.begin_transaction():
        context.run_migrations()


async def run_async_migrations() -> None:
    """Run migrations in 'online' mode with async engine."""
    connectable = async_engine_from_config(
        config.get_section(config.config_ini_section, {}),
        prefix="sqlalchemy.",
        poolclass=pool.NullPool,
    )

    async with connectable.connect() as connection:
        await connection.run_sync(do_run_migrations)
        await connection.commit()

    await connectable.dispose()


def run_migrations_online() -> None:
    """Run migrations in 'online' mode."""
    asyncio.run(run_async_migrations())


if context.is_offline_mode():
    run_migrations_offline()
else:
    run_migrations_online()
