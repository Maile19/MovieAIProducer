# Storyline JSON Export / Import / Template Round-Trip Audit

Fix for: exporting a storyline JSON and immediately re-importing it into
Import Preview failed with `No scenes found: "scenes" must be a non-empty
array.`, and the downloadable Storyline JSON Template did not match the
canonical exported schema.

Requirement enforced: **strict round-trip symmetry** — JSON produced by
Export JSON or by the template download re-imports cleanly with zero data
loss and zero structural mutation of valid scenes, preserving `scenes`
1..N, `project`, `characters` / `character_roster`, `master_blueprint`,
`plant_and_payoff_map`, `director_sync`, `anti_loop_markers`,
`strict_non_verbal_lock`, and `render_pipeline_policy`.

Canonical schema (single source of truth):
`movieai_blue_screen_storyline`, `template_version: "1.0"` —
`CANONICAL_STORYLINE_JSON_SCHEMA` + builders in
`backend/app/domain/storyline_template.py`, mirrored by the TypeScript
types and normalizer in `frontend/src/lib/storylineImport.ts`.

## Mismatches found (export vs import vs template)

| # | File / field | Export JSON (`GET /export`) | Import Preview (`previewStoryline` + `validate_storyline`) | Template (`GET /blueprint/storyline-template`) | Fix |
|---|---|---|---|---|---|
| 1 | Envelope | `{data: {scenes, project, characters, ...}}` | Only root `body.scenes` accepted → exported file always failed preview | Root shape | Backend + frontend normalizer unwraps `data.storyline.scenes` (preferred), `data.scenes`, `storyline.scenes`, `project.scenes`, `data.project.scenes`, `result/output.scenes`, `acts[].scenes` (flattened), with `unwrapped_from` provenance + warning |
| 2 | Scene fields | `act_number`, `slugline`, `narrative_goal`, `speaking_character`, `dialogue`, `transition_type`, `shots[]`; no `title`/`location`/`plot_summary`/`characters_present` | Requires `act`, `title`, `location`, `characters_present`, `beat_goal`, `plot_summary`, `transition_out` | Canonical keys but empty strings | Export now joins `treatment.scene_beat_sheet` via `canonicalize_export_scene` and embeds canonical fields on every `data.scenes[]` entry plus a full `data.storyline`; normalizer derives canonical fields from legacy aliases (`narrative_goal`→`beat_goal`, `dialogue`/`narrative_goal`/`slugline`→`plot_summary`, `slugline`→`title`/`location`, `speaking_character`→`characters_present`, `transition_type`→`transition_out`, `act_number`→`act`) for previously downloaded files |
| 3 | Canonical block | None; preserved blocks only nested inside `settings.treatment` | Ignored/dropped on import | `master_blueprint`, `plant_and_payoff_map` only | One builder (`build_canonical_storyline`) behind template **and** export `data.storyline`; import persists `master_blueprint`, `director_sync`, `anti_loop_markers`, `strict_non_verbal_lock`, `render_pipeline_policy`, `characters` into treatment verbatim when present in the file |
| 4 | Totals / roster | `data.total_scenes`; no `project.total_scenes`/`character_roster` | Declared total must equal scene count | `project.total_scenes` only (no root total, no roster) | Root `total_scenes` mirrors `project.total_scenes` and equals `len(scenes)`; `project.character_roster` declared in template + export |
| 5 | Characters | `base_prompt`, `state_code`-keyed states, no `dialogue_mode` | Roster names only | `base_visual_prompt`, `state_number`-keyed states, no `dialogue_mode` | `dialogue_mode` (`VERBAL_ALLOWED`/`NON_VERBAL_ONLY`) emitted everywhere; Mother/Ignis/Umbra/Cinder locked `NON_VERBAL_ONLY` via `strict_non_verbal_lock`; export also emits `base_visual_prompt` alias |
| 6 | Template scenes | — | Empty required fields failed validation if uploaded unchanged | `title`/`location`/`beat_goal`/`plot_summary`/`transition_out` all `""` | Realistic minimal-valid placeholders (non-empty required fields, closing `transition_out` echoes the cold-open anchor) so template download → direct import succeeds |
| 7 | Unknown `characters_present` | — | Hard error (backend + preview blocked confirm) | — | **Contract change:** roster warning, not error. Name preserved verbatim with exact scene list in the warning; optional `auto_sync_roster` (preview checkbox) creates cast rows on import |
| 8 | Diagnostics | — | Generic "no scenes" with no paths/counts | — | Structured errors: inspected candidate paths, `scene_count`, `unwrapped_from`, missing/duplicate/out-of-range `scene_number` lists; 422 detail carries `code: STORYLINE_IMPORT_INVALID` + diagnostics; JSON parse errors name the parser message (frontend `parseStorylineJson`) |

No streaming/chunk truncation was found in the export path (single JSON
response; `apiRequest` reads the full body) — the 200-scene failure was
purely envelope + field-shape drift (#1/#2), now covered by a 200-scene
handler-level round-trip test.

## Files changed

- `backend/app/domain/storyline_template.py` — canonical schema/constants
  (`DIALOGUE_MODES`, `STRICT_NON_VERBAL_LOCK_NAMES`, `PRESERVED_BLOCK_KEYS`,
  `SCENE_CANDIDATE_PATHS`, `CANONICAL_STORYLINE_JSON_SCHEMA`),
  `normalize_storyline_payload`, `derive_canonical_scene_fields`,
  `canonicalize_export_scene`, `build_canonical_storyline`,
  `dialogue_mode_for_name`, `strict_non_verbal_lock_for_roster`; template
  rebuilt on the canonical builder with filled scene slots;
  `validate_storyline` normalizes first, warns (not errors) on unknown
  roster names while preserving them, and returns preserved blocks +
  diagnostics in `normalized`.
- `backend/app/api/v1/export.py` — beat-sheet-joined canonical scenes on
  `data.scenes[]`, `data.storyline` canonical block, preserved blocks at
  `data.*`, `project.total_scenes`/`character_roster`, per-character
  `dialogue_mode` + `base_visual_prompt`. Legacy package fields retained.
- `backend/app/api/v1/scenes.py` — import handler normalizes before
  peek/validate, structured 422 diagnostics, persists preserved blocks,
  `auto_sync_roster` cast creation, richer success payload
  (`unknown_characters`, `roster_synced`, `unwrapped_from`,
  `inspected_paths`); template handler passes treatment preserved blocks.
  (Pre-existing uncommitted generation-run changes in this file untouched.)
- `frontend/src/lib/storylineImport.ts` (new) — pure TS mirror:
  canonical types, `normalizeStorylinePayload`, `previewStoryline`
  (moved from the panel), `parseStorylineJson`, dialogue-mode helpers.
- `frontend/src/components/scenes/StorylineImportPanel.tsx` — uses the
  lib (re-exports `previewStoryline`/`StorylinePreview` for compatibility),
  sends the normalized storyline, auto-sync-roster checkbox for unknown
  names, template download emits the canonical root shape.
- `frontend/src/lib/api.ts` — canonical type re-exports,
  `StorylineImportResult` diagnostics fields, `importStoryline(..., {autoSyncRoster})`.
- `tests/domain/test_storyline_roundtrip.py` (new),
  `tests/domain/test_storyline_template_import.py` (updated unknown-roster
  contract tests + template assertions),
  `frontend/src/lib/storylineImport.test.mjs` (new), `frontend/package.json`
  (`test:storyline-import` script).

## Verification (commands + results, this change)

```text
.venv/bin/python -m pytest tests/domain/test_storyline_roundtrip.py \
  tests/domain/test_storyline_template_import.py -q
# 53 passed

.venv/bin/python -m pytest tests/domain -q
# 608 passed

.venv/bin/python -m pytest tests/domain/test_storyline_roundtrip.py \
  tests/domain/test_storyline_template_import.py tests/domain/test_cast_lock.py \
  tests/domain/test_canon_sanitizer.py tests/api/test_wave4_export_audio_bible.py \
  tests/api/test_catalog_transpile_qc_export.py -q
# 93 passed

cd frontend && node --test src/lib/storylineImport.test.mjs
# 14 pass, 0 fail

cd frontend && node --test src/lib/storyboardScale.test.mjs src/lib/storylineImport.test.mjs
# 48 pass, 0 fail

cd frontend && npx tsc --noEmit
# clean (exit 0)
```

Coverage highlights: 200-scene export → import → re-export deep equality
on canonical scene fields and all preserved blocks (handler level with
mocked sessions); template download at 200 scenes imports unchanged;
seven legacy envelopes unwrap to identical core scenes; legacy export
scene shape derives fields without wiping `plot_summary`/`beat_goal`;
empty/corrupt payloads report inspected paths and `scene_count=0`;
non-contiguous scenes name the exact missing numbers; unknown roster
names warn with scene lists and auto-sync creates cast rows. Ruff was
not available in the environment (`python -m ruff` not installed), so
lint was skipped; `py_compile` and the full test suites above pass.
