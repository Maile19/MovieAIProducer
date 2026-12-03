"""Tests for the universal isolated training catalog, store, and API."""

from __future__ import annotations

import asyncio
import io
import sqlite3
from pathlib import Path
from types import SimpleNamespace

from fastapi import FastAPI
from fastapi.testclient import TestClient

from backend.app.api.v1 import catalog as catalog_api
from backend.app.api.v1 import isolated_training as api
from backend.app.domain.director_rag import DirectorRAGClient
from backend.app.domain.isolated_training_catalog import (
    effective_project_rag_style,
    effective_project_rag_techniques,
    get_isolated_training_catalog,
    is_cinematic_technique_key,
    is_special_genre_key,
    normalize_style_key,
)
from backend.app.services import isolated_training_store as store_mod
from backend.app.services.isolated_training_store import (
    IsolatedTrainingStore,
    build_style_chunks,
    extract_text_from_bytes,
)
from backend.app.services.screenwriter_rag import ScreenwriterRAGClient


def test_catalog_contains_all_18_styles_and_special_genres():
    catalog = get_isolated_training_catalog()
    assert len(catalog) == 23
    assert sum(1 for entry in catalog if entry["kind"] == "visual_style") == 18
    assert sum(1 for entry in catalog if entry["kind"] == "special_genre") == 3
    assert sum(1 for entry in catalog if entry["kind"] == "cinematic_technique") == 2

    keys = [entry["style_key"] for entry in catalog]
    gacha_idx = keys.index("gacha_life_movie")
    assert keys[gacha_idx + 1 : gacha_idx + 3] == ["continuous_flow", "cold_open"]

    assert normalize_style_key("epic_high_fantasy") == "style_07"
    assert normalize_style_key("kdrama_high_end") == "style_05"
    assert normalize_style_key("roblox_movie") == "roblox_movie"
    assert normalize_style_key("CONTINUOUS_FLOW") == "continuous_flow"
    assert normalize_style_key("Continuous Flow") == "continuous_flow"
    assert normalize_style_key("COLD_OPEN") == "cold_open"
    assert normalize_style_key("Cold Open") == "cold_open"
    assert normalize_style_key("cold-open") == "cold_open"

    assert is_cinematic_technique_key("continuous_flow")
    assert is_cinematic_technique_key("COLD_OPEN")
    assert not is_special_genre_key("continuous_flow")
    assert not is_special_genre_key("cold_open")


def test_extract_text_and_dual_track_chunks():
    text = extract_text_from_bytes("notes.txt", b"Camera lens lighting.\nDialogue hook conflict.")
    chunks = build_style_chunks(
        style_key="style_07",
        namespace="#Style 07",
        item_type="note",
        item_id=1,
        title="Rules",
        text=text,
        target_agents=["screenwriter", "director"],
        priority=10,
    )
    assert {chunk["track"] for chunk in chunks} == {"screenwriter", "director"}
    assert all(chunk["namespace"] == "#Style 07" for chunk in chunks)
    assert all(chunk["priority"] == 10 for chunk in chunks)


def test_store_isolates_datasets_by_style(tmp_path: Path):
    store = IsolatedTrainingStore(db_path=tmp_path / "isolated.db")
    store.add_note("epic_high_fantasy", "Fantasy rule", "No modern cameras.")
    store.add_note("kdrama_high_end", "K-Drama rule", "Soft pastel grading.")
    store.add_file(
        "epic_high_fantasy",
        "screenplay.txt",
        b"INT. CASTLE - DAWN\nA narrow lens follows the hero.",
        ["director"],
    )

    fantasy = store.list_datasets("epic_high_fantasy")
    kdrama = store.list_datasets("kdrama_high_end")
    assert len(fantasy) == 2
    assert len(kdrama) == 1
    assert {item["item_type"] for item in fantasy} == {"note", "file"}
    assert "Soft pastel grading." in kdrama[0]["content"]
    assert all("No modern cameras." not in str(item.get("content") or "") for item in kdrama)

    styles = {entry["style_key"]: entry for entry in store.list_styles()}
    assert styles["style_07"]["notes_count"] == 1
    assert styles["style_07"]["file_count"] == 1
    assert styles["style_05"]["notes_count"] == 1
    assert styles["style_05"]["file_count"] == 0

    file_item = next(item for item in fantasy if item["item_type"] == "file")
    stored = Path(store.get_item("style_07", "file", file_item["id"])["stored_path"])
    assert stored.is_file()
    deleted = store.delete_item("style_07", "file", file_item["id"])
    assert deleted is not None
    assert not stored.exists()
    assert store.get_item("style_05", "note", kdrama[0]["id"]) is not None


def test_api_endpoints_keep_styles_isolated(tmp_path: Path, monkeypatch):
    store = IsolatedTrainingStore(db_path=tmp_path / "api.db")
    monkeypatch.setattr(api, "_store", lambda: store)

    app = FastAPI()
    app.include_router(api.router)
    client = TestClient(app)

    styles = client.get("/isolated-training/styles")
    assert styles.status_code == 200
    assert styles.json()["total"] == 23

    for style_key in ("epic_high_fantasy", "kdrama_high_end"):
        response = client.post(
            f"/isolated-training/{style_key}/urls",
            json={
                "url": "https://www.youtube.com/watch?v=dQw4w9WgXcQ",
                "max_items": 10,
                "target_agents": ["screenwriter", "director"],
            },
        )
        assert response.status_code == 201
        assert response.json()["style_key"] in ("style_07", "style_05")

    response = client.post(
        "/isolated-training/epic_high_fantasy/files",
        files={"file": ("script.txt", io.BytesIO(b"Camera lens lighting. Dialogue hook."), "text/plain")},
        data={"target_agents": "screenwriter,director"},
    )
    assert response.status_code == 201

    response = client.post(
        "/isolated-training/kdrama_high_end/notes",
        json={"title": "Tone", "content": "Pastel color palette and soft lenses.", "target_agents": ["director"]},
    )
    assert response.status_code == 201

    fantasy = client.get("/isolated-training/epic_high_fantasy/datasets").json()
    kdrama = client.get("/isolated-training/kdrama_high_end/datasets").json()
    assert {item["item_type"] for item in fantasy["items"]} == {"url", "file"}
    assert {item["item_type"] for item in kdrama["items"]} == {"url", "note"}
    assert not any(
        "Pastel color palette" in str(item.get("content") or "") for item in fantasy["items"]
    )


def test_techniques_isolation_and_catalog_separation(tmp_path: Path, monkeypatch):
    store = IsolatedTrainingStore(db_path=tmp_path / "tech.db")
    monkeypatch.setattr(api, "_store", lambda: store)

    app = FastAPI()
    app.include_router(api.router)
    app.include_router(catalog_api.router)
    client = TestClient(app)

    special_genres = client.get("/catalog/special-genres")
    assert special_genres.status_code == 200
    assert [g["slug"] for g in special_genres.json()["data"]] == [
        "roblox_movie",
        "minecraft_movie",
        "gacha_life_movie",
    ]

    techniques = client.get("/catalog/cinematic-techniques")
    assert techniques.status_code == 200
    assert [t["slug"] for t in techniques.json()["data"]] == ["continuous_flow", "cold_open"]

    r1 = client.post(
        "/isolated-training/CONTINUOUS_FLOW/urls",
        json={
            "url": "https://www.youtube.com/watch?v=dQw4w9WgXcQ",
            "max_items": 5,
            "target_agents": ["screenwriter", "director"],
        },
    )
    assert r1.status_code == 201
    assert r1.json()["style_key"] == "continuous_flow"

    r2 = client.post(
        "/isolated-training/COLD_OPEN/notes",
        json={
            "title": "Cold Open Hook",
            "content": "Open with immediate visual spectacle and audio bridge.",
            "target_agents": ["screenwriter"],
        },
    )
    assert r2.status_code == 201

    r3 = client.post(
        "/isolated-training/continuous_flow/files",
        files={"file": ("oner.txt", io.BytesIO(b"Fly over city into hotel lobby without cutting."), "text/plain")},
        data={"target_agents": "director"},
    )
    assert r3.status_code == 201

    cf_items = client.get("/isolated-training/continuous_flow/datasets").json()["items"]
    co_items = client.get("/isolated-training/cold_open/datasets").json()["items"]
    gacha_items = client.get("/isolated-training/gacha_life_movie/datasets").json()["items"]
    s1_items = client.get("/isolated-training/style_01/datasets").json()["items"]

    assert {it["item_type"] for it in cf_items} == {"url", "file"}
    assert {it["item_type"] for it in co_items} == {"note"}
    assert gacha_items == []
    assert s1_items == []

    # Deleting from cold_open does not touch continuous_flow or gacha_life_movie
    note_id = co_items[0]["id"]
    del_res = client.delete(f"/isolated-training/cold_open/items/note/{note_id}")
    assert del_res.status_code == 200
    assert client.get("/isolated-training/cold_open/datasets").json()["items"] == []
    assert len(client.get("/isolated-training/continuous_flow/datasets").json()["items"]) == 2


def test_kb_counts_prefer_special_or_technique_genre_and_style_knowledge(tmp_path: Path, monkeypatch):
    dir_db = tmp_path / "dir.db"
    sw_db = tmp_path / "sw.db"

    dcon = sqlite3.connect(dir_db)
    dcon.execute("CREATE TABLE sequence_grammars (genre TEXT, style_code TEXT)")
    dcon.execute("INSERT INTO sequence_grammars VALUES ('roblox_movie', '#Style 18')")
    dcon.execute("INSERT INTO sequence_grammars VALUES ('#Style 18', '#Style 18')")
    dcon.execute("CREATE TABLE style_knowledge (namespace TEXT)")
    dcon.execute("INSERT INTO style_knowledge VALUES ('continuous_flow')")
    dcon.execute("INSERT INTO style_knowledge VALUES ('continuous_flow')")
    dcon.commit()
    dcon.close()

    scon = sqlite3.connect(sw_db)
    scon.execute("CREATE TABLE craft_rules (style_code TEXT)")
    scon.execute("CREATE TABLE scene_beats (style_code TEXT)")
    scon.execute("CREATE TABLE dialogue_micro_patterns (style_code TEXT)")
    scon.execute("CREATE TABLE character_voice_arcs (style_code TEXT)")
    scon.execute("CREATE TABLE style_knowledge (namespace TEXT)")
    scon.execute("INSERT INTO style_knowledge VALUES ('cold_open')")
    scon.commit()
    scon.close()

    monkeypatch.setattr(store_mod, "DIRECTOR_KB_DB", dir_db)
    monkeypatch.setattr(store_mod, "SCREENWRITER_KB_DB", sw_db)

    store = IsolatedTrainingStore(db_path=tmp_path / "iso.db")
    styles = {entry["style_key"]: entry for entry in store.list_styles()}
    assert styles["roblox_movie"]["kb_count"] == 1
    assert styles["style_18"]["kb_count"] == 1
    assert styles["continuous_flow"]["kb_count"] == 2
    assert styles["cold_open"]["kb_count"] == 1
    assert styles["roblox_movie"]["trained_count"] == 0


def test_stackable_technique_rag_injection(monkeypatch):
    proj = SimpleNamespace(
        target_style_code="#Style 07",
        special_genre_slug=None,
        visual_style_mode="hollywood_style",
        settings={"cinematic_techniques": ["CONTINUOUS_FLOW", "cold_open", "invalid_key"]},
    )
    assert effective_project_rag_style(proj) == "#Style 07"
    assert effective_project_rag_techniques(proj) == ["continuous_flow", "cold_open"]

    calls: list[tuple[str, dict]] = []

    class FakeResp:
        def __init__(self, status_code: int, body: dict):
            self.status_code = status_code
            self._body = body
            self.text = ""

        def json(self):
            return self._body

    class FakeAsyncClient:
        def __init__(self, *args, **kwargs):
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, *args):
            return False

        async def post(self, url, json=None, headers=None):
            calls.append((url, json or {}))
            if url.endswith("/api/v1/director/retrieve"):
                return FakeResp(
                    200,
                    {
                        "director_context": "Primary style grammar",
                        "shots": [{"shot_id": "s1", "positive_prompt": "Wide fantasy shot"}],
                        "grammars": [{"title": "Fantasy Seq", "director_master_rule": "Sweeping crane"}],
                    },
                )
            if url.endswith("/api/v1/director/knowledge/retrieve"):
                ns = (json or {}).get("namespace")
                return FakeResp(
                    200,
                    {
                        "namespace": ns,
                        "items": [{"title": f"{ns} rule", "content": f"Directive for {ns}", "source_type": "note"}],
                        "director_context": f"Director context for {ns}",
                    },
                )
            if url.endswith("/retrieve/treatment_beats"):
                return FakeResp(
                    200,
                    {
                        "prompt_block": "Primary treatment beats",
                        "items": [{"id": 1}],
                        "style_family": "photorealistic",
                        "writing_directives": {},
                    },
                )
            if url.endswith("/knowledge/retrieve"):
                ns = (json or {}).get("namespace")
                return FakeResp(
                    200,
                    {
                        "namespace": ns,
                        "items": [{"chunk_id": "c1", "title": f"{ns} craft", "content": f"Writer rule for {ns}", "source_type": "note"}],
                    },
                )
            return FakeResp(404, {})

    monkeypatch.setattr("backend.app.domain.director_rag.httpx.AsyncClient", FakeAsyncClient)
    monkeypatch.setattr("backend.app.services.screenwriter_rag.httpx.AsyncClient", FakeAsyncClient)

    async def _run():
        dir_client = DirectorRAGClient(enabled=True, base_url="http://mock-dir:8765", token="t")
        dir_res = await dir_client.retrieve(
            scene_beat="Hero enters hotel lobby",
            style_code="#Style 07",
            technique_slugs=effective_project_rag_techniques(proj),
        )
        assert "Director context for continuous_flow" in dir_res["director_context"]
        assert "Director context for cold_open" in dir_res["director_context"]
        assert dir_res["telemetry"]["applied_techniques"] == ["continuous_flow", "cold_open"]
        assert dir_res["telemetry"]["technique_hits"] == 2
        assert "continuous_flow" in DirectorRAGClient.format_treatment_grammar(dir_res)
        assert "cold_open" in DirectorRAGClient.format_act_context(dir_res)
        cues, _ = DirectorRAGClient.format_transpile_cues(dir_res)
        assert "Directive for continuous_flow" in cues

        sw_client = ScreenwriterRAGClient(enabled=True, base_url="http://mock-sw:8766")
        sw_res = await sw_client.retrieve_treatment_beats(
            style_code="#Style 07",
            premise="Hero enters hotel lobby",
            technique_slugs=effective_project_rag_techniques(proj),
        )
        assert "Primary treatment beats" in sw_res["prompt_block"]
        assert "Writer rule for continuous_flow" in sw_res["prompt_block"]
        assert "Writer rule for cold_open" in sw_res["prompt_block"]
        assert sw_res["telemetry"]["applied_techniques"] == ["continuous_flow", "cold_open"]
        assert sw_res["telemetry"]["technique_hits"] == 2

    asyncio.run(_run())
