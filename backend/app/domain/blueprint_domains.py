"""Blueprint domain separation and phase context profiles.

The legacy V6.1 prompt_block mixes three different jobs in one text:
screenplay production, screenplay evaluation, and SRT production. Sending
the whole block into every generation call was a measured root cause of the
quality regression (31,994 chars re-sent per 6-scene chunk to a Lite model).

This module separates the domains deterministically by PART heading:

- SCREENPLAY_PRODUCTION: Parts I, II, III, IV, V, VI, VII, VIII, IX, X, XVI
  (identity, story intelligence, dramaturgy, information/suspense, genre,
  dialogue, emotion, continuity, pacing, plan-execute, final rules).
- SCREENPLAY_EVALUATION: Parts I, XI, XIII, XIV, XVI (rule hierarchy,
  validation system, quality scoring, script-doctor protocol, final gate).
- SRT_ANALYSIS: the full legacy block verbatim (its native domain), used
  only by SRT evaluation paths.

Phase profiles then select a budgeted slice: pillars first (operational,
high-signal), then domain sections in document order, sentence-granular,
never exceeding the phase budget (plus one sentence of slack).
"""

from __future__ import annotations

import re
from enum import StrEnum
from typing import Any


class BlueprintDomain(StrEnum):
    SCREENPLAY_PRODUCTION = "screenplay_production"
    SCREENPLAY_EVALUATION = "screenplay_evaluation"
    SRT_ANALYSIS = "srt_analysis"


# PART numeral -> domains it feeds. Unlisted parts feed no domain (dropped).
_PART_DOMAINS: dict[str, frozenset[BlueprintDomain]] = {
    "I": frozenset({BlueprintDomain.SCREENPLAY_PRODUCTION, BlueprintDomain.SCREENPLAY_EVALUATION}),
    "II": frozenset({BlueprintDomain.SCREENPLAY_PRODUCTION}),
    "III": frozenset({BlueprintDomain.SCREENPLAY_PRODUCTION}),
    "IV": frozenset({BlueprintDomain.SCREENPLAY_PRODUCTION}),
    "V": frozenset({BlueprintDomain.SCREENPLAY_PRODUCTION}),
    "VI": frozenset({BlueprintDomain.SCREENPLAY_PRODUCTION}),
    "VII": frozenset({BlueprintDomain.SCREENPLAY_PRODUCTION}),
    "VIII": frozenset({BlueprintDomain.SCREENPLAY_PRODUCTION}),
    "IX": frozenset({BlueprintDomain.SCREENPLAY_PRODUCTION}),
    "X": frozenset({BlueprintDomain.SCREENPLAY_PRODUCTION}),
    "XI": frozenset({BlueprintDomain.SCREENPLAY_EVALUATION}),
    "XIII": frozenset({BlueprintDomain.SCREENPLAY_EVALUATION}),
    "XIV": frozenset({BlueprintDomain.SCREENPLAY_EVALUATION}),
    "XVI": frozenset({BlueprintDomain.SCREENPLAY_PRODUCTION, BlueprintDomain.SCREENPLAY_EVALUATION}),
}

_PART_HEADER_RE = re.compile(r"^PART\s+([IVX]+)\s+—", re.MULTILINE)

# Phase budgets are character budgets validated against production needs
# (2026-12-16): treatment needs global philosophy + rubric skim; act/scene
# generation receives beat sheets and ledgers separately, so its blueprint
# slice can stay small; director needs visual grammar only; the judge needs
# the evaluation rubric. All are 8-25x smaller than the legacy full block.
PHASE_BUDGETS: dict[str, int] = {
    "treatment": 4200,
    "act": 2600,
    "scene": 1400,
    "director": 1600,
    "judge": 3000,
    "evaluation": 3000,
}

_PHASE_DOMAIN: dict[str, BlueprintDomain] = {
    "treatment": BlueprintDomain.SCREENPLAY_PRODUCTION,
    "act": BlueprintDomain.SCREENPLAY_PRODUCTION,
    "scene": BlueprintDomain.SCREENPLAY_PRODUCTION,
    "director": BlueprintDomain.SCREENPLAY_PRODUCTION,
    "judge": BlueprintDomain.SCREENPLAY_EVALUATION,
    "evaluation": BlueprintDomain.SCREENPLAY_EVALUATION,
}


def parse_blueprint_parts(prompt_block: str) -> list[tuple[str, str]]:
    """Split a prompt_block into (roman_numeral, body) by PART headings."""
    text = str(prompt_block or "")
    matches = list(_PART_HEADER_RE.finditer(text))
    if not matches:
        return []
    parts: list[tuple[str, str]] = []
    for idx, match in enumerate(matches):
        start = match.start()
        end = matches[idx + 1].start() if idx + 1 < len(matches) else len(text)
        body = text[match.end():end].strip()
        parts.append((match.group(1), body))
    return parts


def domain_parts(prompt_block: str, domain: BlueprintDomain) -> list[tuple[str, str]]:
    """PART sections belonging to one domain, in document order."""
    if domain is BlueprintDomain.SRT_ANALYSIS:
        return parse_blueprint_parts(prompt_block)
    return [
        (numeral, body)
        for numeral, body in parse_blueprint_parts(prompt_block)
        if domain in _PART_DOMAINS.get(numeral, frozenset())
    ]


def _sentences(text: str) -> list[str]:
    flat = " ".join(str(text).split())
    if not flat:
        return []
    return [s.strip() + "." for s in flat.split(". ") if s.strip()]


def _pillar_lines(manifest: dict[str, Any], domain: BlueprintDomain) -> list[str]:
    pillars = manifest.get("pillars") if isinstance(manifest.get("pillars"), dict) else {}
    lines: list[str] = []
    for key, pillar in pillars.items():
        if domain is BlueprintDomain.SCREENPLAY_EVALUATION and key != "quality_evaluation_6_aspects":
            continue
        if domain is BlueprintDomain.SCREENPLAY_PRODUCTION and key == "quality_evaluation_6_aspects":
            continue
        directives = pillar.get("directives") if isinstance(pillar, dict) else None
        for directive in directives or []:
            text = str(directive).strip()
            if text:
                lines.append(f"[{key}] {text}")
    return lines


def domain_context_block(
    manifest: dict[str, Any] | None,
    *,
    domain: BlueprintDomain = BlueprintDomain.SCREENPLAY_PRODUCTION,
    phase: str = "treatment",
    max_chars: int | None = None,
) -> str:
    """Budgeted, domain-separated blueprint context for one generation phase.

    Pillars (operational directives) are allocated first up to 55% of the
    budget; the remainder is filled with domain PART sections in order.
    Sentence-granular fill keeps the block readable at any budget.
    Raises ValueError when no manifest/prompt_block is supplied, matching
    the fail-closed SSOT contract of blueprint_prompt_block_from_manifest.
    """
    if not isinstance(manifest, dict) or not str(manifest.get("prompt_block") or "").strip():
        raise ValueError(
            "No selected screenwriter blueprint manifest supplied; "
            "selected-blueprint manifest has no prompt_block; "
            "refusing static fallback."
        )
    budget = int(max_chars or PHASE_BUDGETS.get(phase, 2400))
    if domain is BlueprintDomain.SRT_ANALYSIS:
        return str(manifest["prompt_block"])
    if not domain_parts(str(manifest.get("prompt_block") or ""), domain):
        # Legacy/custom blocks without PART structure: compact digest within
        # the same phase budget instead of silently dropping the blueprint.
        from backend.app.domain.master_screenwriter_blueprint import compact_blueprint_digest

        pillars = manifest.get("pillars") if isinstance(manifest.get("pillars"), dict) else None
        aspects = manifest.get("quality_aspects") if isinstance(manifest.get("quality_aspects"), list) else None
        return compact_blueprint_digest(
            str(manifest["prompt_block"]), pillars, aspects, max_chars=budget
        )
    header = f"[BLUEPRINT DOMAIN: {domain.value} | PHASE: {phase}]"
    out: list[str] = [header]
    used = len(header) + 1

    def _append(text: str) -> bool:
        nonlocal used
        cost = len(text) + 1
        if used + cost > budget:
            return False
        out.append(text)
        used += cost
        return True

    pillar_budget_end = int(budget * 0.55)
    for line in _pillar_lines(manifest, domain):
        if used >= pillar_budget_end:
            break
        _append(line)
    for numeral, body in domain_parts(str(manifest.get("prompt_block") or ""), domain):
        _append(f"PART {numeral}")
        for sentence in _sentences(body):
            if not _append(sentence):
                break
        if used >= budget:
            break
    return "\n".join(out)


def phase_blueprint_block(
    manifest: dict[str, Any] | None,
    *,
    phase: str = "treatment",
    max_chars: int | None = None,
) -> str:
    """Resolve the production-path context block for a phase."""
    domain = _PHASE_DOMAIN.get(phase, BlueprintDomain.SCREENPLAY_PRODUCTION)
    return domain_context_block(manifest, domain=domain, phase=phase, max_chars=max_chars)


def estimate_tokens(text: str) -> int:
    """Rough token estimate (~4 chars/token) for prompt diagnostics."""
    return max(1, len(text or "") // 4) if text else 0
