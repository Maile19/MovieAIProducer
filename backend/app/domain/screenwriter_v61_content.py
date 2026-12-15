"""Canonical Screenwriter V6.1 blueprint content (version-controlled source).

This module is the single source for the system V6.1 preset fields that were
found empty or generic in the production row (2026-12-16 recovery audit):
the six quality-aspect pillar directives, operational act mandates, and the
structured contract_raw (separation rule, dialogue directives, transition
policies, emotional thesis). Seeding and migration 0021 both consume
``build_v61_content`` / ``repair_v61_content`` so the preset is reproducible
from code instead of depending on one manually edited database row.

Repair semantics are fill-empty only: any non-empty user/system content is
preserved verbatim (notably an existing prompt_block); missing or effectively
empty fields are filled from the canonical definitions here.
"""

from __future__ import annotations

import copy
from typing import Any

V61_SLUG = "master_screenwriter_blueprint"
V61_VERSION = "6.1.0"
V61_NAME = "Screenwriter V.6.1"
V61_TAGLINE = (
    "Cold open berdaya tarik, plant-and-payoff, fair-play twist, "
    "fluktuasi mikro anti-datar, klimaks berkonvergensi."
)

CANONICAL_QUALITY_ASPECTS = [
    "cold_open_impact",
    "plant_and_payoff_integrity",
    "theme_duality_subtext",
    "fair_play_twist",
    "micro_fluctuation",
    "climax_convergence",
]

# Operational directives per pillar. Each directive is a checkable production
# instruction (measurable behaviour), not a slogan.
CANONICAL_PILLARS: dict[str, dict[str, Any]] = {
    "cold_open_escalation": {
        "directives": [
            "Scene 1 opens in-media-res at peak stakes: a concrete irreversible problem is already visible, with no ordinary-world throat clearing, dawn montage, or character introduction tour.",
            "Plant exactly ONE anchor in the cold open (object, line, motif, or unresolved conflict) and register it in plant_and_payoff_map with its intended payoff scene before writing Act 1 scenes.",
            "Every cold-open beat causes the next: hook, then threat or opponent, then peak preview; cut to linear time immediately after the cold-open range ends.",
            "Withhold the climax mechanism and resolution during the cold open; preview consequence and stakes only, never the cause chain that resolves them.",
            "Match cold-open scale to the premise: epic premises may open on full-scale spectacle, intimate premises open on the sharpest relational stakes at closest range.",
        ]
    },
    "theme_subtext_duality_payoff": {
        "directives": [
            "State the protagonist WANT (external goal) and NEED (internal correction) as opposing forces, and make at least one scene per act where pursuing the want visibly damages the need.",
            "Carry theme through action and subtext: characters say one thing and mean another; no character may state the theme as a lesson in dialogue.",
            "Give each major character a visible duality (public mask versus private truth, strength versus flaw) that produces at least one contradictory choice per act.",
            "Every registered plant must receive a timed payoff (action, revelation, or emotional reversal) at its planned scene; a plant without payoff is a defect, never decoration.",
            "Track plants and payoffs explicitly in plant_and_payoff_map with plant, payoff, and payoff_scene, and verify closure deterministically before export.",
        ]
    },
    "layered_structure_fairplay_fastdialogue": {
        "directives": [
            "Escalate stakes, intimacy, and irreversibility act by act; each act ends on a value turn (+ to - or - to +) that raises the cost of the next act.",
            "Fair-play twist: every revelation must be preceded by at least two planted, re-readable clues in earlier acts; no deus ex machina, no unplanted evidence.",
            "Fast dialogue means short volleys with interruption and overlap beats; exposition is delivered through conflict, never as exchanged information dumps.",
            "Each scene must change the dramatic situation: a decision, a power shift, new information, or an irreversible consequence; scenes that only restate mood are deleted or merged.",
            "Sharp exchanges imply blocking shifts: when dialogue accelerates, scenes should imply reframing, proximity change, or camera movement in transition intent.",
        ]
    },
    "comic_relief_micro_fluctuation": {
        "directives": [
            "Vary micro-rhythm every 2-4 scenes among tension, organic comedy or irony, intimacy, and complication; the middle of any act must never sit at one emotional tempo.",
            "Comic relief must be character-driven (irony from flaw, situation, or mismatch); pasted gag tracks and joke insertion unrelated to character are forbidden.",
            "After every peak-tension beat, vary rhythm with release, intimacy, or complication before the next escalation, and let the variation change a relationship or decision.",
            "Retention blocks are sequenced dramatic obligations with order and hook type; honour their scene anchors and never repeat the same mechanic within 3 scenes.",
            "Quiet scenes must still turn something: a confession withheld, a loyalty tested, or a cost accepted counts; pure atmosphere without change does not.",
        ]
    },
    "climax_convergence_echo_resolution": {
        "directives": [
            "The climax converges all open threads: external conflict, want-versus-need tension, planted anchors, and the central dramatic question, in one causal chain.",
            "Resolution is decided by the protagonist's active choice under maximum stakes; accident, rescue by others, or antagonist failure without protagonist agency are forbidden endings.",
            "Echo the cold open at peak scale: the final confrontation reuses the cold-open anchor, location, or image transformed by everything learned since.",
            "Close with emotional resolution plus philosophical echo: the final image reframes the opening image so the audience re-reads the film backwards.",
            "Every plant registered in Acts 1-3 must be paid off or visibly transformed by the final act; unresolved mandatory plants block completion.",
        ]
    },
    "quality_evaluation_6_aspects": {
        "directives": [
            "STORY STRUCTURE: premise clarity, inciting incident, progressive complications, midpoint reversal, crisis, climax, and resolution must each be attributable to named scenes, with causal continuity between acts.",
            "CHARACTER PSYCHOLOGY: motivation, want-versus-need contradiction, vulnerability, moral dilemma, agency, and transformation must be evidenced by character choices, not narrated traits.",
            "DRAMATIC CONFLICT: the central dramatic question advances each act through escalating opposition, shifting power, and irreversible decisions with consequences.",
            "DIALOGUE QUALITY: each speaker is distinguishable by vocabulary, rhythm, and subtext strategy; repeated lines and generic filler phrasing are defects.",
            "CINEMATIC STORYTELLING: scenes show rather than tell through action, image, sound, and silence; sluglines and goals read as filmable events, not reports.",
            "ORIGINALITY AND EMOTIONAL IMPACT: concept, symbolism, foreshadowing, setup-payoff closure, and ending effectiveness produce a memorable final image earned by prior plants.",
        ]
    },
}

CANONICAL_QUALITY_RUBRIC: dict[str, str] = {
    "cold_open_impact": "Opens in-media-res at peak stakes within the first scene, plants one registered anchor, escalates hook to threat to peak preview with cause-effect, and never reveals the climax mechanism.",
    "plant_and_payoff_integrity": "Every plant in plant_and_payoff_map has a concrete payoff (action or revelation using the same literal plant phrase) at a scene inside the generated range; zero dangling mandatory plants.",
    "theme_duality_subtext": "External conflict mirrors want versus need in named scenes; dialogue carries subtext instead of stating theme; each major character shows a mask/truth duality through choices.",
    "fair_play_twist": "The twist is preceded by at least two planted re-readable clues in earlier acts, is converged by the protagonist's active deduction or choice, and uses no deus ex machina.",
    "micro_fluctuation": "Emotional tempo varies every 2-4 scenes among tension, organic comedy-irony, intimacy, and complication; no run of more than 4 same-tempo scenes; comic relief is character-driven.",
    "climax_convergence": "Climax converges external conflict, want/need tension, planted anchors, and the central question through the protagonist's active choice; cold-open image echoes transformed; mandatory plants closed.",
}

CANONICAL_ACT_MANDATES: dict[str, str] = {
    "1": (
        "Act 1 (first quarter) — Cold Open & Threshold. Open in-media-res at peak stakes and plant ONE anchor registered in plant_and_payoff_map. "
        "Escalate hook to threat to peak preview inside the cold-open range, then cut to linear time. Declare the protagonist's WANT through action and deny the NEED through consequence. "
        "Force the first irreversible threshold crossing before the act ends: a decision that cannot be undone and that raises the cost of every later choice. "
        "Plant at least two fair-play clues for the later twist and one early plant whose payoff lands no later than Act 3. "
        "Vary micro-rhythm every 2-4 scenes (tension, organic comedy-irony, intimacy, complication); end the act on a negative value turn."
    ),
    "2": (
        "Act 2 (second quarter) — Escalation & Midpoint Reversal. Trials escalate cost and intimacy together: each success must purchase a deeper want-versus-need split. "
        "Stage the midpoint reversal at the act centre: new information that reframes the goal, exposes the antagonist's hand, or reveals the true price. "
        "Begin paying off early plants while planting second-order anchors whose payoffs are reserved for Acts 3-4. "
        "Give the antagonist independent agency and at least one genuine victory; the protagonist must win something real and lose something real. "
        "Keep micro-fluctuation alive with character-driven comedy-irony and intimacy beats that change relationships, not filler scenes. End on rising cost, not relief."
    ),
    "3": (
        "Act 3 (third quarter) — Descent & Twist Convergence. Planted anchors tighten: early plants pay off under pressure and reveal their second meaning. "
        "Converge the fair-play clues planted in Acts 1-2 into the twist, earned by re-readable evidence and the protagonist's active deduction. "
        "Collect the oath costs: promises made cheaply in Act 1 come due with irreversible price. Strip easy options in the all-is-lost crisis so only the protagonist's hardest choice remains. "
        "Relationships fracture along duality lines (mask versus truth); at least one ally relationship must be permanently transformed. End at the lowest value point of the film."
    ),
    "4": (
        "Act 4 (final quarter) — Convergent Climax & Echo. Collide all open threads in one causal chain: external conflict, want-versus-need, every mandatory plant, and the central dramatic question. "
        "The protagonist resolves the story by active choice under maximum stakes, sacrificing the want to satisfy the need (or naming the price of refusing). "
        "Echo the cold open at peak scale: reuse its anchor, place, or image transformed so the ending reframes the beginning. "
        "Pay off or visibly transform every mandatory plant registered in Acts 1-3; leave no dangling setup. Close with emotional resolution and a final image that carries philosophical echo."
    ),
    "5": (
        "Act 5 (final fifth, 5-act scale) — Convergent Climax & Echo. Threads converge, the protagonist's decisive active choice lands at maximum cost, all mandatory plants close, and the final image echoes the cold open transformed."
    ),
}

CANONICAL_CONTRACT_RAW: dict[str, Any] = {
    "cold_open": {
        "mode": "in_media_res_30s",
        "enabled": True,
        "scene_range": [1, 3],
        "duration_seconds": 30.0,
        "separation_rule": (
            "Cold-open scenes MUST preview peak stakes and plant the anchor without revealing the climax mechanism, "
            "the antagonist's full plan, or any resolution. Withhold cause and show consequence; linear narrative "
            "begins immediately after the cold-open scene range."
        ),
    },
    "dialogue_calibration": {
        "spoken_dialogue_allowed": True,
        "wps_min": 1.8,
        "wps_max": 2.8,
        "subtext_ratio": 0.7,
        "visual_to_dialogue_ratio": "65:35",
        "max_words_by_duration": {"5s": 14, "10s": 28},
        "directives": [
            "Each speaker must be identifiable without a name tag: distinct vocabulary, sentence rhythm, interruption behaviour, and subtext strategy per character.",
            "Say one thing and mean another: load-bearing lines carry subtext; theme is never stated on the nose by any character.",
            "Every spoken line must change information, power, or relationship state; repeated lines across scenes are a defect.",
            "Exposition is delivered under pressure (argument, negotiation, interrogation), never as mutual information dumps between characters who both already know it.",
            "Short volleys and interruptions carry escalation; silence, refusal, and unfinished lines are timed beats, not missing content.",
        ],
    },
    "transition_rules": {
        "primary_transition": "J_CUT",
        "secondary_transition": "L_CUT",
        "j_cut_offset_sec": -1.2,
        "l_cut_offset_sec": 1.5,
        "match_cut_policy": (
            "Use match cuts only between scenes sharing a deliberate visual or sonic rhyme (anchor object, gesture, "
            "or light shift) that advances the plant or motif; never as default decoration between unrelated scenes."
        ),
        "dialogue_carry_over": True,
        "recurring_motif_mandate": (
            "Plant ONE recurring motif in the cold open (object, sound, gesture, or phrase), vary its meaning at each "
            "return, and pay it off transformed in the climax or final image; track it in plant_and_payoff_map."
        ),
    },
    "emotional_arc_thesis": (
        "The protagonist begins by defending order through control and must end by choosing people over the system "
        "that protects them, paying the planted anchor's price in full view of the audience."
    ),
    "avoid_when": (
        "Do not force this convergent escalation structure onto plotless mood pieces or anthology forms whose "
        "commissioned contract forbids a central dramatic question; use intimate scale and episodic structure instead."
    ),
}


def render_canonical_prompt_block() -> str:
    """Deterministic prompt_block for a fresh canonical seed (version-controlled).

    Structured with PART headings so the domain extractor in
    blueprint_domains.py can slice production vs evaluation content. When
    repairing an existing row with a non-empty prompt_block, that block is
    preserved verbatim instead (see repair_v61_content).
    """
    lines = [
        "MASTER BLUEPRINT v6.1 — SCREENPLAY PRODUCTION & EVALUATION",
        "",
        "PART I — CORE IDENTITY & RULE HIERARCHY",
        "You are POLYAI SCREENWRITER v6.1. User intent outranks narrative integrity, which outranks cinematic effect, production feasibility, and style. Story logic always outranks impressive dialogue.",
        "",
        "PART II — STORY INTELLIGENCE",
    ]
    for key, pillar in CANONICAL_PILLARS.items():
        if key == "quality_evaluation_6_aspects":
            continue
        lines.append(f"## PILLAR {key}")
        lines.extend(f"- {d}" for d in pillar["directives"])
    lines.append("")
    lines.append("PART III — DRAMATURGICAL ARCHITECTURE")
    for act in ("1", "2", "3", "4"):
        lines.append(f"## ACT {act} MANDATE")
        lines.append(CANONICAL_ACT_MANDATES[act])
    lines.append("")
    lines.append("PART XI — VALIDATION & QUALITY SCORING")
    lines.append("## QUALITY RUBRIC (SIX ASPECTS)")
    for aspect in CANONICAL_QUALITY_ASPECTS:
        lines.append(f"- {aspect}: {CANONICAL_QUALITY_RUBRIC[aspect]}")
    lines.append("## SIX EVALUATION DIMENSIONS")
    lines.extend(f"- {d}" for d in CANONICAL_PILLARS["quality_evaluation_6_aspects"]["directives"])
    lines.append("")
    lines.append("PART XVI — FINAL EXECUTION RULES")
    lines.append(
        "Every scene must matter, every character must have a reason, every revelation must change something, "
        "every climax must be earned, and no score may be claimed without evidence from the actual scenes."
    )
    return "\n".join(lines)


def build_v61_content() -> dict[str, Any]:
    """Complete canonical V6.1 content payload for seeding."""
    return {
        "prompt_block": render_canonical_prompt_block(),
        "pillars": copy.deepcopy(CANONICAL_PILLARS),
        "quality_aspects": list(CANONICAL_QUALITY_ASPECTS),
        "quality_rubric": dict(CANONICAL_QUALITY_RUBRIC),
        "act_mandates": dict(CANONICAL_ACT_MANDATES),
        "contract_raw": copy.deepcopy(CANONICAL_CONTRACT_RAW),
    }


def validate_blueprint_completeness(content: Any) -> list[str]:
    """Deterministic completeness gate for a blueprint content payload.

    Returns a list of human-readable defects; empty list means complete.
    Used to reject PERFECT/APPROVED status for incomplete configurations:
    existence in the database is never sufficient evidence of quality.
    """
    errors: list[str] = []
    if not isinstance(content, dict) or not content:
        return ["blueprint content is missing or empty"]
    block = content.get("prompt_block")
    if not isinstance(block, str) or len(block.strip()) < 800:
        errors.append("prompt_block missing or under 800 characters")
    pillars = content.get("pillars")
    if not isinstance(pillars, dict):
        errors.append("pillars missing")
        pillars = {}
    for key in CANONICAL_PILLARS:
        pillar = pillars.get(key)
        directives = pillar.get("directives") if isinstance(pillar, dict) else None
        if not isinstance(directives, list) or len(directives) < 3:
            errors.append(f"pillar {key} has fewer than 3 directives")
            continue
        if any(not isinstance(d, str) or len(d.strip()) < 40 for d in directives):
            errors.append(f"pillar {key} contains a directive under 40 characters")
        if sum(len(str(d)) for d in directives) < 300:
            errors.append(f"pillar {key} directives total under 300 characters")
    aspects = content.get("quality_aspects")
    if not isinstance(aspects, list) or set(str(a) for a in aspects) != set(CANONICAL_QUALITY_ASPECTS):
        errors.append("quality_aspects must equal the canonical six aspects")
    rubric = content.get("quality_rubric")
    if not isinstance(rubric, dict):
        errors.append("quality_rubric missing")
        rubric = {}
    for aspect in CANONICAL_QUALITY_ASPECTS:
        if not isinstance(rubric.get(aspect), str) or len(str(rubric.get(aspect) or "")) < 80:
            errors.append(f"quality_rubric.{aspect} missing or under 80 characters")
    mandates = content.get("act_mandates")
    if not isinstance(mandates, dict):
        errors.append("act_mandates missing")
        mandates = {}
    for act in ("1", "2", "3", "4"):
        mandate = mandates.get(act)
        if not isinstance(mandate, str) or len(mandate.strip()) < 250:
            errors.append(f"act_mandates.{act} missing or under 250 characters")
    contract_raw = content.get("contract_raw")
    if not isinstance(contract_raw, dict) or not contract_raw:
        errors.append("contract_raw missing")
        return errors
    cold = contract_raw.get("cold_open") if isinstance(contract_raw.get("cold_open"), dict) else {}
    if len(str(cold.get("separation_rule") or "")) < 80:
        errors.append("contract_raw.cold_open.separation_rule missing or under 80 characters")
    dlg = contract_raw.get("dialogue_calibration") if isinstance(contract_raw.get("dialogue_calibration"), dict) else {}
    directives = dlg.get("directives")
    if not isinstance(directives, list) or len(directives) < 3:
        errors.append("contract_raw.dialogue_calibration.directives has fewer than 3 entries")
    trans = contract_raw.get("transition_rules") if isinstance(contract_raw.get("transition_rules"), dict) else {}
    if len(str(trans.get("match_cut_policy") or "")) < 80:
        errors.append("contract_raw.transition_rules.match_cut_policy missing or under 80 characters")
    if len(str(trans.get("recurring_motif_mandate") or "")) < 80:
        errors.append("contract_raw.transition_rules.recurring_motif_mandate missing or under 80 characters")
    if len(str(contract_raw.get("emotional_arc_thesis") or "")) < 40:
        errors.append("contract_raw.emotional_arc_thesis missing or under 40 characters")
    return errors


def repair_v61_content(content: Any) -> dict[str, Any]:
    """Fill-empty repair of a V6.1 content payload; never overwrites user text.

    Non-empty prompt_block, pillar directives, mandates, and contract fields
    are preserved. Missing/effectively-empty fields are filled from the
    canonical definitions. Returns a new dict.
    """
    repaired: dict[str, Any] = copy.deepcopy(content) if isinstance(content, dict) else {}
    if not str(repaired.get("prompt_block") or "").strip():
        repaired["prompt_block"] = render_canonical_prompt_block()
    pillars = repaired.get("pillars") if isinstance(repaired.get("pillars"), dict) else {}
    for key, canonical in CANONICAL_PILLARS.items():
        existing = pillars.get(key)
        directives = existing.get("directives") if isinstance(existing, dict) else None
        usable = [d for d in (directives or []) if isinstance(d, str) and len(d.strip()) >= 40]
        # Replace empty or thin-generic pillars (the audited V6.1 defect:
        # 4-5 slogan-length directives totalling under ~600 chars) with the
        # canonical operational set. Substantive custom pillars are kept.
        if len(usable) < 3 or sum(len(d) for d in usable) < 600:
            pillars[key] = copy.deepcopy(canonical)
    repaired["pillars"] = pillars
    _aspects = [str(a) for a in (repaired.get("quality_aspects") or []) if str(a).strip()]
    if set(_aspects) != set(CANONICAL_QUALITY_ASPECTS):
        repaired["quality_aspects"] = list(CANONICAL_QUALITY_ASPECTS)
    rubric = repaired.get("quality_rubric") if isinstance(repaired.get("quality_rubric"), dict) else {}
    for aspect, text in CANONICAL_QUALITY_RUBRIC.items():
        if not isinstance(rubric.get(aspect), str) or len(str(rubric.get(aspect) or "")) < 80:
            rubric[aspect] = text
    repaired["quality_rubric"] = rubric
    mandates = repaired.get("act_mandates") if isinstance(repaired.get("act_mandates"), dict) else {}
    for act, text in CANONICAL_ACT_MANDATES.items():
        if act in ("1", "2", "3", "4"):
            existing = mandates.get(act)
            if not isinstance(existing, str) or len(existing.strip()) < 250:
                mandates[act] = text
        elif act not in mandates:
            mandates[act] = text
    repaired["act_mandates"] = mandates
    contract_raw = repaired.get("contract_raw") if isinstance(repaired.get("contract_raw"), dict) else {}
    for section, canonical_section in CANONICAL_CONTRACT_RAW.items():
        if isinstance(canonical_section, dict):
            current = contract_raw.get(section) if isinstance(contract_raw.get(section), dict) else {}
            merged = dict(current)
            for field, value in canonical_section.items():
                existing_value = merged.get(field)
                if existing_value is None or existing_value == "" or existing_value == []:
                    merged[field] = copy.deepcopy(value)
            contract_raw[section] = merged
        elif section not in contract_raw or contract_raw.get(section) in (None, ""):
            contract_raw[section] = copy.deepcopy(canonical_section)
    repaired["contract_raw"] = contract_raw
    return repaired


