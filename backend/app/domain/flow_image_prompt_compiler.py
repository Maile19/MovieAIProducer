"""Deterministic canonical compiler for queued Google Flow image prompts."""
from __future__ import annotations

import hashlib
import json
from typing import Any

COMPILER_VERSION = "flow-image-v2"
NORMALIZATION_VERSION = "flow-prompt-normalization-v1"
CANONICAL_PROMPT_HASH_COLUMN = "final_prompt_sha256"


def flow_job_provenance_fields(compiled: dict[str, Any], *, project_id: str | None = None,
                               scene_id: str | None = None, shot_id: str | None = None) -> dict[str, Any]:
    """Map one canonical envelope to ORM columns, dual-writing the legacy hash alias."""
    snap = compiled["snapshot"]
    prompt_hash = compiled["final_prompt_sha256"]
    return {
        "prompt_snapshot": snap,
        "prompt_snapshot_hash": compiled["snapshot_hash"],
        "prompt_compiler_version": compiled["compiler_version"],
        "prompt_final_sha256": prompt_hash,
        "final_prompt_sha256": prompt_hash,
        "prompt_normalization_version": compiled["normalization_version"],
        "prompt_aspect_normalization": compiled["normalization"],
        "prompt_anchor_refs": compiled["anchor_refs"],
        "prompt_trace_id": compiled["trace_id"],
        "negative_prompt_snapshot": compiled["negative_prompt"],
        "prompt_source_map": compiled["source_map"],
        "prompt_seed": compiled["seed"],
        "prompt_aspect_ratio": compiled["aspect_ratio"],
        "prompt_anchor_status": compiled["anchor_status"],
        "prompt_project_id": project_id or compiled.get("project_id"),
        "prompt_scene_id": scene_id or compiled.get("scene_id"),
        "prompt_shot_id": shot_id or compiled.get("shot_id"),
        "prompt_normalized_text": compiled["final_prompt"],
        "prompt_scope_mode": snap["scope_mode"],
        "prompt_trace": {"trace_id": compiled["trace_id"], "final_prompt_sha256": prompt_hash},
        "source_map_json": compiled["source_map"],
        "anchor_refs_json": compiled["anchor_refs"],
        "anchor_status_json": compiled["anchor_status"],
        "seed": compiled["seed"],
        "negative_prompt": compiled["negative_prompt"],
        "trace_id": compiled["trace_id"],
        "compiler_version": compiled["compiler_version"],
        "normalization": compiled["normalization"],
    }



def compile_flow_image_prompt(*, raw_prompt: str, negative_prompt: str | None = None,
                              scope_mode: str = "single_block", scene: dict[str, Any] | None = None,
                              shot: dict[str, Any] | None = None,
                              timecode_window: dict[str, Any] | None = None,
                              seed: int | None = None, aspect_ratio: str | None = None,
                              anchors: list[Any] | None = None, project: dict[str, Any] | None = None,
                              scene_id: str | None = None, shot_id: str | None = None,
                              trace_id: str | None = None, project_id: str | None = None,
                              source_map: dict[str, Any] | None = None, dialogue: Any = None,
                              camera: Any = None, character_dna: Any = None, state: Any = None,
                              style: Any = None, rag: Any = None) -> dict[str, Any]:
    """Build normalized prompt plus deterministic, JSON-safe provenance."""
    scene, shot = scene or {}, shot or {}
    mapped_sources = {"scene_scope": "", "dialogue": "", "camera": "", "character_dna": "", "state": "", "style": "", "rag": ""}
    supplied_sources = source_map or {}
    for key in mapped_sources:
        value = supplied_sources.get(key)
        if value is None:
            value = locals()[key] if key != "scene_scope" else None
        if value is None and key == "scene_scope":
            value = " ".join(str(scene.get(name) or "") for name in ("slugline", "narrative_goal"))
        mapped_sources[key] = " ".join(str(value).split()) if value is not None else ""
    parts: list[str] = []
    def add(source: str, text: str) -> None:
        text = " ".join(str(text).split())
        if text:
            parts.append(text)
    for key in ("scene_scope", "dialogue", "camera", "character_dna", "state", "style", "rag"):
        add(key, mapped_sources[key])
    source_map = mapped_sources
    if scope_mode in ("scene_scope", "time_coded"):
        add("scene.slugline", f"Scene: {scene.get('slugline', '')}." if scene.get("slugline") else "")
        add("scene.narrative_goal", f"Environment and narrative: {scene['narrative_goal']}" if scene.get("narrative_goal") else "")
        meta = scene.get("scene_metadata") or {}
        add("scene.environment_tone", meta.get("environment_tone", ""))
        if scope_mode == "time_coded" and timecode_window:
            add("timecode_window", f"Timecode: {timecode_window.get('start', '')}-{timecode_window.get('end', '')}.")
    if scope_mode == "shot_scope":
        fields = ("shot_number", "camera_code", "lens_code", "comp_code", "light_code", "action_description")
        add("shot", "Shot: " + " | ".join(str(shot.get(k) or "") for k in fields))
        add("scene.inherited", f"Inherited scene: {scene.get('slugline', '')} — {scene.get('narrative_goal', '')}" if scene.get("slugline") else "")
    add("raw_prompt", raw_prompt)
    prompt = " ".join(parts)
    original_ratio = (aspect_ratio or "16:9").strip().lower().replace(" ", "")
    ratio = {"2.39:1": "16:9", "2.35:1": "16:9", "1.85:1": "16:9"}.get(original_ratio, original_ratio)
    if ratio not in {"1:1", "4:3", "3:2", "16:9", "9:16", "2:3", "21:9"}:
        ratio = "16:9"
    normalization = {"version": NORMALIZATION_VERSION, "original_aspect_ratio": original_ratio,
                    "normalized_aspect_ratio": ratio, "aspect_ratio_changed": ratio != original_ratio}
    anchor_refs = anchors or []
    anchor_status = "present" if anchor_refs else "none"
    normalized_prompt = " ".join(prompt.split())
    prompt_sha256 = hashlib.sha256(normalized_prompt.encode()).hexdigest()
    normalized_trace_id = trace_id or hashlib.sha256(
        json.dumps({"prompt": normalized_prompt, "scene_id": scene_id, "shot_id": shot_id}, sort_keys=True, separators=(",", ":")).encode()
    ).hexdigest()[:32]
    normalization = {"version": NORMALIZATION_VERSION, "original_aspect_ratio": original_ratio,
                    "normalized_aspect_ratio": ratio, "aspect_ratio_changed": ratio != original_ratio}
    snapshot = {"compiler_version": COMPILER_VERSION, "normalization_version": NORMALIZATION_VERSION,
                "scope_mode": scope_mode, "raw_prompt": raw_prompt, "normalized_prompt": normalized_prompt,
                "final_prompt": normalized_prompt, "final_prompt_sha256": prompt_sha256,
                "negative_prompt": negative_prompt or "", "source_map": source_map,
                "scene": scene, "shot": shot, "project": project or {},
                "project_id": project_id or (project or {}).get("project_id"), "scene_id": scene_id, "shot_id": shot_id,
                "seed": seed, "aspect_ratio": ratio, "normalization": normalization,
                "anchors": anchor_refs, "anchor_refs": anchor_refs, "anchor_status": anchor_status,
                "trace_id": normalized_trace_id, "timecode_window": timecode_window}
    digest = hashlib.sha256(json.dumps(snapshot, sort_keys=True, separators=(",", ":"), default=str).encode()).hexdigest()
    return {"prompt": normalized_prompt, "final_prompt": normalized_prompt, "negative_prompt": negative_prompt or "",
            "snapshot": snapshot, "snapshot_hash": digest, "compiler_version": COMPILER_VERSION,
            "normalization_version": NORMALIZATION_VERSION, "final_prompt_sha256": prompt_sha256,
            "source_map": source_map, "seed": seed, "aspect_ratio": ratio, "normalization": normalization,
            "anchor_refs": anchor_refs, "anchor_status": anchor_status,
            "project_id": snapshot["project_id"], "scene_id": scene_id, "shot_id": shot_id, "trace_id": normalized_trace_id}
