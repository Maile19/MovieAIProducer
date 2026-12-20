from backend.app.domain.flow_image_prompt_compiler import compile_flow_image_prompt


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
    assert out["prompt"] == "keep the light"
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
    assert out["final_prompt"] == "cinematic frame"
    assert out["final_prompt_sha256"]
    assert out["aspect_ratio"] == "16:9"
    assert out["normalization"]["original_aspect_ratio"] == "2.39:1"
    assert out["normalization_version"]
    assert out["anchor_refs"] == [{"path": "ref.png"}]
    assert out["trace_id"]
    assert out["seed"] == 9
    assert out["snapshot"]["seed"] == 9
    assert out["snapshot"]["final_prompt"] == out["final_prompt"]
    assert out["final_prompt_sha256"] == __import__("hashlib").sha256(out["final_prompt"].encode()).hexdigest()


def test_trace_id_is_supplied_or_deterministic():
    args = dict(raw_prompt="x", trace_id="trace-1")
    assert compile_flow_image_prompt(**args)["trace_id"] == "trace-1"
    assert compile_flow_image_prompt(raw_prompt="x")["trace_id"] == compile_flow_image_prompt(raw_prompt="x")["trace_id"]


