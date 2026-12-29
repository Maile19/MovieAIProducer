from __future__ import annotations

import os
import re
from pathlib import Path
from typing import Any

from backend.app.domain.catalog import (
    CAMERA_MATRIX,
    COMPOSITION_MATRIX,
    LENS_MATRIX,
    LIGHTING_MATRIX,
    SPEED_MATRIX,
    STYLE_CATALOG,
)
from backend.app.domain.screenwriter import PolyaScreenwriterEngine
from backend.app.domain.time_segments import format_timestamp_tenths

MIN_FLOW_CLIP_SECONDS = 4.0
MAX_PACKED_CLIP_SECONDS = 8.0

_INTERNAL_CODE_RE = re.compile(
    r"\s*\(?\s*#(?:Cam|Lens|Comp|Light|Act|Speed|Style|State)\s*\d+\s*\)?",
    re.IGNORECASE,
)
_SFX_TAG_RE = re.compile(r"\[SFX:[^\]]*\]", re.IGNORECASE)
_LANE_PREFIX_RE = re.compile(
    r"\b(?:VISUAL|ATMOS|CAMERA|AUDIO|TRANSITION|CONTINUITY|CONTINUITY_DELTA|Pacing|Beat|Subtext|Act\s+\d+)\s*:\s*",
    re.IGNORECASE,
)
_INLINE_AUDIO_RE = re.compile(
    r"\b(?:foley|ambience|sfx|dialogue(?:\s+cue)?)\s*:\s*[^;|.]*",
    re.IGNORECASE,
)
_TIMECODE_AT_RE = re.compile(r"@\d{2}:\d{2}\.\d-\d{2}:\d{2}\.\d")
_COLD_OPEN_RE = re.compile(r"\[COLD OPEN\]", re.IGNORECASE)

_SPEED_PROSE: dict[str, str] = {
    "#Speed 01": "locked-off static frame with subtle breathing and atmospheric micro-motion",
    "#Speed 02": "gentle, organic floating camera drift with natural unhurried pacing",
    "#Speed 03": "smooth, deliberate cinematic dolly motion with steady narrative pacing",
    "#Speed 04": "high-speed kinetic camera tracking, rapid action choreography, subtle motion blur",
    "#Speed 05": "hyper-kinetic burst motion with crisp high-shutter kinetic energy and time-ramped impact",
}


def _lookup(catalog: list[dict[str, str]], code: str | None) -> dict[str, str]:
    clean = (code or "").strip()
    for item in catalog:
        if item.get("code", "").lower() == clean.lower():
            return item
    return {}


def _slugify(value: str) -> str:
    slug = re.sub(r"[^a-z0-9]+", "_", (value or "").lower()).strip("_")
    return slug or "entity"


def sanitize_external_prose(text: str | None) -> str:
    if not text:
        return ""
    cleaned = _SFX_TAG_RE.sub("", str(text))
    cleaned = _COLD_OPEN_RE.sub("", cleaned)
    cleaned = _TIMECODE_AT_RE.sub("", cleaned)
    cleaned = _INLINE_AUDIO_RE.sub("", cleaned)
    cleaned = _LANE_PREFIX_RE.sub("", cleaned)
    cleaned = _INTERNAL_CODE_RE.sub("", cleaned)
    cleaned = re.sub(r"\s*[|;]+\s*", ", ", cleaned)
    cleaned = re.sub(r"\s+", " ", cleaned).strip(" ,.;")
    return cleaned


def resolve_local_media_path(url_or_key: str | None) -> Path | None:
    raw = str(url_or_key or "").strip()
    if not raw:
        return None
    media_root = Path(os.environ.get("FLOW_MEDIA_DIR", "/var/www/producer-media/images")).resolve()
    if raw.startswith("/media/images/"):
        rel = raw[len("/media/images/") :].lstrip("/")
    elif raw.startswith(str(media_root)):
        rel = raw[len(str(media_root)) :].lstrip("/")
    else:
        return None
    if not rel or ".." in Path(rel).parts:
        return None
    candidate = (media_root / rel).resolve()
    if not candidate.is_relative_to(media_root) or not candidate.is_file():
        return None
    return candidate


def _file_ext(path_or_url: str | None, default: str = "jpg") -> str:
    raw = str(path_or_url or "").split("?")[0].split("#")[0]
    if "." in raw:
        ext = raw.rsplit(".", 1)[-1].lower()
        if ext in ("jpg", "jpeg", "png", "webp"):
            return "jpg" if ext == "jpeg" else ext
    return default


def _collect_scene_text_corpus(scene: dict[str, Any], shots: list[dict[str, Any]]) -> str:
    meta = scene.get("scene_metadata") if isinstance(scene.get("scene_metadata"), dict) else {}
    parts = [
        str(scene.get("slugline") or ""),
        str(scene.get("narrative_goal") or ""),
        str(meta.get("speaking_character") or ""),
    ]
    for dl in meta.get("dialogue_lines") or []:
        if isinstance(dl, dict):
            parts.append(f"{dl.get('speaker', '')} {dl.get('line', '')}")
    for al in meta.get("action_lines") or []:
        parts.append(str(al or ""))
    for pp in meta.get("plant_phrases") or []:
        parts.append(str(pp or ""))
    for sh in shots:
        layers = sh.get("fg_bg_layers") if isinstance(sh.get("fg_bg_layers"), dict) else {}
        parts.append(str(sh.get("dialogue") or ""))
        parts.append(str(layers.get("prompt_override") or ""))
        for seg in layers.get("time_segments") or []:
            if isinstance(seg, dict):
                parts.append(str(seg.get("action") or ""))
                parts.append(str(seg.get("fg_description") or ""))
                parts.append(str(seg.get("bg_description") or ""))
    return " ".join(parts)


def _extract_bible_entities(bible: dict[str, Any] | None) -> list[tuple[str, str]]:
    if not isinstance(bible, dict):
        return []
    wr = bible.get("world_rules") if isinstance(bible.get("world_rules"), dict) else {}
    entities: list[tuple[str, str]] = []
    for key in ("units", "mechs", "vehicles", "creatures", "entities", "artifacts"):
        val = wr.get(key)
        if isinstance(val, list):
            for item in val:
                if isinstance(item, str) and item.strip():
                    entities.append((item.strip(), ""))
                elif isinstance(item, dict) and item.get("name"):
                    desc = str(item.get("description") or item.get("visual_anchor") or "").strip()
                    entities.append((str(item["name"]).strip(), desc))
        elif isinstance(val, dict):
            for k, v in val.items():
                if str(k).strip():
                    entities.append((str(k).strip(), str(v or "").strip()))
    return entities


def _match_character(char: dict[str, Any], corpus_low: str) -> str | None:
    name = str(char.get("name") or "").strip()
    if not name:
        return None
    if re.search(rf"\b{re.escape(name.lower())}\b", corpus_low):
        return "scene_text_exact"
    tokens = [t for t in re.split(r"[\s\-]+", name) if len(t) >= 3]
    for tok in tokens:
        if tok.lower() in ("commander", "doctor", "captain", "general", "lord", "lady"):
            continue
        if re.search(rf"\b{re.escape(tok.lower())}\b", corpus_low):
            return "scene_text_alias"
    return None


def _resolve_entities(
    *,
    scene: dict[str, Any],
    shots: list[dict[str, Any]],
    characters: list[dict[str, Any]],
    states_by_char: dict[str, list[dict[str, Any]]],
    bible: dict[str, Any] | None,
    total_acts: int,
) -> list[dict[str, Any]]:
    corpus = _collect_scene_text_corpus(scene, shots)
    corpus_low = corpus.lower()
    char_by_id = {str(c.get("id")): c for c in characters if c.get("id")}
    char_by_name = {str(c.get("name") or "").lower(): c for c in characters if c.get("name")}
    act_num = int(scene.get("act_number") or 1)
    default_state_num = PolyaScreenwriterEngine._resolve_act_to_state_number(act_num, total_acts) or 1
    default_state_code = f"#State 0{default_state_num}"

    ordered: dict[str, tuple[dict[str, Any], str, str | None]] = {}
    for sh in shots:
        layers = sh.get("fg_bg_layers") if isinstance(sh.get("fg_bg_layers"), dict) else {}
        for binding in layers.get("cast_bindings") or []:
            if not isinstance(binding, dict):
                continue
            cid = str(binding.get("character_id") or "")
            cname = str(binding.get("name") or "").lower()
            ch = char_by_id.get(cid) or char_by_name.get(cname)
            if ch and str(ch.get("id")) not in ordered:
                ordered[str(ch["id"])] = (
                    ch,
                    str(binding.get("match_source") or "cast_bindings"),
                    binding.get("state_code"),
                )

    for ch in characters:
        cid = str(ch.get("id") or "")
        if cid in ordered:
            continue
        source = _match_character(ch, corpus_low)
        if source:
            ordered[cid] = (ch, source, None)

    sheet_slots = (
        ("closeup", "closeup_image_url"),
        ("front", "front_image_url"),
        ("three_quarter", "three_quarter_image_url"),
        ("side", "side_image_url"),
        ("back", "back_image_url"),
        ("tpose", "tpose_image_url"),
        ("action", "action_image_url"),
        ("expression", "expression_image_url"),
    )

    entities: list[dict[str, Any]] = []
    for cid, (ch, match_source, bound_state_code) in ordered.items():
        name = str(ch.get("name") or "").strip()
        slug = _slugify(name)
        target_state_code = bound_state_code or default_state_code
        ch_states = states_by_char.get(cid, [])
        active_state = next(
            (s for s in ch_states if str(s.get("state_code") or "").upper() == target_state_code.upper()),
            ch_states[0] if ch_states else None,
        )

        anchor_bits = [sanitize_external_prose(ch.get("base_prompt"))]
        if active_state:
            if active_state.get("wardrobe"):
                anchor_bits.append(f"wearing {sanitize_external_prose(active_state['wardrobe'])}")
            if active_state.get("injuries_and_wear"):
                anchor_bits.append(sanitize_external_prose(active_state["injuries_and_wear"]))
            if active_state.get("expression_anchor"):
                anchor_bits.append(sanitize_external_prose(active_state["expression_anchor"]))
        visual_anchor = f"{name}: {', '.join(b for b in anchor_bits if b)}" if any(anchor_bits) else name

        ref_assets: list[dict[str, Any]] = []
        missing_assets: list[str] = []
        has_any_sheet = False
        for slot_name, col_name in sheet_slots:
            url = str(ch.get(col_name) or "").strip()
            if url:
                has_any_sheet = True
                ext = _file_ext(url)
                ref_assets.append(
                    {
                        "kind": "character_sheet",
                        "slot": slot_name,
                        "filename": f"char_{slug}_sheet_{slot_name}.{ext}",
                        "url": url,
                        "missing": False,
                    }
                )
        if not has_any_sheet:
            missing_assets.append("character_sheet")
            ref_assets.append(
                {
                    "kind": "character_sheet",
                    "slot": "front",
                    "filename": f"char_{slug}_sheet_front.jpg",
                    "url": None,
                    "missing": True,
                }
            )

        state_img = str(active_state.get("image_url") or "").strip() if active_state else ""
        state_slug = _slugify(target_state_code)
        if state_img:
            ext = _file_ext(state_img)
            ref_assets.append(
                {
                    "kind": "state_image",
                    "slot": target_state_code,
                    "filename": f"char_{slug}_{state_slug}.{ext}",
                    "url": state_img,
                    "missing": False,
                }
            )
        else:
            missing_assets.append("state_image")
            ref_assets.append(
                {
                    "kind": "state_image",
                    "slot": target_state_code,
                    "filename": f"char_{slug}_{state_slug}.jpg",
                    "url": None,
                    "missing": True,
                }
            )

        entities.append(
            {
                "character_id": cid,
                "name": name,
                "role": ch.get("role") or "CAST",
                "state_code": target_state_code,
                "visual_anchor": visual_anchor,
                "match_source": match_source,
                "ref_assets": ref_assets,
                "missing_assets": missing_assets,
            }
        )

    known_names = {e["name"].lower() for e in entities}
    mech_candidates = _extract_bible_entities(bible)
    for m_match in re.finditer(r"\b([A-Z][A-Za-z]+-(?:\d+|[IVX]+))\b", corpus):
        token = m_match.group(1)
        if token.lower() not in known_names and all(t[0].lower() != token.lower() for t in mech_candidates):
            mech_candidates.append((token, ""))

    for ent_name, ent_desc in mech_candidates:
        if ent_name.lower() in known_names:
            continue
        if not re.search(rf"\b{re.escape(ent_name.lower())}\b", corpus_low):
            continue
        known_names.add(ent_name.lower())
        slug = _slugify(ent_name)
        anchor = f"{ent_name}: {sanitize_external_prose(ent_desc)}" if ent_desc else f"{ent_name} (signature mech/entity)"
        entities.append(
            {
                "character_id": None,
                "name": ent_name,
                "role": "ENTITY",
                "state_code": None,
                "visual_anchor": anchor,
                "match_source": "world_entity_token",
                "ref_assets": [
                    {
                        "kind": "entity_reference",
                        "slot": "reference",
                        "filename": f"entity_{slug}_ref.jpg",
                        "url": None,
                        "missing": True,
                    }
                ],
                "missing_assets": ["entity_reference"],
            }
        )

    return entities


def _build_audio_cue_sheet(shots: list[dict[str, Any]]) -> dict[str, Any]:
    cues: list[dict[str, Any]] = []
    lines: list[str] = []
    offset = 0.0

    for sh in shots:
        shot_num = int(sh.get("shot_number") or 0)
        shot_dur = float(sh.get("duration_seconds") or 0.0)
        layers = sh.get("fg_bg_layers") if isinstance(sh.get("fg_bg_layers"), dict) else {}
        segs = layers.get("time_segments") or []
        audio_lead = layers.get("audio_lead_seconds")

        if segs:
            for seg in segs:
                if not isinstance(seg, dict):
                    continue
                s_abs = round(offset + float(seg.get("start_sec") or 0.0), 2)
                e_abs = round(offset + float(seg.get("end_sec") or 0.0), 2)
                tc = f"[{format_timestamp_tenths(s_abs)}-{format_timestamp_tenths(e_abs)}]"
                dlg = str(seg.get("dialogue") or "").strip()
                ds = seg.get("dialogue_start_sec")
                de = seg.get("dialogue_end_sec")
                dlg_win = None
                if dlg and ds is not None and de is not None:
                    dlg_win = (
                        f"@{format_timestamp_tenths(offset + float(seg.get('start_sec') or 0.0) + float(ds))}"
                        f"-{format_timestamp_tenths(offset + float(seg.get('start_sec') or 0.0) + float(de))}"
                    )
                amb = str(seg.get("ambience") or "").strip()
                fol = str(seg.get("foley") or "").strip()
                sfx = str(seg.get("sfx") or "").strip()
                tr = str(seg.get("transition_type") or sh.get("transition_type") or "NONE").upper()
                cue = {
                    "shot_number": shot_num,
                    "start_sec": s_abs,
                    "end_sec": e_abs,
                    "timecode": tc,
                    "dialogue": dlg or None,
                    "dialogue_window": dlg_win,
                    "ambience": amb or None,
                    "foley": fol or None,
                    "sfx": sfx or None,
                    "transition_type": tr,
                    "audio_lead_seconds": audio_lead,
                }
                cues.append(cue)
                parts = [f"Shot {shot_num} {tc}"]
                if dlg:
                    parts.append(f'Dialogue: "{dlg}"' + (f" ({dlg_win})" if dlg_win else ""))
                if amb:
                    parts.append(f"Ambience: {amb}")
                if fol:
                    parts.append(f"Foley: {fol}")
                if sfx:
                    parts.append(f"SFX: {sfx}")
                if tr != "NONE":
                    lead_txt = f" (lead {audio_lead}s)" if audio_lead is not None else ""
                    parts.append(f"Transition: {tr}{lead_txt}")
                lines.append(" | ".join(parts))
        else:
            s_abs = round(offset, 2)
            e_abs = round(offset + shot_dur, 2)
            tc = f"[{format_timestamp_tenths(s_abs)}-{format_timestamp_tenths(e_abs)}]"
            dlg = str(sh.get("dialogue") or "").strip()
            tr = str(sh.get("transition_type") or "NONE").upper()
            cue = {
                "shot_number": shot_num,
                "start_sec": s_abs,
                "end_sec": e_abs,
                "timecode": tc,
                "dialogue": dlg or None,
                "dialogue_window": None,
                "ambience": None,
                "foley": None,
                "sfx": None,
                "transition_type": tr,
                "audio_lead_seconds": audio_lead,
            }
            cues.append(cue)
            parts = [f"Shot {shot_num} {tc}"]
            if dlg:
                parts.append(f'Dialogue: "{dlg}"')
            if tr != "NONE":
                parts.append(f"Transition: {tr}")
            lines.append(" | ".join(parts))

        offset = round(offset + shot_dur, 4)

    return {"cues": cues, "formatted_text": "\n".join(lines)}


def _build_duration_audit(shots: list[dict[str, Any]], scene: dict[str, Any]) -> dict[str, Any]:
    short_shots: list[dict[str, Any]] = []
    intra_shot_beats: list[dict[str, Any]] = []
    packed_clips: list[dict[str, Any]] = []
    trim_notes: list[str] = []

    total_seconds = round(sum(float(s.get("duration_seconds") or 0.0) for s in shots), 2)
    if total_seconds <= 0:
        total_seconds = round(float(scene.get("duration_target") or 0.0), 2)

    cur_pack: list[dict[str, Any]] = []
    cur_dur = 0.0
    for sh in shots:
        sn = int(sh.get("shot_number") or 0)
        dur = round(float(sh.get("duration_seconds") or 0.0), 2)
        layers = sh.get("fg_bg_layers") if isinstance(sh.get("fg_bg_layers"), dict) else {}
        for idx, seg in enumerate(layers.get("time_segments") or [], start=1):
            if isinstance(seg, dict):
                seg_dur = round(float(seg.get("end_sec") or 0.0) - float(seg.get("start_sec") or 0.0), 2)
                intra_shot_beats.append(
                    {
                        "shot_number": sn,
                        "beat_index": idx,
                        "duration_seconds": seg_dur,
                        "parent_shot_duration": dur,
                    }
                )
        if 0 < dur < MIN_FLOW_CLIP_SECONDS:
            short_shots.append(
                {
                    "shot_number": sn,
                    "duration_seconds": dur,
                    "reason": f"Shot {sn} ({dur}s) is below {MIN_FLOW_CLIP_SECONDS}s Flow minimum clip duration.",
                }
            )
            trim_notes.append(
                f"Shot {sn} is {dur}s (<{MIN_FLOW_CLIP_SECONDS}s): generate as a {MIN_FLOW_CLIP_SECONDS}s clip or pack with adjacent shot and trim at {dur}s."
            )
        if cur_pack and cur_dur + dur > MAX_PACKED_CLIP_SECONDS:
            packed_clips.append(
                {
                    "shot_numbers": [x["shot_number"] for x in cur_pack],
                    "duration_seconds": round(cur_dur, 2),
                }
            )
            cur_pack = []
            cur_dur = 0.0
        cur_pack.append({"shot_number": sn, "duration_seconds": dur})
        cur_dur += dur

    if cur_pack:
        packed_clips.append(
            {
                "shot_numbers": [x["shot_number"] for x in cur_pack],
                "duration_seconds": round(cur_dur, 2),
            }
        )

    return {
        "total_seconds": total_seconds,
        "min_clip_seconds": MIN_FLOW_CLIP_SECONDS,
        "short_shots": short_shots,
        "intra_shot_beats": intra_shot_beats,
        "packed_clips": packed_clips,
        "trim_notes": trim_notes,
    }


def _build_visual_prompt(
    *,
    project: dict[str, Any],
    bible: dict[str, Any] | None,
    scene: dict[str, Any],
    shots: list[dict[str, Any]],
    entities: list[dict[str, Any]],
) -> tuple[str, str]:
    style_params = bible.get("style_parameters") if isinstance(bible, dict) and isinstance(bible.get("style_parameters"), dict) else {}
    world_rules = bible.get("world_rules") if isinstance(bible, dict) and isinstance(bible.get("world_rules"), dict) else {}

    style_code = str(style_params.get("master_style_code") or project.get("target_style_code") or "#Style 01")
    style_item = _lookup(STYLE_CATALOG, style_code)
    style_name = style_item.get("name") or "Cinematic Film"
    aesthetic = str(style_params.get("aesthetic_directives") or style_item.get("aesthetic_directives") or "").strip()
    color_grade = str(style_params.get("color_grade_emulation") or style_item.get("color_grade_emulation") or "").strip()
    aspect_ratio = str(project.get("aspect_ratio") or "16:9")

    first_shot = shots[0] if shots else {}
    light_item = _lookup(LIGHTING_MATRIX, first_shot.get("light_code"))
    cam_item = _lookup(CAMERA_MATRIX, first_shot.get("camera_code"))
    lens_item = _lookup(LENS_MATRIX, first_shot.get("lens_code"))
    comp_item = _lookup(COMPOSITION_MATRIX, first_shot.get("comp_code"))

    style_bits = [f"{style_name} visual style", f"{aspect_ratio} widescreen"]
    if aesthetic:
        style_bits.append(sanitize_external_prose(aesthetic))
    if color_grade:
        style_bits.append(sanitize_external_prose(color_grade))
    if light_item:
        light_desc = sanitize_external_prose(light_item.get("technical_specifications") or "")
        style_bits.append(f"{light_item['name']} lighting" + (f" ({light_desc})" if light_desc else ""))
    style_anchor = f"Global Style & Lighting: {', '.join(b for b in style_bits if b)}."

    entity_anchors = " ".join(e["visual_anchor"] + "." for e in entities if e.get("visual_anchor"))
    entity_block = f"Characters & Key Entities: {entity_anchors}" if entity_anchors else ""

    slugline = sanitize_external_prose(scene.get("slugline"))
    goal = sanitize_external_prose(scene.get("narrative_goal"))
    env_setting = sanitize_external_prose(world_rules.get("setting") or world_rules.get("world_setting") or "")
    scene_header = f"Setting & Action: {slugline}. {goal}" if slugline else f"Setting & Action: {goal}"
    if env_setting and env_setting.lower() not in scene_header.lower():
        scene_header += f" Environment: {env_setting}."

    shot_beats: list[str] = []
    for sh in shots:
        sn = int(sh.get("shot_number") or 0)
        sh_cam = _lookup(CAMERA_MATRIX, sh.get("camera_code")) or cam_item
        sh_lens = _lookup(LENS_MATRIX, sh.get("lens_code")) or lens_item
        sh_comp = _lookup(COMPOSITION_MATRIX, sh.get("comp_code")) or comp_item
        sh_speed = _SPEED_PROSE.get(str(sh.get("speed_code") or "").strip(), "")

        layers = sh.get("fg_bg_layers") if isinstance(sh.get("fg_bg_layers"), dict) else {}
        segs = layers.get("time_segments") or []
        beat_texts: list[str] = []
        if segs:
            for seg in segs:
                if not isinstance(seg, dict):
                    continue
                seg_bits = [
                    sanitize_external_prose(seg.get("action")),
                    sanitize_external_prose(seg.get("atmosphere")),
                    sanitize_external_prose(seg.get("fg_description")),
                    sanitize_external_prose(seg.get("bg_description")),
                    sanitize_external_prose(seg.get("camera_motion")),
                    sanitize_external_prose(seg.get("framing")),
                    _SPEED_PROSE.get(str(seg.get("speed_code") or "").strip(), ""),
                ]
                seg_line = ", ".join(b for b in seg_bits if b)
                if seg_line:
                    beat_texts.append(seg_line)
        else:
            override = sanitize_external_prose(layers.get("prompt_override"))
            if override:
                beat_texts.append(override)

        optics_bits = [
            sh_cam.get("name", ""),
            sh_lens.get("name", ""),
            sh_comp.get("name", ""),
            sh_speed,
        ]
        optics = ", ".join(b for b in optics_bits if b)
        shot_body = "; ".join(beat_texts) if beat_texts else goal
        shot_beats.append(f"Shot {sn} ({optics}): {shot_body}." if optics else f"Shot {sn}: {shot_body}.")

    prompt_sections = [s for s in (style_anchor, entity_block, scene_header, " ".join(shot_beats)) if s]
    visual_prompt = sanitize_external_prose(" ".join(prompt_sections))

    neg_base = "blurry, low resolution, watermark, subtitles, on-screen text, deformed anatomy, extra limbs, jerky camera, temporal flicker, compression artifacts"
    custom_neg = sanitize_external_prose(world_rules.get("negative_prompts"))
    negative_prompt = f"{custom_neg}, {neg_base}" if custom_neg else neg_base
    return visual_prompt, negative_prompt


def build_manual_flow_package(
    *,
    project: dict[str, Any],
    bible: dict[str, Any] | None,
    scene: dict[str, Any],
    shots: list[dict[str, Any]],
    characters: list[dict[str, Any]],
    states_by_char: dict[str, list[dict[str, Any]]],
    assets: list[dict[str, Any]] | None = None,
) -> dict[str, Any]:
    treatment = (
        project.get("settings", {}).get("treatment")
        if isinstance(project.get("settings"), dict)
        else {}
    ) or {}
    acts = treatment.get("acts")
    total_acts = len(acts) if isinstance(acts, list) and acts else 4

    ordered_shots = sorted(shots, key=lambda s: int(s.get("shot_number") or 0))
    entities = _resolve_entities(
        scene=scene,
        shots=ordered_shots,
        characters=characters,
        states_by_char=states_by_char,
        bible=bible,
        total_acts=total_acts,
    )
    visual_prompt, negative_prompt = _build_visual_prompt(
        project=project,
        bible=bible,
        scene=scene,
        shots=ordered_shots,
        entities=entities,
    )
    audio_cue_sheet = _build_audio_cue_sheet(ordered_shots)
    duration_audit = _build_duration_audit(ordered_shots, scene)

    scene_num = int(scene.get("scene_number") or 1)
    shot_keyframes: list[dict[str, Any]] = []
    for sh in ordered_shots:
        sn = int(sh.get("shot_number") or 0)
        layers = sh.get("fg_bg_layers") if isinstance(sh.get("fg_bg_layers"), dict) else {}
        url = str(layers.get("preview_url") or "").strip()
        ext = _file_ext(url, default="png")
        shot_keyframes.append(
            {
                "shot_number": sn,
                "filename": f"scene{scene_num:02d}_shot{sn:02d}_keyframe.{ext}",
                "url": url or None,
                "missing": not bool(url),
            }
        )

    return {
        "project_id": str(project.get("id") or ""),
        "scene_id": str(scene.get("id") or ""),
        "scene_number": scene_num,
        "slugline": scene.get("slugline") or "",
        "visual_prompt": visual_prompt,
        "negative_prompt": negative_prompt,
        "audio_cue_sheet": audio_cue_sheet,
        "detected_entities": entities,
        "shot_keyframes": shot_keyframes,
        "duration_audit": duration_audit,
        "asset_count": len(assets or []),
    }
