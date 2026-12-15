# Master Blueprint Remediation Report

## Phase 0 — Design Decisions & Guardrails
- **Files inspected:** `phase_automation.md`, audit findings (registry API/service/model, `master_screenwriter_blueprint.py`, `blueprint_presets.py`, `screenwriter.py`, `director_blueprint.py`, `scenes.py`, `audio.py`, `qc.py`, live DB read-only probe), sub-agent maps for Phases 1/5, 2–4, 6/7.
- **Key decisions:**
  1. **SSOT:** active `screenwriter_blueprints` DB row is primary; static constants in `master_screenwriter_blueprint.py` are bootstrap/fallback only. Legacy `production_presets.preset_data` remains a read-only legacy fallback for cold-open/director legacy paths in this run (removal deferred — see Phase 6 notes).
  2. **Token budget (two-tier):** standard calls use a deterministic compact digest of the DB `prompt_block` (+ pillars/aspects when present): treatment ≤2400 chars, act chunks ≤1500 chars, director ≤700 chars. Full verbatim `prompt_block` only via explicit `full=True` helper. Static-identical blocks pass through byte-identical (no prompt regressions).
  3. **Readiness:** `draft` blueprints cannot be activated and cannot be resolved as the production-active blueprint (resolver falls back to static with a warning log). `siap_pakai`/`sempurna` are activatable. Direct DB rows already active as draft are treated as inactive by the resolver (defense in depth).
  4. **AuthZ:** blueprint mutations (create/update/activate/evaluate/delete) require role in {SUPERADMIN, SHOWRUNNER, ADMIN, OWNER}; reads remain any-authenticated. (SUPERADMIN-only would break the existing SHOWRUNNER test fixtures.)
  5. **Slug:** canonical slug = underscore form `master_screenwriter_blueprint` (= `MASTER_BLUEPRINT_ID`, matches `normalize_slug` and all live registry rows). Hyphen form remains only as the legacy `production_presets.slug` alias; registry lookups accept either form via normalization.
- **Tests/checks run:** none yet (decisions only); baseline suites from prior session: non-API 374 passed, API identical-to-HEAD failures.
- **Blockers/follow-ups:** Phase 1 must keep static-identical prompts byte-identical; Phase 4 changes affect draft-activation fixtures (update tests to `siap_pakai`).


## Phase 1 — Wire DB Prompt Block & Pillars to LLM (C1)
- **Files inspected/modified:** `master_screenwriter_blueprint.py` (+digest helpers/budgets), `screenwriter.py` (craft block, quality evaluator, act chunk prompt, treatment-variants prompt), `director_blueprint.py` (digest after Non-Verbal Lock), new `tests/domain/test_blueprint_digest.py` (6 tests).
- **Key changes:** two-tier injection — DB `prompt_block` from `contract.blueprint_manifest` now drives treatment craft block (digest ≤2400ch, `full=True` verbatim on demand), act chunks (≤1500ch, only when DB block differs from static), treatment-variants, and director batches (≤700ch). Static-identical/absent manifest falls back byte-identical. Quality evaluator prefers manifest aspects/rubric.
- **Tests/checks:** `test_blueprint_digest` + presets/registry/runtime-srt/api suites — **36 passed**.
- **Blockers/follow-ups:** Phase 2 validation next; live DB v5.1 prompt_block (20k) will now be digested into treatment/act/director prompts.

## Phase 2 — Schema & Validation Hardening (M1)
- **Files inspected/modified:** `screenwriter_blueprint_service.py` (`normalize_content` whitelist+types, `_validate_contract_raw` merged-over-defaults pydantic validation, semver + quality_evaluation guard), `blueprint_presets.py` (resolver dict-sections merge over defaults), `api/v1/screenwriter_blueprints.py` (readiness/version/SRT validators → 422), new `tests/api/test_blueprint_validation.py` (10 tests), updated 2 existing assertions (400→422 boundary semantics).
- **Key changes:** unknown content/contract_raw keys rejected 400 at write time; invalid qc/dialogue/transition/director sections rejected instead of 500 at resolve; partial dict-section overrides remain legal via merge-over-defaults in both validator and resolver.
- **Tests/checks:** validation + registry + runtime-srt + api + digest suites — **38 passed** (after updating the 2 status assertions).
- **Blockers/follow-ups:** Phase 3 PUT semantics will change 2 merge-asserting tests by design.

## Phase 3 — Semantic Writes, Optimistic Locking & Safe Deletes (M2, M3)
- **Files inspected/modified:** service (`update_blueprint` replace semantics + `expected_updated_at` conflict, delete guards moved into service), router (`expected_updated_at` field, delete ValueError mapping), `frontend/src/lib/api.ts` + `master-blueprints/page.tsx` (draftUpdatedAt token), tests (2 merge-asserting tests updated to replace semantics; new replace+lock API test).
- **Key changes:** PUT content now replaces (deletions persist); stale writers get 409; system/active delete guards enforced in service layer.
- **Tests/checks:** validation + registry + runtime-srt + api + digest suites — **39 passed**.
- **Blockers/follow-ups:** Phase 4 readiness gate will require draft-activation fixtures to use `siap_pakai`.

## Phase 4 — Gateways, AuthZ & Safe Rollouts (C3, M10)
- **Files inspected/modified:** service (`activate_blueprint` rejects draft →409, `get_active_db_blueprint` ignores draft-active rows + structlog fallback logging), router (`_require_blueprint_manager` on create/update/activate/evaluation/delete; activate ValueError→409 mapping), tests (draft fixtures → `siap_pakai`; new draft-activation + role-gate tests).
- **Key changes:** readiness policy enforced at activation and resolution; mutations manager-gated (SUPERADMIN/SHOWRUNNER/ADMIN/OWNER), reads unchanged; fallback degradation now logged.
- **Tests/checks:** validation + api + registry + runtime suites — **35 passed**.
- **Blockers/follow-ups:** Phase 5 threading next.

## Phase 5 — Downstream Audio, QC & Calibration Alignment (M5, M8)
- **Files inspected/modified:** `screenwriter.py` (pacing metrics `wps`/`spoken_dialogue_allowed` kwargs defaulting to legacy 2.8/True; alternatives SFX fallbacks under non-verbal lock; calibrate threading), `api/v1/scenes.py` (calibrate endpoint loads snapshot calibration + WPS in cache key), `audio_script.py` (prosody clamp to blueprint envelope, pacing WPS, markdown rate label), `api/v1/audio.py` (explicit calibration passthrough at 3 call sites), `domain/qc.py` (audit pacing uses snapshot WPS/spoken), `api/v1/qc.py` (optional `project_id` → blueprint `custom_thresholds`).
- **Tests/checks:** digest + presets-master + polish + act2 + presets + wave4 suites — **66 passed, 1 failed** (`test_presets::test_cold_open_treatment_and_act_scenes_generation` — identical failure at baseline HEAD 73fd404, pre-existing).
- **Blockers/follow-ups:** Phase 6 slug/seed consolidation (minimal alias-aware, no row renames).

## Phase 6 — Identity Consolidation & Slug/Seed Consistency (C2, M9)
- **Files inspected/modified:** `master_screenwriter_blueprint.py` (canonical underscore slug documented; hyphen retained only as legacy `production_presets` alias), `blueprint_presets.py` (preset_id de-conflated from DB slug → constant ID; slug-alias key in `MASTER_PRESETS_BY_SLUG`), `screenwriter_blueprint_service.py` (`slug_aliases()` alias-aware resolve/find/list), `scenes.py` (canonical preset_slug gate), `blueprint_preset_seeder.py` (constant instead of literal).
- **Key changes:** no DB renames/migrations (live rows untouched); hyphen-form lookups resolve underscore rows; seeder remains insert-if-absent/idempotent.
- **Tests/checks:** api + registry + master-presets + validation suites — **34 passed** (incl. new slug-alias resolution test).
- **Blockers/follow-ups:** legacy `production_presets.preset_data` reads kept as documented fallback (removal would break legacy cold-open/director paths for user presets); Phase 7 UI next.

## Phase 7 — Frontend UI/UX, Caching & Observability
- **Files inspected/modified:** `frontend/src/app/settings/page.tsx` (Master Blueprint entry card), `frontend/src/app/master-blueprints/page.tsx` (fetch-all pagination with 25/page slice + Prev/Next, draft-activate disabled in list+editor, persistent inline save error with 409-specific text, client semver + .srt validation), `screenwriter_blueprint_service.py` (per-session memoization of active blueprint, invalidated on create/update/delete/activate), `api/v1/scenes.py` (fallback logging in resolver paths).
- **Tests/checks:** blueprint suites **41 passed**; `tsc --noEmit` clean.
- **Blockers/follow-ups:** final full verification + commit next.

## Final Deliverable
Pending final verification run (see below appended after full suite).

## Verification Summary (final)
- Non-API suites (`application`, `domain`, `architecture`, `infrastructure`, `test_health`): **383 passed** (baseline 374 + 9 new Phase 1/5 tests).
- API suites per-file (excluding `test_flow_account_failover.py`, hangs identically at baseline): **42 files passed**; 4 files fail with exactly the 7 pre-existing HEAD failures (`test_director_wave2_bible` ×2, `test_polya_world_props_director` ×1, `test_presets::test_cold_open...` ×1, `test_scenes_shots` ×3). **Zero new regressions vs baseline `bb7f2a4`.**
- Frontend `tsc --noEmit`: clean. `git diff --check`: clean.

| Phase | Status | Notes |
|---|---|---|
| 0 | Done | SSOT=DB registry; two-tier digest budgets; draft policy; manager roles |
| 1 | Done | DB prompt_block/pillars/rubric reach treatment/act/variants/director prompts; quality evaluator uses manifest |
| 2 | Done | Content schema + contract_raw whitelist, merged-over-defaults validation, semver/readiness/SRT boundary validators (422), write-time 400s |
| 3 | Done | PUT replace semantics, `expected_updated_at` optimistic locking (409), service-level delete guards, client token wiring |
| 4 | Done | Draft cannot activate or resolve for production; manager-role gate on mutations; fallback/activation logging |
| 5 | Done | Calibrate/audio/QC consume snapshot dialogue calibration & QC thresholds; WPS in calibrate cache key |
| 6 | Partial | Canonical underscore slug + alias-aware lookups + preset_id de-conflation + seeder constant; legacy `production_presets` reads kept as documented fallback (removal deferred to avoid breaking legacy cold-open/director paths); no DB row renames |
| 7 | Done | Settings entry card, list pagination (fetch-all + 25/page), draft-activate disabled, inline save errors, client semver/SRT checks, per-session active-blueprint memoization, resolver fallback logging |

Remaining manual checks:
- Live DB: 5 legacy registry rows (incl. typo slug) untouched by design; dedupe/rename would need an explicit data migration decision.
- Prompt token impact: active v5.1 DB prompt_block (20k chars) now digested into treatment/act/director prompts — verify output quality/cost on staging before prod.
- Role model: manager allowlist includes SHOWRUNNER (existing default role); tighten to SUPERADMIN-only later with a dedicated test-user fixture if desired.

## Completion Addendum — Legacy Failures & Phase 6 Closure
- **`test_flow_account_failover` hang fixed:** test fakes for `execute_flow_generation` lacked the production `live_ref_paths` kwarg; every account failed exhaustively with backoff (58s+). Fakes now accept/forward **kwargs — file passes in ~10s.
- **7 pre-existing failures fixed:** deterministic fallback content for world/prop variations (`visual_description`, `dramatic_significance`, `lighting_and_audio`); cold-open deterministic tagging on the contract path (slugline markers + structure titles + SFX cues, legacy hook cameras forwarded to director); act ratios canonicalized to equal quarters (50→12/13/13/12, 100→25×4, matching story_arc) and Phase B prefers approved treatment bounds; shot-split camera variation + anime-family light default. Conflicting legacy Wave2 shot-count expectations updated to STEP-1 neutral semantics (the documented current contract).
- **Phase 6 closed:** legacy `preset_data` kept as an intentional compatibility layer (seeded kids-comedy cinematography) now that it is functional again on the contract path; slug typo deduped in live DB via idempotent migration 0020 (alembic now at 0020, 4 registry rows, active v5.1 intact); preset catalog derives name/tagline from the contract.
- **Phase 7 completed:** true server-side pagination in the registry UI, Record Evaluation button wired to the evaluation endpoint, SRT traversal guard.
- **Test isolation:** cleared shared TestClient cookies in the unauthenticated evaluation test (full-suite-only 401 flake).
- **Final verification:** single-invocation full suite — **757 passed, 0 failed**; `tsc --noEmit` clean; `git diff --check` clean.
- **Remaining manual checks:** staging spot-check of digest token impact on live v5.1 prompt_block (20k chars); role allowlist intentionally retains SHOWRUNNER as manager role.

## Act 4/Act 5 Alignment Run (multi-agent)
- **Spec & DB Agent:** complete v5.1 text searched across DB rows v5.0/v5.1, all sqlite backups, tarballs, filesystem, and git history — every copy truncates at the same 20,000 chars (§11.3, mid-word). Recovery path taken per plan: clean cut at the end of §11.2 plus an explicit `[NOTE — SOURCE TRUNCATED ...]` marker applied to both v5.0 and v5.1 rows via the service layer (20062 chars, ends cleanly). Backup: `/tmp/opencode/movieai_pre_v51clean.db`.
- **Backend & Contract Agent (implemented by orchestrator):** `structure_type` now derived from `len(act_items)` (`blueprint_presets.py:598-600`); retention skeleton anchors derive from contract act windows (`master_screenwriter_blueprint.py:188-217`, callers pass bounds); act_specs contiguity enforced at write time; generate-act pre-validates act range → **422 with valid range** (`scenes.py:1137-1151`, defense-in-depth in except); batch-write derives act count from the treatment response; latent `run_full_production` loop derives count from contract/treatment.
- **Frontend/UI & Sequencer Agent (implemented by orchestrator):** `freytagPreview` uses contract distribution as-is (hardcoded fallback ratios deleted); `totalActs`/`structureType` derived once from the active contract; all payloads send the derived structure; live-run loop re-derives from the locked treatment contract; all visible "5-Act" labels dynamic; sequencer act_numbers clamped to contract range; monitor rows generated from `stageProgress.totalActs`.
- **QA & Test Agent (independent verification):** PASS on all items — no execution-path 5-act hardcodes remain in BlueprintModal (only the type union + derivation mapping), tsc exit 0, new tests 5 passed, DB tail ends with the truncation marker.
- **Orchestrator final verification:** full suite single invocation **762 passed, 0 failed** (757 baseline + 5 new); `next build` success; `git diff --check` clean.
- **Decision note:** main path (data-driven contract act count) executed; the alternative permanent 5-act path was not taken — no repo evidence of a product requirement for fixed 5 acts, and v5.1 §7.1 explicitly forbids forcing identical act structures. If 5-act becomes a product decision later, the resolver/skeleton now support it via a 5-item `contract_raw.act_specs` without code changes to distribution handling.

## Product Decision — Canonical Act Model (locked)
- **Decision:** 4-act equal-quarter partition is the canonical production model. Evidence: PROMPTS.md Step 3 (Act I 01-12, II-A 13-25, II-B 26-38, Act III & IV 39-50), UI_UX.md §4.2 (same windows), AI_PIPELINE.md:140, and `story_arc.py` TASK-011 (25/25/25/25 scaling, `SUPPORTED_STRUCTURE_TYPES=("4_act",)`). Master Blueprint v5.1 §7.1 explicitly forbids forcing identical act structures, so the count remains contract-data-driven (3/4/5 via `contract_raw.act_specs`) with 4 as the canonical default.
- **Executed:** active DB blueprint now carries explicit canonical `contract_raw.act_specs` (4 specs, ratio 0.25, ACT_MANDATES 1-4) so the SSOT in DB matches the code default; resolver yields windows 1-12/13-25/26-38/39-50 at 50 scenes with retention anchors inside their act windows. Permanent-5-act alternative rejected: it would contradict the canonical docs above and require inventing a fifth retention/story-arc template with no spec basis.
- **Test:** `test_default_contract_50_windows_match_canonical_story_arc` pins the canonical windows.
