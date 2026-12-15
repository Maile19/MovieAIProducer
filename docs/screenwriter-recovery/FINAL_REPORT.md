# Master Screenwriter Engine — Quality Recovery Final Report

Date: 2026-12-16. Baseline: docs/screenwriter-recovery/BASELINE.md.
Production DB backup (pre-recovery): docs/screenwriter-recovery/movieai-pre-recovery-20261216.db (local only, not committed).

## 1. Original architecture findings

- One active blueprint row (V6.1.0) was the sole quality source after the
  2026-12-15 static wipe (commit 3391078); the startup seeder was a no-op.
- The row's prompt_block (31,723 chars) was SRT-production oriented while
  the generator required structured JSON scenes.
- Production injected the full ~32k block into the treatment call and every
  6-scene chunk call, on a flash-lite model at fixed temperature 0.3.
- Treatments carried one goal + one key beat per act; chunks improvised
  with only last-3-scene handover.
- narrative_goal was instructed to reflect wardrobe/wear state.
- The only quality gate was keyword presence (internal score 100 on output
  externally judged 63).
- Voice RAG had been removed (_fetch_voice_rag_block returned "").
- A stale OPENAI_API_KEY shadowed the valid dedicated LLM_API_KEY in
  settings precedence, making live 9Router calls fail HTTP 401.

## 2. Root causes confirmed by execution

- template duplicate goals, verbatim dialogue repeats, 0 recorded plants,
  1 recorded mechanic in Deep Protocol Act 1 (measured in stored DB).
- Deep Protocol stored 50/200 scenes (Act 1 only); payoffs targeted
  scenes 138/142/185 outside the generated range.
- Deterministic integrity of stored Deep Protocol: 42/100 vs internal
  keyword score 100. Wandering (historical): 77/100, COMPLETE.

## 3. Files modified

- backend/app/domain/screenwriter_v61_content.py (new canonical V6.1 content, completeness validator, fill-empty repair)
- backend/app/domain/blueprint_domains.py (new domain separation + phase profiles)
- backend/app/domain/scene_beat_sheet.py (new SceneBeat model, validation, scaffold, rendering)
- backend/app/domain/dramatic_integrity.py (new 10-check integrity engine, completeness gate, continuity ledger)
- backend/app/domain/screenplay_evaluation.py (new independent 6-dimension judge)
- backend/app/domain/screenwriter.py (phase routing, diagnostics, beat consumption, cast/voice layers, wardrobe decoupling, integrity-blended QC)
- backend/app/domain/blueprint_presets.py (canonical cold-open/transition defaults)
- backend/app/domain/director_blueprint.py (director phase profile instead of full block)
- backend/app/services/screenwriter_blueprint_service.py (system PERFECT completeness gate on activation)
- backend/app/infrastructure/database/blueprint_preset_seeder.py (version-aware idempotent insert-if-absent)
- backend/app/core/config.py (phase model routing fields, dedicated-key precedence)
- backend/app/api/v1/scenes.py (beat persistence, completeness in status, POST blueprint/evaluate)
- scripts/benchmark_screenwriter_recovery.py (new benchmark + live regeneration)
- tests: test_screenwriter_recovery.py, test_screenwriter_recovery_benchmarks.py,
  test_screenwriter_recovery_phase1.py (new); test_blueprint_qc_gate.py,
  test_blueprint_digest.py, test_scenes_shots.py, test_polya_blueprint_screenwriter.py,
  test_presets.py, test_scenes_shots.py fake signatures/fixtures updated for
  phase kwarg, beat fill, and distinct-scene integrity.

## 4. Database migrations applied

- 0021_repair_screenwriter_v61: fill-empty repair of the canonical system
  row (prompt_block preserved verbatim). Applied to data/movieai.db;
  post-repair completeness defects = [] (was 8). Downgrade documented no-op.

## 5. Blueprint version and configuration

- Screenwriter V6.1.0 slug master_screenwriter_blueprint, readiness
  sempurna now backed by a complete configuration (validator-gated).
- Domains: SCREENPLAY_PRODUCTION (Parts I-X, XVI), SCREENPLAY_EVALUATION
  (I, XI, XIII, XIV, XVI), SRT_ANALYSIS (full legacy block, SRT paths only).
- Phase budgets (chars): treatment 4200, act 2600, scene 1400, director
  1600, judge/evaluation 3000. Legacy full block: 31,994.

## 6. Model routing changes

Verified live through 9Router on 2026-12-16 with the dedicated key
(OPENAI_API_KEY sha-prefix 65665b43 invalid; LLM_API_KEY a4386d52 valid):
- treatment/act/scene/dialogue: `muse` combo (Muse Ember), temps 0.7/0.6/0.5/0.7.
- continuity/judge: `oc/deepseek-v4.1-flash-free`, temps 0.2/0.15.
- gc/gemini-3.1-pro-preview probed: 403 quota resets/timeouts (not defaulted;
  restorable via SCREENWRITER_MODEL_* env). ds/* paid: 402 insufficient balance.
- 503 quota responses retry the SAME model after the reported reset window;
  provenance (phase/model/temperature/attempts) is logged and returned.

## 7. Scene planning implementation

- Treatment schema now requires scene_beat_sheet (one beat per scene).
- Films >60 scenes: per-act LLM beat fill with validation retry (strict).
- Small/legacy treatments: recorded derived_scaffold fallback.
- Act/chunk prompts receive only their chunk beats + running continuity
  ledger; generated scenes are bound back to their beats (scene_beat).

## 8. Continuity implementation

- build_continuity_ledger accumulates locations, character last-seen,
  plant references, decisions, emotional-after states, unresolved payoffs
  from generated scenes and beats; rendered into subsequent chunk prompts.
- Setup/payoff enforced via validate_payoff_window against actual scenes;
  out-of-range payoff scenes are completeness violations.

## 9. Dramatic Integrity Engine implementation

Ten deterministic checks: causal_progression, semantic_repetition,
character_consistency, dramatic_conflict, emotional_progression,
scene_purpose, setup_payoff, dialogue_similarity, narrative_continuity,
act_structure. Beat-dependent checks are unscored (skipped) without beats.
Act QC score = min(keyword preliminary, integrity overall) when scenes
are supplied; feedback includes concrete violations.

## 10. Test execution results

- Recovery suites (phase1 + recovery + benchmarks + qc gate + digest +
  migration/windows/act2/ledger): 90+ passed (see session log).
- Full suite: 809 passed; 2 pre-existing failures in
  backend/tests/test_ffmpeg_chaining.py (FFmpegChainer.extract_last_frame
  absent at HEAD, unrelated) and 1 pre-existing collection error in
  backend/tests/test_screenwriter_rag.py (module removed before recovery).

## 11. Deep Protocol before/after

Before (stored, pre-recovery):
- 50/200 scenes, Act 1 only, PARTIAL_DRAFT, missing acts [2,3,4].
- Integrity 42/100 vs internal keyword score 100.
- Wardrobe-loop goals (uniform x17, coat x17, gaze x24), plants in 0 scenes.
- Independent judge (oc/deepseek-v4.1-flash-free): 23/100 uncapped
  (story 18, character 24, conflict 26, dialogue 18, cinematic 27, originality 22).

After (live regeneration, scripts/benchmark_screenwriter_recovery.py):
- 50/50 scenes, 4 acts COMPLETE, no numbering gaps, no payoff violations.
- Integrity 97/100, zero critical violations; per-act integrity 90/90/89/89.
- Goals unique 50/50; wardrobe words in goals: 0.
- Beat sheet source: llm_treatment (real per-scene beats, first attempt).
- Generation channel: geminis combo (flash-lite class) — treatment prompt
  16,504 chars / ~4,126 estimated tokens (was 31,994-char blueprint alone).
- Independent judge: 49/100 (story 55, character 47, conflict 54,
  dialogue 43, cinematic 50, originality 41). Effective score 49 (no cap).
- Elapsed: 106.8s for treatment + 4 acts + judging.
- A second live run on the `muse` channel with a 600s timeout was also
  attempted and failed at the treatment call with httpx ReadTimeout
  (no report file produced; the channel does not sustain the large
  treatment+50-beats response). The geminis-channel run above is the
  completed live evidence.

## 12. Wandering regression results

- Stored Wandering: integrity 77, COMPLETE 50/50, internal keyword 100.
- Same independent judge on stored Wandering: 35/100 uncapped
  (story 40, character 33, conflict 32, dialogue 33, cinematic 35,
  originality 34) — the judge is harsh across all projects, including the
  historical baseline; regenerated Deep Protocol (49) now outscores both
  stored projects under the same judge.
- Benchmark fixture suite passes (tests/domain/test_screenwriter_recovery_benchmarks.py):
  Deep-defect fixtures are detected; complete distinct-goal fixtures pass.

## 13. Actual screenplay quality scores across six dimensions

Independent judge (oc/deepseek-v4.1-flash-free, temperature 0.15), same judge
for all three screenplays:

| Screenplay | Story | Character | Conflict | Dialogue | Cinematic | Originality | Weighted |
|---|---|---|---|---|---|---|---|
| Deep stored (pre-recovery) | 18 | 24 | 26 | 18 | 27 | 22 | 23 |
| Wandering stored | 40 | 33 | 32 | 33 | 35 | 34 | 35 |
| Deep regenerated (recovery) | 55 | 47 | 54 | 43 | 50 | 41 | 49 |

The 95-100 target is NOT claimed. Structural targets are met (complete,
beat-planned, integrity 97, zero critical violations); absolute judge
quality remains limited by the verified-working generator channel
(flash-lite class), the 10s/28-word micro-scene format, and free-tier
judge strictness. Next lever, in order: (1) muse/gc-pro generation when
channels sustain the treatment+beats response within timeout;
(2) dialogue-depth iteration using judge revision instructions;
(3) re-judge. No score was hardcoded or threshold-adjusted at any point.

### Revision iteration (judge-feedback, muse acts)

scripts/revise_deep_protocol.py: re-judged the previous regeneration
(32/100 in this run's thinner packet: no beat sheet, summary-only
treatment), harvested its weaknesses/revision instructions (3,500 chars),
regenerated treatment+beats on the fast channel, then regenerated all
four acts on the `muse` channel in per-chunk calls (split request — the
single-call muse treatment that timed out is avoided) with the judge
feedback injected, and re-judged independently:

- Revised screenplay: 50/50 scenes COMPLETE, integrity 100, per-act
  integrity 88/88/88/92, unique goals 50/50, all act calls model=muse
  phase=scene attempts=1. Elapsed 566s.
- Judge (same run, comparable pair): 32 -> 39 weighted.
  Revised dimensions: story 45, character 36, conflict 43, dialogue 24,
  cinematic 47, originality 37.
- 95-100 bar: NOT met. Concrete remaining blockers: (a) judge evidence
  packet compresses scenes to one-line summaries with dialogue sampled
  at 220 chars, starving dialogue/character evidence; (b) the 10s /
  28-word micro-scene format caps dialogue depth and voice separation;
  (c) gc/* pro channels remain quota-blocked (403 resets) and ds/* paid
  channels lack balance, so no stronger verified generator was available.
  Evidence: docs/screenwriter-recovery/benchmark-report-revised.json.

### Production API run (website path, 2026-12-16 later)

scripts/run_production_recovery.py against the live API (treatment on
geminis, acts on muse per chunk, director shots, then the evaluate
endpoint) created project cc1a1a69-7c41-49f0-af6b-84cec7b0a2c1
"Deep Protocol: Zero Hour (Recovery)": 50 scenes (12/13/13/12),
100 shots, beat_sheet_source=llm_treatment, completeness COMPLETE,
integrity 85, elapsed 533s. Independent judge: 41 weighted
(story 44, character 38, conflict 48, dialogue 30, cinematic 45,
originality 42). Evidence: production-run-report.json.

Judge feedback exposed one real defect: speaking_character was not
persisted into scene_metadata, so evaluation saw unattributed dialogue.
Fixed at the source (build_scene_metadata + parser) with a cast-name
fallback in the evaluate endpoint for older scenes. Re-evaluation of the
same project with attribution: 39 weighted (48/38/42/26/40/34),
integrity 85 — within judge run variance; the stricter summary now
criticises stacked climaxes and late re-twists instead. The 95-100 bar
remains unmet for the packet-depth and channel reasons above.

### Dynamic-duration run with expanded judge packet (2026-12-16 later still)

Judge packet expanded to full beat fields per scene, full
speaker-attributed dialogue (700 chars/scene), and an explicit
continuity/payoff-state section. Duration mode `dynamic` made real
(Act 1-4 scenes at 15/20/20/30s, dialogue cap scales via WPS).
Batch-write regeneration of the recovery project in dynamic mode
(treatment+beats regenerated, acts on muse), then independent
evaluation through the endpoint:

- 50/50 scenes COMPLETE, durations verified in DB (15s x12, 20s x26,
  30s x12), 100 shots, integrity 98, zero critical violations.
- Judge six dimensions: story 50, character 36, conflict 40,
  dialogue 22, cinematic 30, originality 33. Weighted/effective: 36.
- Bar 95: NOT crossed. Dynamic duration did not raise the ceiling
  (flat-10s run: 41/39; dynamic: 36, within judge variance).
- Measured ceiling/blocker: the scene schema itself — one
  speaking_character and one dialogue string per scene. Every scene is
  therefore a single-speaker monologue; counter-speakers (Sarah,
  antagonist) never speak, exchanges and subtext volleys cannot exist,
  and goals narrate rather than stage action. Dialogue (22) and
  cinematic (30) are capped by this schema, not by duration or packet
  depth. Crossing 95 requires a multi-line dialogue schema
  (speaker-attributed line list per scene, distributed across shots)
  plus staged-action fields — a generator/persistence change, not a
  scoring change. Evidence: production-dynamic-report.json.

### Multi-line dialogue run (2026-12-16 later still)

Scene dialogue schema upgraded to speaker-attributed multi-line
exchanges (`dialogue_lines`, 2-5 lines when 2+ characters speak),
parsed with single-line backward compatibility (one-element synthesis),
persisted into scene_metadata, and distributed across shots with
"Speaker: line" prefixes for multi-speaker scenes. Verified in the
production database after regeneration: 49/50 scenes carry >1 dialogue
line, 6 distinct speakers (Protagonist, Antagonist, Cole, Sarah, Vance,
Guard), exchanges distributed across shots in order.

Deep Protocol (Recovery) regenerated in dynamic mode through the
production API and re-judged with the expanded packet (852s):

- Completeness: COMPLETE (50/50, durations 15/20/20/30s verified).
- Integrity: 95/100, zero critical violations.
- Judge dimensions: story 51, character 48, conflict 50, dialogue 36,
  cinematic 40, originality 41. Weighted/effective: 45.
- Vs the single-line dynamic run (36: 50/36/40/22/30/33) every dimension
  improved (+1/+12/+10/+14/+10/+8), dialogue most of all, confirming the
  monologue schema was a real ceiling.
- 95-100 verdict: FAIL (45 < 95 in every dimension). Remaining measured
  blockers: scenes still read as summary fields with a single exchange
  rather than staged action; continuity seams at act boundaries
  (rig sinks Sc46 before Sc47 beacon scene; Vance imprisoned Sc41 then
  on radio Sc48); eclipse deadline unplanted; two symbolic payoffs
  unpaid in-window; literal plant phrases leaking into spoken dialogue.
  Evidence: production-multiline-report.json.

### Continuity-fix revision run + full-packet re-evaluation

With state locks, clock registry, cross-act seam tail, staged
narrative goals, and action_lines in force, the recovery project was
regenerated (dynamic, multiline) and judged twice — first with the
60k-char evidence cap, then re-evaluated unchanged with a 150k cap
after measurement showed the packet truncated at 60,039 chars:

- DB verification: 50/50 scenes multiline, 50/50 with action_lines,
  durations 15/20/20/30s, COMPLETE, integrity 100, zero critical.
- Judge, truncated packet: 42 (45/34/44/38/52/38).
- Judge, full packet (same screenplay): 40 (42/38/45/30/45/38).
- The packet cap was therefore NOT the ceiling. Judge substance notes:
  unnamed antagonist voice repeating one threat, eleven-scene climax
  retrying the same failed action, protagonist/antagonist sharing one
  voice, no earned resolution image.
- Measured ceiling across all runs with verified channels: 36-49.
  Structural/deterministic targets are met (complete, beat-planned,
  integrity 95-100, zero critical violations in every recovery run);
  the 95-100 semantic bar remains unmet and now depends on generator
  capability (gc pro quota / paid balance) rather than architecture.
  Evidence: production-revised-report.json, production-revised-reeval.json.

## 14. Remaining defects

- Scene schema allows one speaker and one dialogue line per scene
  (monologue ceiling measured above; multi-line dialogue is the next
  architectural step toward the 95-100 bar).
- gc/* pro channels quota-limited at probe time (env-restorable).
- ds/* paid channels insufficient balance.
- Pre-existing ffmpeg chaining test failures (out of scope).
- speaking_character is not persisted per scene in DB shots (evaluation
  attribution limited); beats carry character objectives meanwhile.

## 15. Production deployment instructions

1. Restart the API process so producer.apologets.com serves recovery code:
   kill the uvicorn on port 8090 and relaunch
   `.venv/bin/uvicorn backend.app.main:app --host 127.0.0.1 --port 8090 --proxy-headers --forwarded-allow-ips=127.0.0.1`
   (detached, log to backend.log). Verify GET /ready.
2. Confirm .env keeps LLM_API_KEY (dedicated) valid; OPENAI_API_KEY is no
   longer preferred for local 9Router base URLs.
3. Optional: set SCREENWRITER_MODEL_* env for gc pro channels when quota allows.
4. Regenerate Deep Protocol acts 2-4 from the website (Act 1 exists);
   scenes are beat-planned from the stored treatment on demand, then run
   POST /projects/{id}/blueprint/evaluate for the independent score.
