# Master Screenwriter Engine — Recovery Baseline (Phase 0)

Date: 2026-12-16. Branch: main. HEAD: 3391078 (feat blueprint SSOT wipe).
Pre-existing uncommitted work preserved: screenwriter.py chunk parser +
Indonesian QC keywords, tests/domain/test_blueprint_qc_gate.py additions.

## Baseline test status (before any recovery change)

- Subset: test_blueprint_qc_gate, test_blueprint_digest,
  test_act2_quality_patch, test_ledger_prompt_injection,
  test_screenwriter_blueprints_registry, test_screenwriter_blueprints_api,
  test_master_blueprint_presets, test_polya_blueprint_screenwriter
  -> 98 passed.

## Confirmed production facts (verified by execution, not docs)

- Active blueprint: exactly 1 row, Screenwriter V.6.1 (6.1.0), slug
  master_screenwriter_blueprint, readiness sempurna, is_system=1.
- quality_evaluation = {} and evaluation_srt_refs = [] (never evaluated).
- prompt_block = 31,723 chars of SRT-oriented instructions; the words
  json/slugline/narrative_goal/treatment occur 0 times.
- pillars.quality_evaluation_6_aspects.directives = [] (empty).
- contract_raw absent: separation_rule, match_cut_policy,
  recurring_motif_mandate, emotional_arc_thesis, avoid_when and dialogue
  directives all resolve to empty strings (verified via resolver).
- Act mandates are 129-158 chars each (generic one-liners).
- Production injects the full 31,994-char craft block into every
  treatment call and every 6-scene chunk call (full=True everywhere).
- Model: gemini/gemini-3.5-flash-lite via 9Router 127.0.0.1:8080,
  temperature fixed 0.3, timeout 180s.
- Voice RAG removed: _fetch_voice_rag_block returns "".
- QC gate is keyword presence only; Deep Protocol treatment scored 100
  internally while externally judged 63.
- Deep Protocol (recovery target): treatment plans 200 scenes / 4 acts,
  DB holds only 50 scenes, all Act 1. Plants recorded in 0 scenes,
  mechanics recorded: pattern_interrupt x1 only. Payoff scenes 138/142/185
  exceed generated range. narrative_goal wardrobe/gaze loop measured
  (uniform x17, coat x17, gaze x24 across 50 goals; openings repeat x3-x4;
  dialogue Sc5 == Sc11 verbatim).
- Wandering (baseline): 50 scenes across 4 acts (historical, pre-wipe),
  plants in 14 scenes, varied goals. Comparison baseline, not gold.
- DB backup before recovery: docs/screenwriter-recovery/movieai-pre-recovery-20261216.db
