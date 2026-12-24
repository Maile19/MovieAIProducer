from __future__ import annotations

import os
from typing import Any, Dict, List, Optional

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncEngine

from backend.app.services.flow_observability import record_flow_metric


class WorkerPoolService:
    """Manages multi-account worker leases with SQLite WAL + BEGIN IMMEDIATE atomicity."""

    FALLBACK_PROVIDERS = ("magi_2", "seedance_2_5")

    def __init__(self, db_engine: AsyncEngine) -> None:
        self.db_engine = db_engine

    async def recover_expired_leases(self) -> int:
        """Reset expired RENDERING segments to PENDING (or FAILED if retries exhausted) and free workers."""
        async with self.db_engine.connect() as conn:
            await conn.execute(text("BEGIN IMMEDIATE"))
            try:
                expired_rows = (
                    await conn.execute(
                        text(
                            "SELECT segment_id, assigned_worker_id, retry_count, max_retries "
                            "FROM chain_segments "
                            "WHERE status = 'RENDERING' "
                            "AND lease_expires_at IS NOT NULL "
                            "AND lease_expires_at < CURRENT_TIMESTAMP"
                        )
                    )
                ).fetchall()

                recovered_count = 0
                worker_ids_to_free: List[str] = []

                for row in expired_rows:
                    seg_id, worker_id, retry_count, max_retries = row
                    retry_count = retry_count or 0
                    max_retries = max_retries if max_retries is not None else 2

                    if worker_id:
                        worker_ids_to_free.append(worker_id)

                    if retry_count >= max_retries:
                        await conn.execute(
                            text(
                                "UPDATE chain_segments "
                                "SET status = 'FAILED', assigned_worker_id = NULL, lease_expires_at = NULL, "
                                "error_log = COALESCE(error_log, '') || ' | Lease expired and max_retries reached' "
                                "WHERE segment_id = :seg_id"
                            ),
                            {"seg_id": seg_id},
                        )
                    else:
                        await conn.execute(
                            text(
                                "UPDATE chain_segments "
                                "SET status = 'PENDING', retry_count = :next_retry, "
                                "assigned_worker_id = NULL, lease_expires_at = NULL, "
                                "error_log = 'Lease expired; requeued automatically' "
                                "WHERE segment_id = :seg_id"
                            ),
                            {"seg_id": seg_id, "next_retry": retry_count + 1},
                        )
                    recovered_count += 1

                for w_id in set(worker_ids_to_free):
                    await conn.execute(
                        text(
                            "UPDATE worker_accounts "
                            "SET status = 'IDLE', updated_at = CURRENT_TIMESTAMP "
                            "WHERE worker_id = :w_id AND status = 'BUSY'"
                        ),
                        {"w_id": w_id},
                    )

                await conn.execute(text("COMMIT"))
                if recovered_count > 0:
                    record_flow_metric("lease_recoveries", recovered_count)
                return recovered_count
            except Exception:
                await conn.execute(text("ROLLBACK"))
                raise

    async def acquire_next_worker(
        self, preferred_provider: str = "google_flow"
    ) -> Optional[Dict[str, Any]]:
        """Atomically acquire the next available worker using Round-Robin within BEGIN IMMEDIATE.

        Provider order is label-agnostic: the preferred label first, then
        every other distinct provider present in the pool (engine labels
        such as 'magi_2'/'seedance_2_5' included), so acquiring never
        depends on a single hardcoded label matching the seeded rows.
        """
        async with self.db_engine.connect() as conn:
            await conn.execute(text("BEGIN IMMEDIATE"))
            try:
                # Distinct labels actually present, preferred first.
                label_rows = (
                    await conn.execute(
                        text("SELECT DISTINCT provider FROM worker_accounts")
                    )
                ).fetchall()
                present = [r[0] for r in label_rows if r[0]]
                providers_to_try = [preferred_provider] + [
                    p for p in present if p != preferred_provider
                ] + [
                    p for p in self.FALLBACK_PROVIDERS
                    if p != preferred_provider and p not in present
                ]

                selected = None
                for provider in providers_to_try:
                    row = (
                        await conn.execute(
                            text(
                                "SELECT worker_id, provider, proxy_url, daily_quota_used "
                                "FROM worker_accounts "
                                "WHERE provider = :provider "
                                "AND (status = 'IDLE' OR (status = 'COOLDOWN' AND cooldown_until IS NOT NULL AND cooldown_until <= CURRENT_TIMESTAMP)) "
                                "ORDER BY last_used_at ASC NULLS FIRST "
                                "LIMIT 1"
                            ),
                            {"provider": provider},
                        )
                    ).fetchone()
                    if row is not None:
                        selected = row
                        break

                if selected is None:
                    await conn.execute(text("ROLLBACK"))
                    return None

                worker_id, provider, proxy_url, daily_quota_used = selected
                await conn.execute(
                    text(
                        "UPDATE worker_accounts "
                        "SET status = 'BUSY', cooldown_until = NULL, "
                        "last_used_at = CURRENT_TIMESTAMP, updated_at = CURRENT_TIMESTAMP "
                        "WHERE worker_id = :worker_id"
                    ),
                    {"worker_id": worker_id},
                )
                await conn.execute(text("COMMIT"))
                return {
                    "worker_id": worker_id,
                    "provider": provider,
                    "proxy_url": proxy_url,
                    "daily_quota_used": daily_quota_used or 0,
                }
            except Exception:
                await conn.execute(text("ROLLBACK"))
                raise

    async def release_worker(
        self,
        worker_id: str,
        cooldown_seconds: int = 0,
        increment_quota: bool = True,
    ) -> None:
        """Release a worker back to IDLE or COOLDOWN and optionally increment daily_quota_used."""
        async with self.db_engine.connect() as conn:
            await conn.execute(text("BEGIN IMMEDIATE"))
            try:
                quota_clause = (
                    "daily_quota_used = daily_quota_used + 1, "
                    if increment_quota
                    else ""
                )
                if cooldown_seconds > 0:
                    await conn.execute(
                        text(
                            f"UPDATE worker_accounts "
                            f"SET status = 'COOLDOWN', {quota_clause}"
                            f"cooldown_until = datetime('now', :offset), "
                            f"updated_at = CURRENT_TIMESTAMP "
                            f"WHERE worker_id = :worker_id"
                        ),
                        {
                            "worker_id": worker_id,
                            "offset": f"+{int(cooldown_seconds)} seconds",
                        },
                    )
                else:
                    await conn.execute(
                        text(
                            f"UPDATE worker_accounts "
                            f"SET status = 'IDLE', {quota_clause}"
                            f"cooldown_until = NULL, "
                            f"updated_at = CURRENT_TIMESTAMP "
                            f"WHERE worker_id = :worker_id"
                        ),
                        {"worker_id": worker_id},
                    )
                await conn.execute(text("COMMIT"))
            except Exception:
                await conn.execute(text("ROLLBACK"))
                raise

    @staticmethod
    def should_skip_segment(segment: Dict[str, Any]) -> bool:
        """Return True only if segment is DONE and output_video_path exists on disk with size > 50 KB."""
        if segment.get("status") != "DONE":
            return False
        video_path = segment.get("output_video_path")
        if not video_path or not os.path.isfile(video_path):
            return False
        return os.path.getsize(video_path) > 50 * 1024
