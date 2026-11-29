import random
import sqlite3
import time
from typing import Any, Callable, TypeVar

from sqlalchemy import event
from sqlalchemy.ext.asyncio import AsyncEngine, create_async_engine

T = TypeVar("T")


def is_sqlite_locked_error(exc: BaseException) -> bool:
    """Return True if exc is a SQLite locked/busy OperationalError."""
    if not isinstance(exc, sqlite3.OperationalError):
        return False
    msg = str(exc).lower()
    return "locked" in msg or "busy" in msg


def run_sqlite_immediate_tx(
    conn: sqlite3.Connection,
    fn: Callable[[sqlite3.Connection], T],
    *,
    max_attempts: int = 8,
    base_sleep: float = 0.05,
) -> T:
    """Execute fn(conn) inside a short BEGIN IMMEDIATE transaction with retry on SQLITE_BUSY/locked.

    If the connection already has an active outer transaction, participates in it
    without issuing a nested BEGIN or premature commit.
    """
    if conn.in_transaction:
        return fn(conn)

    last_exc: Exception | None = None
    for attempt in range(max_attempts):
        try:
            conn.execute("BEGIN IMMEDIATE")
        except sqlite3.OperationalError as exc:
            if is_sqlite_locked_error(exc) and attempt < max_attempts - 1:
                last_exc = exc
                time.sleep(base_sleep * (2 ** min(attempt, 4)) + random.uniform(0.0, 0.025))
                continue
            raise

        try:
            result = fn(conn)
            if conn.in_transaction:
                conn.commit()
            return result
        except sqlite3.OperationalError as exc:
            if conn.in_transaction:
                try:
                    conn.rollback()
                except Exception:
                    pass
            if is_sqlite_locked_error(exc) and attempt < max_attempts - 1:
                last_exc = exc
                time.sleep(base_sleep * (2 ** min(attempt, 4)) + random.uniform(0.0, 0.025))
                continue
            raise
        except Exception:
            if conn.in_transaction:
                try:
                    conn.rollback()
                except Exception:
                    pass
            raise

    assert last_exc is not None
    raise last_exc


def configure_sqlite_pragmas(dbapi_connection: Any, connection_record: Any) -> None:
    """Enforce strict SQLite concurrency, foreign keys, and WAL settings on connection checkout."""
    cursor = dbapi_connection.cursor()
    cursor.execute("PRAGMA foreign_keys = ON;")
    cursor.execute("PRAGMA journal_mode = WAL;")
    cursor.execute("PRAGMA synchronous = NORMAL;")
    cursor.execute("PRAGMA busy_timeout = 15000;")
    cursor.close()


def create_database_engine(
    url: str,
    echo: bool = False,
    pool_pre_ping: bool = True,
) -> AsyncEngine:
    """Create and configure an asynchronous SQLAlchemy engine.

    Automatically attaches SQLite PRAGMA listeners if using a SQLite URL.
    """
    engine = create_async_engine(
        url,
        echo=echo,
        pool_pre_ping=pool_pre_ping,
    )

    if "sqlite" in url:
        event.listen(engine.sync_engine, "connect", configure_sqlite_pragmas)

    return engine


async def dispose_database_engine(engine: AsyncEngine) -> None:
    """Safely dispose of an asynchronous database engine and release pool connections."""
    await engine.dispose()
