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

from typing import Any

from pydantic import AliasChoices, BaseModel, Field, field_validator

BEAT_SHEET_LLM_MAX_SINGLE_CALL = 60


class SceneBeat(BaseModel):
    """One planned scene. Field names follow existing project conventions
    (act_number, narrative_goal); ``act`` is accepted as an input alias."""

    model_config = {"populate_by_name": True}

    scene_number: int = Field(ge=1)
    act_number: int = Field(default=1, ge=1, le=5, validation_alias=AliasChoices("act_number", "act"))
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

    @field_validator(
        "slugline", "narrative_goal", "dramatic_objective", "character_objective",
        "conflict", "obstacle", "emotional_state_before", "emotional_state_after",
        "information_revealed", "decision_or_reversal", "transition_to_next_scene",
        mode="before",
    )
    @classmethod
    def _coerce_text(cls, value: Any) -> str:
        return str(value or "").strip()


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


def coerce_beats(raw: Any) -> list[SceneBeat]:
    """Parse beat dicts from an LLM payload fragment; invalid entries dropped."""
    beats: list[SceneBeat] = []
    if not isinstance(raw, list):
        return beats
    for item in raw:
        if not isinstance(item, dict):
            continue
        try:
            beats.append(SceneBeat(**item))
        except Exception:
            continue
    beats.sort(key=lambda b: b.scene_number)
    return beats


def beats_from_payload(payload: dict[str, Any] | None) -> list[SceneBeat]:
    if not isinstance(payload, dict):
        return []
    for key in ("scene_beat_sheet", "beats", "scene_beats"):
        beats = coerce_beats(payload.get(key))
        if beats:
            return beats
    return []


def validate_beat_sheet(
    beats: list[SceneBeat],
    *,
    total_scenes: int,
    act_bounds: list[tuple[int, int]],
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
                break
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
        lines.append(
            f"- Scene {beat.scene_number} [{beat.slugline or 'slugline from beat'}] "
            f"goal: {beat.narrative_goal} | objective: {beat.dramatic_objective} | "
            f"conflict: {beat.conflict} | obstacle: {beat.obstacle} | "
            f"emotion: {beat.emotional_state_before} -> {beat.emotional_state_after} | "
            f"reveals: {beat.information_revealed} | decision: {beat.decision_or_reversal} | "
            f"transition: {beat.transition_to_next_scene}"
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
                )
            )
            if mechanic_txt:
                beats[-1].narrative_goal += mechanic_txt
    return beats
