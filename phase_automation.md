# Autonomous Remediation Execution Plan (Phase 0 – Phase 7)

## Mode & Rules
- Execute autonomously in sequence from **Phase 0** through **Phase 7**.
- Do not pause for manual confirmation unless a destructive action or unresolvable test/build failure occurs.
- After completing **each phase**, write a concise status report to `remediation_report.md` (append) covering:
  1. Files inspected and modified
  2. Key changes made
  3. Tests/checks run and results
  4. Blockers or follow-ups for the next phase
- Preserve existing working contracts and avoid breaking unrelated features.

## Phase 0 — Design Decisions & Guardrails (SSOT, Token Budget, Readiness)
1. **Single Source of Truth (SSOT):**
   - Establish the active database Registry (`screenwriter_blueprints` / active DB blueprint) as the primary source of truth.
   - Treat static constants (`MASTER_SCREENWRITER_PROMPT_BLOCK`, `PILLARS`, `QUALITY_ASPECTS`, `RUBRIC_ACT_MANDATES`, etc.) strictly as fallback/bootstrap defaults.
   - Deprecate/remove legacy static preset duplication (`production_presets.preset_data` / `seed_build_preset_db_payload`) gradually where dynamic DB resolution applies, or document/guard migration cleanly so stale static overrides do not win silently.
2. **20k Character Token Budget Strategy (Two-Tier):**
   - Enforce a mandatory compact summary/digest of active `prompt_block` + key mandates for standard per-scene/per-act calls so prompts do not bloat every step.
   - Provide on-demand hooks/helpers to fetch full `prompt_block` / detailed pillars/rubrics only when explicitly needed or within budget.
3. **Readiness Policy:**
   - Define explicit rules for when a blueprint/document is `ready` vs `draft` (and whether `draft` is allowed in non-production/test or blocked in production generation).
   - Ensure backend resolution and UI expose/enforce readiness status consistently instead of silently ignoring it.

## Phase 1 — Wire DB Prompt Block & Pillars to LLM / Generation (C1)
- Connect `build_blueprint_craft_block` (and downstream script/act generation in `screenwriter.py` / `director_blueprint.py`) so active DB `prompt_block`, `pillars`, and `quality_rubric` actually reach the LLM instead of being overridden by static constants.
- Ensure fallback only triggers when DB values are absent/empty, and add/update tests verifying DB `prompt_block` reaches the prompt builder and overrides static defaults when active.

## Phase 2 — Schema & Validation Hardening (M1)
- Tighten Pydantic request/response schemas and validation on blueprint create/update/activate endpoints.
- Reject invalid `contract_raw` or out-of-range `qc_thresholds` cleanly with proper HTTP validation errors (`400`/`422`) instead of `500` or silent coercion.
- Align validator rules between server and client (`screenwriterBlueprints.ts`).

## Phase 3 — Semantic Writes, Optimistic Locking & Safe Deletes (M2, M3)
- Make `PUT` updates perform proper semantic merge/replacement rather than destructive/partial overwrites that lose fields.
- Implement optimistic locking (`version` / `updated_at` / `If-Match`) on blueprint updates and return conflict errors (`409`) on stale writes.
- Ensure delete/deactivate/merge operations persist cleanly in DB and do not resurrect stale state on reload.

## Phase 4 — Gateways, AuthZ & Safe Rollouts (C3, M10)
- Enforce readiness checks and role/permission/tenant authorization on blueprint mutation, activation, and generation endpoints.
- Keep draft/low-risk or non-ready states gated clearly according to Phase 0 policy, with clear error responses and audit logging.

## Phase 5 — Downstream Audio, QC & Calibration Alignment (M5, M8)
- Ensure audio/prosody/calibration/QC pipelines read configured `qc_thresholds` and blueprint contracts rather than bypassing them or silently falling back to hardcoded thresholds.
- Verify provenance/manifest/report outputs reflect active blueprint parameters accurately.

## Phase 6 — Identity Consolidation & Slug/Seed Consistency (C2, M7, M9)
- Consolidate identifier/slug/version/seed handling across `master_screenwriter_blueprint.py`, `screenwriter_blueprint_service.py`, `seeder.py`, and migrations so IDs, slugs, and versions don't fragment or collide.
- Ensure idempotent seeding and clean migration behavior without overwriting active DB state unexpectedly.

## Phase 7 — Frontend UI/UX, Caching & Observability (M1, M2, M3, M4, M6, etc.)
- Place Master Blueprint navigation/access in the expected UI location (e.g., Settings / dedicated clear entry point) and align UI labels/states with backend capabilities.
- Add pagination/filtering to blueprint lists, make SRT/text/version validation meaningful, add caching where repeated DB queries hurt performance, and improve error/fallback observability.

## Final Deliverable
- Once Phase 7 finishes, summarize the full run in `remediation_report.md` with a clear table of status per phase (Done / Partial / Blocked), modified files, and remaining manual checks.
