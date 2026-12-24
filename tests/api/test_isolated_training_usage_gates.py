"""Batch 1-2 regression tests: technique consumers, usage gates, allowlist reads."""

from __future__ import annotations

import pytest
import sqlite3
from pathlib import Path
from types import SimpleNamespace

from fastapi import FastAPI
from fastapi.testclient import TestClient

from backend.app.api.deps import get_current_user
from backend.app.api.v1 import isolated_training as api
from backend.app.domain.isolated_training_catalog import (
    get_isolated_training_target,
    is_technique_usable_for,
)
from backend.app.services.continuous_compiler import ContinuousCompiler
from backend.app.services.isolated_training_store import IsolatedTrainingStore


def _client(tmp_path: Path, monkeypatch) -> tuple[IsolatedTrainingStore, TestClient]:
    store = IsolatedTrainingStore(db_path=tmp_path / "iso.db")
    monkeypatch.setattr(api, "_store", lambda: store)
    app = FastAPI()
    app.dependency_overrides[get_current_user] = lambda: SimpleNamespace(
        id="00000000-0000-0000-0000-000000000001", role="SUPERADMIN", is_active=True
    )
    app.include_router(api.router)
    return store, TestClient(app)


def test_technique_consumers_additive_and_namespaces_unchanged():
    cold = get_isolated_training_target("cold_open")
    flow = get_isolated_training_target("continuous_flow")
    assert cold["consumers"] == ["chain_compiler"]  # screenwriter consumer removed
    assert flow["consumers"] == ["chain_compiler"]
    assert cold["director_namespace"] == "cold_open"
    assert flow["director_namespace"] == "continuous_flow"


def test_is_technique_usable_for_matrix():
    # Screenwriter consumer removed: cold_open now defaults to chain_compiler.
    assert is_technique_usable_for("cold_open", "screenwriter") is False
    assert is_technique_usable_for("cold_open", "chain_compiler") is True
    assert is_technique_usable_for("continuous_flow", "chain_compiler") is True
    assert is_technique_usable_for("continuous_flow", "screenwriter") is False
    assert is_technique_usable_for("COLD_OPEN", "chain_compiler") is True
    assert is_technique_usable_for("style_01", "anything") is True
    assert is_technique_usable_for("nope", "screenwriter") is False
    assert is_technique_usable_for("cold_open", "") is False


def test_usage_defaults_enabled_and_partial_updates_merge(tmp_path: Path):
    store = IsolatedTrainingStore(db_path=tmp_path / "iso.db")
    assert store.get_usage("cold_open") == {
        "style_key": "cold_open", "enabled_train": True, "enabled_use": True
    }
    store.set_usage("cold_open", enabled_train=False)
    assert store.get_usage("cold_open")["enabled_use"] is True
    store.set_usage("cold_open", enabled_use=False)
    assert store.get_usage("cold_open") == {
        "style_key": "cold_open", "enabled_train": False, "enabled_use": False
    }
    with pytest.raises(ValueError):
        store.get_usage("bogus_key")


def test_list_styles_carries_usage_flags(tmp_path: Path):
    store = IsolatedTrainingStore(db_path=tmp_path / "iso.db")
    store.set_usage("cold_open", enabled_train=False)
    styles = {s["style_key"]: s for s in store.list_styles()}
    assert styles["cold_open"]["enabled_train"] is False
    assert styles["cold_open"]["enabled_use"] is True
    assert styles["continuous_flow"]["enabled_train"] is True


def test_usage_endpoints_and_train_gate(tmp_path: Path, monkeypatch):
    store, client = _client(tmp_path, monkeypatch)
    store.add_note("continuous_flow", title="t", content="x" * 50)

    r = client.get("/isolated-training/continuous_flow/usage")
    assert r.status_code == 200 and r.json()["enabled_train"] is True

    r = client.put(
        "/isolated-training/continuous_flow/usage", json={"enabled_train": False}
    )
    assert r.status_code == 200 and r.json()["enabled_train"] is False

    r = client.post("/isolated-training/continuous_flow/train", json={})
    assert r.status_code == 409

    r = client.put(
        "/isolated-training/continuous_flow/usage", json={"enabled_train": True}
    )
    assert r.status_code == 200
    r = client.post("/isolated-training/continuous_flow/train", json={})
    assert r.status_code == 202

    assert client.get("/isolated-training/bogus/usage").status_code == 404


def test_compiler_allowlist_filter_and_case_normalization(tmp_path: Path):
    store = IsolatedTrainingStore(db_path=tmp_path / "iso.db")
    conn = sqlite3.connect(tmp_path / "iso.db")
    rows = [
        ("c1", "continuous_flow", "continuous_flow"),
        ("c2", "continuous_flow", "continuous_flow"),
        ("c3", "cold_open", "cold_open"),
        ("c4", "cold_open", "COLD_OPEN"),
    ]
    for cid, sk, ns in rows:
        conn.execute(
            "INSERT INTO isolated_training_chunks (chunk_id, style_key, namespace,"
            " track, source_type, source_id, title, content_hash, created_at)"
            " VALUES (?, ?, ?, 'screenwriter', 'note', '1', ?, 'h', 1.0)",
            (cid, sk, ns, f"title-{cid}"),
        )
    conn.commit()
    conn.close()

    compiler = ContinuousCompiler(db_engine=None, isolated_training_db_path=tmp_path / "iso.db")
    assert len(compiler._query_pure_isolated_training()) == 2
    assert len(compiler._query_pure_isolated_training(["cold_open"])) == 2
    assert len(compiler._query_pure_isolated_training(["cold_open", "continuous_flow"])) == 4
    assert compiler._query_pure_isolated_training(["style_01"]) == []
    assert len(compiler._query_pure_isolated_training([])) == 2

    # Store accessor is exact-match by design (existing behavior); the compiler
    # above is the layer that normalizes legacy uppercase namespaces.
    assert len(store.chunks_by_style_key("cold_open")) == 1
    assert store.chunks_by_style_key("bogus") == []
