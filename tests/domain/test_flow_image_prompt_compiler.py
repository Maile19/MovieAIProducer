import hashlib
import json

from backend.app.domain.flow_image_prompt_compiler import (
    ALLOWED_ASPECT_RATIOS,
    API_ASPECT_RATIOS,
    FLOW_SEED_MAX,
    MAX_PROMPT_CHARS,
    SUPPORTED_ASPECT_RATIOS,
    compile_flow_image_prompt,
    flow_seed_token,
    resolve_flow_seed,
)
from backend.app.domain.transpiler import LivePromptTranspiler


def test_compiler_is_deterministic_and_records_snapshot_hash():
    args = {"raw_prompt": "  a red door  ", "scope_mode": "scene_scope",
            "scene": {"slugline": "INT. HOUSE", "narrative_goal": "Find the key", "scene_metadata": {}}}
    first = compile_flow_image_prompt(**args)
    second = compile_flow_image_prompt(**args)
    assert first == second
    assert "INT. HOUSE" in first["prompt"]
    assert "a red door" in first["prompt"]
    assert len(first["snapshot_hash"]) == 64


def test_single_block_preserves_unscoped_prompt_only():
    out = compile_flow_image_prompt(raw_prompt="legacy text", scope_mode="single_block")
    assert out["prompt"] == "legacy text"


def test_provenance_includes_sources_seed_aspect_anchors_and_ids():
    out = compile_flow_image_prompt(
        raw_prompt="  keep   the light  ", negative_prompt="blur", seed=17,
        aspect_ratio="9:16", anchors=["ref.png"], project={"project_id": "p"},
        scene_id="s", shot_id="h",
    )
    assert out["prompt"] == "keep the light --seed: 17"
    assert out["final_prompt"] == out["snapshot"]["final_prompt"]
    assert out["final_prompt_sha256"] == hashlib.sha256(out["final_prompt"].encode("utf-8")).hexdigest()
    assert out["negative_prompt"] == "blur"
    assert out["aspect_ratio"] == "9:16"
    assert out["snapshot"]["seed"] == 17
    assert out["snapshot"]["project"]["project_id"] == "p"
    assert out["snapshot"]["scene_id"] == "s"
    assert out["snapshot"]["shot_id"] == "h"
    assert out["source_map"] == {"scene_scope": "", "dialogue": "", "camera": "", "character_dna": "", "state": "", "style": "", "rag": ""}
    assert out["anchor_status"] == "present"


def test_source_specific_content_is_normalized_and_mapped():
    out = compile_flow_image_prompt(
        raw_prompt=" legacy  prompt ", scope_mode="scene_scope",
        scene={"slugline": " INT. ROOM "},
        source_map={"scene_scope": "  source   scope "},
        dialogue="  Hello   there ", camera=" wide  shot ",
        character_dna=" red  coat ", state=" running ", style=" noir ", rag=" lore ",
    )
    assert out["source_map"] == {
        "scene_scope": "source scope", "dialogue": "Hello there", "camera": "wide shot",
        "character_dna": "red coat", "state": "running", "style": "noir", "rag": "lore",
    }
    assert out["snapshot"]["source_map"] == out["source_map"]


def test_normalizes_cinematic_ratio_and_exposes_canonical_provenance():
    out = compile_flow_image_prompt(raw_prompt="cinematic frame", aspect_ratio="2.39:1",
                                    anchors=[{"path": "ref.png"}], seed=9)
    assert out["final_prompt"] == "cinematic frame --seed: 9"
    assert out["final_prompt_sha256"]
    assert out["aspect_ratio"] == "16:9"
    assert out["normalization"]["original_aspect_ratio"] == "2.39:1"
    assert out["normalization_version"]
    assert out["anchor_refs"] == [{"path": "ref.png"}]
    assert out["trace_id"]
    assert out["seed"] == 9
    assert out["snapshot"]["seed"] == 9
    assert out["snapshot"]["final_prompt"] == out["final_prompt"]
    assert out["final_prompt_sha256"] == hashlib.sha256(out["final_prompt"].encode("utf-8")).hexdigest()
    expected_snapshot_hash = hashlib.sha256(
        json.dumps(out["snapshot"], sort_keys=True, separators=(",", ":"), default=str).encode("utf-8")
    ).hexdigest()
    assert out["snapshot_hash"] == expected_snapshot_hash


def test_trace_id_is_supplied_or_deterministic():
    args = dict(raw_prompt="x", trace_id="trace-1")
    assert compile_flow_image_prompt(**args)["trace_id"] == "trace-1"
    assert compile_flow_image_prompt(raw_prompt="x")["trace_id"] == compile_flow_image_prompt(raw_prompt="x")["trace_id"]


def test_aspect_ratio_sets_aligned_between_api_and_compiler():
    assert API_ASPECT_RATIOS == SUPPORTED_ASPECT_RATIOS == ALLOWED_ASPECT_RATIOS
    for ratio in ("16:9", "3:4", "1:1", "9:16", "4:3", "3:2", "2:3", "21:9"):
        out = compile_flow_image_prompt(raw_prompt="frame", aspect_ratio=ratio)
        assert out["aspect_ratio"] == ratio
        assert out["normalization"]["aspect_ratio_changed"] is False


def test_compiler_deduplicates_camera_scene_shot_and_drops_none_tokens():
    out = compile_flow_image_prompt(
        raw_prompt="INT. LAB - NIGHT Discover formula #Cam 01 #Lens 01 hero enters room",
        scope_mode="shot_scope",
        scene={"slugline": "INT. LAB - NIGHT", "narrative_goal": "Discover formula"},
        shot={
            "shot_number": None,
            "camera_code": "#Cam 01",
            "lens_code": "#Lens 01",
            "comp_code": None,
            "light_code": "None",
            "action_description": "",
        },
        source_map={
            "scene_scope": "INT. LAB - NIGHT Discover formula",
            "camera": "#Cam 01 #Lens 01 None null",
        },
        camera="#Cam 01 #Lens 01 None",
    )
    final_prompt = out["final_prompt"]
    assert "None" not in final_prompt
    assert "Shot:" not in final_prompt
    assert final_prompt.count("INT. LAB - NIGHT") == 1
    assert final_prompt.count("#Cam 01") == 1
    assert final_prompt.count("#Lens 01") == 1


def test_transpiler_deduplicates_scene_and_action_and_handles_none_codes():
    res = LivePromptTranspiler.transpile(
        provider_target="google_flow",
        camera_code="None",
        lens_code="#Lens 01",
        slugline="INT. ARCHIVE - NIGHT",
        narrative_goal="Recover the lost film reel",
        action_description="INT. ARCHIVE - NIGHT, Recover the lost film reel",
    )
    prompt = res["positive_prompt"]
    assert "None (None)" not in prompt
    assert prompt.count("INT. ARCHIVE - NIGHT") == 1
    assert prompt.count("Recover the lost film reel") == 1


def test_max_prompt_chars_truncation_sheds_rag_and_style_before_subject_action():
    subject_action = "Hero leaps across neon rooftops in pouring rain " + ("X" * (MAX_PROMPT_CHARS - 120))
    rag_text = "RAG_CUE " * 40
    style_text = "STYLE_CUE " * 40
    out = compile_flow_image_prompt(
        raw_prompt=subject_action,
        scope_mode="single_block",
        rag=rag_text,
        style=style_text,
    )
    final = out["final_prompt"]
    assert len(final) <= MAX_PROMPT_CHARS
    assert "Hero leaps across neon rooftops in pouring rain" in final
    assert "RAG_CUE" not in final
    assert "STYLE_CUE" not in final


def test_resolve_flow_seed_auto_generates_valid_positive_seed():
    seed = resolve_flow_seed(None, "", 0, -42, "not-a-seed", FLOW_SEED_MAX + 1)
    assert isinstance(seed, int)
    assert 1 <= seed <= FLOW_SEED_MAX


def test_resolve_flow_seed_prefers_explicit_and_replaces_stale_token_without_drift():
    chosen = resolve_flow_seed(779595, 111222)
    assert chosen == 779595
    out = compile_flow_image_prompt(
        raw_prompt="Dramatic portrait in rain --seed: 111222",
        scope_mode="single_block",
        seed=chosen,
        aspect_ratio="16:9",
    )
    assert out["final_prompt"].count("--seed:") == 1
    assert out["final_prompt"].endswith(flow_seed_token(779595))
    assert out["final_prompt"] == out["snapshot"]["final_prompt"]
    assert out["final_prompt_sha256"] == hashlib.sha256(out["final_prompt"].encode("utf-8")).hexdigest()
    assert out["snapshot_hash"] == hashlib.sha256(
        json.dumps(out["snapshot"], sort_keys=True, separators=(",", ":"), default=str).encode("utf-8")
    ).hexdigest()


def test_seed_token_preserved_inside_max_prompt_chars_limit():
    raw = "A" * (MAX_PROMPT_CHARS + 200)
    seed = 424242
    out = compile_flow_image_prompt(raw_prompt=raw, scope_mode="single_block", seed=seed)
    assert len(out["final_prompt"]) <= MAX_PROMPT_CHARS
    assert out["final_prompt"].endswith(f"--seed: {seed}")
    assert out["final_prompt"] == out["snapshot"]["final_prompt"]
    assert out["final_prompt_sha256"] == hashlib.sha256(out["final_prompt"].encode("utf-8")).hexdigest()


