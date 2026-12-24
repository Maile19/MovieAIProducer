from __future__ import annotations

import asyncio
import json
import sqlite3
import uuid
from pathlib import Path
import re

from types import SimpleNamespace

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import text
from sqlalchemy.ext.asyncio import create_async_engine

from backend.app.api.deps import get_current_user
from backend.app.main import _ensure_sqlite_schema_sync, create_app
from backend.app.services.worker_pool import WorkerPoolService
from backend.app.core.config import get_settings

def test_wal_migration_and_seed(tmp_path: Path):
    async def _run():
        db_file = tmp_path / "test_movieai.db"
        engine = create_async_engine(f"sqlite+aiosqlite:///{db_file}", future=True)
        async with engine.begin() as conn:
            await conn.run_sync(_ensure_sqlite_schema_sync)
        try:
            async with engine.connect() as conn:
                mode = (await conn.execute(text("PRAGMA journal_mode"))).scalar()
                assert mode.lower() == "wal"
                workers = (await conn.execute(text("SELECT worker_id, provider, status FROM worker_accounts ORDER BY worker_id"))).fetchall()
                assert len(workers) == 5
                assert all(w[1] == "google_flow" and w[2] == "IDLE" for w in workers)
        finally:
            await engine.dispose()
    asyncio.run(_run())

def test_parallel_atomic_lease_acquisition(tmp_path: Path):
    async def _run():
        db_file = tmp_path / "test_parallel.db"
        engine = create_async_engine(f"sqlite+aiosqlite:///{db_file}", future=True)
        async with engine.begin() as conn:
            await conn.run_sync(_ensure_sqlite_schema_sync)
        try:
            pool = WorkerPoolService(engine)
            results = await asyncio.gather(*[pool.acquire_next_worker("google_flow") for _ in range(5)])
            acquired_ids = [r["worker_id"] for r in results if r is not None]
            assert len(acquired_ids) == 5
        finally:
            await engine.dispose()
    asyncio.run(_run())

def test_recover_expired_leases(tmp_path: Path):
    async def _run():
        db_file = tmp_path / "test_recover.db"
        engine = create_async_engine(f"sqlite+aiosqlite:///{db_file}", future=True)
        async with engine.begin() as conn:
            await conn.run_sync(_ensure_sqlite_schema_sync)
        try:
            pool = WorkerPoolService(engine)
            worker = await pool.acquire_next_worker("google_flow")
            assert worker is not None
            w_id = worker["worker_id"]
            chain_id = str(uuid.uuid4())
            seg_id = str(uuid.uuid4())
            async with engine.begin() as conn:
                await conn.execute(text("INSERT INTO continuous_chains (chain_id, project_id, total_segments) VALUES (:cid, 'proj_test', 1)"), {"cid": chain_id})
                await conn.execute(text("INSERT INTO chain_segments (segment_id, chain_id, segment_index, assigned_worker_id, compiled_prompt, negative_prompt, status, retry_count, max_retries, lease_expires_at) VALUES (:sid, :cid, 1, :wid, 'p', 'n', 'RENDERING', 0, 2, datetime('now', '-10 minutes'))"), {"sid": seg_id, "cid": chain_id, "wid": w_id})
            recovered = await pool.recover_expired_leases()
            assert recovered == 1
        finally:
            await engine.dispose()
    asyncio.run(_run())

def test_should_skip_segment(tmp_path: Path):
    valid_file = tmp_path / "valid.mp4"
    valid_file.write_bytes(b"0" * (51 * 1024))
    assert WorkerPoolService.should_skip_segment({"status": "DONE", "output_video_path": str(valid_file)}) is True

def _authed_flow_app():
    app = create_app()
    app.dependency_overrides[get_current_user] = lambda: SimpleNamespace(
        id=uuid.UUID("00000000-0000-0000-0000-000000000001"),
        role="SUPERADMIN",
        is_active=True,
    )
    return app


def test_compile_endpoint_and_workers_smoke(tmp_path: Path, monkeypatch):
    db_file = tmp_path / "smoke_movieai.db"
    monkeypatch.setenv("DATABASE_PATH", str(db_file))
    monkeypatch.setenv("APP_ENV", "test")
    get_settings.cache_clear()
    app = _authed_flow_app()
    with TestClient(app) as client:
        w_resp = client.get("/api/v1/workers")
        assert w_resp.status_code == 200
        proj_id = str(uuid.uuid4())
        conn = sqlite3.connect(db_file)
        conn.execute("INSERT INTO projects (id, title, slug, status, aspect_ratio, target_style_code, operational_stage, settings, created_at, updated_at, visual_style_mode) VALUES (?, 'Obsidian Dawn', 'obsidian-dawn', 'active', '16:9', 'CINE_NOIR', 3, '{}', CURRENT_TIMESTAMP, CURRENT_TIMESTAMP, 'hollywood_style')", (proj_id,))
        conn.execute("INSERT INTO characters (id, project_id, name, role, base_prompt, closeup_image_url, dna_seed, sheet_metadata, sheet_overrides, created_at) VALUES (?, ?, 'Aria Vance', 'Lead', 'detective', '/assets/dna/aria_closeup.png', 424242, '{}', '{}', CURRENT_TIMESTAMP)", (str(uuid.uuid4()), proj_id))
        conn.commit()
        conn.close()
        
        resp = client.post("/api/v1/chains/compile", json={"project_id": proj_id, "total_segments": 2})
        assert resp.status_code == 200
        data = resp.json()
        assert len(data["segments"]) == 2
        for seg in data["segments"]:
            assert len(seg["compiled_prompt"]) > 50

def test_compile_seamless_template_strategy(tmp_path: Path, monkeypatch):
    db_file = tmp_path / "test_seamless.db"
    monkeypatch.setenv("DATABASE_URL", f"sqlite+aiosqlite:///{db_file}")
    app = _authed_flow_app()
    with TestClient(app) as client:
        proj_id = str(uuid.uuid4())
        async def _seed():
            async with app.state.db_engine.begin() as conn:
                await conn.execute(text("INSERT INTO projects (id, title, target_style_code, visual_style_mode, slug, status, aspect_ratio, operational_stage, settings, created_at, updated_at) VALUES (:id, 'Test Proj', 'cinematic', 'hollywood_style', :slug, 'active', '16:9', 'development', '{}', CURRENT_TIMESTAMP, CURRENT_TIMESTAMP)"), {"id": proj_id, "slug": f"test-proj-{proj_id[:8]}"})
                await conn.execute(text("INSERT INTO characters (id, project_id, name, role, base_prompt, dna_seed, sheet_metadata, sheet_overrides, created_at) VALUES (:cid, :pid, 'Hero', 'protagonist', 'tall man', 123, '{}', '{}', CURRENT_TIMESTAMP)"), {"cid": str(uuid.uuid4()), "pid": proj_id})
        asyncio.run(_seed())
        resp = client.post("/api/v1/chains/compile", json={"project_id": proj_id, "total_segments": 2, "prompt_strategy": "SEAMLESS_TEMPLATE"})
        assert resp.status_code == 200
        data = resp.json()
        assert data["prompt_strategy"] == "SEAMLESS_TEMPLATE"

def test_compile_isolated_training_db_strategy(tmp_path: Path, monkeypatch):
    db_file = tmp_path / "test_isolated.db"
    monkeypatch.setenv("DATABASE_URL", f"sqlite+aiosqlite:///{db_file}")
    app = _authed_flow_app()
    with TestClient(app) as client:
        proj_id = str(uuid.uuid4())
        async def _seed():
            async with app.state.db_engine.begin() as conn:
                await conn.execute(text("INSERT INTO projects (id, title, target_style_code, visual_style_mode, slug, status, aspect_ratio, operational_stage, settings, created_at, updated_at) VALUES (:id, 'Test Proj', 'cinematic', 'hollywood_style', :slug, 'active', '16:9', 'development', '{}', CURRENT_TIMESTAMP, CURRENT_TIMESTAMP)"), {"id": proj_id, "slug": f"test-proj-{proj_id[:8]}"})
                await conn.execute(text("INSERT INTO characters (id, project_id, name, role, base_prompt, dna_seed, sheet_metadata, sheet_overrides, created_at) VALUES (:cid, :pid, 'Hero', 'protagonist', 'tall man', 123, '{}', '{}', CURRENT_TIMESTAMP)"), {"cid": str(uuid.uuid4()), "pid": proj_id})
        asyncio.run(_seed())
        resp = client.post("/api/v1/chains/compile", json={"project_id": proj_id, "total_segments": 2, "prompt_strategy": "ISOLATED_TRAINING_DB"})
        assert resp.status_code == 200
        data = resp.json()
        assert data["prompt_strategy"] == "ISOLATED_TRAINING_DB"

def test_strategy_status_endpoint(tmp_path: Path, monkeypatch):
    db_file = tmp_path / "test_status.db"
    monkeypatch.setenv("DATABASE_URL", f"sqlite+aiosqlite:///{db_file}")
    app = _authed_flow_app()
    with TestClient(app) as client:
        resp = client.get("/api/v1/chains/strategy-status")
        assert resp.status_code == 200
        data = resp.json()
        assert "SEAMLESS_TEMPLATE" in data
        assert "ISOLATED_TRAINING_DB" in data
        assert data["SEAMLESS_TEMPLATE"]["ready"] is True

def test_compiled_prompt_sanitization(tmp_path: Path, monkeypatch):
    db_file = tmp_path / "test_sanitization.db"
    monkeypatch.setenv("DATABASE_URL", f"sqlite+aiosqlite:///{db_file}")
    app = _authed_flow_app()
    with TestClient(app) as client:
        proj_id = str(uuid.uuid4())
        async def _seed():
            async with app.state.db_engine.begin() as conn:
                await conn.execute(text("INSERT INTO projects (id, title, target_style_code, visual_style_mode, slug, status, aspect_ratio, operational_stage, settings, created_at, updated_at) VALUES (:id, 'Test Proj', 'cinematic', 'hollywood_style', :slug, 'active', '16:9', 'development', '{}', CURRENT_TIMESTAMP, CURRENT_TIMESTAMP)"), {"id": proj_id, "slug": f"test-proj-{proj_id[:8]}"})
                await conn.execute(text("INSERT INTO characters (id, project_id, name, role, base_prompt, dna_seed, sheet_metadata, sheet_overrides, created_at) VALUES (:cid, :pid, 'Hero', 'protagonist', 'tall man', 123, '{}', '{}', CURRENT_TIMESTAMP)"), {"cid": str(uuid.uuid4()), "pid": proj_id})
        asyncio.run(_seed())
        resp = client.post("/api/v1/chains/compile", json={"project_id": proj_id, "total_segments": 2, "prompt_strategy": "SEAMLESS_TEMPLATE"})
        assert resp.status_code == 200
        data = resp.json()
        
        forbidden = [
            r"Seg \d+", r"segment \d+", r"handoff", r"previous scene",
            r"previous shot", r"end-pose", r"end-frame",
            r"seamless transition", r"No new elements introduced"
        ]
        focal_lengths = []
        for seg in data["segments"]:
            prompt = seg["compiled_prompt"]
            for f in forbidden:
                assert not re.search(f, prompt, re.IGNORECASE), f"Prompt contains forbidden token: {f}"
            match = re.search(r"(\d+)mm", prompt)
            if match:
                focal_lengths.append(match.group(1))
        assert len(set(focal_lengths)) <= 1
