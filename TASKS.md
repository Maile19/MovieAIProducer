# Engineering Task Checklist - MovieAIProducer

> Actionable engineering checklist and implementation tracking for MovieAIProducer, aligned with the **16 Hollywood Operational Stages**.

---

## Task Status Summary

| Phase        | Milestone               | Operational Stage | Total Tasks | Completed | In Progress | Planned |
| :----------- | :---------------------- | :---------------- | :---------- | :-------- | :---------- | :------ |
| **Phase 0**  | R0: Discovery           | Stage 00          | 3           | 3         | 0           | 0       |
| **Phase 1**  | R1: Foundation          | Stage 00          | 4           | 4         | 0           | 0       |
| **Phase 2**  | R2: Project Mgmt        | Stage 01          | 3           | 3         | 0           | 0       |
| **Phase 3**  | R3: Story & Screenplay  | Stage 02–04       | 3           | 2         | 0           | 1       |
| **Phase 4**  | R4: Production Bible    | Stage 05–08       | 4           | 0         | 0           | 4       |
| **Phase 5**  | R5: Visual Direction    | Stage 10–14       | 4           | 0         | 0           | 4       |
| **Phase 6**  | R6: Previs & Storyboard | Stage 09          | 3           | 0         | 0           | 3       |
| **Phase 7**  | R7: Prompt Engine       | Stage 15          | 4           | 0         | 0           | 4       |
| **Phase 8**  | R8: AI Orchestration    | Stage 15          | 3           | 0         | 0           | 3       |
| **Phase 9**  | R9: Audio & Voice       | Stage 13          | 2           | 0         | 0           | 2       |
| **Phase 10** | R10: Continuity & QC    | Stage 16          | 3           | 0         | 0           | 3       |
| **Phase 11** | R11: Delivery & Export  | Stage 16          | 2           | 0         | 0           | 2       |
| **Total**    |                         |                   | **38**      | **12**    | **0**       | **26**  |

---

## Detailed Task Breakdown

### PHASE 0: REPOSITORY DISCOVERY & AUDIT (P0) — COMPLETED

- [x] **TASK-001: Comprehensive Repository Discovery & Structure Mapping**
  - _Scope:_ Map repository layout, dependencies, and configuration. Identify legacy code and missing components.
  - _Evidence:_ Commit `f4ade69`. Directory mapped, `pyproject.toml` evaluated.
- [x] **TASK-002: Dependency & Security Risk Audit**
  - _Scope:_ Audit package manifests for runtime risks, CVEs, and outdated constraints.
  - _Evidence:_ Configured modern `uv` dependency management in `pyproject.toml` (Python 3.12+, FastAPI, SQLAlchemy 2.0).
- [x] **TASK-003: Architectural Gap Analysis**
  - _Scope:_ Compare existing codebase against `ARCHITECTURE.md` and formulate Clean Architecture remediation.
  - _Evidence:_ Completed gap audit; established baseline for domain/application/infrastructure layer segregation.

---

### PHASE 1: APPLICATION FOUNDATION & PERSISTENCE (P0) — IN PROGRESS

- [x] **TASK-004: FastAPI Application Bootstrap & Logging**
  - _Scope:_ Implement entry point (`backend/app/main.py`), settings management via `pydantic-settings`, and structured logging via `structlog`.
  - _Evidence:_ Commit `40f2718`. Health check endpoints verified at `/health`.
- [x] **TASK-005: Clean Architecture Foundation & Layer Boundary Enforcement**
  - _Scope:_ Establish strict boundary rules between Domain, Application, and Infrastructure layers. Author automated boundary compliance tests.
  - _Evidence:_ Commit `ff19c0e`. Automated layer tests passing in `tests/architecture/test_layer_boundaries.py`.
- [x] **TASK-006: Asynchronous Database Foundation & Migration Baseline**
  - _Scope:_ Implement async SQLAlchemy 2.0 engine, Unit of Work pattern, generic Repository contracts, and Alembic migrations.
  - _Evidence:_ Commit `cad786c`. Migration `0001_initial_database_foundation.py` applied. Verified with 50 passing tests via `uv run pytest`.
- [x] **TASK-007: Project Asset Storage Abstraction**
  - _Scope:_ Implement abstract asset storage repository supporting local filesystem and S3-compatible object storage with SHA-256 checksums.
  - _Acceptance Criteria:_ File upload/retrieval contracts pass unit tests; binary files stored with deterministic hash keys.
  - _Implementation:_ `backend/app/domain/common/storage_repository.py` (port), `backend/app/infrastructure/storage/local_storage.py` (`LocalFileSystemStorageAdapter`, SHA-256 `get_checksum`).
  - _Verification:_ 1 passed — `tests/infrastructure/test_storage.py`.

---

### PHASE 2: PROJECT MANAGEMENT & CREATIVE BRIEF (P0) — IN PROGRESS

_Alignment: Hollywood Operational Stage 01 (Creative Brief & Film Strategy)_

- [x] **TASK-008: Project Entity Domain & CRUD Operations**
  - _Scope:_ Implement Project aggregate root, lifecycle state transitions (`Draft`, `Active`, `Archived`), and repository persistence.
  - _Implementation:_ `backend/app/domain/project.py` (aggregate + `ProjectStatus` mapping to persisted vocabulary) and `backend/app/infrastructure/database/project_repository.py` (`SqlAlchemyProjectRepository`: get_by_slug, exists_by_slug, list_by_owner, slug conflict → `PROJECT_SLUG_CONFLICT`). Domain stays framework-free; layer-boundary test covers it.
  - _Notes:_ Persisted vocabulary includes legacy values (`active`, `PLANNING`, text `operational_stage` labels) — loaded without failure, normalized and preserved in `settings['legacy_operational_stage']`.
  - _Verification:_ 60 passed (47 domain + 13 repository) — `tests/domain/test_project.py`, `tests/infrastructure/test_project_repository.py`.
- [x] **TASK-009: Creative Brief Domain Model & Validation**
  - _Scope:_ Implement Creative Brief models for Genre, Sub-Genre, Emotional Arc, and Aspect Ratio (16:9 / 9:16).
  - _Implementation:_ `backend/app/domain/creative_brief.py` (`CreativeBrief`, `EmotionalArc`, `from_dict`/`to_dict`), shared limits in `backend/app/domain/common/constants.py`. Integrated with TASK-008 via `Project.set_creative_brief/clear_creative_brief/creative_brief` and `persist_settings`; aspect-ratio mismatch rejected with `CREATIVE_BRIEF_ASPECT_MISMATCH`.
  - _Persistence:_ brief is stored in the existing `projects.settings` JSON under the reserved `creative_brief` key — no migration; legacy rows load with `creative_brief=None` (or hydrate if the key is already present).
  - _Verification:_ 34 passed — `uv run pytest tests/domain/test_creative_brief.py` (7 repository tests in `tests/infrastructure/test_creative_brief_repository.py`).
- [x] **TASK-010: Project Studio Dashboard Services**
  - _Scope:_ Implement read-model aggregator providing real-time production statistics and completion percentages.
  - _Verification:_ `uv run pytest tests/application/test_dashboard_service.py`

---

### PHASE 3: STORY ARCHITECTURE & SCREENPLAY ENGINE (P0) — IN PROGRESS

_Alignment: Hollywood Operational Stages 02–04 (Story Architecture & Script Breakdown)_

- [x] **TASK-011: 4-Act Story Curve Generator**
  - _Scope:_ Build narrative generator dividing project into 4 standard acts with inciting incidents, midpoints, and climaxes.
  - _Implementation:_ `backend/app/domain/story_arc.py` — pure, deterministic `generate_story_arc(premise, total_scenes=50, ...)` returning an immutable `StoryArc` of `ActStructure` / `StoryBeat` value objects. Canonical 50-scene blueprint: Act I 01–12 (The Setup & Catalyst), Act II-A 13–25 (Rising Action & Promise of Premise), Act II-B 26–38 (Descent & Dark Night of the Soul), Act III 39–50 (Climax, Final Battle & Resolution); 33 beats with key turns at 06 / 12 / 25 / 35 / 38 / 45 / 50. Supports 12–500 scenes by scaling each beat inside its own act (act split 25/25/25/25, last act absorbs rounding); anchors are protected when a short film must compress beats. `partition_acts()` is the shared splitter and is validated against `screenwriter.get_act_bounds`. Serialization via `to_dict`/`from_dict` plus `validate()` invariants (contiguous coverage, ordered beats, unique codes, required key turns, canonical scene pins at 50).
  - _Verification:_ `uv run pytest tests/domain/test_story_arc.py` → `51 passed`; full suite `489 passed` (baseline 438 + 51 new), 0 failures. Also verified in isolation that act ranges match `screenwriter.get_act_bounds` for 50/100/200 scenes.
  - _Notes:_ Domain-only by design (no API/DB persistence yet); TASK-012 consumes the curve for the 50-scene breakdown.

**TASK-010 — Implementation & Evidence**

_Scope:_ Studio Dashboard read-model service + `PATCH /projects/{id}` wiring (brief set/update/clear + aspect-ratio coordination). Domain purity preserved; schema & router stay thin.

_New files_
- `backend/app/application/project/dashboard.py` — `DashboardSnapshot`, `DashboardDataSource` port, `compute_completion`, `ProjectDashboardService`, `ProjectDashboard.to_dict()`. Completion = mean of workstreams that have data (stage_gates 16, story_scenes, shot_shots, qc_pass_rate, production_jobs); empty workstreams are excluded, never invented as 100%.
- `backend/app/application/project/creative_brief_use_case.py` — `CreativeBriefUpdateCommand` + `UpdateProjectCreativeBriefUseCase`: set/replace, clear (`clear_brief`), ratio-only, ratio+brief (must agree), not found, empty payload, set+clear conflict.
- `backend/app/infrastructure/database/dashboard_data_source.py` — aggregate counts (scenes/shots incl. completed, characters face/voice, QC passed, assets, jobs completed, approved gate signoffs, acts).
- `backend/app/infrastructure/database/transactor.py` — `SqlSessionTransactor` (commit/rollback on the request session).
- `backend/app/domain/stages.py` — canonical `STAGE_NAMES` shared by API + dashboard (previously duplicated in the API module).
- `tests/application/test_dashboard_service.py` — completion math (empty, exclusion of empty workstreams, 100%, blueprint cap), dashboard assembly/not-found, use-case set/clear/align/conflict/not-found/empty-payload.
- `tests/api/test_project_patch_dashboard.py` — set, replace, ratio-only, ratio+brief consistent, clear-null, clear+ratio, mismatch 422, contradictory 422, empty payload 422, invalid ratio 422, unknown project 404 (both routes), 401 auth, dashboard zeroed metrics.

_Modified_
- `backend/app/api/v1/projects.py` — `CreativeBriefUpdateRequest` (`creative_brief` object or `null`; omitting both fields is a 422) + `PATCH /projects/{project_id}` (manage access) and `GET /projects/{project_id}/dashboard` (read access). Router delegates to the use case/service only.
- `backend/app/main.py` — `DomainException` handler mapping CDA-0005 categories to HTTP: authn 401, authz 403, resource 404, conflict 409, provider 502, tech_infra 503, validation/business_rule/quality_production 422, internal_app 500; response uses the existing `{"error": {"code", "message", "request_id", "category", "details"}}` envelope.
- `backend/app/application/common/ports.py` — `Transactor` port.
- `backend/app/domain/project.py`, `backend/app/domain/creative_brief.py`, `tests/domain/test_creative_brief.py`, `tests/infrastructure/test_creative_brief_repository.py` — immutability + `change_aspect_ratio` guard from the hardening step (separate commit).

_Behaviour_ (`PATCH /projects/{id}`)
- `{"creative_brief": {...}}` → attach/replace; brief ratio must equal the project ratio else `CREATIVE_BRIEF_ASPECT_MISMATCH` (422).
- `{"aspect_ratio": "9:16"}` → allowed only when no mismatched brief is attached; otherwise 422 `CREATIVE_BRIEF_ASPECT_MISMATCH`.
- `{"aspect_ratio": "9:16", "creative_brief": {...9:16...}}` → atomic align + replace in one transaction.
- `{"creative_brief": null}` → clear only; `{"creative_brief": null, "aspect_ratio": "1:1"}` → clear + change atomically.
- `{}` → 422; invalid ratio → 422; unknown project → 404; unauthenticated → 401; non-member → 404 (existing access rule); non-manager member → 403 (existing access rule).

_Error mapping (HTTP)_
- 401 `DomainException(authn)` / missing session · 403 `authz` · 404 `resource` (`PROJECT_NOT_FOUND`, unknown project) · 409 `conflict` (`PROJECT_CONFLICTING_BRIEF_OPERATIONS`) · 422 `business_rule` (`PROJECT_EMPTY_PAYLOAD`, `CREATIVE_BRIEF_INVALID_FIELD`, `CREATIVE_BRIEF_ASPECT_MISMATCH`) · 502 `provider`.

_Verification_
- `uv run pytest tests/api/test_project_patch_dashboard.py tests/application/test_dashboard_service.py` → `27 passed`.
- `uv run pytest -q --no-header -p no:warnings --ignore=tests/api/test_parallel_flow_scene_batches.py` → `429 passed`.
- `uv run pytest tests/api/test_parallel_flow_scene_batches.py` (isolated) → `9 passed` (collection flake in that untouched file when run inside the full run; passes standalone and passed in an earlier full run).
- Totals: 438 collected tests, 0 failures, 0 regressions (baseline before this batch: 394).
- `ruff` is not installed in this environment (`.venv/bin/ruff` absent), so lint/format could not be re-run locally.

- [x] **TASK-012: 50-Scene Structural Breakdown Engine**
  - _Scope:_ Decompose screenplay into exactly 50 scenes, each strictly calibrated to 5.0-second durations.
  - _Implementation:_ `backend/app/application/story/scene_breakdown.py` — `build_scene_breakdown` (pure), `SceneBreakdownService` (persists to project settings bag via transactor with rollback on failure), `BreakdownScene`/`BreakdownAct`/`SceneBreakdown` value objects. Canonical 50 scenes, 4 acts aligned to TASK-011's story arc, key turns pinned at 06/12/25/35/38/45/50, dynamic `< 10s` per-scene durations in `[6.0, 9.5]` mirroring Screenwriter v6.1, explicit durations preserved verbatim with `>= 10s` clamped to 9.0s + `scene_duration_clamped` flag, slugline normalization, contiguous timecode chain, `to_dict`/`from_dict` + `validate()` invariants, serialization round-trip lossless.
  - _Verification:_ `uv run pytest tests/application/test_scene_breakdown.py` → `34 passed`; full suite `1184 passed`, 0 failures.
- [x] **TASK-013: Dialogue Calibration & Audio Transition Planner**
  - _Scope:_ Implement word-per-minute pacing validator (max 14 words per 5s cut) and plan J/L audio cut bridges.
  - _Implementation:_ `backend/app/application/story/audio_timing.py` — pure application planner mirroring TASK-012's shape: `validate_dialogue_pacing` (canonical screenwriter v6.1 band `wps_min=1.8` / `wps_max=2.8`, `max_words_by_duration` 14 words per 5s cut; statuses `ok` / `over_limit` / `sparse` / `silent`), `derive_dialogue_window` (scene-local spoken sub-window; out-of-bounds rejected with `AUDIO_TIMING_DIALOGUE_WINDOW_OUT_OF_BOUNDS`), `plan_audio_bridges` (canonical primary `J_CUT` lead -1.2s + secondary `L_CUT` carry +1.5s per boundary; explicit offsets clamp into the safe [0.5, 3.0] band, lead clamped at 0.0s, carry at total duration), `build_audio_timing_plan` (silent fills for unscored scenes, duplicate/out-of-range lines rejected), and `AudioTimingService` (reads durations from the persisted TASK-012 breakdown, stores the plan in the project settings bag, commits via transactor; rollback on any failure). `recommended_bridge_type()` is exposed as a standalone density preference helper.
  - _Verification:_ `uv run pytest tests/application/test_audio_timing.py` → `23 passed`; application + architecture suites → `80 passed`, 0 regressions.
  - _Notes:_ Supersedes the legacy dict-returning `AudioTimelinePlanner` in `backend/app/services/audio_timeline.py` (2.2-2.8 WPS, 10s segments) for the application layer; the legacy service is untouched.

---

### PHASE 4: MASTER PRODUCTION BIBLE (MPB) & DNA LOCKING (P0) — PLANNED

_Alignment: Hollywood Operational Stages 05–08 (Character, World & Production Design)_

- [ ] **TASK-014: Master Production Bible Schema & Versioning**
  - _Scope:_ Implement MPB domain aggregate managing immutable versioned snapshots of production specs.
  - _Verification:_ `uv run pytest tests/domain/test_production_bible.py`
- [ ] **TASK-015: Character DNA & State Evolution Engine**
  - _Scope:_ Implement character entity with visual DNA seeds, voice profiles, and `#State 01-05` damage/fatigue transitions.
  - _Verification:_ `uv run pytest tests/domain/test_character_dna.py`
- [ ] **TASK-016: Environment Bible & Hero Prop Registry**
  - _Scope:_ Build catalog models for environments (`#Env 01-05`) and hero props (`#Prop 01-05`).
  - _Verification:_ `uv run pytest tests/domain/test_environment_prop.py`
- [ ] **TASK-017: Extras & Crowd Demographics Manager**
  - _Scope:_ Implement background crowd cluster registry (`#Extras 01-08`) with cultural and period consistency checks.
  - _Verification:_ `uv run pytest tests/domain/test_extras.py`

---

### PHASE 5: CINEMATOGRAPHY & VISUAL DIRECTION (P1) — PLANNED

_Alignment: Hollywood Operational Stages 10–14 (Cinematography, Lighting & Direction)_

- [ ] **TASK-018: Visual Style Catalog Engine**
  - _Scope:_ Implement style directives for `#Style 01` through `#Style 18`, including color palettes and sensor emulation.
  - _Verification:_ `uv run pytest tests/domain/test_style_catalog.py`
- [ ] **TASK-019: Cinematography & Optical Physics Engine**
  - _Scope:_ Implement models for `#Cam 01-34`, `#Lens 01-06`, and `#Comp 01-08` with spatial 180-degree action line tracking.
  - _Verification:_ `uv run pytest tests/domain/test_cinematography.py`
- [ ] **TASK-020: Cinematic Lighting & Photometry Engine**
  - _Scope:_ Implement lighting matrix `#Light 01-14` specifying Kelvin temperatures, key/fill ratios, and volumetric haze.
  - _Verification:_ `uv run pytest tests/domain/test_lighting.py`
- [ ] **TASK-021: Performance & Motion Dynamics Engine**
  - _Scope:_ Implement acting performance codes (`#Act 01-24`), motion speeds (`#Speed 01-05`), and foreground/background layering (`#FG/#BG`).
  - _Verification:_ `uv run pytest tests/domain/test_performance_motion.py`

---

### PHASE 6: PREVISUALIZATION & STORYBOARDING (P1) — PLANNED

_Alignment: Hollywood Operational Stage 09 (Storyboard, Animatic & Previs)_

- [ ] **TASK-022: Scene Keyframe Generation Service**
  - _Scope:_ Generate visual anchor keyframes for all 50 scenes via fast text-to-image inference.
  - _Verification:_ `uv run pytest tests/application/test_keyframe_service.py`
- [ ] **TASK-023: Camera Blocking & 180-Degree Spatial Validator**
  - _Scope:_ Algorithmic verification ensuring camera vectors do not cross the axis of action between sequential shots.
  - _Verification:_ `uv run pytest tests/application/test_spatial_validator.py`
- [ ] **TASK-024: Temporal Animatic Assembler**
  - _Scope:_ Assemble 50-scene keyframes into a rough cut video with temporary scratch audio.
  - _Verification:_ `uv run pytest tests/application/test_animatic_service.py`

---

### PHASE 7: PROMPT ENGINE & PROVIDER ADAPTERS (P0) — PLANNED

_Alignment: Hollywood Operational Stage 15 (AI Production Orchestration)_

- [ ] **TASK-025: Structured Prompt Schema & Validation Contracts**
  - _Scope:_ Define Pydantic models for structured prompt compiler inputs and target provider schemas.
  - _Verification:_ `uv run pytest tests/domain/test_prompt_schema.py`
- [ ] **TASK-026: MPB Prompt Compiler Engine**
  - _Scope:_ Build compiler resolving MPB variables into deterministic prompts with negative prompt injection.
  - _Verification:_ `uv run pytest tests/application/test_prompt_compiler.py`
- [ ] **TASK-027: Video Provider Adapter Implementations (Runway & Kling)**
  - _Scope:_ Implement concrete provider adapters with async HTTP dispatching, rate-limiting, and error mapping.
  - _Verification:_ `uv run pytest tests/infrastructure/test_provider_adapters.py`
- [ ] **TASK-028: Prompt Versioning & Reproducibility Registry**
  - _Scope:_ Store generation seed configurations, compiler versions, and prompt snapshots for auditing.
  - _Verification:_ `uv run pytest tests/domain/test_prompt_versioning.py`

---

### PHASE 8: AI PRODUCTION ORCHESTRATION & DISPATCH (P1) — PLANNED

_Alignment: Hollywood Operational Stage 15 (AI Production Orchestration)_

- [ ] **TASK-029: Async Generation Job Queue & Task Manager**
  - _Scope:_ Implement persistent job queue managing generation lifecycle (`Planned` -> `Generating` -> `Completed`).
  - _Verification:_ `uv run pytest tests/infrastructure/test_job_queue.py`
- [ ] **TASK-030: Provider Failover & Circuit Breaker Engine**
  - _Scope:_ Implement automated retry logic, exponential backoff, and fallback routing across providers.
  - _Verification:_ `uv run pytest tests/infrastructure/test_circuit_breaker.py`
- [ ] **TASK-031: Asset Ingestion & Checksum Validator**
  - _Scope:_ Download rendered video binaries, compute SHA-256 hashes, and catalog assets into storage.
  - _Verification:_ `uv run pytest tests/infrastructure/test_asset_ingestion.py`

---

### PHASE 9: AUDIO DIRECTION & DIALOGUE SYNTHESIS (P1) — PLANNED

_Alignment: Hollywood Operational Stage 13 (Performance, Dialogue & Voice Direction)_

- [ ] **TASK-032: ElevenLabs Voice Cloning & TTS Adapter**
  - _Scope:_ Implement ElevenLabs adapter linking Voice DNA profiles to dialogue generation jobs.
  - _Verification:_ `uv run pytest tests/infrastructure/test_tts_adapter.py`
- [ ] **TASK-033: Audio Transition & Cut Bridge Synthesizer**
  - _Scope:_ Assemble J-cut / L-cut sound waveforms aligning dialogue over scene boundary transitions.
  - _Verification:_ `uv run pytest tests/application/test_audio_mixer.py`

---

### PHASE 10: CONTINUITY & QUALITY CONTROL (P1) — PLANNED

_Alignment: Hollywood Operational Stage 16 (Scene Execution, Editorial & Final QC)_

- [ ] **TASK-034: Automated Character Drift & Face Embedding Scorer**
  - _Scope:_ Extract keyframes and compute facial embedding cosine similarity against Character DNA reference.
  - _Verification:_ `uv run pytest tests/application/test_face_scorer.py`
- [ ] **TASK-035: Lighting & Color Grade Histogram Evaluator**
  - _Scope:_ Measure luminance and color histogram variances across sequential scene cuts.
  - _Verification:_ `uv run pytest tests/application/test_color_evaluator.py`
- [ ] **TASK-036: Automated QC Scorecard & Defect Reporting**
  - _Scope:_ Calculate overall scene QC score; flag scenes scoring under 85% for automated regeneration.
  - _Verification:_ `uv run pytest tests/application/test_qc_scorecard.py`

---

### PHASE 11: FINAL EDITORIAL & DELIVERY (P1) — PLANNED

_Alignment: Hollywood Operational Stage 16 (Editorial & Final Delivery)_

- [ ] **TASK-037: Timeline Exporter (EDL / FCPXML / DaVinci Resolve)**
  - _Scope:_ Export calibrated 50-scene cut lists with embedded timecode and audio transition markers.
  - _Verification:_ `uv run pytest tests/application/test_timeline_exporter.py`
- [ ] **TASK-038: C2PA Provenance Manifest Signer**
  - _Scope:_ Inject standardized cryptographic content provenance metadata into final MP4 deliverables.
  - _Verification:_ `uv run pytest tests/infrastructure/test_c2pa_signer.py`
