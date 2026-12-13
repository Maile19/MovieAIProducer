from __future__ import annotations

import asyncio
import json
from pathlib import Path
from typing import Any, Dict, List, Optional

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncEngine
from starlette.concurrency import run_in_threadpool

from backend.app.services.ffmpeg_chainer import FFmpegChainer
from backend.app.services.provider_vault import list_configured_provider_keys
from backend.app.services.video_orchestrator import get_job_status, start_render_job
from backend.app.services.worker_pool import WorkerPoolService


class ChainOrchestrator:
    """Orchestrates SEQUENTIAL and PARALLEL_BRIDGE continuous chains using real provider adapters."""

    def __init__(self, db_engine: AsyncEngine) -> None:
        self.db_engine = db_engine
        self.pool = WorkerPoolService(db_engine)

    @staticmethod
    def _resolve_chain_provider(worker_provider: Optional[str]) -> str:
        """Resolve the adapter provider_key for a continuous segment.

        The worker pool label is not an adapter key: seeded accounts carry
        provider='google_flow' (a Flow browser-session label) and operators
        may register engine labels ('magi_2', 'seedance_2_5'). Vault keys are
        adapter keys (sand_ai / byteplus_modelark / wavespeed / kie_ai /
        fal_ai). Resolution order:

        1. The worker label itself, when it is a configured adapter key.
        2. 'auto_best' — the video orchestrator picks the cheapest
           configured adapter across engines, so a configured Magi 2 /
           Seedance 2.5 credential always wins over the label mismatch.
        3. The raw label (legacy behavior) when no vault credential exists
           at all; start_render_job then raises the honest
           ProviderNotConfigured-style error instead of 'Unknown provider'.
        """
        configured = set(list_configured_provider_keys())
        if worker_provider and worker_provider in configured:
            return worker_provider
        if configured:
            return "auto_best"
        return worker_provider or "auto_best"

    async def _render_single_segment(
        self,
        chain_id: str,
        project_id: str,
        placement: str,
        seg: Dict[str, Any],
        skip_existing: bool = True,
    ) -> Optional[str]:
        """Render a single segment via WorkerPoolService + video_orchestrator.start_render_job."""
        if skip_existing and self.pool.should_skip_segment(seg):
            return seg.get("last_frame_extracted_path")

        if not FFmpegChainer.check_disk_space(threshold_gb=5):
            raise RuntimeError("Insufficient disk space (< 5 GB free) for video rendering.")

        worker = await self.pool.acquire_next_worker("google_flow")
        if not worker:
            raise RuntimeError("No idle workers available in pool.")

        worker_id = worker["worker_id"]
        # Stored in chain_segments.provider_used for audit; the adapter
        # provider_key is resolved separately in the payload below.
        provider = worker["provider"]
        seg_id = seg["segment_id"]
        seg_idx = seg["segment_index"]

        try:
            async with self.db_engine.begin() as conn:
                await conn.execute(
                    text(
                        "UPDATE chain_segments SET status = 'RENDERING', "
                        "assigned_worker_id = :wid, provider_used = :prov, "
                        "lease_expires_at = datetime('now', '+15 minutes') "
                        "WHERE segment_id = :sid"
                    ),
                    {"wid": worker_id, "prov": provider, "sid": seg_id},
                )

            dna_refs = json.loads(seg["dna_anchor_refs"]) if seg.get("dna_anchor_refs") else []
            adapter_provider = self._resolve_chain_provider(provider)
            payload = {
                "provider_key": adapter_provider,
                "engine": provider if provider in ("magi_2", "seedance_2_5") else None,
                "prompt": seg["compiled_prompt"],
                "negative_prompt": seg["negative_prompt"],
                "duration": 10,
                "resolution": "720p",
                "fps": 24,
                "use_elevenlabs_audio": False,
                "flow_images": {
                    "start_frame": seg.get("start_frame_path"),
                    "end_frame": seg.get("end_frame_path"),
                    "custom_bg": seg.get("custom_bg_path"),
                    "dna_anchor_refs": dna_refs,
                    "worker_id": worker_id,
                    "proxy_url": worker.get("proxy_url"),
                },
            }

            scene_ref = f"{placement}_seg_{seg_idx}"
            job_resp = await run_in_threadpool(start_render_job, project_id, scene_ref, payload)
            job_id = job_resp.get("job_id")

            # Poll job status until completed or failed
            output_video: Optional[str] = None
            for _ in range(120):
                status_resp = await run_in_threadpool(get_job_status, project_id, scene_ref, job_id)
                st = str(status_resp.get("status", "")).lower()
                if st in ("completed", "done", "success"):
                    output_video = status_resp.get("video_path") or status_resp.get("output_path")
                    break
                if st in ("failed", "error"):
                    raise RuntimeError(status_resp.get("error") or "Provider render failed")
                await asyncio.sleep(5)

            if not output_video or not Path(output_video).exists():
                raise RuntimeError("Provider completed without valid output_video_path")

            frame_path = Path(output_video).with_name(f"clip_{seg_idx:02d}_last.png")
            if not FFmpegChainer.extract_last_frame(Path(output_video), frame_path):
                raise RuntimeError("Failed to extract last frame")

            qc = FFmpegChainer.validate_clip_and_frame(Path(output_video), frame_path)
            if not qc.get("passed"):
                raise RuntimeError(f"Micro-QC failed: {qc.get('reason')}")

            async with self.db_engine.begin() as conn:
                await conn.execute(
                    text(
                        "UPDATE chain_segments SET status = 'DONE', "
                        "output_video_path = :vpath, last_frame_extracted_path = :fpath, "
                        "qc_passed = 1, lease_expires_at = NULL "
                        "WHERE segment_id = :sid"
                    ),
                    {"vpath": str(output_video), "fpath": str(frame_path), "sid": seg_id},
                )
                await conn.execute(
                    text(
                        "UPDATE chain_segments SET start_frame_path = :fpath "
                        "WHERE chain_id = :cid AND segment_index = :next_idx"
                    ),
                    {"fpath": str(frame_path), "cid": chain_id, "next_idx": seg_idx + 1},
                )

            await self.pool.release_worker(worker_id, cooldown_seconds=0, increment_quota=True)
            return str(frame_path)
        except Exception as exc:
            async with self.db_engine.begin() as conn:
                await conn.execute(
                    text(
                        "UPDATE chain_segments SET status = 'PENDING', "
                        "retry_count = retry_count + 1, error_log = :err, "
                        "assigned_worker_id = NULL, lease_expires_at = NULL "
                        "WHERE segment_id = :sid"
                    ),
                    {"err": str(exc), "sid": seg_id},
                )
            await self.pool.release_worker(worker_id, cooldown_seconds=60, increment_quota=False)
            raise

    async def run_chain(self, chain_id: str, skip_existing: bool = True) -> Dict[str, Any]:
        """Execute chain in SEQUENTIAL or PARALLEL_BRIDGE mode and stitch final video."""
        await self.pool.recover_expired_leases()

        async with self.db_engine.begin() as conn:
            chain_row = (
                await conn.execute(
                    text("SELECT project_id, placement, mode, audio_track_path FROM continuous_chains WHERE chain_id = :cid"),
                    {"cid": chain_id},
                )
            ).fetchone()
            if not chain_row:
                raise ValueError(f"Chain '{chain_id}' not found.")
            project_id, placement, mode, audio_track_path = chain_row

            await conn.execute(
                text("UPDATE continuous_chains SET status = 'RUNNING', updated_at = CURRENT_TIMESTAMP WHERE chain_id = :cid"),
                {"cid": chain_id},
            )

            seg_rows = (
                await conn.execute(
                    text("SELECT * FROM chain_segments WHERE chain_id = :cid ORDER BY segment_index ASC"),
                    {"cid": chain_id},
                )
            ).mappings().all()

        segments = [dict(r) for r in seg_rows]

        try:
            if mode == "PARALLEL_BRIDGE":
                sem = asyncio.Semaphore(5)

                async def _bounded(s: Dict[str, Any]):
                    async with sem:
                        return await self._render_single_segment(chain_id, project_id, placement, s, skip_existing)

                await asyncio.gather(*[_bounded(s) for s in segments])
            else:
                prev_last_frame: Optional[str] = None
                for s in segments:
                    if prev_last_frame and not s.get("start_frame_path"):
                        s["start_frame_path"] = prev_last_frame
                    prev_last_frame = await self._render_single_segment(
                        chain_id, project_id, placement, s, skip_existing
                    )

            final_path = await self.stitch_chain(chain_id, audio_track_path)
            return {"chain_id": chain_id, "status": "DONE", "final_video_path": final_path}
        except Exception as exc:
            async with self.db_engine.begin() as conn:
                await conn.execute(
                    text("UPDATE continuous_chains SET status = 'PARTIAL', updated_at = CURRENT_TIMESTAMP WHERE chain_id = :cid"),
                    {"cid": chain_id},
                )
            raise RuntimeError(f"Chain '{chain_id}' halted: {exc}") from exc

    async def stitch_chain(self, chain_id: str, audio_track_path: Optional[str] = None) -> str:
        """Stitch all DONE segments of a chain into a normalized 24fps MP4."""
        async with self.db_engine.connect() as conn:
            rows = (
                await conn.execute(
                    text(
                        "SELECT output_video_path, status FROM chain_segments "
                        "WHERE chain_id = :cid ORDER BY segment_index ASC"
                    ),
                    {"cid": chain_id},
                )
            ).fetchall()

        if not rows or any(r[1] != "DONE" or not r[0] for r in rows):
            raise ValueError(f"Chain '{chain_id}' is not ready for stitching; not all segments are DONE.")

        clip_paths = [Path(r[0]) for r in rows]
        out_path = clip_paths[0].parent / f"chain_{chain_id}_final.mp4"
        audio_p = Path(audio_track_path) if audio_track_path else None

        ok = FFmpegChainer.stitch_chain_clips(clip_paths, out_path, audio_p)
        if not ok:
            raise RuntimeError("FFmpeg stitching failed.")

        async with self.db_engine.begin() as conn:
            await conn.execute(
                text(
                    "UPDATE continuous_chains SET status = 'DONE', final_video_path = :fpath, "
                    "updated_at = CURRENT_TIMESTAMP WHERE chain_id = :cid"
                ),
                {"fpath": str(out_path), "cid": chain_id},
            )
        return str(out_path)
