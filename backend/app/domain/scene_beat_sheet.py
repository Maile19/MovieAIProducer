"""Scene-level beat sheet: the plan of record between treatment and scenes.

Recovery architecture (Phase 2): a treatment that only states one goal and
one key beat per act cannot drive 50-200 scenes; each 6-scene chunk used to
improvise locally and fall into template loops. Now every scene is planned
before generation with its dramatic objective, conflict, emotional shift,
information revealed, decision, setup/payoff references, and transition.
Chunk prompts receive only their own beats.

Beat sources, in order:
1. LLM-planned beats returned inside the treatment response (production).
2. Per-act LLM fill calls for large films when the treatment call omitted
   or truncated beats (strict: failure raises).
3. Deterministic scaffold derived from act goals + retention anchors +
   ledger windows (legacy treatments and small fixtures only; always
   recorded as ``beat_sheet_source="derived_scaffold"`` and logged, never
   silent).
"""

from __future__ import annotations

import json
import logging
import os
import re
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from pydantic import AliasChoices, BaseModel, Field, PrivateAttr, field_validator, model_validator

logger = logging.getLogger(__name__)

BEAT_SHEET_LLM_MAX_SINGLE_CALL = 60

# Top-level / nested containers that may carry beat dicts in LLM payloads.
_BEAT_CONTAINER_KEYS = ("scene_beat_sheet", "beats", "scene_beats", "beat_sheet")
# Wrapper keys unwrapped one level when the payload is nested ({"data": {...}}).
_BEAT_WRAPPER_KEYS = ("data", "result", "output")
# Scene-number field aliases accepted from LLM payloads.
_SCENE_NUMBER_ALIASES = ("scene_number", "scene", "scene_no", "scene_id", "number", "sceneNumber")
# Max per-entry drop reasons kept in diagnostics/log lines.
_MAX_DROP_REASONS = 10
# Post-mortem payload capture: characters kept in the truncated dump.
_POSTMORTEM_MAX_CHARS = 8000
_POSTMORTEM_MAX_ITEMS = 25


def _normalize_positive_int(value: Any, field_name: str) -> int:
    """Normalize an LLM-supplied scene/act number to a positive int.

    Accepts ints, integral floats, and unambiguous strings such as
    ``"Scene 1"``, ``"scene_01"``, ``"#3"`` or ``"12"``. Anything else
    (bools, multiple numbers, non-numeric text) raises ValueError so the
    caller can record an explicit drop reason instead of guessing.
    """
    if isinstance(value, bool):
        raise ValueError(f"{field_name} must be an integer, got bool {value!r}")
    if isinstance(value, int):
        number = value
    elif isinstance(value, float):
        if not value.is_integer():
            raise ValueError(f"{field_name} must be an integer, got {value!r}")
        number = int(value)
    elif isinstance(value, str):
        text = value.strip()
        match = re.fullmatch(r"(?:(?:scene|act)[_\-\s#]*)?(\d+)", text, flags=re.IGNORECASE)
        if match is None:
            match = re.fullmatch(r"(?:#\s*)(\d+)", text)
        if match is None:
            raise ValueError(f"{field_name} string {value!r} is not an unambiguous scene number")
        number = int(match.group(1))
    else:
        raise ValueError(f"{field_name} must be an integer, got {type(value).__name__} {value!r}")
    if number < 1:
        raise ValueError(f"{field_name} must be >= 1, got {number}")
    return number


class SceneBeat(BaseModel):
    """One planned scene. Field names follow existing project conventions
    (act_number, narrative_goal); ``act`` is accepted as an input alias.
    Scene-number aliases (``scene``, ``scene_no``, ``scene_id``, ``number``,
    ``sceneNumber``) and string forms (``"Scene 1"``, ``"scene_01"``) are
    normalized by the before-validators below."""

    model_config = {"populate_by_name": True}

    scene_number: int = Field(
        ge=1,
        validation_alias=AliasChoices(
            "scene_number", "scene", "scene_no", "scene_id", "number", "sceneNumber"
        ),
    )
    act_number: int = Field(
        default=1,
        ge=1,
        le=5,
        validation_alias=AliasChoices("act_number", "act", "act_no", "actNumber"),
    )
    slugline: str = ""
    narrative_goal: str = ""
    dramatic_objective: str = ""
    character_objective: str = ""
    conflict: str = ""
    obstacle: str = ""
    emotional_state_before: str = ""
    emotional_state_after: str = ""
    information_revealed: str = ""
    decision_or_reversal: str = ""
    setup_references: list[Any] = Field(default_factory=list)
    payoff_references: list[Any] = Field(default_factory=list)
    continuity_requirements: list[str] = Field(default_factory=list)
    transition_to_next_scene: str = ""
    estimated_duration_seconds: float = Field(default=10.0, gt=0)
    # --- Causal/psychology schema v2 (Phase 2, additive) -------------------
    # Derivable text fields default to None (sentinel): an omitted field is
    # filled deterministically from the legacy fields by the model validator
    # below and counted as derived in causal_chain_audit; an explicitly
    # supplied empty string stays empty so the strict boundary validator can
    # catch a model that included the field but left it blank.
    previous_condition: str | None = None
    new_condition: str | None = None
    causal_parent_scene: int | None = None
    status_change: str | None = None
    misbelief_challenged: str | None = None
    fear_triggered: str = ""
    dilemma_options: list[str] = Field(default_factory=list)
    dilemma_chosen: str | None = None
    price_paid: str | None = None
    relationship_before: str = ""
    relationship_after: str = ""
    emotion_subject: str = ""
    tension_level: int = Field(default=0, ge=0, le=10)
    is_turning_point: bool = Field(
        default=False,
        validation_alias=AliasChoices("is_turning_point", "turning_point"),
    )
    micro_beat: str | None = None

    # Fields filled by _derive_v2_fields (omitted-in-payload), so audits can
    # distinguish explicit model output from deterministic derivation even
    # though assignment marks them in model_fields_set.
    _derived_v2_fields: set[str] = PrivateAttr(default_factory=set)

    @model_validator(mode="after")
    def _derive_v2_fields(self) -> SceneBeat:
        """Fill omitted v2 fields from legacy fields (recorded derivation).

        Only None (omitted) values are derived. Explicit values — including
        explicit empty strings — are never overwritten.
        """
        if self.previous_condition is None:
            self._derived_v2_fields.add("previous_condition")
            self.previous_condition = (
                self.emotional_state_before or self.dramatic_objective or ""
            ).strip()
        if self.new_condition is None:
            self._derived_v2_fields.add("new_condition")
            self.new_condition = (
                self.emotional_state_after or self.decision_or_reversal or ""
            ).strip()
        if self.causal_parent_scene is None:
            self._derived_v2_fields.add("causal_parent_scene")
            self.causal_parent_scene = self.scene_number - 1 if self.scene_number > 1 else 0
        if self.status_change is None:
            self._derived_v2_fields.add("status_change")
            self.status_change = str(self.decision_or_reversal or "").strip()
        if self.misbelief_challenged is None:
            self._derived_v2_fields.add("misbelief_challenged")
            self.misbelief_challenged = (
                f"Belief tested by: {self.conflict}" if str(self.conflict or "").strip() else ""
            )
        if self.dilemma_chosen is None:
            self._derived_v2_fields.add("dilemma_chosen")
            self.dilemma_chosen = str(self.decision_or_reversal or "").strip()
        if self.price_paid is None:
            self._derived_v2_fields.add("price_paid")
            obstacle = str(self.obstacle or "").strip()
            self.price_paid = f"Cost surfaces: {obstacle}" if obstacle else ""
        if self.micro_beat is None:
            self.micro_beat = (
                str(self.transition_to_next_scene or "").strip()
                or f"{self.emotional_state_before} -> {self.emotional_state_after}".strip(" -")
            )
        return self

    @field_validator(
        "slugline", "narrative_goal", "dramatic_objective", "character_objective",
        "conflict", "obstacle", "emotional_state_before", "emotional_state_after",
        "information_revealed", "decision_or_reversal", "transition_to_next_scene",
        mode="before",
    )
    @classmethod
    def _coerce_text(cls, value: Any) -> str:
        return str(value or "").strip()

    @field_validator("scene_number", mode="before")
    @classmethod
    def _normalize_scene_number(cls, value: Any) -> Any:
        return _normalize_positive_int(value, "scene_number")

    @field_validator("act_number", mode="before")
    @classmethod
    def _normalize_act_number(cls, value: Any) -> Any:
        if value is None:
            return 1
        return _normalize_positive_int(value, "act_number")

    @field_validator("setup_references", "payoff_references", mode="before")
    @classmethod
    def _coerce_ref_list(cls, value: Any) -> Any:
        if value is None:
            return []
        if isinstance(value, list):
            return value
        return [value]

    @field_validator("dilemma_options", mode="before")
    @classmethod
    def _coerce_dilemma_options(cls, value: Any) -> Any:
        if value is None:
            return []
        if isinstance(value, list):
            return [str(item) for item in value]
        if isinstance(value, dict):
            return [str(v) for v in value.values() if str(v).strip()]
        return [str(value)]

    @field_validator("continuity_requirements", mode="before")
    @classmethod
    def _coerce_str_list(cls, value: Any) -> Any:
        if value is None:
            return []
        if isinstance(value, list):
            return [str(item) for item in value]
        return [str(value)]

    @field_validator("estimated_duration_seconds", mode="before")
    @classmethod
    def _normalize_duration(cls, value: Any) -> Any:
        # A missing/non-positive duration must not discard an otherwise
        # valid beat; fall back to the schema default of 10s.
        try:
            duration = float(value)
        except (TypeError, ValueError):
            return 10.0
        return duration if duration > 0 else 10.0


_REQUIRED_TEXT_FIELDS = (
    "narrative_goal",
    "dramatic_objective",
    "conflict",
    "obstacle",
    "emotional_state_before",
    "emotional_state_after",
    "information_revealed",
    "decision_or_reversal",
)


def _short_validation_reason(exc: Exception) -> str:
    """One-line, bounded reason for a dropped beat entry."""
    text = " ".join(str(exc).split())
    return text[:240]


def _coerce_beats_detailed(raw: Any) -> tuple[list[SceneBeat], list[str], int]:
    """Coerce a raw fragment, returning (beats, drop_reasons, raw_count)."""
    beats: list[SceneBeat] = []
    drops: list[str] = []
    if not isinstance(raw, list):
        return beats, drops, 0
    for idx, item in enumerate(raw):
        if not isinstance(item, dict):
            drops.append(f"entry[{idx}] not an object (got {type(item).__name__})")
            continue
        try:
            beats.append(SceneBeat(**item))
        except Exception as exc:  # noqa: BLE001 - drop reason recorded below
            drops.append(
                f"entry[{idx}] keys={sorted(item.keys())[:12]}: {_short_validation_reason(exc)}"
            )
            continue
    beats.sort(key=lambda b: b.scene_number)
    return beats, drops, len(raw)


def coerce_beats(raw: Any) -> list[SceneBeat]:
    """Parse beat dicts from an LLM payload fragment; invalid entries dropped.

    Drops are logged (bounded) with per-entry reasons so a payload whose
    beats all fail coercion is diagnosable instead of silently empty.
    """
    beats, drops, raw_count = _coerce_beats_detailed(raw)
    if drops:
        logger.warning(
            "coerce_beats_dropped raw_count=%s dropped=%s kept=%s reasons=%s",
            raw_count, len(drops), len(beats), drops[:_MAX_DROP_REASONS],
        )
    elif raw_count and not beats:
        logger.warning("coerce_beats_empty raw_count=%s", raw_count)
    return beats


def _candidate_containers(payload: dict[str, Any]) -> list[tuple[str, Any]]:
    """(label, raw) beat containers found in a payload, in priority order.

    Searches top-level keys, one wrapper level (``data``/``result``/
    ``output``), and nested per-act containers (``acts[].<key>``).
    """
    containers: list[tuple[str, Any]] = []
    seen_ids: set[int] = set()

    def _add(label: str, raw: Any) -> None:
        if isinstance(raw, list) and id(raw) not in seen_ids:
            seen_ids.add(id(raw))
            containers.append((label, raw))

    for key in _BEAT_CONTAINER_KEYS:
        _add(key, payload.get(key))
    for wrapper in _BEAT_WRAPPER_KEYS:
        inner = payload.get(wrapper)
        if isinstance(inner, dict):
            for key in _BEAT_CONTAINER_KEYS:
                _add(f"{wrapper}.{key}", inner.get(key))
            for act in inner.get("acts") or []:
                if isinstance(act, dict):
                    for key in _BEAT_CONTAINER_KEYS:
                        _add(f"{wrapper}.acts[].{key}", act.get(key))
    for act in payload.get("acts") or []:
        if isinstance(act, dict):
            for key in _BEAT_CONTAINER_KEYS:
                _add(f"acts[].{key}", act.get(key))
    return containers


def summarize_beat_payload(payload: Any) -> dict[str, Any]:
    """Safe structural summary of an LLM beat payload for logs/post-mortems.

    Reports top-level and nested container keys, raw candidate counts,
    extracted scene numbers, and drop reasons — never secret values.
    """
    summary: dict[str, Any] = {
        "top_level_keys": [],
        "containers": {},
        "nested_act_keys": [],
        "raw_candidate_count": 0,
        "extracted_scene_numbers": [],
        "dropped_count": 0,
        "drop_reasons": [],
    }
    if not isinstance(payload, dict):
        summary["payload_type"] = type(payload).__name__
        return summary
    summary["top_level_keys"] = sorted(str(k) for k in payload.keys())[:40]
    nested_keys: list[str] = []
    for act in payload.get("acts") or []:
        if isinstance(act, dict):
            for key in sorted(str(k) for k in act.keys()):
                if key not in nested_keys:
                    nested_keys.append(key)
    summary["nested_act_keys"] = nested_keys[:40]
    beats: list[SceneBeat] = []
    drops: list[str] = []
    raw_total = 0
    for label, raw in _candidate_containers(payload):
        coerced, container_drops, raw_count = _coerce_beats_detailed(
            _nested_entries_with_parent_act(payload, label, raw)
        )
        summary["containers"][label] = {"raw": raw_count, "kept": len(coerced)}
        raw_total += raw_count
        beats.extend(coerced)
        drops.extend(container_drops)
    summary["raw_candidate_count"] = raw_total
    summary["extracted_scene_numbers"] = sorted({b.scene_number for b in beats})[:200]
    summary["dropped_count"] = len(drops)
    summary["drop_reasons"] = drops[:_MAX_DROP_REASONS]
    return summary


def _nested_entries_with_parent_act(
    payload: dict[str, Any], label: str, raw: Any
) -> Any:
    """For ``acts[].<key>`` containers, inject the parent act_number into
    copies of beat dicts that carry no act alias (mirrors beats_from_payload)."""
    if "acts[]" not in label or not isinstance(raw, list):
        return raw
    parent_act: Any = None
    # Recover the parent act by identity match on the container list.
    sources: list[dict[str, Any]] = [payload]
    for wrapper in _BEAT_WRAPPER_KEYS:
        inner = payload.get(wrapper)
        if isinstance(inner, dict):
            sources.append(inner)
    for source in sources:
        for act in source.get("acts") or []:
            if not isinstance(act, dict):
                continue
            for key in _BEAT_CONTAINER_KEYS:
                if act.get(key) is raw:
                    parent_act = act.get("act_number", act.get("act"))
                    break
            if parent_act is not None:
                break
        if parent_act is not None:
            break
    if parent_act is None:
        return raw
    out: list[Any] = []
    for item in raw:
        if isinstance(item, dict) and not any(
            alias in item for alias in ("act_number", "act", "act_no", "actNumber")
        ):
            entry = dict(item)
            entry["act_number"] = parent_act
            out.append(entry)
        else:
            out.append(item)
    return out


def beats_from_payload(payload: dict[str, Any] | None) -> list[SceneBeat]:
    """Extract beats from any known container in an LLM payload.

    Merges top-level, wrapper-level, and nested ``acts[].<key>`` containers
    (first occurrence wins per scene_number). When nothing usable is
    extracted but the payload carried candidates, a bounded diagnostic
    warning is logged (keys, raw counts, drop reasons, extracted scenes).
    """
    if not isinstance(payload, dict):
        logger.warning(
            "beats_from_payload_empty payload_type=%s (expected JSON object)",
            type(payload).__name__ if payload is not None else "None",
        )
        return []
    merged: dict[int, SceneBeat] = {}
    raw_total = 0
    drops: list[str] = []
    for label, raw in _candidate_containers(payload):
        coerced, container_drops, raw_count = _coerce_beats_detailed(
            _nested_entries_with_parent_act(payload, label, raw)
        )
        raw_total += raw_count
        drops.extend(container_drops)
        for beat in coerced:
            merged.setdefault(beat.scene_number, beat)
    beats = [merged[n] for n in sorted(merged)]
    if not beats:
        summary = summarize_beat_payload(payload)
        logger.warning(
            "beats_from_payload_empty keys=%s nested_act_keys=%s containers=%s "
            "raw_candidates=%s dropped=%s drop_reasons=%s",
            summary["top_level_keys"],
            summary["nested_act_keys"],
            summary["containers"],
            raw_total,
            len(drops),
            (drops or summary["drop_reasons"])[:_MAX_DROP_REASONS],
        )
    return beats


_SECRET_KEY_RE = re.compile(r"(api[_-]?key|authorization|token|secret|password|cookie)", re.IGNORECASE)


def _redact_for_postmortem(value: Any, depth: int = 0) -> Any:
    if depth > 6:
        return "<truncated: depth>"
    if isinstance(value, dict):
        out: dict[str, Any] = {}
        for key, item in list(value.items())[:60]:
            if _SECRET_KEY_RE.search(str(key)):
                out[str(key)] = "***redacted***"
            else:
                out[str(key)] = _redact_for_postmortem(item, depth + 1)
        return out
    if isinstance(value, list):
        items = [_redact_for_postmortem(item, depth + 1) for item in value[:_POSTMORTEM_MAX_ITEMS]]
        if len(value) > _POSTMORTEM_MAX_ITEMS:
            items.append(f"<truncated: {len(value) - _POSTMORTEM_MAX_ITEMS} more items>")
        return items
    if isinstance(value, str) and len(value) > 500:
        return value[:500] + "<truncated>"
    return value


def capture_failed_beat_payload(
    payload: Any,
    *,
    act_number: int,
    attempt: int,
    errors: list[str],
    max_chars: int = _POSTMORTEM_MAX_CHARS,
) -> str:
    """Capture a bounded, redacted dump of a failed per-act LLM payload.

    Always logs the truncated dump; additionally writes a JSON artifact
    when ``MOVIEAI_BEAT_POSTMORTEM_DIR`` is set. Returns the truncated
    JSON string (also suitable for embedding in an exception message).
    """
    summary = summarize_beat_payload(payload)
    redacted = _redact_for_postmortem(payload)
    try:
        dump = json.dumps(redacted, default=str, ensure_ascii=False)
    except (TypeError, ValueError):
        dump = repr(redacted)
    truncated = dump[:max_chars]
    if len(dump) > max_chars:
        truncated += f"…<truncated {len(dump) - max_chars} chars>"
    logger.warning(
        "beat_sheet_postmortem act=%s attempt=%s errors=%s summary=%s payload=%s",
        act_number, attempt, errors[:4], summary, truncated,
    )
    postmortem_dir = (os.environ.get("MOVIEAI_BEAT_POSTMORTEM_DIR") or "").strip()
    if postmortem_dir:
        try:
            directory = Path(postmortem_dir)
            directory.mkdir(parents=True, exist_ok=True)
            stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%S%fZ")
            artifact = directory / f"beat-sheet-act{act_number}-attempt{attempt}-{stamp}.json"
            artifact.write_text(
                json.dumps(
                    {
                        "act_number": act_number,
                        "attempt": attempt,
                        "errors": errors[:10],
                        "summary": summary,
                        "payload_truncated": truncated,
                    },
                    default=str,
                    ensure_ascii=False,
                    indent=2,
                ),
                encoding="utf-8",
            )
            logger.warning("beat_sheet_postmortem_artifact act=%s path=%s", act_number, artifact)
        except OSError as exc:  # post-mortem capture must never mask the real failure
            logger.warning("beat_sheet_postmortem_artifact_failed act=%s error=%s", act_number, exc)
    return truncated


def validate_beat_sheet(
    beats: list[SceneBeat],
    *,
    total_scenes: int,
    act_bounds: list[tuple[int, int]],
    strict_v61_graph: bool = False,
    strict_v61_psychology: bool = False,
) -> list[str]:
    """Coverage + prerequisite-field validation. Empty list means valid."""
    errors: list[str] = []
    numbers = [b.scene_number for b in beats]
    expected = list(range(1, int(total_scenes) + 1))
    if sorted(numbers) != expected:
        missing = [n for n in expected if n not in set(numbers)]
        dupes = sorted({n for n in numbers if numbers.count(n) > 1})
        if missing:
            errors.append(f"beat sheet missing scenes: {missing[:20]}")
        if dupes:
            errors.append(f"beat sheet duplicate scenes: {dupes[:20]}")
    by_number = {b.scene_number: b for b in beats}
    for idx, (start, end) in enumerate(act_bounds, start=1):
        for number in range(start, end + 1):
            beat = by_number.get(number)
            if beat is not None and beat.act_number != idx:
                errors.append(f"scene {number} beat act {beat.act_number} != bounds act {idx}")
                break
    for beat in beats:
        for field in _REQUIRED_TEXT_FIELDS:
            if not str(getattr(beat, field) or "").strip():
                errors.append(f"scene {beat.scene_number} beat missing {field}")
        _before = str(beat.emotional_state_before or "").strip().lower()
        _after = str(beat.emotional_state_after or "").strip().lower()
        if _before and _after and _before == _after:
            errors.append(
                f"scene {beat.scene_number} beat emotional_state_after must differ from emotional_state_before"
            )
        for ref in list(beat.setup_references) + list(beat.payoff_references):
            ref_scene = ref.get("payoff_scene") if isinstance(ref, dict) else None
            if isinstance(ref_scene, int) and not (1 <= ref_scene <= int(total_scenes)):
                errors.append(
                    f"scene {beat.scene_number} references nonexistent payoff scene {ref_scene}"
                )
        for ref in beat.setup_references or []:
            if isinstance(ref, int) and not isinstance(ref, bool):
                if ref < 1 or ref >= beat.scene_number:
                    errors.append(
                        f"scene {beat.scene_number} has non-causal setup_reference {ref} (>= scene_number)"
                    )
                elif strict_v61_graph and ref in by_number:
                    src_payoffs = {
                        r for r in (by_number[ref].payoff_references or [])
                        if isinstance(r, int) and not isinstance(r, bool)
                    }
                    if beat.scene_number not in src_payoffs:
                        errors.append(
                            f"scene {ref} missing reciprocal payoff_reference to scene {beat.scene_number}"
                        )
        if strict_v61_psychology:
            for p_field in (
                "fear_triggered",
                "relationship_before",
                "relationship_after",
                "emotion_subject",
                "dilemma_chosen",
                "misbelief_challenged",
                "previous_condition",
                "new_condition",
            ):
                if not str(getattr(beat, p_field, "") or "").strip():
                    errors.append(f"scene {beat.scene_number} beat missing v6.1 psychology field {p_field}")
            if not [o for o in (beat.dilemma_options or []) if str(o).strip()]:
                errors.append(f"scene {beat.scene_number} beat missing v6.1 dilemma_options")
    return errors


def boundary_scene_numbers(
    beats: list[SceneBeat],
    *,
    act_bounds: list[tuple[int, int]] | None = None,
    ledger: list[dict[str, Any]] | None = None,
) -> set[int]:
    """Scenes getting STRICT causal validation (Q4): act starts/ends,
    midpoint, declared turning points, and plant/payoff target scenes."""
    numbers: set[int] = set()
    bounds = act_bounds or []
    for start, end in bounds:
        numbers.add(int(start))
        numbers.add(int(end))
    if beats:
        total = max(b.scene_number for b in beats)
        numbers.add(max(1, total // 2))  # midpoint
        numbers.add(total)  # climax/resolution
        for beat in beats:
            if beat.is_turning_point:
                numbers.add(beat.scene_number)
            for ref in beat.payoff_references or []:
                if isinstance(ref, dict) and isinstance(ref.get("payoff_scene"), int):
                    numbers.add(int(ref["payoff_scene"]))
    for entry in ledger or []:
        if isinstance(entry, dict):
            for key in ("payoff_scene", "payoff_target_scene", "target_scene"):
                try:
                    target = int(entry.get(key) or 0)
                except (TypeError, ValueError):
                    continue
                if target >= 1:
                    numbers.add(target)
                break
    return numbers


_DILEMMA_ARTICLES = {"a", "an", "the"}


def normalize_dilemma_text(value: Any) -> str:
    """Normalize text for dilemma matching only (originals are preserved).

    Lowercases, strips surrounding quotes/punctuation, collapses
    whitespace, and drops English articles so paraphrases that differ
    only in casing, punctuation, or leading articles compare equal.
    """
    text = str(value or "").strip().strip("\"'“”‘’«»").lower()
    text = re.sub(r"[^\w\s-]", " ", text)
    tokens = [t for t in text.split() if t not in _DILEMMA_ARTICLES]
    return " ".join(tokens)


def _dilemma_token_set(normalized: str) -> set[str]:
    return set(normalized.split())


def _dilemma_snap_target(chosen: str, options: list[str]) -> str | None:
    """Return the option to snap ``chosen`` to, or None if already a member.

    Membership tiers, in order: legacy prefix-24 substring match and
    normalized exact match pass untouched. Anything else deterministically
    snaps to the highest token-containment option; zero/ambiguous overlap
    falls back to the first option. Caller guarantees options are non-empty.
    """
    lowered = str(chosen).strip().lower()
    for option in options:
        opt_low = str(option).strip().lower()
        if lowered.startswith(opt_low[:24]) or opt_low[:24] in lowered:
            return None
    chosen_norm = normalize_dilemma_text(chosen)
    if not chosen_norm:
        return None
    option_norms = [normalize_dilemma_text(o) for o in options]
    if chosen_norm in option_norms:
        return None
    chosen_tokens = _dilemma_token_set(chosen_norm)
    best: str | None = None
    best_score = 0.0
    for option, opt_norm in zip(options, option_norms):
        opt_tokens = _dilemma_token_set(opt_norm)
        if not chosen_tokens or not opt_tokens:
            continue
        score = len(chosen_tokens & opt_tokens) / min(len(chosen_tokens), len(opt_tokens))
        if score > best_score:
            best, best_score = option, score
    return best if best is not None and best_score > 0 else options[0]


def validate_causal_chain(
    beats: list[SceneBeat],
    *,
    act_bounds: list[tuple[int, int]] | None = None,
    ledger: list[dict[str, Any]] | None = None,
    repairs: list[dict[str, Any]] | None = None,
) -> list[str]:
    """Causal-chain coherence over SceneBeat v2 fields.

    Blocking (strict) for act-boundary, turning-point, and payoff beats:
    dilemma_chosen, price_paid, and misbelief_challenged must be non-empty.
    Every beat must have a valid causal parent (0 only for scene 1, else a
    strictly earlier scene) and non-empty previous/new conditions. Routine
    intermediate beats are covered by sampled audit instead (Q4).

    Dilemma membership on strict beats is repairable, never a hard fail by
    itself: an exact/prefix match passes untouched; a derived or
    paraphrased choice deterministically snaps to the best-overlap option
    (first option on zero/ambiguous overlap) and, when ``repairs`` is
    supplied, appends a structured record. Empty chosen still fails via
    the non-empty check above.
    """
    errors: list[str] = []
    if not beats:
        return ["causal chain: no beats supplied"]
    strict = boundary_scene_numbers(beats, act_bounds=act_bounds, ledger=ledger)
    known = {b.scene_number for b in beats}
    total = max(known)
    for beat in beats:
        n = beat.scene_number
        parent = beat.causal_parent_scene
        if parent is None or parent < 0 or parent >= n or parent > total:
            errors.append(f"scene {n} beat causal_parent_scene {parent} is not an earlier scene")
        elif n > 1 and parent == 0:
            errors.append(f"scene {n} beat causal_parent_scene 0 (scene 1 only)")
        elif parent >= 1 and parent not in known:
            errors.append(f"scene {n} beat causal_parent_scene {parent} has no beat")
        if not str(beat.previous_condition or "").strip():
            errors.append(f"scene {n} beat missing previous_condition")
        if not str(beat.new_condition or "").strip():
            errors.append(f"scene {n} beat missing new_condition")
        if n in strict:
            for field in ("dilemma_chosen", "price_paid", "misbelief_challenged"):
                if not str(getattr(beat, field) or "").strip():
                    errors.append(f"scene {n} boundary beat missing {field} (strict causal chain)")
            _options = [str(o) for o in beat.dilemma_options if str(o).strip()]
            if _options and beat.dilemma_chosen:
                _snapped = _dilemma_snap_target(str(beat.dilemma_chosen), _options)
                if _snapped is not None:
                    _original = str(beat.dilemma_chosen)
                    _derived = "dilemma_chosen" in getattr(beat, "_derived_v2_fields", set())
                    beat.dilemma_chosen = _snapped
                    _record = {
                        "scene_number": n,
                        "original": _original,
                        "snapped": _snapped,
                        "reason": "derived_fallback" if _derived else "paraphrase_snap",
                    }
                    if repairs is not None:
                        repairs.append(_record)
                    logger.warning(
                        "dilemma_chosen_snapped scene=%s reason=%s original=%r snapped=%r",
                        n, _record["reason"], _original, _snapped,
                    )
    return errors


_V2_EXPLICIT_FIELDS = (
    "previous_condition", "new_condition", "causal_parent_scene",
    "misbelief_challenged", "dilemma_chosen", "price_paid",
)


def causal_chain_audit(
    beats: list[SceneBeat],
    *,
    act_bounds: list[tuple[int, int]] | None = None,
    ledger: list[dict[str, Any]] | None = None,
    sample_size: int = 8,
) -> dict[str, Any]:
    """Strict errors + sampled routine-beat audit + explicit-field coverage.

    Explicit coverage counts fields the source payload actually supplied
    (``model_fields_set``); omitted fields were derivation-filled by the
    SceneBeat validator and are reported as derived, never silently passed
    off as explicit model output.
    """
    _repairs: list[dict[str, Any]] = []
    errors = validate_causal_chain(
        beats, act_bounds=act_bounds, ledger=ledger, repairs=_repairs
    )
    strict = boundary_scene_numbers(beats, act_bounds=act_bounds, ledger=ledger)
    routine = [b for b in beats if b.scene_number not in strict]
    # Deterministic spread sample over routine beats (no RNG: reproducible).
    if routine and sample_size > 0:
        step = max(1, len(routine) // max(1, sample_size))
        sampled = routine[::step][:sample_size]
    else:
        sampled = []
    sampled_violations: list[str] = []
    for beat in sampled:
        for field in ("dilemma_chosen", "price_paid", "new_condition"):
            if not str(getattr(beat, field) or "").strip():
                sampled_violations.append(f"scene {beat.scene_number} sampled beat missing {field}")
    explicit: dict[str, float] = {}
    if beats:
        for field in _V2_EXPLICIT_FIELDS:
            hits = sum(
                1 for b in beats
                if field in b.model_fields_set and field not in b._derived_v2_fields
            )
            explicit[field] = round(hits / len(beats), 3)
    return {
        "strict_errors": errors,
        "strict_beats": sorted(strict),
        "sampled_audit": {
            "checked": len(sampled),
            "scenes": [b.scene_number for b in sampled],
            "violations": sampled_violations,
        },
        "explicit_field_coverage": explicit,
        "dilemma_repairs": _repairs,
        "valid": not errors,
    }


def normalize_plant_phrases(
    phrases: list[Any] | None,
    ledger: list[dict[str, Any]] | None,
) -> tuple[list[str], dict[str, str]]:
    """Map generated plant phrases onto canonical ledger phrases.

    Returns (canonical_phrases, variants) where variants maps each
    non-canonical surface form to the canonical phrase it collapsed to
    (or ``"unregistered"``). Token-overlap matching (>=0.6 Jaccard on
    content words) catches paraphrase drift without fuzzy string tricks.
    """
    from backend.app.domain.master_screenwriter_blueprint import normalize_plant_phrase

    canonicals: list[str] = []
    for entry in ledger or []:
        if isinstance(entry, dict) and str(entry.get("plant") or "").strip():
            canon = normalize_plant_phrase(str(entry["plant"]))
            if canon and canon not in canonicals:
                canonicals.append(canon)

    def _tokens(text: str) -> set[str]:
        return set(re.findall(r"[a-z0-9']+", text.lower()))

    out: list[str] = []
    variants: dict[str, str] = {}
    for raw in phrases or []:
        phrase = str(raw or "").strip()
        if not phrase:
            continue
        norm = normalize_plant_phrase(phrase)
        match = next((c for c in canonicals if c.lower() == norm.lower()), None)
        if match is None and canonicals:
            ptoks = _tokens(norm)
            best, best_sim = None, 0.0
            for canon in canonicals:
                ctoks = _tokens(canon)
                if ptoks and ctoks:
                    sim = len(ptoks & ctoks) / len(ptoks | ctoks)
                    if sim > best_sim:
                        best, best_sim = canon, sim
            if best is not None and best_sim >= 0.6:
                match = best
        chosen = match or norm
        if match is None:
            variants[phrase] = "unregistered"
        elif phrase != match:
            variants[phrase] = match
        if chosen not in out:
            out.append(chosen)
    return out, variants


def repair_beat_emotional_equality(beat: SceneBeat) -> bool:
    """Deterministically repair before==after emotional states.

    A beat whose after-state merely repeats its before-state carries no
    progression; treating it as valid wastes a full-window retry. Append
    a neutral progression marker so the states differ while preserving
    the LLM's chosen emotion word. Returns True when a repair was applied.
    """
    before = str(beat.emotional_state_before or "").strip()
    after = str(beat.emotional_state_after or "").strip()
    if not before or not after or before.lower() != after.lower():
        return False
    beat.emotional_state_after = f"{after.rstrip('.')} shifting"
    return True


def validate_beats_for_range(
    beats: list[SceneBeat],
    *,
    start: int,
    end: int,
    act_number: int | None = None,
    total_scenes: int | None = None,
    extracted_scene_numbers: list[int] | None = None,
) -> list[str]:
    """Content-contract validation for one act/range window of beats.

    Empty list means valid. Unlike ``coerce_beats`` (which silently drops
    malformed entries), an empty or incomplete window is reported here as
    specific errors so callers can feed them back on a bounded retry
    instead of mistaking the output for valid data.

    ``extracted_scene_numbers`` (all beats extracted from the payload,
    before range filtering) distinguishes "missing from the payload" from
    "present but filtered out by the act/scene window".
    """
    errors: list[str] = []
    numbers = [b.scene_number for b in beats]
    expected = list(range(int(start), int(end) + 1))
    missing = [n for n in expected if n not in set(numbers)]
    if missing:
        errors.append(f"beats missing scenes: {missing[:20]}")
        if extracted_scene_numbers is not None:
            extracted = sorted(set(extracted_scene_numbers))
            if not extracted:
                errors.append(
                    "no valid beats extracted from payload for this act "
                    "(see beats_from_payload_empty / beat_sheet_postmortem diagnostics)"
                )
            elif not (set(extracted) & set(expected)):
                errors.append(
                    f"extracted beats scenes {extracted[:20]} are all outside "
                    f"scenes {start}-{end} (present in payload but filtered "
                    f"out by scene range/act bounds)"
                )
    dupes = sorted({n for n in numbers if numbers.count(n) > 1})
    if dupes:
        errors.append(f"beats duplicate scenes: {dupes[:20]}")
    out_of_range = sorted({n for n in numbers if n not in set(expected)})
    if out_of_range:
        errors.append(
            f"beats outside scenes {start}-{end}: {out_of_range[:20]}"
        )
    for beat in beats:
        if act_number is not None and beat.act_number != int(act_number):
            errors.append(
                f"scene {beat.scene_number} beat act {beat.act_number} != act {act_number}"
            )
        for field in _REQUIRED_TEXT_FIELDS + ("character_objective",):
            if not str(getattr(beat, field, "") or "").strip():
                errors.append(f"scene {beat.scene_number} beat missing {field}")
        _before = str(beat.emotional_state_before or "").strip().lower()
        _after = str(beat.emotional_state_after or "").strip().lower()
        if _before and _after and _before == _after:
            errors.append(
                f"scene {beat.scene_number} beat emotional_state_after must differ from emotional_state_before"
            )
        if total_scenes is not None:
            for ref in list(beat.setup_references) + list(beat.payoff_references):
                ref_scene = ref.get("payoff_scene") if isinstance(ref, dict) else None
                if isinstance(ref_scene, int) and not (1 <= ref_scene <= int(total_scenes)):
                    errors.append(
                        f"scene {beat.scene_number} references nonexistent payoff scene {ref_scene}"
                    )
    return errors


def beats_for_range(beats: list[SceneBeat], start: int, end: int) -> list[SceneBeat]:
    return [b for b in beats if start <= b.scene_number <= end]


def render_beats_for_chunk(beats: list[SceneBeat]) -> str:
    """Compact chunk-scoped beat block for act/scene prompts."""
    if not beats:
        return ""
    lines = ["[SCENE BEAT SHEET — PLAN OF RECORD FOR THIS CHUNK]"]
    lines.append(
        "Write exactly these scenes following these beats. Each scene's narrative_goal must execute its "
        "beat's dramatic objective and decision; do not repeat a previous scene's goal, wording, or dialogue."
    )
    for beat in beats:
        refs: list[str] = []
        if beat.setup_references:
            refs.append(f"setups={beat.setup_references}")
        if beat.payoff_references:
            refs.append(f"payoffs={beat.payoff_references}")
        # Phase 0 render-what-you-store: character_objective and
        # continuity_requirements were stored on every beat but never
        # rendered, so chunk LLMs never saw them. v2 causal fields render
        # when present so Previous -> Trigger -> Decision -> New Condition
        # is executable instead of prose hope.
        extra: list[str] = []
        if str(beat.character_objective or "").strip():
            extra.append(f"character_want: {beat.character_objective}")
        if beat.continuity_requirements:
            extra.append(f"continuity: {'; '.join(beat.continuity_requirements)}")
        if str(beat.previous_condition or "").strip() or str(beat.new_condition or "").strip():
            extra.append(
                f"condition: {beat.previous_condition or '?'} -> {beat.new_condition or '?'}"
                f" (caused by Scene {beat.causal_parent_scene or 0})"
            )
        if str(beat.misbelief_challenged or "").strip():
            extra.append(f"misbelief_challenged: {beat.misbelief_challenged}")
        if beat.dilemma_options:
            extra.append(f"dilemma_options: {' / '.join(str(o) for o in beat.dilemma_options)}")
        if str(beat.dilemma_chosen or "").strip():
            extra.append(f"dilemma_chosen: {beat.dilemma_chosen}")
        if str(beat.price_paid or "").strip():
            extra.append(f"price_paid: {beat.price_paid}")
        if str(beat.relationship_before or "").strip() or str(beat.relationship_after or "").strip():
            extra.append(
                f"relationship: {beat.relationship_before or '?'} -> {beat.relationship_after or '?'}"
            )
        if str(beat.micro_beat or "").strip():
            extra.append(f"micro_beat: {beat.micro_beat}")
        if beat.tension_level:
            extra.append(f"tension: {beat.tension_level}/10")
        lines.append(
            f"- Scene {beat.scene_number} [{beat.slugline or 'slugline from beat'}] "
            f"goal: {beat.narrative_goal} | objective: {beat.dramatic_objective} | "
            f"conflict: {beat.conflict} | obstacle: {beat.obstacle} | "
            f"emotion: {beat.emotional_state_before} -> {beat.emotional_state_after} | "
            f"reveals: {beat.information_revealed} | decision: {beat.decision_or_reversal} | "
            f"transition: {beat.transition_to_next_scene}"
            + (f" | {' | '.join(extra)}" if extra else "")
            + (f" | {'; '.join(refs)}" if refs else "")
        )
    return "\n".join(lines)


def derive_beat_scaffold(
    treatment: dict[str, Any],
    *,
    total_scenes: int,
    act_bounds: list[tuple[int, int]],
    retention_blocks: list[Any] | None = None,
    ledger: list[dict[str, Any]] | None = None,
) -> list[SceneBeat]:
    """Deterministic fallback beats for legacy treatments without LLM beats.

    Every field is filled from act goal/key beat, retention anchors, and
    ledger windows so downstream validation and chunk prompts still have a
    per-scene plan. Callers must label the source as derived_scaffold.
    """
    acts = {int(a.get("act_number") or 0): a for a in (treatment.get("acts") or []) if isinstance(a, dict)}
    anchors: dict[int, Any] = {}
    for block in retention_blocks or []:
        anchor = getattr(block, "scene_anchor", None)
        if anchor is None and isinstance(block, dict):
            anchor = block.get("scene_anchor")
        if anchor:
            anchors[int(anchor)] = block
    payoff_windows: dict[int, list[dict[str, Any]]] = {}
    for entry in ledger or []:
        try:
            target = int(entry.get("payoff_scene") or 0)
        except (TypeError, ValueError):
            target = 0
        if target >= 1:
            payoff_windows[target] = payoff_windows.get(target, []) + [entry]

    beats: list[SceneBeat] = []
    for act_idx, (start, end) in enumerate(act_bounds, start=1):
        act_info = acts.get(act_idx) or {}
        act_goal = str(act_info.get("dramatic_goal") or treatment.get("logline") or "Advance the central dramatic question.")
        key_beat = str(act_info.get("key_beat") or act_goal)
        span = max(1, end - start + 1)
        for offset, number in enumerate(range(start, end + 1)):
            position = "opening" if offset == 0 else "closing" if offset == span - 1 else "middle"
            mechanic = anchors.get(number)
            mechanic_txt = ""
            if mechanic is not None:
                hook = getattr(mechanic, "hook_type", None) or (mechanic.get("hook_type") if isinstance(mechanic, dict) else "")
                mechanic_txt = f" Retention obligation ({hook}): stage this beat explicitly."
            payoff_refs = [
                {"plant": str(e.get("plant") or ""), "payoff_scene": int(e.get("payoff_scene") or 0)}
                for e in payoff_windows.get(number, [])
            ]
            setup_refs = [str(e.get("plant") or "") for e in (ledger or []) if e.get("plant")]
            beats.append(
                SceneBeat(
                    scene_number=number,
                    act_number=act_idx,
                    slugline="",
                    narrative_goal=f"{position.capitalize()} beat of Act {act_idx}: {act_goal}",
                    dramatic_objective=act_goal,
                    character_objective=f"Protagonist pursues the act objective under mounting cost ({key_beat})",
                    conflict=f"Opposition to the act objective escalates: {key_beat}",
                    obstacle="Concrete obstacle forces a changed decision, not restated exposition",
                    emotional_state_before="Guarded advance",
                    emotional_state_after="Costly resolve" if position != "middle" else "Pressured uncertainty",
                    information_revealed=f"Act {act_idx} key development: {key_beat}",
                    decision_or_reversal=(
                        "Irreversible decision closes the act threshold" if position == "closing"
                        else "Decision under pressure changes the next scene's options"
                    ),
                    setup_references=setup_refs if number == start else [],
                    payoff_references=payoff_refs,
                    continuity_requirements=[f"Carry Act {act_idx} state from previous scene"],
                    transition_to_next_scene="Consequence carries directly into the next scene",
                    estimated_duration_seconds=10.0,
                    # Causal v2 (explicit in scaffold; LLM beats derive when omitted):
                    previous_condition="Guarded advance",
                    new_condition="Costly resolve" if position != "middle" else "Pressured uncertainty",
                    causal_parent_scene=number - 1 if number > 1 else 0,
                    status_change=(
                        "Irreversible decision closes the act threshold" if position == "closing"
                        else "Decision under pressure changes the next scene's options"
                    ),
                    misbelief_challenged=f"Opposition to the act objective escalates: {key_beat}",
                    dilemma_options=[
                        "Hold course and pay the escalating cost",
                        "Change course and surrender the act objective",
                    ],
                    dilemma_chosen="Hold course and pay the escalating cost",
                    price_paid="Concrete obstacle forces a changed decision, not restated exposition",
                    relationship_before="Trust intact at act open",
                    relationship_after="Trust strained by the paid cost",
                    tension_level={"opening": 4, "middle": 6, "closing": 8}[position],
                    is_turning_point=position != "middle",
                    micro_beat="Consequence carries directly into the next scene",
                )
            )
            if mechanic_txt:
                beats[-1].narrative_goal += mechanic_txt
    return beats


def reconcile_setup_payoff_graph(
    beats: list[SceneBeat],
    *,
    known_scene_numbers: set[int] | None = None,
) -> dict[str, Any]:
    """Enforce causal setup_references (< scene_number) and bi-directional payoff_references.

    - Strips self-references and non-causal forward links (setup_ref >= scene_number).
    - Strips non-causal backward payoff links (payoff_ref <= scene_number).
    - Normalizes non-causal causal_parent_scene (self/forward/negative) to a valid prior scene.
    - When ``known_scene_numbers`` is supplied (e.g. partial-batch materialization),
      cross-batch causal setup/payoff links within ``known_scene_numbers`` are preserved.
    - Populates reciprocal payoff_references on every setup source scene and
      reciprocal setup_references on every payoff target scene present in ``beats``.
    """
    by_number = {b.scene_number: b for b in beats}
    valid_numbers = known_scene_numbers if known_scene_numbers is not None else set(by_number.keys())
    removed_non_causal: list[tuple[int, int]] = []
    repaired_causal_parents: list[tuple[int, int | None, int]] = []

    for beat in beats:
        sn = beat.scene_number
        parent = beat.causal_parent_scene
        if sn <= 1:
            if parent != 0:
                repaired_causal_parents.append((sn, parent, 0))
                beat.causal_parent_scene = 0
        elif parent is None or parent <= 0 or parent >= sn or parent not in valid_numbers:
            fallback_parent = (
                sn - 1
                if (sn - 1) in valid_numbers
                else max((n for n in valid_numbers if 1 <= n < sn), default=0)
            )
            repaired_causal_parents.append((sn, parent, fallback_parent))
            beat.causal_parent_scene = fallback_parent

        clean_setups: list[Any] = []
        seen_ints: set[int] = set()
        for ref in beat.setup_references or []:
            if isinstance(ref, int) and not isinstance(ref, bool):
                if 1 <= ref < sn and ref in valid_numbers:
                    if ref not in seen_ints:
                        clean_setups.append(ref)
                        seen_ints.add(ref)
                else:
                    removed_non_causal.append((sn, ref))
            else:
                clean_setups.append(ref)
        beat.setup_references = clean_setups

        clean_payoffs: list[Any] = []
        seen_pay_ints: set[int] = set()
        for ref in beat.payoff_references or []:
            if isinstance(ref, int) and not isinstance(ref, bool):
                if ref > sn and ref in valid_numbers:
                    if ref not in seen_pay_ints:
                        clean_payoffs.append(ref)
                        seen_pay_ints.add(ref)
            else:
                clean_payoffs.append(ref)
        beat.payoff_references = clean_payoffs

    # Pass 2: bi-directional pairing
    for beat in beats:
        sn = beat.scene_number
        for ref in list(beat.setup_references or []):
            if isinstance(ref, int) and not isinstance(ref, bool) and ref in by_number:
                src = by_number[ref]
                if sn not in (src.payoff_references or []):
                    src.payoff_references.append(sn)
        for ref in list(beat.payoff_references or []):
            if isinstance(ref, int) and not isinstance(ref, bool) and ref in by_number:
                tgt = by_number[ref]
                if sn not in (tgt.setup_references or []):
                    tgt.setup_references.append(sn)

    # Sort integer refs deterministically
    paired_edges = 0
    for beat in beats:
        int_setups = sorted({r for r in (beat.setup_references or []) if isinstance(r, int) and not isinstance(r, bool)})
        other_setups = [r for r in (beat.setup_references or []) if not (isinstance(r, int) and not isinstance(r, bool))]
        beat.setup_references = int_setups + other_setups

        int_payoffs = sorted({r for r in (beat.payoff_references or []) if isinstance(r, int) and not isinstance(r, bool)})
        other_payoffs = [r for r in (beat.payoff_references or []) if not (isinstance(r, int) and not isinstance(r, bool))]
        beat.payoff_references = int_payoffs + other_payoffs
        paired_edges += len(int_payoffs)

    return {
        "total_beats": len(beats),
        "removed_non_causal_setups": removed_non_causal,
        "repaired_causal_parents": repaired_causal_parents,
        "paired_edges": paired_edges,
        "beats_with_payoffs": sum(1 for b in beats if b.payoff_references),
    }


def backfill_v61_psychological_fields(beats: list[SceneBeat]) -> int:
    """Deterministically fill blank v6.1 psychological fields from beat context."""
    filled = 0
    for beat in beats:
        changed = False
        if not str(beat.fear_triggered or "").strip():
            conflict = str(beat.conflict or beat.obstacle or "escalating threat").strip()
            beat.fear_triggered = f"Loss of agency under pressure: {conflict[:120]}"
            changed = True
        if not str(beat.relationship_before or "").strip():
            beat.relationship_before = f"Guarded alliance entering scene {beat.scene_number}"
            changed = True
        if not str(beat.relationship_after or "").strip():
            turn = str(beat.decision_or_reversal or beat.emotional_state_after or "shifted trust").strip()
            beat.relationship_after = f"Recalibrated dynamic after: {turn[:120]}"
            changed = True
        if not str(beat.emotion_subject or "").strip():
            obj = str(beat.character_objective or beat.emotional_state_after or "protagonist resolve").strip()
            beat.emotion_subject = f"Protagonist inner stake: {obj[:120]}"
            changed = True
        if changed:
            filled += 1
    return filled
