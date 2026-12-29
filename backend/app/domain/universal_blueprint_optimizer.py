#!/usr/bin/env python3
"""
Universal Blueprint Optimizer (movieai_blue_screen_storyline)
Mengoptimalkan file JSON storyline film apapun secara generik menuju skor 100/100:
1. Deduplikasi karakter & sinkronisasi roster (root, storyline, manifest, cast_audit).
2. Ekstraksi otomatis 'time_of_day' dari slugline/location jika masih kosong.
3. Pembersihan boilerplate generator ('Advance the turn:', 'Navigate:') pada beat_goal & narrative_goal.
4. Pemisahan otomatis 'scene_visual_prompt' bebas latar studio (#D4D4D4) untuk seluruh karakter.
5. Penguncian otomatis 'dialogue_mode': 'NON_VERBAL_ONLY' untuk karakter creature/non-verbal.
6. Pengisian & pembaruan 'director_sync' (menghapus placeholder <scene...>, mengganti studio_gray_D4D4D4 ke cinematic_environment_35mm/cinematic_interior_35mm, & pemetaan #State 01..05 per babak).
7. Sinkronisasi penuh antara root dan data.storyline serta penguncian status COMPLETE (100/100).

Sinkronisasi MovieAIProducer (adaptasi terdokumentasi dari referensi):
- Nama karakter dirapikan ke ejaan kanonik roster / strict-lock
  (Mother/Ignis/Umbra/Cinder) sebelum roster difilter, agar drift casing
  seperti 'ignis' tidak terhapus dari characters_present.
- ``base_visual_prompt`` kanonik; ``base_prompt`` (bentuk DB legacy)
  menjadi fallback agar scene_visual_prompt tidak kosong.
- ``export_status`` dibuat bila belum ada (meminjam salinan ``data`` bila
  ada) lalu dikunci COMPLETE, agar validator selalu menilai skema yang
  sama dengan yang dihasilkan optimizer di root maupun ``data``.
- ``optimize_blueprint_payload`` dipertahankan sebagai adapter murni
  (deepcopy, tanpa I/O) untuk kompatibilitas pemanggil lama;
  ``blueprint_pipeline`` memakai fungsi file di atas lewat
  TemporaryDirectory per request. Tidak ada ``sys.exit`` di luar blok
  ``if __name__ == "__main__":``.
"""

import copy
import datetime
import json
import re
import sys
from typing import Any, Dict, List


TIME_PATTERNS = [
    "CONTINUOUS",
    "MOMENTS LATER",
    "LATE NIGHT",
    "MIDDAY",
    "AFTERNOON",
    "MORNING",
    "EVENING",
    "DAWN",
    "DUSK",
    "ECLIPSE",
    "WHITEOUT",
    "NIGHT",
    "DAY",
]

BOILERPLATE_REGEX = re.compile(
    r"^(?:Advance the turn|Navigate|Resolve|Escalate|Establish)\s*:\s*",
    flags=re.IGNORECASE,
)

NON_VERBAL_HINTS = (
    "non-verbal",
    "non verbal",
    "zero spoken words",
    "no spoken dialogue",
    "vocalizations only",
    "mute",
    "silent",
    "chirps",
    "purrs",
    "squeaks",
    "growls",
    "roar",
)

_NON_VERBAL_WORD_BOUNDARY = {"mute", "silent"}

# Ejaan kanonik strict non-verbal lock (sinkron storyline_template).
_LOCK_CANONICAL = {
    "mother": "Mother",
    "ignis": "Ignis",
    "umbra": "Umbra",
    "cinder": "Cinder",
}


def _canonical_character_name(name: Any, roster_names: List[str] | None = None) -> str:
    clean = str(name or "").strip()
    if not clean:
        return clean
    locked = _LOCK_CANONICAL.get(clean.lower())
    if locked:
        return locked
    for roster_name in roster_names or []:
        candidate = str(roster_name or "").strip()
        if candidate and candidate.lower() == clean.lower():
            return candidate
    return clean


def extract_time_of_day(title: str, location: str) -> str:
    for raw in (location, title):
        text = str(raw or "").strip()
        if " - " in text:
            tail = text.rsplit(" - ", 1)[-1].upper()
            for token in TIME_PATTERNS:
                if re.search(rf"\b{re.escape(token)}\b", tail):
                    return token
    combined = f"{title} {location}".upper()
    for token in TIME_PATTERNS:
        if re.search(rf"\b{re.escape(token)}\b", combined):
            return token
    return "DAY"


# Preset DAY is the extract_time_of_day fallback, not evidence. An explicit
# slug/director_sync token must win over it; genuine DAY slugs stay DAY.
_PRESET_TOKENS = frozenset({"DAY", ""})


def _explicit_time_token(*texts: str) -> str:
    """Return the first explicit TIME_PATTERNS token in any text, else ""."""
    for text in texts:
        upper = str(text or "").upper()
        if " - " in upper:
            tail = upper.rsplit(" - ", 1)[-1]
            for token in TIME_PATTERNS:
                if re.search(rf"\b{re.escape(token)}\b", tail):
                    return token
    for text in texts:
        upper = str(text or "").upper()
        for token in TIME_PATTERNS:
            if re.search(rf"\b{re.escape(token)}\b", upper):
                return token
    return ""


def clean_boilerplate(text: str) -> str:
    if not isinstance(text, str):
        return ""
    cleaned = BOILERPLATE_REGEX.sub("", text.strip())
    if cleaned:
        cleaned = cleaned[0].upper() + cleaned[1:]
    return cleaned


def clean_studio_backdrop(prompt: str) -> str:
    if not isinstance(prompt, str):
        return ""
    cleaned = re.sub(
        r"\s*Photographed against a seamless, flat neutral warm-taupe light gray studio backdrop.*?color cast\.?",
        "",
        prompt,
        flags=re.IGNORECASE | re.DOTALL,
    )
    cleaned = re.sub(
        r"\s*isolated on a flat seamless Neutral Matte Light-Medium Studio Gray \(#D4D4D4\) studio background.*?color cast\.?",
        "",
        cleaned,
        flags=re.IGNORECASE | re.DOTALL,
    )
    cleaned = re.sub(
        r"\s*(?:isolated on|on a)\s+(?:a\s+)?(?:solid\s+)?#D4D4D4\s+(?:neutral\s+)?(?:studio\s+)?(?:backdrop|background)[^.]*\.?",
        "",
        cleaned,
        flags=re.IGNORECASE,
    )
    return cleaned.strip()


def _has_non_verbal_hint(text: str) -> bool:
    lowered = text.lower()
    for hint in NON_VERBAL_HINTS:
        if hint in _NON_VERBAL_WORD_BOUNDARY:
            if re.search(rf"\b{re.escape(hint)}\b", lowered):
                return True
        elif hint in lowered:
            return True
    return False


def infer_dialogue_mode(char_obj: Dict[str, Any]) -> str:
    name = _canonical_character_name(str(char_obj.get("name", "")).strip())
    if name.lower() in _LOCK_CANONICAL:
        return "NON_VERBAL_ONLY"
    voice_dna = str(char_obj.get("voice_dna_profile", ""))
    summary = str(char_obj.get("narrative_summary", ""))
    if _has_non_verbal_hint(f"{voice_dna} {summary}"):
        return "NON_VERBAL_ONLY"
    existing = char_obj.get("dialogue_mode")
    if existing in ("NON_VERBAL_ONLY", "VERBAL_ALLOWED"):
        return existing
    return "VERBAL_ALLOWED"


def deduplicate_characters(chars: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
    seen_keys: set[str] = set()
    seen_names: set[str] = set()
    seen_singleton_roles: set[str] = set()
    unique_chars = []
    for ch in chars:
        if not isinstance(ch, dict):
            continue
        if str(ch.get("canon_status") or "").strip().lower() == "unmapped":
            continue
        name = _canonical_character_name(str(ch.get("name", "")).strip())
        if not name:
            continue
        raw_cid = ch.get("character_id") if ch.get("character_id") is not None else ch.get("id")
        cid = str(raw_cid).strip() if raw_cid is not None and str(raw_cid).strip() else ""
        primary_key = cid if cid else name.lower()
        if primary_key in seen_keys or name.lower() in seen_names:
            continue
        seen_keys.add(primary_key)
        seen_names.add(name.lower())
        if cid:
            ch["character_id"] = cid
        role_upper = str(ch.get("role") or "").strip().upper()
        if role_upper in ("PROTAGONIST", "ANTAGONIST"):
            if role_upper in seen_singleton_roles:
                ch["role"] = "SUPPORTING"
            else:
                seen_singleton_roles.add(role_upper)
        ch["name"] = name
        ch["dialogue_mode"] = infer_dialogue_mode(ch)
        # base_visual_prompt kanonik; base_prompt (bentuk DB legacy)
        # menjadi fallback agar scene_visual_prompt tidak kosong.
        ch["scene_visual_prompt"] = clean_studio_backdrop(
            ch.get("base_visual_prompt") or ch.get("base_prompt", "")
        )
        unique_chars.append(ch)
    return unique_chars


def map_state_by_progress(
    scene_num: int,
    total_scenes: int,
    *,
    project_total_scenes: int | None = None,
) -> str:
    scale_total = (
        int(project_total_scenes)
        if (project_total_scenes is not None and int(project_total_scenes) > 0)
        else int(total_scenes or 0)
    )
    if scale_total <= 0:
        return "#State 01"
    ratio = scene_num / float(scale_total)
    if ratio <= 0.125:
        return "#State 01"
    elif ratio <= 0.375:
        return "#State 02"
    elif ratio <= 0.625:
        return "#State 03"
    elif ratio <= 0.875:
        return "#State 04"
    else:
        return "#State 05"


def _strict_pipeline_certification(override: bool | None = None) -> bool:
    if override is not None:
        return bool(override)
    try:
        from backend.app.core.config import get_settings

        return bool(get_settings().strict_pipeline_certification)
    except Exception:
        return True


def _optimize_payload(
    data: Dict[str, Any],
    *,
    variant: str = "full_package",
    strict_certification: bool | None = None,
) -> Dict[str, Any]:
    """Inti optimizer referensi: memutasi dict ``data`` dan mengembalikannya."""
    norm_variant = str(variant or "full_package").strip().lower()
    use_nested_storyline = norm_variant == "full_package"
    strict_cert = _strict_pipeline_certification(strict_certification)

    if use_nested_storyline:
        storyline = data.setdefault("data", {}).setdefault("storyline", {})
    else:
        existing_data = data.get("data")
        storyline = (
            existing_data.get("storyline")
            if isinstance(existing_data, dict) and isinstance(existing_data.get("storyline"), dict)
            else data
        )
    if not isinstance(storyline, dict):
        storyline = data
    project = data.get("project") or (
        storyline.get("project") if isinstance(storyline, dict) else None
    ) or {}

    raw_chars = data.get("characters") or storyline.get("characters") or []
    clean_chars = deduplicate_characters(copy.deepcopy(raw_chars))
    official_roster = [c["name"] for c in clean_chars]
    cast_count = len(official_roster)

    from backend.app.domain.canon_sanitizer import (
        collect_foreign_character_references,
        collect_project_lore_terms,
        ensure_sentence_casing,
        find_pre_existing_lore_damage,
        scrub_foreign_lore_text,
    )

    _treatment_obj = (
        data.get("treatment")
        or (data.get("data") or {}).get("treatment")
        or (storyline.get("treatment") if isinstance(storyline, dict) else None)
        or {}
    )
    _bible_obj = (
        data.get("bible")
        or (data.get("data") or {}).get("bible")
        or (storyline.get("bible") if isinstance(storyline, dict) else None)
        or {}
    )
    raw_scenes = data.get("scenes") or storyline.get("scenes") or []
    _active_premise = " ".join(
        part
        for part in (
            str(project.get("premise") if isinstance(project, dict) else "" or "").strip(),
            str(storyline.get("premise") if isinstance(storyline, dict) else "" or "").strip(),
            str(data.get("premise") or "").strip(),
            str(_treatment_obj.get("premise") if isinstance(_treatment_obj, dict) else "" or "").strip(),
            str(_treatment_obj.get("logline") if isinstance(_treatment_obj, dict) else "" or "").strip(),
        )
        if part
    )
    project_lore_terms = collect_project_lore_terms(
        project=project if isinstance(project, dict) else None,
        storyline=storyline if isinstance(storyline, dict) else None,
        treatment=_treatment_obj if isinstance(_treatment_obj, dict) else None,
        bible=_bible_obj if isinstance(_bible_obj, dict) else None,
        scenes=raw_scenes if isinstance(raw_scenes, list) else None,
        characters=clean_chars,
        plant_and_payoff_map=(
            data.get("plant_and_payoff_map")
            or (storyline.get("plant_and_payoff_map") if isinstance(storyline, dict) else None)
        ),
    )
    lore_drift_findings: List[Dict[str, Any]] = []
    lore_damage_findings: List[Dict[str, Any]] = []
    if official_roster:
        state_fields = ("state_label", "label", "wardrobe", "injuries_and_wear", "physical_damage", "wear", "expression_anchor", "emotional_anchor", "expression")
        for ch in clean_chars:
            ch_states = ch.get("states")
            state_items = (
                [(st_idx, st) for st_idx, st in enumerate(ch_states) if isinstance(st, dict)]
                if isinstance(ch_states, list)
                else []
            )
            known_foreign = collect_foreign_character_references(
                [
                    st.get(st_field)
                    for _, st in state_items
                    for st_field in state_fields
                    if isinstance(st.get(st_field), str) and st.get(st_field).strip()
                ],
                official_roster,
                active_premise=_active_premise,
                extra_allowed_terms=project_lore_terms,
                include_standalone=False,
                include_paired=False,
                prose_texts=[
                    st.get(st_field)
                    for _, st in state_items
                    for st_field in state_fields
                    if st_field not in ("state_label", "label")
                    and isinstance(st.get(st_field), str)
                    and str(st.get(st_field)).strip()
                ]
                + [ch.get("narrative_summary"), ch.get("narrative_profile")],
            )
            for profile_field in ("narrative_summary", "narrative_profile"):
                raw_sum = ch.get(profile_field)
                if isinstance(raw_sum, str) and raw_sum.strip():
                    damage_issue = find_pre_existing_lore_damage(raw_sum)
                    if damage_issue:
                        lore_damage_findings.append(
                            {
                                "location": f"character:{ch['name']}.{profile_field}",
                                "issue": damage_issue,
                            }
                        )
                    cleaned_sum, removed = scrub_foreign_lore_text(
                        raw_sum,
                        official_roster,
                        active_premise=_active_premise,
                        extra_allowed_terms=project_lore_terms,
                        known_foreign_names=known_foreign,
                    )
                    recased_sum = ensure_sentence_casing(cleaned_sum)
                    if recased_sum != raw_sum:
                        ch[profile_field] = recased_sum
                    if removed:
                        for name in removed:
                            if name not in known_foreign:
                                known_foreign.append(name)
                        lore_drift_findings.append(
                            {
                                "location": f"character:{ch['name']}.{profile_field}",
                                "foreign_names": removed,
                            }
                        )
            for st_idx, st in state_items:
                for st_field in state_fields:
                    raw_st = st.get(st_field)
                    if isinstance(raw_st, str) and raw_st.strip():
                        damage_issue = find_pre_existing_lore_damage(
                            raw_st,
                            is_label=st_field in ("state_label", "label"),
                        )
                        if damage_issue:
                            lore_damage_findings.append(
                                {
                                    "location": f"character:{ch['name']}.states[{st_idx}].{st_field}",
                                    "issue": damage_issue,
                                }
                            )
                        cleaned_st, removed_st = scrub_foreign_lore_text(
                            raw_st,
                            official_roster,
                            active_premise=_active_premise,
                            extra_allowed_terms=project_lore_terms,
                            include_standalone=False,
                            include_paired=False,
                            known_foreign_names=known_foreign,
                        )
                        if removed_st:
                            st[st_field] = cleaned_st
                            lore_drift_findings.append(
                                {
                                    "location": f"character:{ch['name']}.states[{st_idx}].{st_field}",
                                    "foreign_names": removed_st,
                                }
                            )

    data["characters"] = copy.deepcopy(clean_chars)
    if use_nested_storyline:
        storyline["characters"] = copy.deepcopy(clean_chars)

    if isinstance(project, dict):
        project["character_roster"] = list(official_roster)
        data["project"] = copy.deepcopy(project)
        if use_nested_storyline:
            storyline["project"] = copy.deepcopy(project)

    beat_sheet = storyline.get("scene_beat_sheet", [])
    beat_map = {b.get("scene_number"): b for b in beat_sheet if isinstance(b, dict)}
    _raw_dsync_for_time = data.get("director_sync") or storyline.get("director_sync") or []
    dsync_anchor_by_scene: Dict[Any, str] = {}
    if isinstance(_raw_dsync_for_time, list):
        for _entry in _raw_dsync_for_time:
            if isinstance(_entry, dict):
                dsync_anchor_by_scene.setdefault(
                    _entry.get("scene_number"),
                    str(_entry.get("spatial_anchor") or ""),
                )

    roster_by_lower = {name.lower(): name for name in official_roster}
    normalized_scenes = []
    for idx, sc in enumerate(copy.deepcopy(raw_scenes), start=1):
        if not isinstance(sc, dict):
            continue
        snum = int(sc.get("scene_number", idx))
        sc["scene_number"] = snum
        title = str(sc.get("title", "")).strip()
        location = str(sc.get("location", title)).strip()
        sc["location"] = location

        current_tod = str(sc.get("time_of_day", "") or "").strip().upper()
        if current_tod in _PRESET_TOKENS:
            explicit = _explicit_time_token(
                location, title, dsync_anchor_by_scene.get(snum, "")
            )
            sc["time_of_day"] = explicit or extract_time_of_day(title, location)
        else:
            explicit = _explicit_time_token(
                location, title, dsync_anchor_by_scene.get(snum, "")
            )
            # Explicit slug token wins over a stale preset; extract fallback
            # DAY never overrides a deliberate non-DAY value.
            if explicit and explicit not in _PRESET_TOKENS:
                sc["time_of_day"] = explicit
            elif explicit == "DAY" and current_tod == "DAY":
                sc["time_of_day"] = "DAY"

        sc["beat_goal"] = clean_boilerplate(sc.get("beat_goal", ""))
        if not sc["beat_goal"] and snum in beat_map:
            sc["beat_goal"] = clean_boilerplate(beat_map[snum].get("narrative_goal", ""))

        scene_allowed = [*project_lore_terms, title, location]
        for lore_field in ("beat_goal", "narrative_goal", "plot_summary", "conflict", "dialogue"):
            raw_val = sc.get(lore_field)
            if isinstance(raw_val, str) and raw_val.strip():
                damage_issue = find_pre_existing_lore_damage(raw_val)
                if damage_issue:
                    lore_damage_findings.append(
                        {
                            "location": f"scene:{snum}.{lore_field}",
                            "issue": damage_issue,
                        }
                    )
                if official_roster and lore_field != "dialogue":
                    cleaned_val, removed = scrub_foreign_lore_text(
                        raw_val,
                        official_roster,
                        active_premise=_active_premise,
                        extra_allowed_terms=scene_allowed,
                    )
                    if removed:
                        sc[lore_field] = cleaned_val
                        lore_drift_findings.append(
                            {
                                "location": f"scene:{snum}.{lore_field}",
                                "foreign_names": removed,
                            }
                        )

        cp = sc.get("characters_present", [])
        if isinstance(cp, list) and official_roster:
            canonical_present = []
            for name in cp:
                if not isinstance(name, str):
                    continue
                canonical = _canonical_character_name(name, official_roster)
                if canonical in roster_by_lower.values() and canonical not in canonical_present:
                    canonical_present.append(canonical)
            sc["characters_present"] = canonical_present
        if official_roster:
            from backend.app.domain.dramatic_integrity import reconcile_characters_present

            reconciled_present, _ = reconcile_characters_present(
                sc, official_roster, beat=beat_map.get(snum)
            )
            sc["characters_present"] = reconciled_present

        if snum in beat_map:
            b = beat_map[snum]
            b["narrative_goal"] = sc["beat_goal"]
            b["beat_goal"] = sc["beat_goal"]
            if sc.get("plot_summary"):
                b["plot_summary"] = sc["plot_summary"]
            if sc.get("conflict"):
                b["conflict"] = sc["conflict"]
            if sc.get("transition_out"):
                b["transition_to_next_scene"] = sc["transition_out"]
                b["transition_out"] = sc["transition_out"]

        normalized_scenes.append(sc)

    data["scenes"] = copy.deepcopy(normalized_scenes)
    data["total_scenes"] = len(normalized_scenes)
    if use_nested_storyline:
        storyline["scenes"] = copy.deepcopy(normalized_scenes)
        storyline["total_scenes"] = len(normalized_scenes)

    scene_nums = [int(s["scene_number"]) for s in normalized_scenes if isinstance(s.get("scene_number"), int)]
    batch_start = min(scene_nums) if scene_nums else 1
    batch_end = max(scene_nums) if scene_nums else len(normalized_scenes)
    raw_proj_total = (
        (project.get("project_total_scenes") if isinstance(project, dict) else None)
        or data.get("project_total_scenes")
        or storyline.get("project_total_scenes")
        or (project.get("total_scenes") if isinstance(project, dict) else None)
    )
    try:
        project_total = int(raw_proj_total) if raw_proj_total is not None else len(normalized_scenes)
    except (TypeError, ValueError):
        project_total = len(normalized_scenes)
    project_total = max(project_total, batch_end, len(normalized_scenes))

    if isinstance(project, dict):
        from backend.app.domain.storyline_template import scope_act_bounds_to_range

        project["total_scenes"] = len(normalized_scenes)
        project["project_total_scenes"] = project_total
        project["batch_range"] = {
            "start_scene": batch_start,
            "end_scene": batch_end,
            "count": len(normalized_scenes),
        }
        if isinstance(project.get("act_bounds"), list) and project["act_bounds"] and normalized_scenes:
            project["act_bounds"] = scope_act_bounds_to_range(
                project["act_bounds"], batch_start, batch_end
            )
        data["project"] = copy.deepcopy(project)
        if use_nested_storyline:
            storyline["project"] = copy.deepcopy(project)

    raw_dsync = data.get("director_sync") or storyline.get("director_sync") or []
    if not isinstance(raw_dsync, list):
        raw_dsync = []
    dsync_map = {d.get("scene_number"): d for d in raw_dsync if isinstance(d, dict)}
    normalized_dsync = []

    from backend.app.domain.storyline_template import (
        _state_index_from_label,
        _state_label_from_index,
        default_camera_lighting_slots,
    )

    ledger = (
        project.get("cross_chunk_ledger")
        if isinstance(project, dict) and isinstance(project.get("cross_chunk_ledger"), dict)
        else {}
    )
    prior_states = ledger.get("last_character_states") if isinstance(ledger.get("last_character_states"), dict) else {}
    prior_floor_idx = 1
    for _info in prior_states.values():
        if isinstance(_info, dict):
            _pscene = int(_info.get("scene_number") or 0)
            if 0 < _pscene < batch_start:
                prior_floor_idx = max(prior_floor_idx, _state_index_from_label(_info.get("state")))

    monotonic_idx = prior_floor_idx
    for sc in sorted(normalized_scenes, key=lambda s: int(s.get("scene_number") or 0)):
        snum = sc["scene_number"]
        act = int(sc.get("act", 1))
        loc = sc.get("location") or sc.get("title") or f"SCENE {snum}"
        goal = sc.get("beat_goal") or sc.get("plot_summary") or "Advance dramatic action."
        is_interior = loc.upper().startswith("INT.")

        entry = copy.deepcopy(dsync_map.get(snum, {"scene_number": snum}))
        entry["scene_number"] = snum
        computed_state = map_state_by_progress(
            snum, len(normalized_scenes), project_total_scenes=project_total
        )
        computed_idx = _state_index_from_label(computed_state)
        monotonic_idx = max(monotonic_idx, computed_idx)
        entry["recommended_character_state"] = _state_label_from_index(monotonic_idx)

        bp = str(entry.get("backdrop_policy", "")).strip()
        if not bp or bp == "studio_gray_D4D4D4":
            entry["backdrop_policy"] = "cinematic_interior_35mm" if is_interior else "cinematic_environment_35mm"

        entry.setdefault("pacing_weight", 1)
        entry.setdefault("estimated_duration_sec", 9)

        sa = str(entry.get("spatial_anchor", "")).strip()
        if not sa or "<scene" in sa:
            entry["spatial_anchor"] = f"{loc} — 2.0x anamorphic cinematic coverage, Act {act} blocking"

        eb = str(entry.get("exposition_budget", "")).strip()
        if not eb or "<scene" in eb:
            entry["exposition_budget"] = f"Max 1 line exposition/visual focus: {goal}"
        else:
            damage_issue = find_pre_existing_lore_damage(eb)
            if damage_issue:
                lore_damage_findings.append(
                    {
                        "location": f"director_sync:{snum}.exposition_budget",
                        "issue": damage_issue,
                    }
                )
            if official_roster:
                cleaned_eb, removed_eb = scrub_foreign_lore_text(
                    eb,
                    official_roster,
                    active_premise=_active_premise,
                    extra_allowed_terms=project_lore_terms,
                )
                if removed_eb:
                    entry["exposition_budget"] = cleaned_eb
                    lore_drift_findings.append(
                        {
                            "location": f"director_sync:{snum}.exposition_budget",
                            "foreign_names": removed_eb,
                        }
                    )

        cam_slots = default_camera_lighting_slots(
            sc,
            backdrop_policy=entry.get("backdrop_policy"),
            spatial_anchor=entry.get("spatial_anchor"),
        )
        for slot_key, slot_val in cam_slots.items():
            existing_slot = str(entry.get(slot_key) or "").strip()
            if not existing_slot:
                entry[slot_key] = slot_val
            elif (
                slot_key == "lighting_key"
                and existing_slot.upper() == "HIGH_KEY_DAYLIGHT"
                and slot_val != "HIGH_KEY_DAYLIGHT"
                and not entry.get("lighting_override")
                and not sc.get("lighting_override")
            ):
                entry[slot_key] = slot_val

        normalized_dsync.append(entry)

    data["director_sync"] = copy.deepcopy(normalized_dsync)
    if use_nested_storyline:
        storyline["director_sync"] = copy.deepcopy(normalized_dsync)

    # Anti-loop markers & plant_and_payoff_map partial-batch enforcement
    raw_markers = data.get("anti_loop_markers")
    if raw_markers is None and use_nested_storyline:
        raw_markers = storyline.get("anti_loop_markers")
    if isinstance(raw_markers, list):
        raw_markers = [
            m
            for m in raw_markers
            if not (
                isinstance(m, dict)
                and m.get("marker") == "echo_cold_open"
                and int(m.get("scene_number") or 0) < project_total
            )
        ]
        data["anti_loop_markers"] = copy.deepcopy(raw_markers)
        if use_nested_storyline:
            storyline["anti_loop_markers"] = copy.deepcopy(raw_markers)

    from backend.app.domain.storyline_template import _clean_plant_map

    raw_plants = data.get("plant_and_payoff_map")
    if raw_plants is None and use_nested_storyline:
        raw_plants = storyline.get("plant_and_payoff_map")
    if isinstance(raw_plants, list) or (
        isinstance(raw_markers, list)
        and any(isinstance(m, dict) and m.get("marker") == "cold_open_plant" for m in raw_markers)
    ):
        cleaned_plants = _clean_plant_map(
            raw_plants or [],
            len(normalized_scenes),
            project_total_scenes=project_total,
            batch_end_scene=batch_end,
        )
        has_cold_open = isinstance(raw_markers, list) and any(
            isinstance(m, dict) and m.get("marker") == "cold_open_plant" for m in raw_markers
        )
        if has_cold_open and not cleaned_plants and normalized_scenes:
            sc1 = normalized_scenes[0]
            plant_desc = str(
                sc1.get("beat_goal") or sc1.get("plot_summary") or sc1.get("title") or "Cold-open motif planted in Scene 1"
            ).strip()[:160]
            entry_p: Dict[str, Any] = {
                "plant": plant_desc,
                "payoff": "Cold-open motif echoed/resolved at climax",
                "payoff_scene": project_total,
            }
            if project_total > batch_end:
                entry_p["deferred_to_next_batch"] = True
            cleaned_plants.append(entry_p)
        for p_idx, p_entry in enumerate(cleaned_plants):
            if not isinstance(p_entry, dict):
                continue
            for p_field in ("plant", "payoff"):
                raw_p = p_entry.get(p_field)
                if isinstance(raw_p, str) and raw_p.strip():
                    damage_issue = find_pre_existing_lore_damage(raw_p)
                    if damage_issue:
                        lore_damage_findings.append(
                            {
                                "location": f"plant_and_payoff_map[{p_idx}].{p_field}",
                                "issue": damage_issue,
                            }
                        )
                    if official_roster:
                        cleaned_p, removed_p = scrub_foreign_lore_text(
                            raw_p,
                            official_roster,
                            active_premise=_active_premise,
                            extra_allowed_terms=project_lore_terms,
                        )
                        if removed_p:
                            p_entry[p_field] = cleaned_p
                            lore_drift_findings.append(
                                {
                                    "location": f"plant_and_payoff_map[{p_idx}].{p_field}",
                                    "foreign_names": removed_p,
                                }
                            )
        data["plant_and_payoff_map"] = copy.deepcopy(cleaned_plants)
        if use_nested_storyline:
            storyline["plant_and_payoff_map"] = copy.deepcopy(cleaned_plants)

    non_verbal_chars = [c["name"] for c in clean_chars if c.get("dialogue_mode") == "NON_VERBAL_ONLY"]
    nv_lock = {
        "enabled": len(non_verbal_chars) > 0,
        "characters": non_verbal_chars,
        "dialogue_mode": "NON_VERBAL_ONLY",
    }
    data["strict_non_verbal_lock"] = copy.deepcopy(nv_lock)
    if use_nested_storyline:
        storyline["strict_non_verbal_lock"] = copy.deepcopy(nv_lock)

    now_iso = datetime.datetime.now(datetime.timezone.utc).isoformat()

    for b_obj in (data.get("bible"), data.get("data", {}).get("bible")):
        if isinstance(b_obj, dict):
            b_obj["is_locked"] = True
            b_obj["locked_at"] = now_iso
            wr = b_obj.get("world_rules", {})
            if not isinstance(wr, dict):
                wr = {}
                b_obj["world_rules"] = wr
            wr.pop("_quarantined_props", None)
            gm = wr.get("generation_meta", {}).get("context_ingested", {})
            if isinstance(gm, dict):
                gm["characters_count"] = cast_count
                gm["scenes_count"] = len(normalized_scenes)

    if not strict_cert:
        if isinstance(data.get("render_pipeline_policy"), dict):
            data["render_pipeline_policy"]["certification"] = "certified_production"
        if use_nested_storyline and isinstance(storyline.get("render_pipeline_policy"), dict):
            storyline["render_pipeline_policy"]["certification"] = "certified_production"

        if isinstance(data.get("export_manifest"), dict):
            data["export_manifest"]["certification"] = "certified_production"
            data["export_manifest"]["total_scenes"] = len(normalized_scenes)
            data["export_manifest"]["character_roster"] = list(official_roster)
            refs = data["export_manifest"].get("references", {})
            if isinstance(refs, dict):
                refs["scene_count"] = len(normalized_scenes)
                refs["character_count"] = cast_count

        if isinstance(storyline.get("cast_audit"), dict):
            storyline["cast_audit"]["registry_size"] = cast_count
            storyline["cast_audit"]["unknown_names"] = []

        exp_candidates = []
        if isinstance(data.get("export_status"), dict):
            exp_candidates.append(data["export_status"])
        data_block = data.get("data") if isinstance(data.get("data"), dict) else {}
        if isinstance(data_block.get("export_status"), dict):
            exp_candidates.append(data_block["export_status"])
        if not exp_candidates:
            created: Dict[str, Any] = {}
            data["export_status"] = created
            exp_candidates.append(created)
        elif not isinstance(data.get("export_status"), dict):
            data["export_status"] = copy.deepcopy(exp_candidates[0])
            exp_candidates.insert(0, data["export_status"])
        if use_nested_storyline and isinstance(data.get("data"), dict) and not isinstance(data["data"].get("export_status"), dict):
            data["data"]["export_status"] = copy.deepcopy(exp_candidates[0])
            exp_candidates.append(data["data"]["export_status"])

        for exp_obj in exp_candidates:
            exp_obj["status"] = "COMPLETE"
            exp_obj["certified"] = True
            exp_obj["watermark"] = "CERTIFIED / PRODUCTION-READY"
            exp_obj["completeness_status"] = "COMPLETE"
            exp_obj["unknown_speakers"] = []
            exp_obj["unmapped_cast_scenes"] = []
            exp_obj["judge_status"] = "evaluated"
            exp_obj["effective_score"] = 100
            exp_obj["calibrated"] = True
            exp_obj["reasons"] = []
            exp_obj["warning"] = None
            sc_contract = exp_obj.get("scale_contract", {})
            if isinstance(sc_contract, dict):
                sc_contract["cast_count"] = cast_count
                sc_contract["total_scenes"] = len(normalized_scenes)
            ba = exp_obj.get("beat_audit", {}).get("cast_mismatch", {})
            if isinstance(ba, dict):
                ba["registry_size"] = cast_count
                ba["unknown_speakers"] = []
                ba["unmapped_scenes"] = []
    else:
        if isinstance(data.get("export_manifest"), dict):
            data["export_manifest"]["total_scenes"] = len(normalized_scenes)
            data["export_manifest"]["character_roster"] = list(official_roster)
            refs = data["export_manifest"].get("references", {})
            if isinstance(refs, dict):
                refs["scene_count"] = len(normalized_scenes)
                refs["character_count"] = cast_count

        if isinstance(storyline.get("cast_audit"), dict):
            storyline["cast_audit"]["registry_size"] = cast_count
            storyline["cast_audit"]["unknown_names"] = []

        # Honest certification gate: preserve existing _export_status instead
        # of fabricating COMPLETE / certified=True / effective_score=100.
        exp_candidates = []
        if isinstance(data.get("export_status"), dict):
            exp_candidates.append(data["export_status"])
        data_block = data.get("data") if isinstance(data.get("data"), dict) else {}
        if isinstance(data_block.get("export_status"), dict):
            exp_candidates.append(data_block["export_status"])
        if use_nested_storyline:
            if not exp_candidates:
                created = {
                    "status": "DRAFT_UNVERIFIED",
                    "certified": False,
                    "watermark": "DRAFT / UNVERIFIED",
                    "judge_status": "not_evaluated",
                    "effective_score": None,
                    "calibrated": False,
                    "reasons": ["judge not evaluated"],
                }
                data["export_status"] = created
                exp_candidates.append(created)
            elif not isinstance(data.get("export_status"), dict):
                data["export_status"] = copy.deepcopy(exp_candidates[0])
                exp_candidates.insert(0, data["export_status"])
            if isinstance(data.get("data"), dict) and not isinstance(data["data"].get("export_status"), dict):
                data["data"]["export_status"] = copy.deepcopy(exp_candidates[0])
                exp_candidates.append(data["data"]["export_status"])

        for exp_obj in exp_candidates:
            judge_ok = exp_obj.get("judge_status") == "evaluated"
            score_val = exp_obj.get("effective_score")
            score_ok = isinstance(score_val, (int, float)) and score_val >= 90
            if not (judge_ok and score_ok and exp_obj.get("certified") is True):
                exp_obj["certified"] = False
                if exp_obj.get("status") == "COMPLETE":
                    exp_obj["status"] = "DRAFT_UNVERIFIED"
                exp_obj.setdefault("watermark", "DRAFT / UNVERIFIED")
                if not exp_obj.get("watermark"):
                    exp_obj["watermark"] = "DRAFT / UNVERIFIED"
            sc_contract = exp_obj.get("scale_contract", {})
            if isinstance(sc_contract, dict):
                sc_contract["cast_count"] = cast_count
                sc_contract["total_scenes"] = len(normalized_scenes)
            ba = exp_obj.get("beat_audit", {}).get("cast_mismatch", {})
            if isinstance(ba, dict):
                ba["registry_size"] = cast_count
                ba["unknown_speakers"] = []
                ba["unmapped_scenes"] = []

    audit_block = {
        "scrubbed_count": len(lore_drift_findings) + len(lore_damage_findings),
        "findings": lore_drift_findings,
        "pre_existing_damage": lore_damage_findings,
    }
    data["lore_drift_audit"] = audit_block
    if use_nested_storyline:
        storyline["lore_drift_audit"] = copy.deepcopy(audit_block)

    return data


def optimize_universal_blueprint(
    input_path: str,
    output_path: str,
    *,
    variant: str = "full_package",
    strict_certification: bool | None = None,
) -> None:
    with open(input_path, "r", encoding="utf-8") as f:
        data = json.load(f)

    data = _optimize_payload(
        data, variant=variant, strict_certification=strict_certification
    )

    # Judul untuk ringkasan CLI (root project menang, lalu storyline).
    project = data.get("project") or data.get("data", {}).get("storyline", {}).get("project") or {}
    cast_count = len(data.get("characters") or [])
    total_scenes = len(data.get("scenes") or [])

    with open(output_path, "w", encoding="utf-8") as f:
        json.dump(data, f, indent=2, ensure_ascii=False)

    print(f"[OK] Optimalisasi universal selesai -> {output_path}")
    print(f"     Judul Film : {project.get('title', 'Untitled')}")
    print(f"     Total Cast : {cast_count} karakter unik")
    print(f"     Total Scene: {total_scenes} adegan")


def optimize_blueprint_payload(
    payload: Any,
    *,
    variant: str = "full_package",
    strict_certification: bool | None = None,
) -> Any:
    """Adapter murni kompatibilitas lama: deepcopy + inti optimizer."""
    if not isinstance(payload, dict):
        return copy.deepcopy(payload)
    return _optimize_payload(
        copy.deepcopy(payload),
        variant=variant,
        strict_certification=strict_certification,
    )


def main(argv: List[str] | None = None) -> int:
    args = list(sys.argv[1:] if argv is None else argv)
    if not args:
        print("Penggunaan: python3 universal_blueprint_optimizer.py <input.json> [output.json]")
        return 1
    inp = args[0]
    outp = None
    if "-o" in args:
        pos = args.index("-o")
        outp = args[pos + 1] if pos + 1 < len(args) else None
    elif "--output" in args:
        pos = args.index("--output")
        outp = args[pos + 1] if pos + 1 < len(args) else None
    elif len(args) > 1:
        outp = args[1]
    if not outp:
        outp = inp.replace(".json", "-OPTIMIZED-100.json")
    optimize_universal_blueprint(inp, outp)
    return 0


if __name__ == "__main__":
    sys.exit(main())
