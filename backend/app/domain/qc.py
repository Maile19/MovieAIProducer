"""Cinematic Quality Control (QC) Evaluation Engine.

Evaluates generated video and audio against strict Hollywood production thresholds:
- InsightFace Cosine Similarity (face identity consistency)
- CLIP Text-to-Video Semantic Alignment
- LAION Aesthetic Predictor Rating
- Optical Flow Temporal Jitter Variance
- Audio SNR & Acoustic Clarity

Also provides deterministic DB-backed Scene & Project Continuity Auditing across:
1. Narrative & Pacing Compliance (slugline, dramatic goal, 2.8 wps dialogue pacing, cue hygiene)
2. Continuity & Character DNA Lock (roster match, Voice DNA, act-mapped #State, audio cuts)
3. Optical & Shot Coverage (shot count, valid #Cam/#Lens/#Comp/#Light codes, duration fit)
4. Visual Asset Readiness (character ref sheets & shot keyframe media; never fabricates scores)
"""

from collections import Counter
from typing import Any

from backend.app.domain.catalog import (
    CAMERA_MATRIX,
    COMPOSITION_MATRIX,
    LENS_MATRIX,
    LIGHTING_MATRIX,
    STYLE_CATALOG,
)
from backend.app.domain.master_screenwriter_blueprint import (
    detect_adjacent_beat_repetitions,
    extract_mechanic_labels,
    is_generic_single_word_plant,
    normalize_plant_phrase,
    plant_identity_hit,
    validate_payoff_window,
)
from backend.app.domain.screenwriter import PolyaScreenwriterEngine, parse_structured_slugline

_VALID_CAM_CODES = {c["code"] for c in CAMERA_MATRIX}
_VALID_LENS_CODES = {c["code"] for c in LENS_MATRIX}
_VALID_COMP_CODES = {c["code"] for c in COMPOSITION_MATRIX}
_VALID_LIGHT_CODES = {c["code"] for c in LIGHTING_MATRIX}
_VALID_STYLE_CODES = {c["code"] for c in STYLE_CATALOG}
_SLAPSTICK_MARKERS = ("boing", "record scratch", "tape rewind", "environmental cue:")


class QCEvaluationEngine:
    """Evaluates biometric, aesthetic, acoustic, and narrative-continuity quality."""

    @staticmethod
    def _extract_dialogue_from_shots(shots: list[Any]) -> str:
        lines: list[str] = []
        for sh in shots:
            raw = (getattr(sh, "dialogue", None) if not isinstance(sh, dict) else sh.get("dialogue")) or ""
            cleaned = str(raw).strip()
            if cleaned and cleaned not in lines:
                lines.append(cleaned)
        return "\n".join(lines)

    @staticmethod
    def _extract_plant_ledger(project: Any) -> list[dict[str, Any]]:
        """Safely read plant_and_payoff_map from project settings/treatment/contract.

        Returns [] when no ledger exists (hard gate then stays silent — legacy
        projects without a Master Blueprint ledger are never failed on this rule).
        """
        settings = getattr(project, "settings", None)
        if not isinstance(settings, dict):
            return []
        candidates: list[Any] = []
        tr = settings.get("treatment")
        if isinstance(tr, dict):
            candidates.append(tr)
            data = tr.get("data")
            if isinstance(data, dict):
                candidates.append(data)
            contract = tr.get("blueprint_contract") or tr.get("contract")
            if isinstance(contract, dict):
                candidates.append(contract)
                cfg = contract.get("screenwriter_config")
                if isinstance(cfg, dict):
                    candidates.append(cfg)
                candidates.append(contract.get("manifest"))
        candidates.append(settings.get("blueprint_contract"))
        candidates.append(settings.get("screenwriter_config"))
        candidates.append(settings)
        for cand in candidates:
            if isinstance(cand, dict):
                ledger = cand.get("plant_and_payoff_map")
                if isinstance(ledger, list) and ledger:
                    return [e for e in ledger if isinstance(e, dict)]
        return []

    @staticmethod
    def _scene_record(scene: Any, shots: list[Any]) -> dict[str, Any]:
        """Project-neutral scene text record (works for ORM rows and plain dicts)."""
        def _g(obj: Any, key: str, default: Any = "") -> Any:
            if isinstance(obj, dict):
                return obj.get(key, default)
            return getattr(obj, key, default)
        dial = " ".join(str(_g(sh, "dialogue", "") or "") for sh in (shots or []))
        return {
            "scene_number": int(_g(scene, "scene_number", 0) or 0),
            "narrative_goal": str(_g(scene, "narrative_goal", "") or ""),
            "slugline": str(_g(scene, "slugline", "") or ""),
            "dialogue": dial,
            "scene_metadata": _g(scene, "scene_metadata", {}) or {},
        }

    @staticmethod
    def audit_scene(
        # Flag temporal jitter: #Speed 04/05 or #Cam 22/25/26
        # Flag face consistency: #Cam 08/09/16
        scene: Any,
        shots: list[Any],
        characters: list[Any] | None = None,
        states_by_char: dict[Any, list[Any]] | None = None,
        project: Any = None,
        bible: Any = None,
        total_acts: int = 4,
        scene_index: dict[int, dict[str, Any]] | None = None,
        plant_ledger: list[dict[str, Any]] | None = None,
    ) -> dict[str, Any]:
        """Run genuine deterministic QC audit on a scene from real SQLite records."""
        chars = characters or []
        states_map = states_by_char or {}
        slugline = str(getattr(scene, "slugline", "") or "")
        narrative_goal = str(getattr(scene, "narrative_goal", "") or "").strip()
        duration_target = float(getattr(scene, "duration_target", 10.0) or 10.0)
        act_number = int(getattr(scene, "act_number", 1) or 1)

        proj_settings = getattr(project, "settings", None)
        if not isinstance(proj_settings, dict):
            proj_settings = {}
        bible_styles = getattr(bible, "style_parameters", None)
        if not isinstance(bible_styles, dict):
            bible_styles = {}
        style_code = (
            bible_styles.get("master_style_code")
            or getattr(project, "target_style_code", None)
            or "#Style 01"
        )
        genre_str = str(proj_settings.get("genre") or proj_settings.get("genre_tone") or "").lower()
        allow_slapstick = style_code in ("#Style 10", "#Style 14") or any(
            tok in genre_str for tok in ("slapstick", "comedy", "kids")
        )

        issues: list[dict[str, str]] = []
        critical_defects: list[str] = []
        warnings: list[str] = []

        def _add_issue(category: str, severity: str, message: str, suggestion: str) -> None:
            issues.append({
                "category": category,
                "severity": severity,
                "message": message,
                "suggestion": suggestion,
            })
            if severity == "CRITICAL":
                critical_defects.append(message)
            elif severity == "WARNING":
                warnings.append(message)

        # ------------------------------------------------------------------
        # 1. Narrative & Pacing Compliance (0-100)
        # ------------------------------------------------------------------
        narrative_pts = 0
        parsed_slug = parse_structured_slugline(slugline)
        if parsed_slug["setting"] and parsed_slug["location"]:
            narrative_pts += 35
        elif parsed_slug["location"]:
            narrative_pts += 15
            _add_issue(
                "narrative_pacing",
                "WARNING",
                f"Slugline '{slugline}' lacks INT./EXT. prefix.",
                "Format slugline as 'INT./EXT. LOCATION - TIME_OF_DAY' via Director Polish.",
            )
        else:
            _add_issue(
                "narrative_pacing",
                "CRITICAL",
                "Scene slugline is empty or malformed.",
                "Set a valid screenplay slugline (e.g., 'INT. STUDIO - NIGHT').",
            )

        goal_words = len(narrative_goal.split())
        if goal_words >= 3:
            narrative_pts += 25
        elif goal_words >= 1:
            narrative_pts += 10
            _add_issue(
                "narrative_pacing",
                "WARNING",
                "Narrative goal is overly terse (< 3 words).",
                "Expand narrative goal with clear character objective and dramatic value shift.",
            )
        else:
            _add_issue(
                "narrative_pacing",
                "CRITICAL",
                "Missing narrative_goal / dramatic beat.",
                "Describe the scene's dramatic conflict or run Director Polish.",
            )

        scene_dialogue = QCEvaluationEngine._extract_dialogue_from_shots(shots)
        _dlg_cal: dict[str, Any] = {}
        _snap = proj_settings.get("blueprint_contract") if isinstance(proj_settings.get("blueprint_contract"), dict) else {}
        _snap_cfg = _snap.get("screenwriter_config") if isinstance(_snap.get("screenwriter_config"), dict) else {}
        if isinstance(_snap_cfg.get("dialogue_calibration"), dict):
            _dlg_cal = _snap_cfg["dialogue_calibration"]
        _audit_wps_raw = _dlg_cal.get("wps_max")
        _audit_wps = float(_audit_wps_raw) if isinstance(_audit_wps_raw, (int, float)) and not isinstance(_audit_wps_raw, bool) and float(_audit_wps_raw) > 0 else 2.8
        pacing = PolyaScreenwriterEngine._compute_dialogue_pacing_metrics(
            scene_dialogue,
            duration_target,
            wps=_audit_wps,
            spoken_dialogue_allowed=bool(_dlg_cal.get("spoken_dialogue_allowed", True)),
        )
        if not scene_dialogue or pacing["passes_duration_limit"]:
            narrative_pts += 25
        else:
            _add_issue(
                "narrative_pacing",
                "CRITICAL",
                f"Dialogue overflow: {pacing['word_count']} words (~{pacing['estimated_duration_seconds']}s @ {_audit_wps:g} wps) exceeds {duration_target:.1f}s ({pacing['max_allowed_words']}w max).",
                "Use Dialogue Calibrator to pick a tighter spoken take or increase scene duration.",
            )

        lowered_dlg = scene_dialogue.lower()
        slapstick_hit = any(marker in lowered_dlg for marker in _SLAPSTICK_MARKERS)
        if not slapstick_hit or allow_slapstick:
            narrative_pts += 15
        else:
            _add_issue(
                "narrative_pacing",
                "WARNING",
                "Legacy slapstick/placeholder cue detected in non-comedy project.",
                "Replace placeholder cue with style-authentic [SFX: ...] or calibrated dialogue.",
            )

        # ------------------------------------------------------------------
        # 2. Continuity & Character DNA Lock (0-100)
        # ------------------------------------------------------------------
        continuity_pts = 0
        matched_char = None
        cast_known = bool(chars)
        if chars:
            haystack = f"{narrative_goal.lower()} {scene_dialogue.lower()}"
            haystack_tokens = {
                tok.strip(".,:;!?\"'()[]{}")
                for tok in haystack.replace("/", " ").replace("-", " ").split()
            }
            for ch in chars:
                c_name = str(getattr(ch, "name", "") or "").strip()
                c_role_tokens = {
                    tok.strip(".,:;!?\"'()[]{}")
                    for tok in str(getattr(ch, "role", "") or "").strip().lower().replace("/", " ").replace("-", " ").split()
                }
                # Master Blueprint generation normally names dramatic roles
                # (Protagonist/Antagonist) before cast names are locked. A
                # matching role token is a valid cast anchor; it does not
                # waive Voice DNA/state checks below.
                if (c_name and c_name.lower() in haystack) or (c_role_tokens & haystack_tokens):
                    matched_char = ch
                    break
            if matched_char:
                continuity_pts += 30
            else:
                matched_char = chars[0]
                continuity_pts += 10
                _add_issue(
                    "continuity_dna",
                    "WARNING",
                    "No cast character explicitly referenced in scene narrative_goal or dialogue.",
                    f"Anchor scene beat to an ensemble character (e.g. {getattr(chars[0], 'name', 'Lead')}).",
                )

            voice_dna = str(getattr(matched_char, "voice_dna_profile", "") or "").strip()
            if voice_dna:
                continuity_pts += 25
            else:
                _add_issue(
                    "continuity_dna",
                    "WARNING",
                    f"Character '{getattr(matched_char, 'name', 'Lead')}' is missing Voice DNA Profile.",
                    "Define Voice DNA in Master Production Bible -> Character DNA tab.",
                )

            char_states = states_map.get(getattr(matched_char, "id", None), [])
            target_state_num = PolyaScreenwriterEngine._resolve_act_to_state_number(act_number, total_acts) or 1
            target_state_code = f"#State 0{target_state_num}"
            matched_state = next(
                (s for s in char_states if str(getattr(s, "state_code", "")).upper() == target_state_code.upper()),
                char_states[0] if char_states else None,
            )
            if matched_state and str(getattr(matched_state, "wardrobe", "") or "").strip():
                continuity_pts += 25
            else:
                _add_issue(
                    "continuity_dna",
                    "WARNING",
                    f"Act {act_number} state ({target_state_code}) missing or lacks wardrobe anchor for '{getattr(matched_char, 'name', 'Lead')}'.",
                    f"Configure {target_state_code} wardrobe & expression anchor in Character Matrix.",
                )
        else:
            # Project-level pending state: do not repeat this one global gap as
            # a scene warning on every audit. It remains visible through the
            # project summary's top_gaps / pending flags (summarize_project_qc),
            # and scene scores still reflect the missing DNA points.
            continuity_pts += 25

        has_cut_bridge = any(
            str(getattr(sh, "transition_type", "NONE") or "NONE").upper() in ("J_CUT", "L_CUT", "HARD_CUT")
            for sh in shots
        )
        if shots and (has_cut_bridge or not scene_dialogue):
            continuity_pts += 20
        elif shots:
            continuity_pts += 10
            _add_issue(
                "continuity_dna",
                "WARNING",
                "Spoken dialogue present without J-Cut / L-Cut / Hard-Cut transition strategy.",
                "Select a Cut Strategy in Dialogue Calibrator to prevent abrupt audio boundaries.",
            )

        # ------------------------------------------------------------------
        # 3. Optical & Shot Coverage (0-100)
        # ------------------------------------------------------------------
        optical_pts = 0
        shot_duration_total = round(sum(float(getattr(sh, "duration_seconds", 0.0) or 0.0) for sh in shots), 2)
        if not shots:
            _add_issue(
                "optical_coverage",
                "CRITICAL",
                "Scene has 0 configured shots.",
                "Run Dual-Brain Auto-Split Coverage Planner or add at least 1 optical shot.",
            )
        else:
            valid_code_hits = 0
            for sh in shots:
                c_ok = getattr(sh, "camera_code", None) in _VALID_CAM_CODES
                l_ok = getattr(sh, "lens_code", None) in _VALID_LENS_CODES
                cp_ok = getattr(sh, "comp_code", None) in _VALID_COMP_CODES
                lg_ok = getattr(sh, "light_code", None) in _VALID_LIGHT_CODES
                valid_code_hits += (1 if c_ok else 0) + (1 if l_ok else 0) + (1 if cp_ok else 0) + (1 if lg_ok else 0)
            code_ratio = valid_code_hits / (len(shots) * 4)
            optical_pts += round(40 * code_ratio)
            if code_ratio < 1.0:
                _add_issue(
                    "optical_coverage",
                    "WARNING",
                    "One or more shots contain non-standard optical matrix codes.",
                    "Select valid #Cam, #Lens, #Comp, and #Light codes in Shot List Manager.",
                )

            if style_code in _VALID_STYLE_CODES:
                optical_pts += 20
            else:
                _add_issue(
                    "optical_coverage",
                    "WARNING",
                    f"Project style code '{style_code}' is outside canonical #Style 01–#Style 18 matrix.",
                    "Lock a canonical #Style code in Visual DNA tab.",
                )

            dur_diff = abs(shot_duration_total - duration_target)
            if dur_diff <= 1.5:
                optical_pts += 40
            elif shot_duration_total > 0:
                optical_pts += 20
                _add_issue(
                    "optical_coverage",
                    "WARNING",
                    f"Total shot duration ({shot_duration_total:.1f}s) diverges from scene target ({duration_target:.1f}s).",
                    "Re-run Auto-Split for target duration or adjust individual shot durations.",
                )

        # ------------------------------------------------------------------
        # 4. Visual Asset Readiness (0-100, truthful pending_asset reporting)
        # ------------------------------------------------------------------
        asset_pts = 0
        has_char_ref = False
        if matched_char:
            has_char_ref = any(
                bool(getattr(matched_char, col, None))
                for col in (
                    "closeup_image_url",
                    "front_image_url",
                    "three_quarter_image_url",
                    "side_image_url",
                    "expression_image_url",
                )
            )
            if not has_char_ref:
                char_states = states_map.get(getattr(matched_char, "id", None), [])
                has_char_ref = any(bool(getattr(s, "image_url", None)) for s in char_states)

        if has_char_ref:
            asset_pts += 50
        else:
            _add_issue(
                "asset_readiness",
                "INFO",
                "Character visual reference sheet not rendered/uploaded yet (pending_asset).",
                "Generate or upload character close-up/front sheet in Master Production Bible.",
            )

        shots_with_media = 0
        for sh in shots:
            layers = getattr(sh, "fg_bg_layers", None)
            if isinstance(layers, dict) and (layers.get("preview_url") or layers.get("custom_background")):
                shots_with_media += 1
        media_ratio = (shots_with_media / len(shots)) if shots else 0.0
        asset_pts += round(50 * media_ratio)
        if shots_with_media == 0:
            _add_issue(
                "asset_readiness",
                "INFO",
                "No visual keyframe/preview media attached to scene shots yet (pending_asset).",
                "Generate a 360p preview keyframe in Scene Detail Drawer or Studio Viewport.",
            )

        if has_char_ref and shots_with_media > 0:
            asset_status = "ready"
        elif has_char_ref or shots_with_media > 0:
            asset_status = "partial"
        else:
            asset_status = "pending_asset"

        # ------------------------------------------------------------------
        # 5. HARD GATE (Act 2-4 quality patch): mechanic-label hygiene,
        #    plant identity consistency, literal payoff closure in window.
        #    Adjacent-beat repetition is project-level (summarize_project_qc).
        # ------------------------------------------------------------------
        hard_gate_failures: list[str] = []
        _leaked_labels = extract_mechanic_labels(narrative_goal)
        _scene_meta = getattr(scene, "scene_metadata", None)
        if not isinstance(_scene_meta, dict):
            _scene_meta = scene.get("scene_metadata") if isinstance(scene, dict) else {}
            if not isinstance(_scene_meta, dict):
                _scene_meta = {}
        if _leaked_labels:
            # Any mechanic label surviving in narrative_goal text is leakage;
            # structured metadata is where mechanics belong.
            hard_gate_failures.append(
                f"Raw mechanic label(s) {_leaked_labels} present in narrative_goal (should live only in scene_metadata)."
            )

        _ledger = plant_ledger if plant_ledger is not None else QCEvaluationEngine._extract_plant_ledger(project)
        _payoff_reports: list[dict[str, Any]] = []
        if _ledger:
            _index = dict(scene_index or {})
            _cur_num = int(getattr(scene, "scene_number", 0) or (scene.get("scene_number") if isinstance(scene, dict) else 0) or 0)
            if _cur_num and _cur_num not in _index:
                _index[_cur_num] = QCEvaluationEngine._scene_record(scene, shots)
            for _entry in _ledger:
                _rep = validate_payoff_window(_entry, _index)
                _payoff_reports.append(_rep)
                # Scene attribution: payoff/generic failures attach only to scenes
                # inside the payoff window; a missing payoff must not mark every
                # earlier scene FAIL. Generic-plant identity debt attaches to the
                # target scene (definition lives with its target).
                _target = _rep.get("payoff_scene") or 0
                _in_window = _cur_num in (_rep.get("window_scenes") or [])
                if not _in_window and _rep.get("status") == "FAIL":
                    continue
                if _rep.get("generic_plant_warning"):
                    _msg = (
                        f"Plant identity inconsistent: '{_entry.get('plant', '')}' is a generic single-word plant; "
                        f"require the literal object phrase from the treatment ledger."
                    )
                    if _msg not in hard_gate_failures:
                        hard_gate_failures.append(_msg)
                if _rep.get("status") == "FAIL":
                    if not _rep.get("plant_phrase_in_window"):
                        _msg = (
                            f"Plant payoff FAIL: plant '{normalize_plant_phrase(str(_entry.get('plant') or ''))}' "
                            f"does not appear (literal phrase/token identity) in payoff window {_rep.get('window_scenes')}."
                        )
                    else:
                        _msg = (
                            f"Plant payoff FAIL: payoff action for '{normalize_plant_phrase(str(_entry.get('plant') or ''))}' "
                            f"not executed in window {_rep.get('window_scenes')} (target scene {_rep.get('payoff_scene')})."
                        )
                    if _msg not in hard_gate_failures:
                        hard_gate_failures.append(_msg)
        for _msg in hard_gate_failures:
            _add_issue(
                "hard_gate_quality",
                "CRITICAL",
                _msg,
                "Rewrite narrative_goal as a natural dramatic action, store mechanics in scene_metadata, "
                "name the literal plant phrase, and execute the payoff action in the target scene (+/-1).",
            )

        sub_scores = {
            "narrative_pacing": int(min(100, max(0, narrative_pts))),
            "continuity_dna": int(min(100, max(0, continuity_pts))),
            "optical_coverage": int(min(100, max(0, optical_pts))),
            "asset_readiness": int(min(100, max(0, asset_pts))),
        }
        # Calibration (Master Blueprint): continuum_score measures screenplay /
        # shot-plan continuity. Asset readiness is production readiness (rendered
        # character sheets and keyframes), reported separately below; pending
        # media must not masquerade as narrative discontinuity. Hard-gate
        # failures remain CRITICAL regardless of this averaging change.
        continuum_subscores = {
            "narrative_pacing": sub_scores["narrative_pacing"],
            "continuity_dna": sub_scores["continuity_dna"],
            "optical_coverage": sub_scores["optical_coverage"],
        }
        overall_score_100 = round(sum(continuum_subscores.values()) / 3.0, 1)
        overall_score = round(overall_score_100 / 100.0, 3)
        production_readiness_score_100 = float(sub_scores["asset_readiness"])

        if critical_defects or overall_score_100 < 55.0:
            audit_status = "FAIL"
        elif overall_score_100 >= 80.0 and len(warnings) == 0:
            audit_status = "PASS"
        elif overall_score_100 >= 75.0 and len(critical_defects) == 0:
            audit_status = "PASS" if len(warnings) <= 1 else "WARN"
        else:
            audit_status = "WARN"

        findings_json = [f"[{iss['severity']}] {iss['message']}" for iss in issues]
        if not findings_json:
            findings_json.append("[PASS] Narrative pacing, Character DNA continuity, optical coverage, and assets verified.")

        return {
            "scene_id": str(getattr(scene, "id", "")),
            "scene_number": getattr(scene, "scene_number", None),
            "overall_score": overall_score,
            "overall_score_100": overall_score_100,
            "continuum_score_100": overall_score_100,
            "production_readiness_score_100": production_readiness_score_100,
            "cast_known": cast_known,
            "passed": audit_status == "PASS",
            "status": audit_status,
            "asset_status": asset_status,
            "sub_scores": sub_scores,
            "issues": issues,
            "critical_defects": critical_defects,
            "warnings": warnings,
            "hard_gate_failures": hard_gate_failures,
            "plant_payoff_reports": _payoff_reports,
            "findings_json": findings_json,
            "metrics": {
                "face_similarity_insightface": None,
                "clip_text_video_score": None,
                "aesthetic_score": None,
                "temporal_jitter_variance": None,
                "audio_snr_db": None,
                "asset_readiness_ratio": round(media_ratio, 2),
                "dialogue_word_count": pacing["word_count"],
                "dialogue_max_words": pacing["max_allowed_words"],
                "shots_count": len(shots),
                "shot_duration_total": shot_duration_total,
                "style_code": style_code,
            },
        }

    @staticmethod
    def summarize_project_qc(
        project_id: str,
        scenes: list[Any],
        shots_by_scene: dict[Any, list[Any]],
        characters: list[Any],
        states_by_char: dict[Any, list[Any]],
        project: Any = None,
        bible: Any = None,
    ) -> dict[str, Any]:
        """Aggregate real project-wide QC Continuum score and top continuity gaps."""
        if not scenes:
            return {
                "project_id": project_id,
                "continuum_score": 0.0,
                "production_readiness_score": 0.0,
                "cast_known": False,
                "total_scenes": 0,
                "pass_count": 0,
                "warn_count": 0,
                "fail_count": 0,
                "pending_asset_count": 0,
                "status": "EMPTY",
                "top_gaps": [],
                "scene_audits": [],
            }

        total_acts = 4
        proj_settings = getattr(project, "settings", None)
        if isinstance(proj_settings, dict):
            tr = proj_settings.get("treatment") or {}
            if isinstance(tr.get("acts"), list) and tr["acts"]:
                total_acts = len(tr["acts"])
            elif tr.get("structure_type") == "3_act":
                total_acts = 3
            elif tr.get("structure_type") == "5_act":
                total_acts = 5

        _ledger = QCEvaluationEngine._extract_plant_ledger(project)
        _scene_index: dict[int, dict[str, Any]] = {}
        for _sc in scenes:
            _rec = QCEvaluationEngine._scene_record(_sc, shots_by_scene.get(getattr(_sc, "id", None), []))
            if _rec["scene_number"]:
                _scene_index[_rec["scene_number"]] = _rec
        _beat_repetitions = detect_adjacent_beat_repetitions(list(_scene_index.values()))

        has_cast = bool(characters)
        audits: list[dict[str, Any]] = []
        gap_counter: Counter[str] = Counter()
        if not has_cast:
            gap_counter[
                "Project has no cast characters locked in Master Production Bible."
            ] += 1
        pass_count = 0
        warn_count = 0
        fail_count = 0
        pending_asset_count = 0

        for sc in scenes:
            sc_shots = shots_by_scene.get(getattr(sc, "id", None), [])
            audit = QCEvaluationEngine.audit_scene(
                scene=sc,
                shots=sc_shots,
                characters=characters,
                states_by_char=states_by_char,
                project=project,
                bible=bible,
                total_acts=total_acts,
                scene_index=_scene_index,
                plant_ledger=_ledger,
            )
            audits.append({
                "scene_id": audit["scene_id"],
                "scene_number": audit["scene_number"],
                "overall_score_100": audit["overall_score_100"],
                "production_readiness_score_100": audit.get("production_readiness_score_100", 0.0),
                "cast_known": audit.get("cast_known", has_cast),
                "status": audit["status"],
                "asset_status": audit["asset_status"],
                "hard_gate_failures": list(audit.get("hard_gate_failures") or []),
            })
            if audit["status"] == "PASS":
                pass_count += 1
            elif audit["status"] == "WARN":
                warn_count += 1
            else:
                fail_count += 1
            if audit["asset_status"] == "pending_asset":
                pending_asset_count += 1
            for iss in audit["issues"]:
                if iss["severity"] in ("CRITICAL", "WARNING"):
                    gap_counter[iss["message"]] += 1

        # Hard gate (d): adjacent beat repetition forces FAIL on affected scenes.
        _beat_by_scene: dict[int, list[dict[str, Any]]] = {}
        for _hit in _beat_repetitions:
            for _n in _hit.get("scenes") or []:
                try:
                    _beat_by_scene.setdefault(int(_n), []).append(_hit)
                except (TypeError, ValueError):
                    continue
        if _beat_by_scene:
            _adjusted = []
            for _a in audits:
                _n = _a.get("scene_number")
                if _n in _beat_by_scene and _a.get("status") != "FAIL":
                    _hits = _beat_by_scene[_n]
                    _changed = dict(_a)
                    _changed["status"] = "FAIL"
                    _changed["hard_gate_failures"] = [
                        f"Adjacent beat repetition: '{h.get('mechanic')}' reused in scenes {h.get('scenes')} (span {h.get('span')})."
                        for h in _hits
                    ]
                    fail_count += 1
                    try:
                        warn_count = max(0, warn_count - (1 if _a.get("status") == "WARN" else 0))
                    except Exception:
                        pass
                    _adjusted.append(_changed)
                else:
                    _adjusted.append(_a)
            audits = _adjusted
            for _hit in _beat_repetitions:
                gap_counter[
                    f"Adjacent beat repetition: '{_hit.get('mechanic')}' in scenes {_hit.get('scenes')}"
                ] += 1

        continuum_score = round(sum(a["overall_score_100"] for a in audits) / len(audits), 1)
        production_readiness_score = round(
            sum(a.get("production_readiness_score_100", 0.0) for a in audits) / len(audits), 1
        ) if audits else 0.0
        overall_status = "FAIL" if fail_count > 0 else ("PASS" if warn_count == 0 and continuum_score >= 80.0 else "WARN")
        top_gaps = [{"message": msg, "affected_scenes": cnt} for msg, cnt in gap_counter.most_common(5)]

        return {
            "project_id": project_id,
            "continuum_score": continuum_score,
            "production_readiness_score": production_readiness_score,
            "cast_known": has_cast,
            "total_scenes": len(audits),
            "pass_count": pass_count,
            "warn_count": warn_count,
            "fail_count": fail_count,
            "pending_asset_count": pending_asset_count,
            "status": overall_status,
            "top_gaps": top_gaps,
            "scene_audits": audits,
            "adjacent_beat_repetitions": _beat_repetitions,
            "plant_ledger_entries": len(_ledger),
        }

    @staticmethod
    def evaluate(
        face_similarity: float | None = None,
        clip_score: float | None = None,
        aesthetic_score: float | None = None,
        temporal_jitter: float | None = None,
        audio_snr_db: float | None = None,
        custom_thresholds: dict[str, float] | None = None,
    ) -> dict[str, Any]:
        """Gatekeeper evaluation. Missing metrics are UNSCORED (excluded
        from the weighted score with an explicit warning) — never replaced
        with fabricated passing defaults — and a missing metric blocks
        `passed` (Phase 0 fail-open closure)."""
        critical_defects: list[str] = []
        warnings: list[str] = []

        thresholds = {
            "min_face_critical": 0.75,
            "min_face_warning": 0.85,
            "min_clip_critical": 0.70,
            "min_clip_warning": 0.80,
            "min_aesthetic_critical": 6.0,
            "min_aesthetic_warning": 8.0,
            "max_jitter_critical": 0.20,
            "max_jitter_warning": 0.10,
            "min_snr_critical": 22.0,
            "min_snr_warning": 32.0,
            "min_overall_score": 0.79,
        }
        if custom_thresholds:
            face_val = custom_thresholds.get("insightface_min", custom_thresholds.get("face_similarity"))
            if face_val is not None:
                thresholds["min_face_warning"] = float(face_val)
                thresholds["min_face_critical"] = max(0.50, float(face_val) - 0.10)
            clip_val = custom_thresholds.get("clip_min", custom_thresholds.get("clip_score"))
            if clip_val is not None:
                thresholds["min_clip_warning"] = float(clip_val)
                thresholds["min_clip_critical"] = max(0.50, float(clip_val) - 0.10)
            jitter_val = custom_thresholds.get(
                "optical_flow_jitter_max",
                custom_thresholds.get("temporal_jitter", custom_thresholds.get("temporal_jitter_variance")),
            )
            if jitter_val is not None:
                thresholds["max_jitter_warning"] = float(jitter_val)
                thresholds["max_jitter_critical"] = float(jitter_val) + 0.10
            aes_val = custom_thresholds.get("laion_min", custom_thresholds.get("aesthetic_score"))
            if aes_val is not None:
                thresholds["min_aesthetic_warning"] = float(aes_val)
                thresholds["min_aesthetic_critical"] = max(4.0, float(aes_val) - 2.0)
            snr_val = custom_thresholds.get("audio_snr_db_min", custom_thresholds.get("audio_snr_db"))
            if snr_val is not None:
                thresholds["min_snr_warning"] = float(snr_val)
                thresholds["min_snr_critical"] = max(12.0, float(snr_val) - 10.0)
            if "overall_score" in custom_thresholds:
                thresholds["min_overall_score"] = float(custom_thresholds["overall_score"])

        # 1. Normalize individual metrics into 0.0 - 1.0 scale.
        # None metrics are unscored: excluded from weighting, warned, and
        # they block `passed` below (no fabricated defaults).
        unavailable_metrics: list[str] = []
        weighted_parts: list[tuple[float, float]] = []  # (weight, normalized)

        if face_similarity is None:
            unavailable_metrics.append("face_similarity")
        else:
            norm_face = float(face_similarity)
            weighted_parts.append((0.30, norm_face))
            if norm_face < thresholds["min_face_critical"]:
                critical_defects.append(f"Critical face similarity failure: {norm_face:.2f} < {thresholds['min_face_critical']:.2f}")
            elif norm_face < thresholds["min_face_warning"]:
                warnings.append(f"Sub-optimal face similarity: {norm_face:.2f} < {thresholds['min_face_warning']:.2f} (Identity drift risk)")

        if clip_score is None:
            unavailable_metrics.append("clip_score")
        else:
            norm_clip = float(clip_score)
            weighted_parts.append((0.25, norm_clip))
            if norm_clip < thresholds["min_clip_critical"]:
                critical_defects.append(f"Prompt semantic misalignment: {norm_clip:.2f} < {thresholds['min_clip_critical']:.2f}")
            elif norm_clip < thresholds["min_clip_warning"]:
                warnings.append(f"Moderate prompt divergence: {norm_clip:.2f}")

        # Aesthetic score is 1.0 to 10.0
        if aesthetic_score is None:
            unavailable_metrics.append("aesthetic_score")
        else:
            raw_aesthetic = float(aesthetic_score)
            norm_aesthetic = min(max(raw_aesthetic / 10.0, 0.0), 1.0)
            weighted_parts.append((0.25, norm_aesthetic))
            if raw_aesthetic < thresholds["min_aesthetic_critical"]:
                critical_defects.append(f"Aesthetic rating below cinematic threshold: {raw_aesthetic:.1f}/10 < {thresholds['min_aesthetic_critical']:.1f}")
            elif raw_aesthetic < thresholds["min_aesthetic_warning"]:
                warnings.append(f"Marginal aesthetic quality: {raw_aesthetic:.1f}/10 < {thresholds['min_aesthetic_warning']:.1f}")

        # Temporal jitter (lower is better, ideally <= 0.12)
        if temporal_jitter is None:
            unavailable_metrics.append("temporal_jitter")
        else:
            raw_jitter = float(temporal_jitter)
            weighted_parts.append((0.10, max(0.0, 1.0 - (raw_jitter * 4.0))))
            if raw_jitter > thresholds["max_jitter_critical"]:
                critical_defects.append(f"Severe temporal jitter: {raw_jitter:.2f} > {thresholds['max_jitter_critical']:.2f} frame instability")
            elif raw_jitter > thresholds["max_jitter_warning"]:
                warnings.append(f"Elevated temporal jitter: {raw_jitter:.2f} > {thresholds['max_jitter_warning']:.2f}")

        # Audio SNR (in dB, ideally >= 25dB)
        if audio_snr_db is None:
            unavailable_metrics.append("audio_snr_db")
        else:
            raw_snr = float(audio_snr_db)
            weighted_parts.append((0.10, min(max(raw_snr / 40.0, 0.0), 1.0)))
            if raw_snr < thresholds["min_snr_critical"]:
                critical_defects.append(f"Acoustic SNR floor breach: {raw_snr:.1f} dB")
            elif raw_snr < thresholds["min_snr_warning"]:
                warnings.append(f"Elevated background noise: SNR {raw_snr:.1f} dB")

        for _m in unavailable_metrics:
            warnings.append(f"Metric unavailable (unscored, gate cannot pass): {_m}")

        # 2. Weighted overall score over PRESENT metrics only
        # (30% Face + 25% CLIP + 25% Aesthetic + 10% Stability + 10% Audio,
        # renormalized when a metric is unscored).
        _total_weight = sum(w for w, _ in weighted_parts)
        weighted_score = (
            sum(w * v for w, v in weighted_parts) / _total_weight
            if _total_weight > 0 else 0.0
        )
        overall_score = round(min(max(weighted_score, 0.0), 1.0), 3)

        # 3. Passed gate rule
        passed = (
            (overall_score >= thresholds["min_overall_score"])
            and (len(critical_defects) == 0)
            and not unavailable_metrics
        )

        findings = []
        if critical_defects:
            findings.extend([f"[CRITICAL] {d}" for d in critical_defects])
        if warnings:
            findings.extend([f"[WARNING] {w}" for w in warnings])
        if passed and not findings:
            findings.append("[PASS] All cinematic metrics exceed standard release thresholds.")

        from backend.app.services.qc_inference import get_all_inference_readiness

        engine_readiness = get_all_inference_readiness()["engines"]
        unavailable_engines = [
            name for name, info in engine_readiness.items() if info.get("status") != "READY"
        ]
        scoring_mode = "CALIBRATED" if (not unavailable_metrics and not unavailable_engines) else "DETERMINISTIC_FALLBACK"

        return {
            "overall_score": overall_score,
            "passed": passed,
            "scoring_mode": scoring_mode,
            "metrics": {
                "face_similarity_insightface": face_similarity,
                "clip_text_video_score": clip_score,
                "aesthetic_score": aesthetic_score,
                "temporal_jitter_variance": temporal_jitter,
                "audio_snr_db": audio_snr_db,
            },
            "critical_defects": critical_defects,
            "warnings": warnings,
            "findings_json": findings,
            "unavailable_metrics": unavailable_metrics,
            "unavailable_engines": unavailable_engines,
            "engine_readiness": engine_readiness,
        }

    @classmethod
    def build_post_render_qc_report(
        cls,
        *,
        shot_id: str,
        scene: Any,
        shots: list[Any],
        characters: list[Any] | None = None,
        states_by_char: dict[Any, list[Any]] | None = None,
        project: Any = None,
        bible: Any = None,
        asset_id: str | None = None,
        job_error: str | None = None,
    ) -> dict[str, Any]:
        """Build a non-blocking post-render qc_reports payload with honest telemetry."""
        from backend.app.services.qc_inference import build_post_render_qc_telemetry

        det_audit = cls.audit_scene(
            scene=scene,
            shots=shots,
            characters=characters,
            states_by_char=states_by_char,
            project=project,
            bible=bible,
        )
        telemetry = build_post_render_qc_telemetry(deterministic_audit=det_audit)
        det_score = telemetry["deterministic_fallback_score"]
        raw_issues = list(det_audit.get("issues") or [])
        failed_reasons = [str(i) for i in raw_issues if i]
        project_id_val = getattr(project, "id", None) or getattr(scene, "project_id", None)
        scene_id_val = getattr(scene, "id", None)
        return {
            "shot_id": str(shot_id),
            "asset_id": str(asset_id) if asset_id else None,
            "overall_score": det_score if det_score is not None else 0.0,
            "passed": False,  # Perceptual engines uncalibrated; never masquerades as certified pass
            "face_similarity": None,
            "clip_score": None,
            "aesthetic_score": None,
            "temporal_jitter": None,
            "audio_snr_db": None,
            "findings_json": {
                "issues": raw_issues,
                "deterministic_audit": {
                    "overall_score_100": det_audit.get("overall_score_100"),
                    "status": det_audit.get("status"),
                },
                "correlation": {
                    "project_id": str(project_id_val) if project_id_val is not None else None,
                    "scene_id": str(scene_id_val) if scene_id_val is not None else None,
                    "shot_id": str(shot_id),
                    "asset_id": str(asset_id) if asset_id else None,
                },
                "failure_summary": {
                    "has_failures": bool(failed_reasons or job_error),
                    "issue_count": len(failed_reasons),
                    "reasons": failed_reasons[:10],
                    **({"job_error": str(job_error)} if job_error else {}),
                },
                **telemetry,
            },
        }
