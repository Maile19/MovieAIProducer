# Storyline JSON Round-Trip — Post-Fix Regression Lock (pre-deploy audit)

Scope: lock the Export JSON / Import Preview / Storyline JSON Template
round-trip fix against regressions, protecting (a) the pre-existing
uncommitted generation-run changes in `scenes.py`, (b) preserved
blueprint/policy blocks, (c) non-verbal character locks, (d) roster
warning semantics, and (e) 200-scene round-trip fidelity. Companion to
`storyline-json-roundtrip-audit.md` (previous round, unchanged here).

## 1. Regression Risk Matrix

| File | Guarded invariant | Status | Residual risk |
|---|---|---|---|
| `backend/app/api/v1/scenes.py` (generation-run hunks) | Stale-takeover claim (`GENERATION_RUN_STALE_TAKEOVER_SECONDS=90`), `updated_at` refresh, bool release — byte-identical to pre-fix capture; import/export handlers reference no generation-run symbols | **Locked** — 3 gen-run hunks untouched; `test_generation_run_claim.py` (6) + coexistence test pass | Low: future edits near `_claim_generation_run` still need diff review at commit time |
| `backend/app/domain/storyline_template.py` | `CANONICAL_STORYLINE_JSON_SCHEMA` + `build_canonical_storyline` sole authority for template **and** export `data.storyline`; precedence `scenes > data.storyline.scenes > data.scenes > storyline.scenes > project.scenes > acts[].scenes` | **Locked** — precedence reordered to the specified chain this round; derivation never overwrites richer canonical fields (tested) | Low: `result/output.scenes` fallbacks sit between `storyline.scenes` and `project.scenes` (harmless, undocumented envelopes) |
| `backend/app/api/v1/export.py` | `data.storyline` embedded beside legacy `data.scenes` package fields; legacy consumers unaffected (additive keys only) | **Locked** — handler round-trip test asserts both shapes | Low: payload size grows (canonical scenes duplicated in `data.scenes` + `data.storyline`); acceptable at 500-scene clamp |
| Preserved blocks | `master_blueprint` 6.1.0/`master_screenwriter_blueprint`; per-scene `director_sync` (all 6 fields); `anti_loop_markers` 55/65/113/158 + escalation metadata; `render_pipeline_policy`; closing `FADE OUT.` | **Locked this round** — builder previously dropped list-shaped `director_sync`/`strict_non_verbal_lock`; now any-shape verbatim passthrough + per-scene extras carry-through (validate → beat sheet → scene metadata → export) | Medium-low: real DB treatments (5 projects inspected) carry none of these blocks yet — they populate on first import of a real file; extras under unknown per-scene key names beyond the 7 carried keys would still strip |
| `strict_non_verbal_lock` | Mother/Ignis/Umbra/Cinder `NON_VERBAL_ONLY`; template/export/import all derive or preserve | **Locked** — template + exact-fixture tests assert all four locked | Low |
| Roster contract (`scenes.py`, `storylineImport.ts`, panel, `api.ts`) | Unknowns = warnings with exact scene lists, text preserved; `auto_sync_roster` opt-in only (checkbox default off, reset per file; API flag only sent when checked; preview is pure/non-mutating — tested) | **Locked** — named fixture (Dr Aris Thorne@3, Inquisitor Vaelin@7, Lord Aldrich@9, Mother@11) green BE+FE | Low: auto-synced rows are bare SUPPORTING cast (no states) until normal cast-generation flows run |
| Hard errors | Gaps/empty/malformed/missing-required = 422 with `inspected_paths`, `scene_count`, exact missing numbers | **Locked** — BE handler + FE preview parity incl. declared-total (added this round) | Low: malformed JSON at the HTTP layer surfaces as FastAPI's own 422 (file-dialog path covers it with parser message) |
| Panel gating | Confirm disabled on hard errors (`preview.errors.length===0` gate), enabled with warnings / auto-sync | **Verified by code + tsc + build**; no browser click-through run this round | Medium-low: DOM behavior not exercised in a real browser; logic is unit-tested in the pure lib |

## 2. Diff & Uncommitted-State Audit (`scenes.py`)

Current `git diff backend/app/api/v1/scenes.py` hunks:

- **Pre-existing uncommitted generation-run work (NOT touched by the fix):**
  `@@ -171` stale-takeover constant + comment; `@@ -185`
  `_claim_generation_run` stale takeover + `updated_at` refresh;
  `@@ -3318` release endpoint returning the real `released` bool.
  Content verified line-by-line against the pre-fix capture from the
  previous round — identical. No added line from the round-trip fix
  references `_generation_runs`, `_generation_registry`, or
  `_claim/_release_generation_run`.
- **Round-trip fix hunks (disjoint regions):** storyline_template imports
  (incl. `PRESERVED_SCENE_EXTRA_KEYS` this round), request-model
  docstring + `auto_sync_roster` field, template-handler preserved-block
  kwargs, import-handler normalization/422/persistence/auto-sync blocks,
  per-scene extras into `scene_metadata` (this round).
- Coexistence proven by test: claiming a generation run, running a full
  storyline import, and asserting `_generation_runs` and registry
  identity fields are unchanged (`test_import_does_not_mutate_generation_run_state`),
  plus the pre-existing `tests/api/test_generation_run_claim.py` (6 passed).

`git status` at audit time: 8 modified tracked files (7 round-trip +
`BlueprintModal.tsx` pre-existing generation-run UI work, untouched) and
untracked: previous audit doc, `storylineImport.ts(.test.mjs)`,
`test_storyline_roundtrip.py`, `test_storyline_regression_lock.py`, plus
pre-existing `generationRun.ts(.test.mjs)` and
`test_generation_run_claim.py`. No stray files; `storyline-json-roundtrip-audit.md`
is the previous round's untracked deliverable, unmodified this round.
Production build artifacts (`.next`) are ignored.

## 3. Contract Parity Checklist

| Check | Export JSON | Template | Import (BE) | Preview (FE) |
|---|---|---|---|---|
| Envelope | `{data:{storyline,scenes,…}}` | canonical root | unwraps all candidate paths (precedence locked) | same precedence + merge |
| Scenes 1..N contiguous | emitted as-is (no renumbering) | generated 1..N | hard error w/ exact missing list | hard error w/ exact list |
| Required text fields | beat-sheet joined, else derived | minimal-valid placeholders | hard error naming scene+field | hard error naming scene+field |
| Declared total == len(scenes) | root+project totals = len | same | hard error | hard error (added this round) |
| Legacy derivation | n/a (emits canonical) | n/a | fills only empty fields from aliases; richer canonical wins (tested) | same |
| Unknown roster names | emitted as stored | roster names only | warning + preserved + exact scenes | warning + preserved + exact scenes |
| `auto_sync_roster` | n/a | n/a | creates cast rows only when flag true | checkbox default-off; flag sent only when checked |
| `dialogue_mode` / strict lock | emitted per character | emitted; lock derived from roster | preserved; invalid modes coerced w/ warning | lock helper mirrors BE |
| Preserved blocks | treatment values or derived defaults | defaults (per-scene `director_sync` list) | verbatim when present in file; existing treatment kept otherwise | passthrough via normalized payload |
| Closing `transition_out` | from beat/metadata | `FADE OUT.` | preserved verbatim | preserved verbatim |

## 4. Exact Test Commands & Pass Counts

```text
.venv/bin/python -m pytest tests/domain/test_storyline_regression_lock.py \
  tests/domain/test_storyline_roundtrip.py \
  tests/domain/test_storyline_template_import.py \
  tests/api/test_generation_run_claim.py -q
# 71 passed

.venv/bin/python -m pytest tests/domain tests/api/test_generation_run_claim.py \
  tests/api/test_wave4_export_audio_bible.py \
  tests/api/test_catalog_transpile_qc_export.py -q
# 631 passed

cd frontend && node --test src/lib/storylineImport.test.mjs \
  src/lib/storyboardScale.test.mjs src/lib/generationRun.test.mjs
# 59 passed (storylineImport: 20, incl. 6 regression-lock cases)

cd frontend && npx tsc --noEmit
# clean (exit 0)

cd frontend && npm run build
# success — all 10 routes generated
```

### Follow-up patches applied this round (before merge)

1. **Builder passthrough widened** (`build_canonical_storyline`): preserved
   blocks now pass through in any shape (dict/list/scalar). Previously a
   list-shaped `director_sync` or `strict_non_verbal_lock` from a real
   file/treatment was silently replaced by defaults on export.
2. **Per-scene director extras carry-through**: `PRESERVED_SCENE_EXTRA_KEYS`
   (`director_sync`, `recommended_character_state`, `backdrop_policy`,
   `pacing_weight`, `estimated_duration_sec`, `spatial_anchor`,
   `exposition_budget`) now survive validate → beat sheet → DB scene
   metadata → export canonicalization, instead of being stripped.
3. **`default_director_sync` per-scene**: template now emits a 200-entry
   per-scene list with all six fields instead of a summary dict.
4. **Template closing transition** is now exactly `FADE OUT.`.
5. **Envelope precedence** reordered on both sides to
   `data.storyline.scenes > data.scenes > storyline.scenes > project.scenes > acts[].scenes`
   (canonical root `scenes` remains first).
6. **Frontend parity**: declared-`total_scenes` hard check in preview;
   canonical TS types widened (`director_sync` list-or-object, lock
   list-or-object, per-scene extras).
7. **JSON Schema widened** to match (director_sync/strict-lock anyOf,
   per-scene extra properties).

No further patch is required before merge. Remaining residual risks are
the medium-low items in the matrix (unknown per-scene key names beyond
the carried seven; browser click-through not exercised this round).

## 5. Full-Export Upgrade Addendum

Applied after the completeness audit (`PARTIAL / MISSING FIELDS`):

- **Root completeness (non-breaking):** Export JSON now also mirrors
  `export_status` and the `bible` snapshot at the document root and adds
  a read-only `export_manifest` (`manifest_version`, `exported_at`,
  `source_project_id`/slug, `certification`, `total_scenes`,
  `character_roster`, `act_bounds`, and non-binary `references`:
  bible version, scene/shot/character counts, `generation_run_ref: null`,
  `binaries_included: false`, `render_logs_included: false`). The legacy
  `data` package (`treatment`, `bible`, `characters`, `scenes`,
  `export_status`, `project`, `total_scenes`) is unchanged, and import
  normalizers ignore the new root keys (tested BE+FE).
- **Anti-loop markers:** supplied markers (e.g. 55/65/113/158 on
  200-scene 6.1.0 projects) pass through verbatim; export resolves them
  from treatment → blueprint block → project settings, and the builder
  unwraps a `{"markers": [...]}` wrapper. `[1, N]` defaults apply only
  when no markers exist anywhere.
- **Closing transition:** `build_canonical_storyline` fills a missing
  closing `transition_out` with `FADE OUT.` (6.1.0 contract) while
  preserving any existing non-empty transition; `validate_storyline`
  warns (never rewrites) when the closing scene has none.
- **Director metadata allowlist:** `PRESERVED_SCENE_EXTRA_KEYS` now also
  carries `director_note`, `camera_blocking`, `mood`, and `tags`
  through export canonicalization, validation, the beat sheet, DB scene
  metadata (generic loop in `scenes.py` import persistence — no
  `scenes.py` edit), and the frontend normalizer/types. Generic
  untyped keys such as `custom_key` remain intentionally excluded and
  are dropped by backend validation/export canonicalization.
- **Coverage:** `test_full_export_root_manifest_and_legacy_parity`,
  `test_director_extras_and_fade_out_200_round_trip`,
  `test_builder_fade_out_and_antiloop_hardening`, and
  `test_validate_warns_on_missing_closing_transition` (backend);
  full-export extras + manifest-key tolerance cases (frontend). The
  exact-fixture director entries now include the four new keys, so the
  200-scene regression lock covers them too.
- **Unchanged by design:** `storyline-json-roundtrip-audit.md`,
  `scenes.py` generation-run hunks, `BlueprintModal.tsx`, and legacy
  `data.scenes[].shots` / DB-backed shot rows.
