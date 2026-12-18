"""Stage S13-S15: Pure-Python Screenwriter TTS/SSML Delivery Script & SRT/VTT Subtitle Engine.

Compiles ordered scenes, shots, character Voice DNA profiles, act-mapped #State emotional
anchors, and J-Cut / L-Cut audio bridge offsets into deterministic TTS delivery metadata,
valid XML-escaped SSML, SubRip (.srt), and WebVTT (.vtt) outputs without heavy audio dependencies.
"""

from __future__ import annotations

import re
from typing import Any
from xml.sax.saxutils import escape as xml_escape
from difflib import SequenceMatcher

from backend.app.domain.screenwriter import PolyaScreenwriterEngine

_SFX_OR_NON_VERBAL_RE = re.compile(r"^\s*(?:\[(?:SFX|NON-VERBAL|SILENT)[^\]]*\]|\([^)]*\))\s*$", re.IGNORECASE)

# Character-name resolution is DYNAMIC: maps are built per export from the
# actual cast/speaker names in the script data (see _build_cast_name_maps),
# never from a static name table.
def _build_cast_name_maps(
    cast_names: list[str] | None,
) -> tuple[dict[str, str], dict[str, set[str]]]:
    """Build (first-token -> full name, full-name-lower -> alias tokens) maps.

    Aliases are every alphabetic token of the full name (so hyphenated
    surnames contribute each part), derived from the name itself — no
    character-specific hardcoded entries.
    """
    first_to_full: dict[str, str] = {}
    aliases_by_full: dict[str, set[str]] = {}
    for raw in cast_names or []:
        full = " ".join(str(raw or "").split()).strip(" ,")
        if not full or full.lower() in ("narrator", "sfx / ambience"):
            continue
        words = re.findall(r"[A-Za-z]+", full)
        if not words:
            continue
        first_to_full.setdefault(words[0].lower(), full)
        aliases = {w.lower() for w in words}
        aliases.add(full.lower())
        aliases_by_full[full.lower()] = aliases
    return first_to_full, aliases_by_full


def _format_srt_timestamp(seconds: float) -> str:
    ms_total = max(0, int(round(seconds * 1000)))
    hours, rem = divmod(ms_total, 3_600_000)
    minutes, rem = divmod(rem, 60_000)
    secs, millis = divmod(rem, 1000)
    return f"{hours:02d}:{minutes:02d}:{secs:02d},{millis:03d}"


def _format_vtt_timestamp(seconds: float) -> str:
    ms_total = max(0, int(round(seconds * 1000)))
    hours, rem = divmod(ms_total, 3_600_000)
    minutes, rem = divmod(rem, 60_000)
    secs, millis = divmod(rem, 1000)
    return f"{hours:02d}:{minutes:02d}:{secs:02d}.{millis:03d}"


def _is_non_spoken_cue(text: str) -> bool:
    cleaned = (text or "").strip()
    if not cleaned:
        return True
    if _SFX_OR_NON_VERBAL_RE.match(cleaned):
        return True
    # Strip all bracketed/parenthetical tags; if nothing remains, it is pure SFX/non-verbal
    spoken_only = re.sub(r"\[[^\]]*\]|\([^)]*\)", " ", cleaned).strip()
    return len(spoken_only) == 0


def _calibration_bounds(dialogue_calibration: Any) -> tuple[float | None, float | None]:
    """Extract (wps_min, wps_max) from a dict or config object calibration."""
    if isinstance(dialogue_calibration, dict):
        lo, hi = dialogue_calibration.get("wps_min"), dialogue_calibration.get("wps_max")
    elif dialogue_calibration is not None:
        lo, hi = getattr(dialogue_calibration, "wps_min", None), getattr(dialogue_calibration, "wps_max", None)
    else:
        lo = hi = None
    lo_f = float(lo) if isinstance(lo, (int, float)) and not isinstance(lo, bool) and float(lo) > 0 else None
    hi_f = float(hi) if isinstance(hi, (int, float)) and not isinstance(hi, bool) and float(hi) > 0 else None
    return lo_f, hi_f


def _dialogue_calibration_from_project(project: Any) -> dict[str, Any] | None:
    settings = getattr(project, "settings", None)
    if not isinstance(settings, dict):
        return None
    snapshot = settings.get("blueprint_contract")
    if not isinstance(snapshot, dict):
        return None
    cfg = snapshot.get("screenwriter_config")
    if isinstance(cfg, dict) and isinstance(cfg.get("dialogue_calibration"), dict):
        return cfg["dialogue_calibration"]
    return None


def _derive_prosody(
    voice_dna_profile: str | None,
    emotional_anchor: str | None,
    transition_type: str,
    *,
    dialogue_calibration: Any = None,
) -> dict[str, Any]:
    voice_low = (voice_dna_profile or "").lower()
    emo_low = (emotional_anchor or "").lower()
    combined = f"{voice_low} {emo_low}"

    speaking_rate_wps = 2.8
    prosody_rate = "100%"
    prosody_pitch = "0st"
    pause_before_ms = 150
    pause_after_ms = 250

    if any(k in combined for k in ("clipped", "urgent", "staccato", "rapid", "sharp", "tense", "frantic")):
        speaking_rate_wps = 3.0
        prosody_rate = "108%"
        prosody_pitch = "+1st"
        pause_before_ms = 100
        pause_after_ms = 180
    elif any(k in combined for k in ("slow", "measured", "calm", "stoic", "solemn", "whisper", "hollow", "still")):
        speaking_rate_wps = 2.3
        prosody_rate = "88%"
        prosody_pitch = "-2st"
        pause_before_ms = 260
        pause_after_ms = 380

    if any(k in emo_low for k in ("grief", "weary", "broken", "dread", "somber", "exhausted")):
        prosody_pitch = "-2st"
    elif any(k in emo_low for k in ("panic", "fierce", "defiant", "alarm", "shock")):
        prosody_pitch = "+2st"

    if transition_type == "J_CUT":
        pause_before_ms = max(80, pause_before_ms - 60)
    elif transition_type == "L_CUT":
        pause_after_ms = pause_after_ms + 180

    # Phase 5: clamp delivery rate into the blueprint dialogue envelope.
    _wps_min, _wps_max = _calibration_bounds(dialogue_calibration)
    if _wps_min is not None:
        speaking_rate_wps = max(speaking_rate_wps, _wps_min)
    if _wps_max is not None:
        speaking_rate_wps = min(speaking_rate_wps, _wps_max)

    return {
        "speaking_rate_wps": speaking_rate_wps,
        "prosody_rate": prosody_rate,
        "prosody_pitch": prosody_pitch,
        "pause_before_ms": pause_before_ms,
        "pause_after_ms": pause_after_ms,
    }


def _build_ssml_line(text: str, prosody: dict[str, Any]) -> str:
    escaped = xml_escape((text or "").strip())
    return (
        "<speak>"
        f'<prosody rate="{prosody["prosody_rate"]}" pitch="{prosody["prosody_pitch"]}">'
        f'<break time="{prosody["pause_before_ms"]}ms"/>'
        f"{escaped}"
        f'<break time="{prosody["pause_after_ms"]}ms"/>'
        "</prosody>"
        "</speak>"
    )


class AudioScriptCompiler:
    """Deterministic Stage S13-S15 TTS Delivery Script, SSML, and SRT/VTT Compiler."""

    @staticmethod
    def compile_audio_script(
        project: Any,
        scenes: list[Any],
        scene_shots: dict[Any, list[Any]],
        characters: list[Any],
        char_states: dict[Any, list[Any]],
        total_acts: int = 4,
        *,
        dialogue_calibration: Any = None,
    ) -> dict[str, Any]:
        """Compile ordered scenes/shots with Voice DNA, #State emotion, SSML, and J/L-Cut cumulative timestamps.

        ``dialogue_calibration`` (blueprint ``dialogue_calibration``) clamps
        prosody rates and drives pacing WPS; when omitted it is read from the
        project's persisted blueprint-contract snapshot.
        """
        if dialogue_calibration is None:
            dialogue_calibration = _dialogue_calibration_from_project(project)
        _cal_lo, _cal_hi = _calibration_bounds(dialogue_calibration)
        _pacing_wps = _cal_hi if _cal_hi is not None else 2.8
        _spoken_allowed = True
        if isinstance(dialogue_calibration, dict) and "spoken_dialogue_allowed" in dialogue_calibration:
            _spoken_allowed = bool(dialogue_calibration.get("spoken_dialogue_allowed"))
        elif dialogue_calibration is not None and hasattr(dialogue_calibration, "spoken_dialogue_allowed"):
            _spoken_allowed = bool(getattr(dialogue_calibration, "spoken_dialogue_allowed"))
        chars = characters or []
        cues: list[dict[str, Any]] = []
        cumulative_cursor = 0.0
        cue_index = 0

        for sc in scenes:
            shots = scene_shots.get(getattr(sc, "id", None), [])
            sc_duration = float(getattr(sc, "duration_target", 10.0) or 10.0)
            sc_act = int(getattr(sc, "act_number", 1) or 1)
            sc_num = int(getattr(sc, "scene_number", 1) or 1)
            sc_slug = str(getattr(sc, "slugline", "") or f"SCENE {sc_num:02d}")
            sc_goal = str(getattr(sc, "narrative_goal", "") or "")

            units: list[dict[str, Any]]
            if shots:
                units = [
                    {
                        "shot_id": str(getattr(sh, "id", "")),
                        "shot_number": int(getattr(sh, "shot_number", idx + 1) or (idx + 1)),
                        "duration": float(getattr(sh, "duration_seconds", 5.0) or 5.0),
                        "dialogue": getattr(sh, "dialogue", None),
                        "transition_type": str(getattr(sh, "transition_type", "NONE") or "NONE").upper(),
                        "fg_bg_layers": getattr(sh, "fg_bg_layers", {}) if isinstance(getattr(sh, "fg_bg_layers", None), dict) else {},
                    }
                    for idx, sh in enumerate(shots)
                ]
            else:
                units = [
                    {
                        "shot_id": None,
                        "shot_number": 1,
                        "duration": sc_duration,
                        "dialogue": None,
                        "transition_type": "NONE",
                        "fg_bg_layers": {},
                    }
                ]

            for unit in units:
                unit_start = cumulative_cursor
                unit_end = cumulative_cursor + unit["duration"]
                cumulative_cursor = unit_end

                raw_dialogue = str(unit["dialogue"] or "").strip()
                if not raw_dialogue:
                    continue

                cue_index += 1
                is_sfx = _is_non_spoken_cue(raw_dialogue)

                # Match speaking character from roster
                matched_char = None
                if chars:
                    goal_low = sc_goal.lower()
                    dlg_low = raw_dialogue.lower()
                    haystack_tokens = {
                        tok.strip(".,:;!?\"'()[]{}")
                        for tok in f"{goal_low} {dlg_low}".replace("/", " ").replace("-", " ").split()
                    }
                    for cand in chars:
                        c_name = str(getattr(cand, "name", "") or "").strip()
                        c_role_tokens = {
                            tok.strip(".,:;!?\"'()[]{}")
                            for tok in str(getattr(cand, "role", "") or "").strip().lower().replace("/", " ").replace("-", " ").split()
                        }
                        if (c_name and (c_name.lower() in dlg_low or c_name.lower() in goal_low)) or (c_role_tokens & haystack_tokens):
                            matched_char = cand
                            break
                    if matched_char is None:
                        matched_char = chars[0]

                speaker_name = getattr(matched_char, "name", None) or ("SFX / Ambience" if is_sfx else "Narrator")
                voice_dna = str(getattr(matched_char, "voice_dna_profile", "") or "").strip() or None

                emotion_cue = "Neutral"
                active_state_code = "#State 01"
                if matched_char:
                    states = char_states.get(getattr(matched_char, "id", None), [])
                    target_st_num = PolyaScreenwriterEngine._resolve_act_to_state_number(sc_act, total_acts) or 1
                    active_state_code = f"#State 0{target_st_num}"
                    st_obj = next(
                        (s for s in states if str(getattr(s, "state_code", "")).upper() == active_state_code.upper()),
                        states[0] if states else None,
                    )
                    if st_obj:
                        active_state_code = str(getattr(st_obj, "state_code", active_state_code))
                        emotion_cue = str(getattr(st_obj, "expression_anchor", "") or getattr(st_obj, "state_label", "") or "Baseline")

                transition = unit["transition_type"]
                timeline_audio_lead = unit["fg_bg_layers"].get("audio_lead_seconds")
                if isinstance(timeline_audio_lead, (int, float)):
                    audio_lead = max(0.0, float(timeline_audio_lead))
                elif transition == "J_CUT":
                    audio_lead = 1.0
                elif transition == "L_CUT":
                    audio_lead = 0.5
                else:
                    audio_lead = 0.0

                pacing = PolyaScreenwriterEngine._compute_dialogue_pacing_metrics(
                    raw_dialogue, unit["duration"], wps=_pacing_wps, spoken_dialogue_allowed=_spoken_allowed
                )
                est_dur = float(pacing["estimated_duration_seconds"] or 0.0)

                if transition == "J_CUT":
                    audio_start = max(0.0, round(unit_start - audio_lead, 3))
                    audio_end = round(max(audio_start + max(1.0, est_dur), unit_end), 3)
                elif transition == "L_CUT":
                    audio_start = round(unit_start, 3)
                    audio_end = round(unit_end + audio_lead, 3)
                else:
                    audio_start = round(unit_start, 3)
                    audio_end = round(max(audio_start + 0.5, unit_end), 3)

                prosody = _derive_prosody(
                    voice_dna, emotion_cue, transition, dialogue_calibration=dialogue_calibration
                )
                ssml = _build_ssml_line(raw_dialogue, prosody)

                cues.append({
                    "cue_number": cue_index,
                    "scene_id": str(getattr(sc, "id", "")),
                    "act_number": sc_act,
                    "scene_number": sc_num,
                    "slugline": sc_slug,
                    "shot_id": unit["shot_id"],
                    "shot_number": unit["shot_number"],
                    "speaker": speaker_name,
                    "voice_profile": voice_dna or "Voice DNA Unset (Default Studio Voice)",
                    "has_voice_dna": bool(voice_dna),
                    "active_state_code": active_state_code,
                    "emotion_cue": emotion_cue,
                    "text": raw_dialogue,
                    "is_sfx": is_sfx,
                    "word_count": pacing["word_count"],
                    "estimated_duration_seconds": est_dur,
                    "passes_duration_limit": pacing["passes_duration_limit"],
                    "transition_type": transition,
                    "audio_lead_seconds": audio_lead,
                    "shot_start_seconds": round(unit_start, 3),
                    "shot_end_seconds": round(unit_end, 3),
                    "start_seconds": audio_start,
                    "end_seconds": audio_end,
                    "speaking_rate_wps": prosody["speaking_rate_wps"],
                    "prosody_rate": prosody["prosody_rate"],
                    "prosody_pitch": prosody["prosody_pitch"],
                    "pause_before_ms": prosody["pause_before_ms"],
                    "pause_after_ms": prosody["pause_after_ms"],
                    "ssml": ssml,
                })

        return {
            "project_id": str(getattr(project, "id", "")),
            "project_title": str(getattr(project, "title", "Production")),
            "total_scenes": len(scenes),
            "total_cues": len(cues),
            "spoken_cues": sum(1 for c in cues if not c["is_sfx"]),
            "sfx_cues": sum(1 for c in cues if c["is_sfx"]),
            "total_runtime_seconds": round(cumulative_cursor, 2),
            "cues": cues,
        }

    @staticmethod
    def render_full_ssml(script_data: dict[str, Any]) -> str:
        """Render complete XML-valid SSML document wrapping all voice cues."""
        title_esc = xml_escape(str(script_data.get("project_title") or "Production"))
        lines = [
            '<?xml version="1.0" encoding="UTF-8"?>',
            f'<speak version="1.0" xmlns="http://www.w3.org/2001/10/synthesis" xml:lang="en-US">',
            f"  <!-- {title_esc} — Screenwriter TTS Delivery Script -->",
        ]
        for cue in script_data.get("cues", []):
            speaker_esc = xml_escape(str(cue.get("speaker") or "Speaker"))
            state_esc = xml_escape(str(cue.get("active_state_code") or "#State 01"))
            emo_esc = xml_escape(str(cue.get("emotion_cue") or "Neutral"))
            text_esc = xml_escape(str(cue.get("text") or ""))
            lines.append(
                f'  <!-- Scene {cue["scene_number"]:02d} Shot #{cue["shot_number"]} | '
                f'{speaker_esc} ({state_esc}: {emo_esc}) | {cue["start_seconds"]:.2f}s-{cue["end_seconds"]:.2f}s [{cue["transition_type"]}] -->'
            )
            lines.append(
                f'  <prosody rate="{cue["prosody_rate"]}" pitch="{cue["prosody_pitch"]}">'
                f'<break time="{cue["pause_before_ms"]}ms"/>'
                f"{text_esc}"
                f'<break time="{cue["pause_after_ms"]}ms"/>'
                "</prosody>"
            )
        lines.append("</speak>")
        return "\n".join(lines)

    @staticmethod
    def render_markdown(script_data: dict[str, Any]) -> str:
        """Render human-readable Voiceover & TTS Delivery Binder Markdown."""
        lines = [
            f"# {str(script_data.get('project_title') or 'Production').upper()} — STAGE S13-S15 AUDIO & TTS DELIVERY SCRIPT",
            "",
            f"- **Total Scenes:** {script_data.get('total_scenes', 0)}",
            f"- **Total Audio Cues:** {script_data.get('total_cues', 0)} ({script_data.get('spoken_cues', 0)} spoken, {script_data.get('sfx_cues', 0)} SFX)",
            f"- **Cumulative Timeline Runtime:** {script_data.get('total_runtime_seconds', 0.0)}s",
            "",
            "---",
            "",
        ]
        for cue in script_data.get("cues", []):
            lines.extend(
                [
                    f"### Cue #{cue['cue_number']:03d} — Act {cue['act_number']} | Scene {cue['scene_number']:02d} ({cue['slugline']}) | Shot #{cue['shot_number']}",
                    f"- **Speaker:** **{cue['speaker']}** (`{cue['active_state_code']}` — {cue['emotion_cue']})",
                    f"- **Voice DNA:** {cue['voice_profile']}",
                    f"- **Timeline:** `{cue['start_seconds']:.2f}s -> {cue['end_seconds']:.2f}s` (`{cue['transition_type']}`, lead `{cue['audio_lead_seconds']}s`)",
                    f"- **Delivery:** rate `{cue['prosody_rate']}`, pitch `{cue['prosody_pitch']}`, `{cue['word_count']}w` (~{cue['estimated_duration_seconds']}s @ {cue.get('speaking_rate_wps', 2.8)} wps)",
                    f"- **Line:** {cue['text']}",
                    f"- **SSML:** `{cue['ssml']}`",
                    "",
                ]
            )
        if not script_data.get("cues"):
            lines.append("*No dialogue or SFX cues found in project shots.*")
        return "\n".join(lines)

    @staticmethod
    def _sanitize_srt_text(
        final_blocks: list[tuple[int, str, str, str]],
        cast_names: list[str] | None = None,
    ) -> str:
        """HOTFIX V3.2 — run all pre-write strip/clamp checks on rendered SRT cue payloads.

        Input rows are ``(old_index, start_srt, end_srt, content)`` already
        rendered with a speaker prefix. Output is re-indexed SRT or ``""``.
        ``cast_names`` supplies the dynamic cast for [ACTION:] speaker
        resolution and self-address stripping; when omitted, speaker
        prefixes already present in the rows are used.
        """
        derived_names = list(cast_names or [])
        for _i, _s, _e, _text in final_blocks:
            if ": " in _text:
                cand = _text.split(": ", 1)[0].strip()
                if cand and cand[0].isupper() and len(cand) <= 40 and "[" not in cand:
                    derived_names.append(cand)
        first_to_full, aliases_by_full = _build_cast_name_maps(derived_names)
        cleaned: list[tuple[float, float, str]] = []
        last_end = 0.0
        for _old_index, start_str, end_str, content in final_blocks:
            # parse timestamps back to seconds
            def _to_seconds(ts: str) -> float:
                h, m, s = ts.split(":")
                s, ms = s.split(",")
                return int(h) * 3600 + int(m) * 60 + int(s) + int(ms) / 1000.0

            start = _to_seconds(start_str)
            end = _to_seconds(end_str)
            if end <= start:
                end = start + 0.5

            text = (content or "").strip()

            # 1) Strip outer quotation marks around the whole payload (after speaker prefix, or entirely)
            if text.startswith('"') and text.endswith('"') and len(text) >= 2:
                text = text[1:-1].strip()
            # Also "[Speaker]: \"Dialogue\""
            if '": "' in text:
                left, right = text.split('": "', 1)
                if right.endswith('"'):
                    text = f"{left}: {right[:-1]}"

            # Extract speaker prefix if present
            speaker = ""
            payload = text
            if ": " in text:
                cand, rest = text.split(": ", 1)
                if cand and cand[0].isupper() and len(cand) <= 40 and "[" not in cand:
                    speaker = cand.strip()
                    payload = rest
            payload = payload.strip()

            # Remember the original terminal punctuation so vocative stripping
            # (which removes a trailing ", <Name>.") cannot replace a normal
            # "." / "!" / "?" with a blanket "...".
            term_match = re.search(r"([.!?])[\"']?\s*$", payload)
            original_terminal = term_match.group(1) if term_match else ""

            # Quotation-strip payload-only as a safety net
            if payload.startswith('"') and payload.endswith('"') and len(payload) >= 2:
                payload = payload[1:-1].strip()

            # 2) Extract speaker from [ACTION: <Name> ...] when prefix missing,
            # resolved against the dynamic cast map built above.
            if not speaker:
                m = re.match(r"\[(?:ACTION|SFX)\s*:\s*([A-Za-z]+)", payload, flags=re.IGNORECASE)
                if m:
                    speaker = first_to_full.get(m.group(1).lower()) or "Narrator"
                else:
                    speaker = "Narrator"

            # 3) Self-addressing strip — all name tokens + aliases derived
            # dynamically from this speaker's own full cast name.
            aliases = set(aliases_by_full.get(speaker.lower(), set()))
            for tok in speaker.split():
                aliases.add(tok.lower().strip("-"))

            # Sort longest-first so full hyphenated tokens beat their parts
            for token in sorted(aliases, key=len, reverse=True):
                if not token:
                    continue
                # Remove vocative: ", Name." / ", Name," / "Name," / leading "Name."
                pattern = rf"(?:^|(?<=[\s,.;!?]))\b{re.escape(token)}\b\s*[,.;!?]?"
                payload = re.sub(pattern, "", payload, flags=re.IGNORECASE)
            payload = re.sub(r"\s{2,}", " ", payload).strip()
            payload = re.sub(r"\s+([,.!?])", r"\1", payload)
            # Keep terminal punctuation; only drop orphan commas/spaces left by
            # the vocative strip (V3.3: do not blanket-strip "." / "!" / "?").
            payload = payload.strip(" ,")

            # Re-attach only when payload survives a real cleanup (no "..."-only output)
            bare = re.sub(r"[\s.,!?…—\-\"']+", "", payload)
            if not bare:
                continue

            # 4) Hanging preposition/article guard → "..." ONLY for genuine dangling endings.
            # Normal terminal punctuation (. ! ? … —) is left untouched.
            dangling = {"the", "a", "an", "to", "of", "in", "with", "and", "but", "that"}
            if re.search(r"[.!?…—]$", payload):
                core = payload.rstrip(".!?").strip()
                last_word = re.findall(r"[A-Za-z']+", core)
                if last_word and last_word[-1].lower() in dangling:
                    payload = core + "..."
            else:
                # Missing terminal punctuation: restore what the source had,
                # otherwise a plain "." (never a default "...").
                payload += original_terminal or "."

            # 5) Max gap clamp (defensive; V3.3 already shifted cues by 2.0s)
            if cleaned and (start - last_end) > 6.0:
                shifted_start = last_end + 2.0
                duration = end - start
                start = shifted_start
                end = start + duration

            cleaned.append((start, end, f"{speaker}: {payload}"))
            last_end = end

        # V3.4 (1) — surgical adjacent-line split repair. Pairwise lookahead:
        # same speaker + next payload starts lowercase + current ends with "."
        # → strip ONLY that trailing period. Nothing else is touched.
        for i in range(len(cleaned) - 1):
            cur_start, cur_end, cur_text = cleaned[i]
            nxt_start, nxt_end, nxt_text = cleaned[i + 1]
            if ": " not in cur_text or ": " not in nxt_text:
                continue
            cur_speaker, cur_payload = cur_text.split(": ", 1)
            nxt_speaker, nxt_payload = nxt_text.split(": ", 1)
            if cur_speaker != nxt_speaker:
                continue
            if not re.match(r"^[a-z]", nxt_payload):
                continue
            if cur_payload.rstrip().endswith(".") and not cur_payload.rstrip().endswith("..."):
                cleaned[i] = (cur_start, cur_end, f"{cur_speaker}: {cur_payload.rstrip()[:-1].rstrip()}")

        out_lines: list[str] = []
        for i, (s, e, c) in enumerate(cleaned, start=1):
            out_lines.extend([str(i), f"{_format_srt_timestamp(s)} --> {_format_srt_timestamp(e)}", c, ""])
        return "\n".join(out_lines).rstrip()

    @staticmethod
    def export_clean_srt(
        script_data: dict[str, Any],
        include_sfx: bool = False,
        fmt: str = "srt",
        cast_names: list[str] | None = None,
    ) -> str:
        """Single unified SRT/VTT export entry point (HOTFIX V3.2).

        This is the ONLY function that renders subtitle files. The legacy
        :meth:`compile_subtitles` delegates here. All sanitizers (empty-block
        deletion, [ACTION:] speaker extraction, quote stripping,
        self-addressing stripping, >6.0s gap clamp) run before return, so no
        caller can bypass them.
        """
        target_fmt = (fmt or "srt").lower().strip()
        if target_fmt not in ("srt", "vtt"):
            target_fmt = "srt"

        selected_cues = [
            c for c in script_data.get("cues", [])
            if include_sfx or not c.get("is_sfx")
        ]

        # V3.3 — no synthetic narrator filler blocks. Dedup still drops near-duplicate cues.
        def _is_duplicate(new_text: str, prior: list[dict[str, Any]]) -> bool:
            flat_new = re.sub(r"\s+", " ", (new_text or "").strip().lower())
            if not flat_new:
                return True
            for prev in prior:
                if prev.get("is_sfx"):
                    continue
                flat_prev = re.sub(r"\s+", " ", (prev.get("text") or "").strip().lower())
                if flat_prev and SequenceMatcher(None, flat_new, flat_prev).ratio() > 0.70:
                    return True
            return False

        # V3.4 (3) — single final resolution lock. Closure/departure phrases may
        # appear only in Act 5 (the final 4-6 cues). Earlier ones are dropped, so
        # the hero cannot speak the resolution and then go back to fighting.
        _CLOSURE_RE = re.compile(
            r"the road is open|let us walk|we carry no more debt|"
            r"the eclipse is breaking|the path is clear",
            re.IGNORECASE,
        )
        total_spoken = len(selected_cues)
        resolution_start = max(0, total_spoken - 6)
        has_act5 = any(int(c.get("act_number") or 0) == 5 for c in selected_cues)

        processed: list[dict[str, Any]] = []
        prev_end = 0.0

        for cue_index, cue in enumerate(selected_cues):
            start_ts = float(cue["start_seconds"])
            end_ts = float(cue["end_seconds"])
            duration = max(0.0, end_ts - start_ts)

            # Deduplication — drop the cue outright (never leave a "..." placeholder)
            if _is_duplicate(cue.get("text", ""), processed):
                continue

            # V3.4 (3) — a resolution phrase is legal only when the cue belongs
            # to Act 5. Without Act 5 in the project, allow it only in the last
            # 4-6 cues so a 4-act story still closes at the very end.
            if _CLOSURE_RE.search(cue.get("text", "") or ""):
                act_no = int(cue.get("act_number") or 0)
                if has_act5:
                    if act_no != 5:
                        continue
                elif cue_index < resolution_start:
                    continue

            # V3.4 (2) — tension-aware gap spacing. Exploration/Descent
            # (Acts 1-2): 1.5-3.0s. Chase/Siege/Climax (Acts 3-4): 0.3-1.0s.
            act_no = int(cue.get("act_number") or 1)
            target_gap = 0.6 if act_no >= 3 else 2.0
            gap = start_ts - prev_end
            if gap > 6.0:
                # Hard cap: never leave dead air, but keep it tension-appropriate.
                gap = 2.0 if act_no < 3 else target_gap
                start_ts = prev_end + gap
                end_ts = start_ts + duration
            elif gap > target_gap + (0.5 if act_no < 3 else 0.3):
                start_ts = prev_end + target_gap
                end_ts = start_ts + duration

            if cue.get("transition_type") != "J_CUT" and start_ts < prev_end + 0.15:
                shift = (prev_end + 0.15) - start_ts
                start_ts += shift
                end_ts += shift

            new_cue = dict(cue)
            new_cue["start_seconds"] = start_ts
            new_cue["end_seconds"] = end_ts
            processed.append(new_cue)
            prev_end = end_ts

        # ---- render to (idx, start, end, content) rows, then sanitize ----
        # Dynamic cast for this export: explicit cast_names win, unioned
        # with every distinct speaker already present in the script cues.
        effective_cast_names = list(cast_names or [])
        for _cue in script_data.get("cues", []):
            _spk = str(_cue.get("speaker") or "").strip()
            if _spk:
                effective_cast_names.append(_spk)
        first_to_full, _aliases_by_full = _build_cast_name_maps(effective_cast_names)
        rows: list[tuple[int, str, str, str]] = []
        for idx, cue in enumerate(processed, start=1):
            start_s = float(cue["start_seconds"])
            end_s = float(cue["end_seconds"])
            if end_s <= start_s:
                end_s = start_s + 0.5
            speaker = (cue.get("speaker") or "").strip()
            text = (cue.get("text") or "").strip()

            # Drop empty / ellipsis-only payloads up-front (dedup leftovers)
            if re.sub(r"[\s.,!?…—\-\"']+", "", text) == "":
                continue

            # Filler cues were synthesized with speaker="" and a Camera-pan
            # [ACTION:] body. The spec requires "{Character_Name}:" on every
            # block; a filler has no character, so use the neutral "Narrator"
            # owner only when the body is a synthetic pan (no cast name inside).
            # Cast-named [ACTION: <FirstName> ...] cues resolve via the
            # dynamic cast map built from this script's own speakers.
            if not speaker:
                m = re.match(r"\[(?:ACTION|SFX)\s*:\s*([A-Za-z]+)", text, flags=re.IGNORECASE)
                if m:
                    speaker = first_to_full.get(m.group(1).lower()) or "Narrator"
                else:
                    speaker = "Narrator"

            content = f"{speaker}: {text}"
            rows.append((idx, _format_srt_timestamp(start_s), _format_srt_timestamp(end_s), content))

        cleaned_srt = AudioScriptCompiler._sanitize_srt_text(
            rows, cast_names=effective_cast_names
        )

        if target_fmt == "vtt":
            # Reuse the identical sanitized block list; only the header/timestamp
            # separator differs. Convert ",mmm" → ".mmm" on timing lines.
            vtt_lines = ["WEBVTT", ""]
            for block in cleaned_srt.split("\n\n") if cleaned_srt else []:
                if not block.strip():
                    continue
                lines = block.split("\n")
                if len(lines) >= 3:
                    timing = lines[1].replace(",", ".")
                    content_line = lines[2]
                    # VTT convention in this codebase uses <v Speaker>voice</v>-style
                    # prefixes, but the unified contract is "{Speaker}: text" —
                    # keep it identical to the SRT payload to avoid a second path.
                    vtt_lines.extend([lines[0], timing, content_line, ""])
            return "\n".join(vtt_lines).rstrip()

        return cleaned_srt

    @staticmethod
    def compile_subtitles(
        script_data: dict[str, Any],
        fmt: str = "srt",
        include_sfx: bool = False,
        cast_names: list[str] | None = None,
    ) -> str:
        """Legacy alias — delegates to the single unified exporter.

        HOTFIX V3.2: all SRT/VTT rendering now lives in
        :meth:`export_clean_srt` so the sanitizers cannot be bypassed.
        Kept only for backward compatibility with existing callers/tests.
        """
        return AudioScriptCompiler.export_clean_srt(
            script_data, include_sfx=include_sfx, fmt=fmt, cast_names=cast_names
        )
