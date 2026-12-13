"""Provider alignment regressions: continuous worker labels (google_flow /
magi_2 / seedance_2_5) must never surface as 'Unknown provider' when an
adapter credential (sand_ai, byteplus_modelark, wavespeed, kie_ai, fal_ai)
is configured; with no credential they must surface the honest
not-configured error. ElevenLabs runs only when use_elevenlabs_audio is
explicitly True; missing/False skips it (continuous chains always False).
"""
from unittest.mock import patch
import backend.app.services.chain_orchestrator as co_mod

import pytest

from backend.app.services import video_orchestrator as vo
from backend.app.services.chain_orchestrator import ChainOrchestrator
from backend.app.services.worker_pool import WorkerPoolService


# ---------------------------------------------------------------------------
# video_orchestrator resolver
# ---------------------------------------------------------------------------

def test_worker_label_resolves_via_marker_not_unknown():
    for label in ("google_flow", "magi_2", "seedance_2_5", "GOOGLE_FLOW"):
        resolved = vo._resolve_provider_key({"provider_key": label})
        assert resolved.startswith(vo.CONTINUOUS_WORKER_ALIAS_PREFIX), label


def test_registered_adapter_key_passes_through():
    assert vo._resolve_provider_key({"provider_key": "sand_ai"}) == "sand_ai"
    assert vo._resolve_provider_key({"provider_key": "byteplus_modelark"}) == "byteplus_modelark"


def test_auto_best_without_credentials_raises_not_configured_not_unknown():
    with patch.object(vo, "list_configured_provider_keys", return_value=[]):
        with pytest.raises(vo.VideoPipelineError) as exc:
            vo._resolve_provider_key({"provider_key": "auto_best"})
    assert "Unknown provider" not in str(exc.value)
    assert "API key" in str(exc.value)


def test_auto_best_with_sand_ai_credential_resolves_sand_ai():
    with patch.object(vo, "list_configured_provider_keys", return_value=["sand_ai"]):
        assert vo._resolve_provider_key({"provider_key": "auto_best", "engine": "magi_2"}) == "sand_ai"


def test_elevenlabs_skipped_when_flag_false_even_with_credential():
    cred = {"api_key": "x", "base_url_override": None, "extra_config_json": "{}"}
    with patch.object(vo, "get_provider_credential", return_value=cred):
        out = vo._prepare_audio(
            {"use_elevenlabs_audio": False, "prompt": "hello"},
            "pid", "sid", {"dialogue": "hello"},
        )
    assert "audio_path" not in out and "audio_url" not in out


def test_elevenlabs_skipped_when_flag_omitted_even_with_credential():
    cred = {"api_key": "x", "base_url_override": None, "extra_config_json": "{}"}
    with patch.object(vo, "get_provider_credential", return_value=cred):
        out = vo._prepare_audio({"prompt": "hello"}, "pid", "sid", {"dialogue": "hello"})
    assert "audio_path" not in out and "audio_url" not in out


def test_elevenlabs_skipped_without_credential_when_flag_true():
    with patch.object(vo, "get_provider_credential", return_value=None):
        out = vo._prepare_audio(
            {"use_elevenlabs_audio": True, "prompt": "hello"},
            "pid", "sid", {"dialogue": "hello"},
        )
    assert "audio_path" not in out


# ---------------------------------------------------------------------------
# ChainOrchestrator label -> adapter resolution
# ---------------------------------------------------------------------------

def test_chain_provider_google_flow_label_with_credential_uses_auto_best():
    with patch.object(
        co_mod, "list_configured_provider_keys",
        return_value=["sand_ai"],
    ):
        assert ChainOrchestrator._resolve_chain_provider("google_flow") == "auto_best"


def test_chain_provider_configured_label_wins():
    with patch.object(
        co_mod, "list_configured_provider_keys",
        return_value=["wavespeed", "sand_ai"],
    ):
        assert ChainOrchestrator._resolve_chain_provider("wavespeed") == "wavespeed"


def test_chain_provider_no_credential_keeps_label_for_honest_error():
    with patch.object(
        co_mod, "list_configured_provider_keys",
        return_value=[],
    ):
        # start_render_job rewrites the label via its alias marker and raises
        # the not-configured error with portal details.
        assert ChainOrchestrator._resolve_chain_provider("google_flow") == "google_flow"
        marker = vo._resolve_provider_key({"provider_key": "google_flow"})
        assert marker.startswith(vo.CONTINUOUS_WORKER_ALIAS_PREFIX)


# ---------------------------------------------------------------------------
# WorkerPoolService fallback labels
# ---------------------------------------------------------------------------

def test_worker_fallback_providers_include_engine_labels():
    assert WorkerPoolService.FALLBACK_PROVIDERS == ("magi_2", "seedance_2_5")


# ---------------------------------------------------------------------------
# ContinuousCompiler persists dna_anchor_refs into chain_segments rows
# ---------------------------------------------------------------------------

def test_compile_persists_dna_anchor_refs_per_segment(tmp_path, monkeypatch):
    import asyncio
    import json
    import sqlite3

    from sqlalchemy.ext.asyncio import create_async_engine

    from backend.app.services.continuous_compiler import ContinuousCompiler

    db = tmp_path / "mini.db"
    conn = sqlite3.connect(str(db))
    conn.executescript(
        """
        CREATE TABLE projects (id TEXT PRIMARY KEY, title TEXT, target_style_code TEXT,
                               special_genre_slug TEXT, visual_style_mode TEXT);
        CREATE TABLE characters (id TEXT PRIMARY KEY, project_id TEXT, name TEXT, role TEXT,
                                 base_prompt TEXT, closeup_image_url TEXT, front_image_url TEXT,
                                 three_quarter_image_url TEXT, dna_seed INTEGER);
        CREATE TABLE scenes (id TEXT PRIMARY KEY, project_id TEXT, scene_number INTEGER,
                             slugline TEXT, narrative_goal TEXT, scene_metadata TEXT);
        CREATE TABLE continuous_chains (chain_id TEXT PRIMARY KEY, project_id TEXT, placement TEXT,
                                        mode TEXT, total_segments INTEGER, status TEXT,
                                        prompt_strategy TEXT, created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                                        updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP);
        CREATE TABLE chain_segments (segment_id TEXT PRIMARY KEY, chain_id TEXT, segment_index INTEGER,
                                     compiled_prompt TEXT, negative_prompt TEXT, status TEXT,
                                     audio_start_sec REAL, audio_end_sec REAL, dna_anchor_refs TEXT,
                                     provider_used TEXT, error_log TEXT, retry_count INTEGER DEFAULT 0);
        """
    )
    conn.execute("INSERT INTO projects VALUES ('p1','T','#Style 01','', 'hollywood_style')")
    conn.execute(
        "INSERT INTO characters VALUES ('c1','p1','Mara Velez','PROTAGONIST','bio','/close.png','/front.png','/tq.png',123)"
    )
    conn.execute(
        "INSERT INTO scenes VALUES ('s19','p1',19,'INT. BOOTH','Uses canister to force admission', ?)",
        (json.dumps({"plant_phrases": ["scorched 35mm film canister"],
                    "payoff_targets": [{"payoff_action": "force admission of liability"}]}),),
    )
    conn.commit()
    conn.close()

    engine = create_async_engine(f"sqlite+aiosqlite:///{db}")
    comp = ContinuousCompiler(db_engine=engine)

    async def fake_llm(context, user_prompt):
        return "TEST visual prompt: scorched 35mm film canister"

    comp._generate_prompt_with_llm = fake_llm

    async def run():
        try:
            return await comp.compile_manifest(
                project_id="p1",
                placement="PRE_SCENE_19",
                mode="SEQUENTIAL",
                total_segments=2,
                dialogue_script="uses canister to force admission of liability",
                prompt_strategy="SEAMLESS_TEMPLATE",
                technique_allowlist=["continuous_flow"],
            )
        finally:
            await engine.dispose()

    manifest = asyncio.run(run())
    assert manifest["segments"][0]["dna_anchor_refs"] == ["/close.png", "/front.png", "/tq.png"]

    check = sqlite3.connect(str(db))
    rows = check.execute(
        "SELECT dna_anchor_refs FROM chain_segments ORDER BY segment_index"
    ).fetchall()
    check.close()
    assert len(rows) == 2
    for (stored,) in rows:
        assert json.loads(stored) == ["/close.png", "/front.png", "/tq.png"]
