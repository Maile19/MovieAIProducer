"""Master Screenwriter Blueprint — inti dramaturgi Polya AI Screenwriter (STEP 2).

Sumber falsafah: instruksi EKSEKUSI STEP 2 (Pembuka & Eskalasi Awal; Tema/Subteks/
Dualitas & Plant-and-Payoff; Struktur Berlapis/Fair Play Twist/Dialog Cepat;
Comic Relief & Zona Fluktuasi Mikro; Klimaks Berkonvergensi & Resolusi Menggema).

Modul ini sekarang hanya berisi helper logika (digest opt-in, mekanik
plant-and-payoff deterministik, token/dialogue helpers). Konten blueprint
statis telah dihapus: source of truth adalah blueprint dinamis terpilih
user di tabel screenwriter_blueprints (saat ini Screenwriter V.6.1).
"""

from __future__ import annotations

import math
import re
from typing import Any, Literal

MASTER_BLUEPRINT_ID = "master_screenwriter_blueprint"
CANONICAL_BLUEPRINT_SLUG = MASTER_BLUEPRINT_ID

# COLD_OPEN_SEPARATION_RULE removed: cold-open rules now come only from the
# selected dynamic blueprint row.
# Static blueprint content removed (2026-12-15): pillars, quality aspects,
# rubric, and the prompt block now live only in the user-selected dynamic
# blueprint row (screenwriter_blueprints).

# Retention skeleton per act (order matters; scaled anchors computed at resolve-time).
# hook_type values must stay within blueprint_presets.HookType literal.
_RETENTION_SKELETON: list[tuple[int, str, str, str]] = [
    # (act_number, mechanic, hook_type, block_id_suffix)
    (1, "Cold-open peak-stakes hook plants the central anchor motif", "zeigarnik_loop", "cold_open_hook"),
    (1, "Organic comic-irony release after first escalation (character-driven)", "comic_rule_of_three", "early_comic_relief"),
    (2, "Subtext reversal: stated goal masks the true want", "subtext_reversal", "midpoint_subtext"),
    (2, "Pattern interrupt breaks the expected escalation rhythm", "pattern_interrupt", "midpoint_interrupt"),
    (3, "Oath cost: the protagonist pays for an earlier promise", "oath_cost", "descent_cost"),
    (3, "Intimacy beat deepens duality before the crisis", "ma_rupture", "intimacy_before_crisis"),
    (4, "Fair-play clue convergence reframes the twist", "surveillance_reframe", "twist_convergence"),
    (4, "Final suspense: active choice under maximum stakes (climax convergence)", "final_suspense", "climax_choice"),
]

# Static act mandates and quality rubric removed: both now come only from
# the selected dynamic blueprint's content.

ScaleMode = Literal["intimate", "standard", "epic"]


def default_scale_mode(genre_tone: str = "", premise: str = "") -> ScaleMode:
    """Genre/premise-aware conflict scale (STEP 2 pillar: skala konflik mengikuti premis).

    Epic only when the premise itself demands large-scale conflict/warfare;
    otherwise intimate/standard. No keyword structure heuristic from STEP 1 is
    revived here — this only picks cold-open/climax magnitude language.
    """
    text = f"{genre_tone} {premise}".lower()
    epic_markers = ("war", "battle", "kingdom", "dragon", "monster", "army", "epic", "invasion", "empire")
    intimate_markers = ("intimate", "drama", "romance", "family", "portrait", "chamber", "character study")
    if any(m in text for m in epic_markers):
        return "epic"
    if any(m in text for m in intimate_markers):
        return "intimate"
    return "standard"


def scale_directive(scale: ScaleMode) -> str:
    if scale == "epic":
        return (
            "EPIC SCALE (premise-driven): cold open and climax may stage full-scale warfare "
            "(e.g. dragon kingdoms vs monsters); spectacle serves causality, never replaces it."
        )
    if scale == "intimate":
        return (
            "INTIMATE SCALE: stakes are relational/emotional; spectacle is restraint — "
            "peak tension lives in glances, refusals, and charged silence."
        )
    return "STANDARD SCALE: escalate from personal stakes toward public consequence as acts progress."


def build_retention_skeleton(
    total_scenes: int,
    act_bounds: list[tuple[int, int]] | None = None,
) -> list[dict[str, Any]]:
    """Scaled retention blocks for the Master Blueprint.

    With ``act_bounds`` (contract act windows), anchors are placed inside
    their own act window (evenly spaced within the act) and blocks whose act
    exceeds the contract act count are dropped. Without bounds, the legacy
    fractile-over-total anchoring is preserved byte-identical.
    """
    safe_total = max(4, min(500, int(total_scenes or 50)))
    blocks: list[dict[str, Any]] = []
    _window_pos: dict[int, int] = {}
    _window_counts: dict[int, int] = {}
    if act_bounds:
        for _act_no, *_rest in _RETENTION_SKELETON:
            if _act_no <= len(act_bounds):
                _window_counts[_act_no] = _window_counts.get(_act_no, 0) + 1
    for idx, (act_no, mechanic, hook_type, suffix) in enumerate(_RETENTION_SKELETON):
        if act_bounds:
            if act_no > len(act_bounds):
                continue
            _w_start, _w_end = act_bounds[act_no - 1]
            _span = max(1, _w_end - _w_start + 1)
            _k = _window_counts.get(act_no, 1)
            _j = _window_pos.get(act_no, 0)
            _window_pos[act_no] = _j + 1
            anchor = _w_start + ((_j + 1) * _span) // (_k + 1)
            anchor = max(_w_start, min(_w_end, anchor))
        else:
            anchor = max(1, min(safe_total, int(round((idx + 1) / (len(_RETENTION_SKELETON) + 1) * safe_total)) or 1))
        blocks.append({
            "block_id": f"msb-{suffix}",
            "order_index": idx,
            "act_number": act_no,
            "scene_anchor": anchor,
            "scene_span": None,
            "mechanic": mechanic,
            "hook_type": hook_type,
            "enabled": True,
            "locked": False,
        })
    return blocks


# Digest budgets are opt-in only (full=False). Production prompt paths
# inject the DB prompt_block verbatim by default so 100% of the active
# blueprint's quality reaches the LLM; the compact digest remains
# available for callers that explicitly request it.
TREATMENT_DIGEST_MAX_CHARS = 2400
ACT_DIGEST_MAX_CHARS = 1500
DIRECTOR_DIGEST_MAX_CHARS = 700

_SECTION_HEADER_RE = re.compile(r"^\s*(\d+\.|#{1,6}\s|\[)")


def _first_sentence(text: str, cap: int = 320) -> str:
    """First sentence of a section body, capped."""
    flat = " ".join(str(text).split())
    if not flat:
        return ""
    head = flat.split(". ")[0]
    if not head.endswith("."):
        head = head + "."
    return head[:cap]


def compact_blueprint_digest(
    prompt_block: str | None,
    pillars: dict[str, Any] | None = None,
    quality_aspects: list[str] | None = None,
    *,
    max_chars: int = ACT_DIGEST_MAX_CHARS,
) -> str:
    """Deterministic compact digest of a DB ``prompt_block`` within budget.

    Keeps the header line plus, per section, its header and first sentence;
    falls back to pillar first-directives when the block is short and to a
    plain truncation when the block has no section headers. An empty block
    raises: there is no static blueprint fallback.
    """
    block = str(prompt_block or "").strip()
    if not block:
        raise ValueError(
            "compact_blueprint_digest requires a selected-blueprint prompt_block; "
            "static blueprint fallback has been removed."
        )
    if len(block) <= max_chars:
        digest = block
    else:
        lines = block.splitlines()
        header = next((ln.strip() for ln in lines if ln.strip()), "")
        sections: list[str] = []
        current_header = ""
        current_body: list[str] = []

        def _flush() -> None:
            if current_header:
                first = _first_sentence(" ".join(current_body))
                sections.append(f"{current_header} {first}".strip())

        for line in lines:
            stripped = line.strip()
            if not stripped or stripped == header:
                continue
            if _SECTION_HEADER_RE.match(stripped):
                _flush()
                current_header = stripped
                current_body = []
            else:
                current_body.append(stripped)
        _flush()
        if sections:
            digest = "\n".join([header, *sections]).strip()
        else:
            cut = block[: max_chars + 1]
            last_stop = max(cut.rfind(". "), cut.rfind("\n"))
            digest = (cut[:last_stop + 1] if last_stop > 0 else cut[:max_chars]).strip()
        if len(digest) > max_chars:
            digest = digest[:max_chars].rsplit(" ", 1)[0].strip()
    if len(block) < 200 and isinstance(pillars, dict):
        extras: list[str] = []
        for pillar in pillars.values():
            directives = pillar.get("directives") if isinstance(pillar, dict) else None
            if directives:
                extras.append(str(directives[0])[:140])
        if extras:
            digest = digest + "\n" + "\n".join(f"- {item}" for item in extras)
    aspects = [str(a) for a in (quality_aspects or []) if str(a).strip()]
    if aspects:
        suffix = "Quality aspects: " + ", ".join(aspects)
        if len(digest) + len(suffix) + 1 <= max_chars + 400:
            digest = digest + "\n" + suffix
    return digest[: max_chars + 400] if len(digest) > max_chars + 400 else digest


def blueprint_prompt_block_from_manifest(
    manifest: dict[str, Any] | None,
    *,
    full: bool = True,
    max_chars: int = ACT_DIGEST_MAX_CHARS,
) -> str:
    """Resolve prompt text from a DB blueprint manifest (SSOT), static fallback.

    The verbatim DB block is returned by default so the full active
    blueprint quality reaches the LLM prompt. Pass ``full=False`` only
    when a caller explicitly wants the compact digest within ``max_chars``.
    """
    if isinstance(manifest, dict) and manifest:
        block = manifest.get("prompt_block")
        if isinstance(block, str) and block.strip():
            if full:
                return block
            return compact_blueprint_digest(
                block,
                manifest.get("pillars") if isinstance(manifest.get("pillars"), dict) else None,
                manifest.get("quality_aspects") if isinstance(manifest.get("quality_aspects"), list) else None,
                max_chars=max_chars,
            )
        # A manifest was supplied (a blueprint is selected) but carries no
        # prompt_block: fail closed instead of silently substituting the
        # static blueprint, so output always comes from the selected
        # blueprint alone. The static block is only the no-selection
        # (manifest None/empty) domain default below.
        raise ValueError(
            "Selected screenwriter blueprint manifest has no prompt_block; "
            "refusing static fallback."
        )
    raise ValueError(
        "No selected screenwriter blueprint manifest supplied; "
        "static blueprint fallback has been removed."
    )


# blueprint_manifest() removed: manifests are built only from the selected
# dynamic blueprint row (see blueprint_presets._master_blueprint_raw).

# ============================================================================
# Act 2-4 QUALITY PATCH: deterministic mechanic extraction, plant-phrase
# normalization, literal payoff verification, adjacent-beat repetition.
# ============================================================================

import re as _re

MECHANIC_LABEL_MAP: dict[str, str] = {
    "pattern interrupt": "pattern_interrupt",
    "pattern_interrupt": "pattern_interrupt",
    "oath cost": "oath_cost",
    "oath_cost": "oath_cost",
    "intimacy beat": "intimacy_before_crisis",
    "intimacy_before_crisis": "intimacy_before_crisis",
    "surveillance reframe": "surveillance_reframe",
    "surveillance_reframe": "surveillance_reframe",
    "cold-open hook": "zeigarnik_loop",
    "cold_open_hook": "zeigarnik_loop",
    "zeigarnik loop": "zeigarnik_loop",
    "zeigarnik_loop": "zeigarnik_loop",
    "comic relief": "comic_rule_of_three",
    "comic_rule_of_three": "comic_rule_of_three",
    "subtext reversal": "subtext_reversal",
    "subtext_reversal": "subtext_reversal",
    "final suspense": "final_suspense",
    "final_suspense": "final_suspense",
    "ma rupture": "ma_rupture",
    "ma_rupture": "ma_rupture",
}
_MECHANIC_SORTED = sorted(MECHANIC_LABEL_MAP.keys(), key=len, reverse=True)
_STOPWORDS = {"a","an","the","of","to","in","on","at","and","or","for","with","by","from","her","his","their","she","he","they","it","its"}
_PAYOFF_VERBS = ("shatter","destroy","break","crush","burn","read","reads","read aloud","open","opens","reveal","reveals","free","frees","release","releases","awaken","awakens","wake","wakes","unfold","unfolds","deliver","delivers","confess","confesses","burns","reads aloud","breaks","shatters","destroys","frees dawn","unveil","unveils")
_GENERIC_SINGLE = {"seal","letter","page","book","door","key","stone","heart","sword","ring","crown","dragon","fire","light","shadow","blood","oath","promise","truth","secret"}

def _norm_text(text: str) -> str:
    t = (text or "").lower()
    t = _re.sub(r"[_-]+", " ", t)
    t = _re.sub(r"[^a-z0-9 ]+", " ", t)
    return _re.sub(r"\s+", " ", t).strip()

def extract_mechanic_labels(text: str) -> list[str]:
    """Extract canonical mechanic ids present in text (order-stable, deduped)."""
    if not text:
        return []
    low = " " + _norm_text(text) + " "
    found: list[str] = []
    for label in _MECHANIC_SORTED:
        key = " " + _norm_text(label) + " "
        if key in low:
            canon = MECHANIC_LABEL_MAP[label]
            if canon not in found:
                found.append(canon)
    return found

def clean_narrative_goal(text: str) -> tuple[str, list[str]]:
    """Strip mechanical label fragments from narrative_goal; return (clean, labels).

    Removes parenthetical/bracketed label clusters and colon/comma prefixes
    that are purely mechanic labels, collapses whitespace, and preserves the
    remaining dramatic action sentence. Never invents new prose: if cleaning
    would empty the goal, the original text is returned with labels recorded.
    """
    labels = extract_mechanic_labels(text or "")
    if not labels:
        return (text or "").strip(), []
    cleaned = str(text or "")
    # Remove parenthetical / bracketed segments that consist mainly of a label.
    def _drop(seg_match) -> str:
        seg = seg_match.group(0)
        return " " if extract_mechanic_labels(seg) else seg
    cleaned = _re.sub(r"\([^)]*\)", _drop, cleaned)
    cleaned = _re.sub(r"\[[^\]]*\]", _drop, cleaned)
    # Drop leading label prefix before ':' or ' - ' or ',' when prefix is only a label.
    for sep in (":", " - ", ","):
        if sep in cleaned:
            head, tail = cleaned.split(sep, 1)
            if extract_mechanic_labels(head) and len(_norm_text(head).split()) <= 5:
                cleaned = tail.strip()
                break
    cleaned = _re.sub(r"\s+", " ", cleaned).strip()
    # Strip leading label phrases (with optional separators) repeatedly.
    changed = True
    while changed and cleaned:
        changed = False
        low = _norm_text(cleaned)
        for label in _MECHANIC_SORTED:
            key = _norm_text(label)
            if low == key or low.startswith(key + " "):
                if low == key:
                    cleaned = ""
                else:
                    words = cleaned.split()
                    cleaned = " ".join(words[len(key.split()):])
                    cleaned = cleaned.lstrip(" :,-—–;-")
                changed = True
                break
    cleaned = cleaned.strip(" .,:;-")
    # Strip trailing mechanic clauses ("... triggering the final suspense choice",
    # "... <label> beat/choice/moment"): cut at the label and drop the clause glue
    # (participles/articles) immediately before it so no dangling fragment remains.
    if extract_mechanic_labels(cleaned):
        for _lab in extract_mechanic_labels(cleaned):
            _needle = _norm_text(_lab)
            _idx = cleaned.lower().find(_needle)
            if _idx >= 0:
                _prefix = cleaned[:_idx].strip()
                _glue = {"triggering", "causing", "delivering", "creating", "making", "bringing", "as", "while", "and", "the", "a", "an", "of", "to", "into", "during", "before", "with"}
                _words = _prefix.split()
                while _words and _words[-1].strip(",.;:").lower() in _glue:
                    _words.pop()
                _prefix = " ".join(_words).rstrip(",;: ")
                if len(_norm_text(_prefix).split()) >= 3:
                    cleaned = _prefix
                break
    # Drop sentences that merely announce a mechanic (label-only sentences).
    _sentences = [seg.strip() for seg in _re.split(r"(?<=[.!?])\s+", cleaned) if seg.strip()]
    _kept = []
    for _seg in _sentences:
        _seg_labels = extract_mechanic_labels(_seg)
        if not _seg_labels:
            _kept.append(_seg)
            continue
        _rest = _norm_text(_seg)
        for _lab in _seg_labels:
            _rest = _rest.replace(_norm_text(_lab), " ")
        _rest_words = [w for w in _rest.split() if w not in ("occurs", "occurred", "happens", "beat", "moment", "here", "now", "then")]
        if len(_rest_words) >= 4:
            _kept.append(_seg)
    if _kept:
        cleaned = " ".join(_kept)
    elif _sentences:
        # Every sentence was a pure mechanic announcement: goal is empty after
        # scrubbing. Caller falls back to a neutral dramatic-beat goal.
        cleaned = ""
    # A residue of only filler verbs ("Occurs") is not a dramatic goal.
    _filler_only = {"occurs", "occurred", "happens", "happened", "beat", "moment", "here"}
    if cleaned and all(w in _filler_only for w in _norm_text(cleaned).split()):
        cleaned = ""
    if not cleaned:
        return "", labels
    return cleaned[0].upper() + cleaned[1:] if cleaned else cleaned, labels

def normalize_plant_phrase(plant: str) -> str:
    """Canonical literal identity phrase for a planted object (stopwords removed)."""
    words = [w for w in _norm_text(plant or "").split() if w not in _STOPWORDS]
    return " ".join(words)

def plant_phrase_forms(plant: str) -> set[str]:
    """All acceptable literal forms: full phrase + last-2-words + last word (for partial refs)."""
    norm = _norm_text(plant or "")
    canon = normalize_plant_phrase(plant or "")
    forms = {f for f in (norm, canon) if f}
    words = canon.split()
    if len(words) >= 2:
        forms.add(" ".join(words[-2:]))
    if words:
        forms.add(words[-1])
    return {f for f in forms if f}

def phrase_in_text(phrase: str, text: str) -> bool:
    p = _norm_text(phrase)
    if not p:
        return False
    return f" {p} " in f" {_norm_text(text)} "

def plant_identity_hit(plant: str, text: str) -> bool:
    """Deterministic identity check: literal phrase form OR content-token coverage.

    A plant description like "the fractured obsidian seal bearing the crown
    insignia in the burning capital" is the same identity as a scene naming
    "fractured obsidian seal ... crown insignia" (>=50% of distinctive content
    tokens, at least 2 tokens). A bare generic word ("seal") never suffices.
    """
    if is_generic_single_word_plant(plant or ""):
        return False
    if any(phrase_in_text(f, text) for f in plant_phrase_forms(plant or "")):
        # Exclude trivial last-word-only hits for multi-word plants.
        if len(normalize_plant_phrase(plant or "").split()) <= 2:
            return True
        strong = {f for f in plant_phrase_forms(plant or "") if len(f.split()) >= 2}
        if any(phrase_in_text(f, text) for f in strong):
            return True
    tokens = [
        w for w in normalize_plant_phrase(plant or "").split()
        if len(w) >= 3 and w not in _PAYOFF_VERBS and w not in {"during", "scene", "climax", "cold"}
    ]
    if len(tokens) < 2:
        return False
    text_tokens = set(_norm_text(text or "").split())
    hits = [w for w in tokens if w in text_tokens]
    return len(hits) >= 2 and (len(hits) / len(tokens)) >= 0.5


def is_generic_single_word_plant(plant: str) -> bool:
    words = normalize_plant_phrase(plant or "").split()
    return len(words) == 1 and words[0] in _GENERIC_SINGLE

def payoff_action_present(payoff_text: str, scene_text: str) -> bool:
    """True if scene_text contains a payoff verb OR the payoff phrase itself."""
    if not scene_text:
        return False
    st = _norm_text(scene_text)
    pt = _norm_text(payoff_text or "")
    if pt and pt in st:
        return True
    return any(f" {v} " in f" {st} " or st.startswith(v) for v in _PAYOFF_VERBS)

def validate_payoff_window(entry: dict[str, Any], scenes_by_number: dict[int, dict[str, Any]]) -> dict[str, Any]:
    """Validate one ledger entry against scenes in target window (+/-1).

    scenes_by_number maps scene_number -> {narrative_goal, dialogue?, slugline?}.
    Returns {plant, plant_phrase, payoff_scene, window_scenes, payoff_in_window,
             plant_phrase_in_window, generic_plant_warning, status}.
    """
    plant = str(entry.get("plant") or "")
    payoff = str(entry.get("payoff") or "")
    try:
        target = int(entry.get("payoff_scene") or entry.get("payoff") or 0)
    except (TypeError, ValueError):
        target = 0
    # payoff_scene may arrive as string digits inside payoff field fallback only if int-like.
    if target == 0:
        raw = entry.get("payoff_scene")
        try:
            target = int(raw)  # type: ignore[arg-type]
        except (TypeError, ValueError):
            target = 0
    window = [n for n in (target - 1, target, target + 1) if n >= 1]
    generic_plant = is_generic_single_word_plant(plant)
    phrase_hit = False
    action_hit = False
    for n in window:
        sc = scenes_by_number.get(n) or {}
        text = " ".join(str(sc.get(k) or "") for k in ("narrative_goal", "dialogue", "slugline"))
        has_identity = plant_identity_hit(plant, text)
        if has_identity:
            phrase_hit = True
        # Payoff action must co-occur with the plant identity in the same scene text.
        if has_identity and payoff_action_present(payoff, text):
            action_hit = True
    # A generic single-word plant definition is itself an inconsistent identity.
    closed = bool(phrase_hit and action_hit and not generic_plant)
    return {
        "plant": plant,
        "plant_phrase": normalize_plant_phrase(plant),
        "payoff": payoff,
        "payoff_scene": target,
        "window_scenes": window,
        "payoff_in_window": closed,
        "plant_phrase_in_window": phrase_hit,
        "payoff_action_in_window": action_hit,
        "generic_plant_warning": generic_plant,
        "status": "PASS" if closed else "FAIL",
    }

def detect_adjacent_beat_repetitions(scenes: list[dict[str, Any]], window: int = 3) -> list[dict[str, Any]]:
    """Detect same mechanic label reused within `window` consecutive scenes.

    Each scene dict may carry scene_metadata.retention_mechanisms or
    mechanic_labels, or raw narrative_goal text (labels extracted on the fly).
    Returns list of {mechanic, scenes: [..], span}.
    """
    ordered = sorted(scenes, key=lambda s: int(s.get("scene_number") or 0))
    by_mechanic: dict[str, list[int]] = {}
    for sc in ordered:
        num = int(sc.get("scene_number") or 0)
        meta = sc.get("scene_metadata") or {}
        labels: list[str] = []
        if isinstance(meta, dict):
            labels = list(meta.get("retention_mechanisms") or meta.get("mechanic_labels") or [])
        if not labels:
            labels = extract_mechanic_labels(str(sc.get("narrative_goal") or ""))
        for lab in labels:
            by_mechanic.setdefault(str(lab), []).append(num)
    hits: list[dict[str, Any]] = []
    for mech, nums in by_mechanic.items():
        uniq = sorted(set(nums))
        for i in range(len(uniq)):
            for j in range(i + 1, len(uniq)):
                if uniq[j] - uniq[i] <= window:
                    hits.append({"mechanic": mech, "scenes": [uniq[i], uniq[j]], "span": uniq[j] - uniq[i]})
                    break
    return hits


def format_scene_metadata_for_downstream(metadata: Any) -> str:
    """One-line deterministic downstream summary of scene_metadata.

    Used by the Director planner and ContinuousCompiler so canonical plant
    phrases, payoff targets, and retention mechanics reach shot/clip
    compilation explicitly instead of only sitting in the DB.
    """
    if not isinstance(metadata, dict):
        return ""
    parts: list[str] = []
    plants = [str(x).strip() for x in (metadata.get("plant_phrases") or []) if str(x).strip()]
    if plants:
        parts.append("PLANTS=" + "; ".join(plants))
    payoffs: list[str] = []
    for item in metadata.get("payoff_targets") or []:
        if isinstance(item, dict):
            txt = str(item.get("payoff_action") or item.get("payoff") or item.get("action") or "").strip()
        else:
            txt = str(item or "").strip()
        if txt:
            payoffs.append(txt)
    if payoffs:
        parts.append("PAYOFFS=" + "; ".join(payoffs))
    mechanics = [str(x).strip() for x in (metadata.get("retention_mechanisms") or metadata.get("mechanic_labels") or []) if str(x).strip()]
    if mechanics:
        parts.append("MECHANICS=" + ",".join(mechanics))
    micro = str(metadata.get("micro_beat") or "").strip()
    if micro:
        parts.append(f"MICRO_BEAT={micro}")
    return " | ".join(parts)


def spoken_word_tokens(text: str) -> list[str]:
    """Spoken tokens only (bracketed cues stripped), matching pacing metrics."""
    spoken = re.sub(r"\[[^\]]*\]|\([^)]*\)", " ", str(text or "")).strip()
    return re.findall(r"[A-Za-z0-9]+(?:['’-][A-Za-z0-9]+)*", spoken)


def count_spoken_words(text: str | None) -> int:
    return len(spoken_word_tokens(text or ""))


def max_words_for_shot(duration_seconds: float, wps: float = 2.8) -> int:
    """Deterministic per-shot word cap: floor(duration * wps). 5.0s @2.8 -> 14."""
    try:
        return max(1, int(math.floor(float(duration_seconds or 0.0) * float(wps or 2.8))))
    except (TypeError, ValueError):
        return 1


def clamp_shot_dialogue(text: str | None, duration_seconds: float, wps: float = 2.8) -> str | None:
    """Clamp one shot's spoken dialogue to its floor-WPS envelope.

    Sentence-aware when possible (keep whole early sentences that fit), else
    a hard word prefix. Non-spoken cues pass through untouched.
    """
    raw = str(text or "").strip()
    if not raw:
        return None
    spoken_count = len(spoken_word_tokens(raw))
    cap = max_words_for_shot(duration_seconds, wps)
    if spoken_count <= cap:
        return raw
    if raw.lstrip().startswith("[") and not spoken_word_tokens(raw):
        return raw
    sentences = [c.strip() for c in re.split(r"(?<=[.!?])\s+", raw) if c.strip()]
    kept: list[str] = []
    used = 0
    for sent in sentences:
        n = len(spoken_word_tokens(sent))
        if used + n <= cap:
            kept.append(sent)
            used += n
        else:
            break
    if kept:
        out = " ".join(kept).strip()
        return out or None
    words = raw.split()
    out_words: list[str] = []
    ws = 0
    for w in words:
        if re.fullmatch(r"\[[^\]]*\]", w):
            continue
        ws += len(spoken_word_tokens(w)) or 1
        if ws > cap:
            break
        out_words.append(w)
    out = " ".join(out_words).strip().rstrip(",;:—-")
    if out and out[-1] not in ".!?":
        out += "."
    return out or None


def split_dialogue_by_shot_caps(raw_text: str, shot_durations: list[float], wps: float = 2.8, *, distribute: bool = False) -> list[str | None]:
    """Split dialogue across shots under each shot's floor WPS cap.

    Hard guarantee: no shot exceeds ``floor(duration*wps)`` spoken words
    (14w on a 5s shot). ``distribute=True`` spreads tokens evenly as the
    legacy director splitter did (even for 2-word lines), then clamps.
    ``distribute=False`` (default) packs whole clauses forward intact: a
    clause moves to the next shot when it does not fit the remaining room;
    only a clause longer than a full empty shot's cap is split at the
    boundary, tail carrying forward; a lone over-cap clause falls back to
    even distribution. A final safety clamp always enforces the cap.
    """
    raw = str(raw_text or "").strip()
    durations = list(shot_durations or [10.0])
    n = max(1, len(durations))
    if not raw:
        return [None] * n
    caps = [max_words_for_shot(d, wps) for d in durations]
    if n == 1:
        return [clamp_shot_dialogue(raw, durations[0], wps)]
    chunks: list[str | None] = [None] * n
    if distribute:
        all_tokens = spoken_word_tokens(raw)
        if len(all_tokens) <= 2:
            chunks[0] = clamp_shot_dialogue(raw, durations[0], wps)
            return chunks
        per = max(1, math.ceil(len(all_tokens) / n))
        for i in range(n):
            start_i = i * per
            if start_i >= len(all_tokens):
                chunks[i] = None
            else:
                piece = " ".join(all_tokens[start_i:min(len(all_tokens), (i + 1) * per)])
                chunks[i] = clamp_shot_dialogue(piece, durations[i], wps)
        return chunks
    clauses = [c.strip() for c in re.split(r"(?<=[.!?;,])\s+", raw) if c.strip()] or [raw]
    if len(clauses) == 1 and len(spoken_word_tokens(raw)) > caps[0]:
        return split_dialogue_by_shot_caps(raw, durations, wps, distribute=True)
    idx = 0
    used_words = 0

    def _append(i: int, text: str) -> None:
        chunks[i] = (chunks[i] + " " + text).strip() if chunks[i] else text

    for clause in clauses:
        text = clause
        while text and idx < n:
            words_here = len(spoken_word_tokens(text))
            room = caps[idx] - used_words
            if words_here <= room:
                _append(idx, text)
                used_words += words_here
                text = ""
                break
            if room <= 0:
                idx += 1
                used_words = 0
                continue
            if used_words > 0 and idx < n - 1:
                idx += 1
                used_words = 0
                continue
            if idx >= n - 1:
                prefix = clamp_shot_dialogue(text, room / wps, wps) if room > 0 else None
                if prefix:
                    _append(idx, prefix)
                    used_words += len(spoken_word_tokens(prefix))
                text = ""
                break
            clamped = clamp_shot_dialogue(text, durations[idx], wps)
            if not clamped:
                idx += 1
                used_words = 0
                continue
            _append(idx, clamped)
            tail_words = spoken_word_tokens(text)[len(spoken_word_tokens(clamped)):]
            text = " ".join(tail_words)
            idx += 1
            used_words = 0
    for i in range(n):
        if chunks[i]:
            chunks[i] = clamp_shot_dialogue(chunks[i], durations[i], wps)
    return chunks

def build_scene_metadata(
    *,
    narrative_goal: str,
    retention_mechanisms: list[str] | None = None,
    plant_phrases: list[str] | None = None,
    payoff_targets: list[dict[str, Any]] | None = None,
    micro_beat: str = "",
    speaking_character: str = "",
    dialogue_lines: list[dict[str, Any]] | None = None,
    action_lines: list[str] | None = None,
) -> dict[str, Any]:
    """Build structured scene_metadata dict stored on SceneModel.scene_metadata."""
    labels = list(retention_mechanisms or []) or extract_mechanic_labels(narrative_goal or "")
    metadata: dict[str, Any] = {
        "retention_mechanisms": labels,
        "mechanic_labels": labels,
        "plant_phrases": [normalize_plant_phrase(p) for p in (plant_phrases or []) if normalize_plant_phrase(p)],
        "payoff_targets": list(payoff_targets or []),
        "micro_beat": micro_beat or "",
        "label_source": "metadata",
    }
    # Persisted so later evaluation can attribute dialogue to its speaker
    # (recovery fix: unattributed dialogue was scored as narration).
    speaker = str(speaking_character or "").strip()
    if speaker:
        metadata["speaking_character"] = speaker
    lines = [
        {"speaker": str(d.get("speaker") or "").strip(), "line": str(d.get("line") or "").strip()}
        for d in (dialogue_lines or [])
        if isinstance(d, dict) and str(d.get("line") or "").strip()
    ]
    if lines:
        metadata["dialogue_lines"] = lines
    actions = [str(a).strip()[:300] for a in (action_lines or []) if str(a).strip()][:4]
    if actions:
        metadata["action_lines"] = actions
    return metadata

