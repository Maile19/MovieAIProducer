"""Deterministic canonical compiler for queued Google Flow image prompts."""
from __future__ import annotations

import hashlib
import json
import re
import secrets
from typing import Any

COMPILER_VERSION = "flow-image-v2"
NORMALIZATION_VERSION = "flow-prompt-normalization-v1"
CANONICAL_PROMPT_HASH_COLUMN = "final_prompt_sha256"
MAX_PROMPT_CHARS = 4000
FLOW_SEED_MAX = 2147483647
_SEED_TOKEN_RE = re.compile(r"\s*--seed:\s*\d+", re.IGNORECASE)


def resolve_flow_seed(*candidates: Any) -> int:
    """Resolve the single positive seed used by a Flow job.

    Explicit values (request seed, cast/DNA seed) win over generated values.
    Zero and non-positive seeds are treated as unspecified because Flow expects
    a positive 32-bit seed. Generated seeds stay inside the provider's range.
    """
    for value in candidates:
        if value is None or value == "":
            continue
        try:
            seed = int(value)
        except (TypeError, ValueError):
            continue
        if 0 < seed <= FLOW_SEED_MAX:
            return seed
    return secrets.randbelow(FLOW_SEED_MAX) + 1


def flow_seed_token(seed: int) -> str:
    """Canonical seed token embedded into the final Flow prompt."""
    return f"--seed: {int(seed)}"

ALLOWED_ASPECT_RATIOS = frozenset({"16:9", "3:4", "1:1", "9:16", "4:3", "3:2", "2:3", "21:9"})
API_ASPECT_RATIOS = ALLOWED_ASPECT_RATIOS
SUPPORTED_ASPECT_RATIOS = ALLOWED_ASPECT_RATIOS
CINEMATIC_RATIO_MAP = {"2.39:1": "16:9", "2.35:1": "16:9", "1.85:1": "16:9"}
_NULL_TOKENS = {"none", "null", "undefined"}


def _clean_text(value: Any) -> str:
    if value is None:
        return ""
    text = " ".join(str(value).split())
    return "" if text.lower() in _NULL_TOKENS else text


def _clean_tokens(value: Any) -> str:
    """Clean structured metadata tokens, dropping any standalone None/null/undefined tokens."""
    text = _clean_text(value)
    if not text:
        return ""
    parts = [tok for tok in text.split() if tok.lower() not in _NULL_TOKENS]
    return " ".join(parts)


def _normalize_aspect_ratio(aspect_ratio: str | None) -> dict[str, Any]:
    original = _clean_text(aspect_ratio).lower().replace(" ", "") or "16:9"
    remapped = CINEMATIC_RATIO_MAP.get(original, original)
    reason = ""
    if remapped != original:
        reason = f"Aspect ratio {original} remapped to {remapped}."
    if remapped not in SUPPORTED_ASPECT_RATIOS:
        reason = f"Aspect ratio {original} is not supported; defaulted to 16:9."
        remapped = "16:9"
    return {
        "version": NORMALIZATION_VERSION,
        "original_aspect_ratio": original,
        "normalized_aspect_ratio": remapped,
        "aspect_ratio_changed": remapped != original,
        "coercion_reason": reason,
    }


def _assemble_prompt(segments: list[tuple[int, str]], limit: int = MAX_PROMPT_CHARS) -> str:
    def render(items: list[tuple[int, str]]) -> str:
        return " ".join(text for _, text in items)

    text = render(segments)
    if len(text) <= limit:
        return text
    kept = list(segments)
    for priority in (0, 1, 2, 3, 4, 5):
        index = len(kept) - 1
        while index >= 0:
            if kept[index][0] == priority:
                kept.pop(index)
                text = render(kept)
                if len(text) <= limit:
                    return text
            index -= 1
    return render(kept)[:limit]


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
                              style: Any = None, rag: Any = None,
                              fold_negative: bool = False) -> dict[str, Any]:
    """Build normalized prompt plus deterministic, JSON-safe provenance."""
    scene, shot = scene or {}, shot or {}
    explicit_sources = {"dialogue": dialogue, "camera": camera, "character_dna": character_dna,
                        "state": state, "style": style, "rag": rag}
    mapped_sources = {"scene_scope": "", **{key: "" for key in explicit_sources}}
    supplied_sources = source_map or {}
    for key in mapped_sources:
        value = supplied_sources.get(key)
        if value is None and key != "scene_scope":
            value = explicit_sources[key]
        if value is None and key == "scene_scope":
            value = " ".join(
                part for part in (_clean_text(scene.get(name)) for name in ("slugline", "narrative_goal")) if part
            )
        # Provenance records the normalized text actually used for assembly.
        if key in ("scene_scope", "camera"):
            mapped_sources[key] = _clean_tokens(value)
        else:
            mapped_sources[key] = _clean_text(value)

    slugline = _clean_text(scene.get("slugline"))
    narrative_goal = _clean_text(scene.get("narrative_goal"))
    derived_scope = _clean_tokens(" ".join(p for p in (slugline, narrative_goal) if p))
    scene_meta = scene.get("scene_metadata") or {}
    if not isinstance(scene_meta, dict):
        scene_meta = {}
    environment_tone = _clean_text(scene_meta.get("environment_tone"))
    camera_codes = tuple(
        tok for tok in (_clean_tokens(shot.get(key)) for key in ("camera_code", "lens_code", "comp_code", "light_code")) if tok
    )
    derived_camera = " ".join(camera_codes)
    shot_scope = scope_mode == "shot_scope"
    scene_scope = scope_mode in ("scene_scope", "time_coded")
    raw_prompt_text = raw_prompt or ""
    if seed is not None:
        # The compiler owns the seed token. Strip any caller-supplied token
        # before assembly so stale or duplicated values cannot survive.
        raw_prompt_text = _SEED_TOKEN_RE.sub(" ", raw_prompt_text)
    raw_prompt_clean = _clean_text(raw_prompt_text)
    raw_lower = raw_prompt_clean.lower()

    segments: list[tuple[int, str]] = []
    seen: set[str] = set()

    def _is_covered(text: Any) -> bool:
        normalized = _clean_text(text)
        if not normalized:
            return True
        low = normalized.lower()
        if low in seen:
            return True
        if raw_lower and low in raw_lower:
            return True
        return any(low in existing for existing in seen)

    def add(text: Any, priority: int = 6) -> None:
        normalized = _clean_text(text)
        if not normalized:
            return
        low = normalized.lower()
        if low in seen:
            return
        seen.add(low)
        segments.append((priority, normalized))

    if mapped_sources["scene_scope"]:
        same_as_derived = bool(derived_scope and mapped_sources["scene_scope"].lower() == derived_scope.lower())
        if not (scene_scope or shot_scope) or (not (slugline or narrative_goal)) or not same_as_derived:
            if not _is_covered(mapped_sources["scene_scope"]):
                add(mapped_sources["scene_scope"], 5)

    if mapped_sources["dialogue"] and not _is_covered(mapped_sources["dialogue"]):
        add(mapped_sources["dialogue"], 4)

    if mapped_sources["camera"]:
        cam_tokens = [tok for tok in mapped_sources["camera"].split() if tok]
        uncovered_cam_tokens = [
            tok for tok in cam_tokens
            if tok.lower() not in raw_lower and not (shot_scope and tok in camera_codes)
        ]
        if uncovered_cam_tokens and not (shot_scope and _clean_tokens(mapped_sources["camera"]) == derived_camera):
            add(" ".join(uncovered_cam_tokens), 5)

    for key, priority in (("character_dna", 2), ("state", 3), ("style", 1), ("rag", 0)):
        if mapped_sources[key] and not _is_covered(mapped_sources[key]):
            add(mapped_sources[key], priority)

    if scene_scope:
        if slugline and not _is_covered(slugline):
            add(f"Scene: {slugline}.", 5)
        if narrative_goal and not _is_covered(narrative_goal):
            add(f"Environment and narrative: {narrative_goal}", 5)
        if environment_tone and not _is_covered(environment_tone):
            add(environment_tone, 5)
        if scope_mode == "time_coded" and timecode_window:
            start = _clean_tokens(timecode_window.get("start"))
            end = _clean_tokens(timecode_window.get("end"))
            if start or end:
                add(f"Timecode: {start}-{end}.", 5)

    if shot_scope:
        shot_fields: list[str] = []
        seen_shot_tokens: set[str] = set()
        shot_num = _clean_tokens(shot.get("shot_number"))
        action_desc = _clean_text(shot.get("action_description"))
        candidate_fields = [shot_num, *camera_codes, action_desc]
        for field in candidate_fields:
            if not field:
                continue
            f_low = field.lower()
            if f_low in seen_shot_tokens:
                continue
            if field in camera_codes and raw_lower and f_low in raw_lower:
                continue
            if field == action_desc and _is_covered(action_desc):
                continue
            seen_shot_tokens.add(f_low)
            shot_fields.append(field)
        if shot_fields:
            add("Shot: " + " | ".join(shot_fields))
        inherited_parts = [
            part for part in (slugline, narrative_goal)
            if part and not _is_covered(part)
        ]
        if inherited_parts:
            inherited = inherited_parts[0] + (f" — {inherited_parts[1]}" if len(inherited_parts) > 1 else "")
            add(f"Inherited scene: {inherited}", 5)

    add(raw_prompt_clean)
    if fold_negative and negative_prompt:
        neg_tokens = [tok.strip() for tok in str(negative_prompt).split(",") if tok.strip()]
        if neg_tokens and "strictly avoid:" not in raw_lower and "avoid:" not in raw_lower:
            add(f"Strictly avoid: {', '.join(neg_tokens[:12])}.", 4)
    seed_suffix = f" {flow_seed_token(seed)}" if seed is not None else ""
    prompt = _assemble_prompt(segments, limit=MAX_PROMPT_CHARS - len(seed_suffix))

    normalization = _normalize_aspect_ratio(aspect_ratio)
    ratio = normalization["normalized_aspect_ratio"]
    anchor_refs = anchors or []
    anchor_status = "present" if anchor_refs else "none"
    normalized_prompt = " ".join((prompt + seed_suffix).split())
    prompt_sha256 = hashlib.sha256(normalized_prompt.encode()).hexdigest()
    normalized_trace_id = trace_id or hashlib.sha256(
        json.dumps({"prompt": normalized_prompt, "scene_id": scene_id, "shot_id": shot_id}, sort_keys=True, separators=(",", ":")).encode()
    ).hexdigest()[:32]
    snapshot = {"compiler_version": COMPILER_VERSION, "normalization_version": NORMALIZATION_VERSION,
                "scope_mode": scope_mode, "raw_prompt": raw_prompt, "normalized_prompt": normalized_prompt,
                "final_prompt": normalized_prompt, "final_prompt_sha256": prompt_sha256,
                "negative_prompt": negative_prompt or "", "source_map": mapped_sources,
                "scene": scene, "shot": shot, "project": project or {},
                "project_id": project_id or (project or {}).get("project_id"), "scene_id": scene_id, "shot_id": shot_id,
                "seed": seed, "aspect_ratio": ratio, "normalization": normalization,
                "anchors": anchor_refs, "anchor_refs": anchor_refs, "anchor_status": anchor_status,
                "trace_id": normalized_trace_id, "timecode_window": timecode_window}
    digest = hashlib.sha256(json.dumps(snapshot, sort_keys=True, separators=(",", ":"), default=str).encode()).hexdigest()
    return {"prompt": normalized_prompt, "final_prompt": normalized_prompt, "negative_prompt": negative_prompt or "",
            "snapshot": snapshot, "snapshot_hash": digest, "compiler_version": COMPILER_VERSION,
            "normalization_version": NORMALIZATION_VERSION, "final_prompt_sha256": prompt_sha256,
            "source_map": mapped_sources, "seed": seed, "aspect_ratio": ratio, "normalization": normalization,
            "anchor_refs": anchor_refs, "anchor_status": anchor_status,
            "project_id": snapshot["project_id"], "scene_id": scene_id, "shot_id": shot_id, "trace_id": normalized_trace_id,
            "coercion_reason": normalization["coercion_reason"]}
