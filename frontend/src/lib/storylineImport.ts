/**
 * Canonical storyline JSON (movieai_blue_screen_storyline v1.0) import
 * helpers: envelope normalization, legacy field derivation, and the
 * Import Preview pre-validation mirror.
 *
 * Single source of truth: backend/app/domain/storyline_template.py
 * (CANONICAL_STORYLINE_JSON_SCHEMA, normalize_storyline_payload,
 * validate_storyline). This module mirrors those rules exactly so a
 * file produced by Export JSON or by the Storyline JSON Template
 * download previews — and imports — identically on both sides.
 * Pure (no React/DOM imports) so it is unit-testable with `node --test`.
 */

export const STORYLINE_TEMPLATE_VERSION = "1.0";
export const STORYLINE_KIND = "movieai_blue_screen_storyline";

export const VERBAL_ALLOWED = "VERBAL_ALLOWED";
export const NON_VERBAL_ONLY = "NON_VERBAL_ONLY";
export type DialogueMode = typeof VERBAL_ALLOWED | typeof NON_VERBAL_ONLY;
export const DIALOGUE_MODES: readonly DialogueMode[] = [
  VERBAL_ALLOWED,
  NON_VERBAL_ONLY,
];

/** Characters locked to NON_VERBAL_ONLY whenever present on the roster. */
export const STRICT_NON_VERBAL_LOCK_NAMES = [
  "Mother",
  "Ignis",
  "Umbra",
  "Cinder",
] as const;

/** Scene-list candidate paths, in priority order (mirrors the backend). */
export const SCENE_CANDIDATE_PATHS = [
  "scenes",
  "data.storyline.scenes",
  "data.scenes",
  "storyline.scenes",
  "result.scenes",
  "output.scenes",
  "project.scenes",
  "data.project.scenes",
  "acts[].scenes",
  "data.acts[].scenes",
  "storyline.acts[].scenes",
] as const;

/**
 * Optional per-scene director keys carried verbatim through
 * normalization, preview, and import (mirrors the backend
 * PRESERVED_SCENE_EXTRA_KEYS allowlist). Arbitrary untyped keys such
 * as a generic `custom_key` stay out of the allowlist on purpose.
 */
export const PRESERVED_SCENE_EXTRA_KEYS = [
  "director_sync",
  "recommended_character_state",
  "backdrop_policy",
  "pacing_weight",
  "estimated_duration_sec",
  "spatial_anchor",
  "exposition_budget",
  "director_note",
  "camera_blocking",
  "mood",
  "tags",
] as const;

export interface CanonicalScene {
  scene_number: number;
  act: number;
  title: string;
  location: string;
  time_of_day: string;
  characters_present: string[];
  beat_goal: string;
  conflict: string;
  plot_summary: string;
  transition_out: string;
  // Optional per-scene director extras, preserved verbatim when present.
  director_sync?: Record<string, unknown>;
  recommended_character_state?: string;
  backdrop_policy?: string;
  pacing_weight?: number;
  estimated_duration_sec?: number;
  spatial_anchor?: string;
  exposition_budget?: string;
  director_note?: string;
  camera_blocking?: string;
  mood?: string;
  tags?: string[];
  [key: string]: unknown;
}

export interface CanonicalCharacter {
  name: string;
  role?: string;
  dialogue_mode: DialogueMode;
  narrative_summary?: string;
  base_visual_prompt?: string;
  voice_dna_profile?: string;
  states?: unknown[];
  [key: string]: unknown;
}

export interface CanonicalStoryline {
  template_version: typeof STORYLINE_TEMPLATE_VERSION;
  kind: typeof STORYLINE_KIND;
  total_scenes?: number;
  project: {
    id: string;
    title: string;
    premise?: string;
    total_scenes: number;
    structure_type: string;
    character_roster?: string[];
    act_bounds?: Array<{
      act_number: number;
      start_scene: number;
      end_scene: number;
    }>;
    [key: string]: unknown;
  };
  master_blueprint?: Record<string, unknown>;
  characters: CanonicalCharacter[];
  plant_and_payoff_map?: Array<{
    plant: string;
    payoff: string;
    payoff_scene: number;
  }>;
  director_sync?: Record<string, unknown> | unknown[];
  anti_loop_markers?: unknown[];
  strict_non_verbal_lock?:
    | {
        enabled: boolean;
        characters: string[];
        dialogue_mode: typeof NON_VERBAL_ONLY;
      }
    | string[];
  render_pipeline_policy?: Record<string, unknown>;
  scenes: CanonicalScene[];
  [key: string]: unknown;
}

export interface StorylinePreview {
  sceneCount: number;
  errors: string[];
  warnings: string[];
  matchedCharacters: string[];
  unknownCharacters: string[];
  unknownCharacterScenes: Record<string, number[]>;
  rosterKnown: boolean;
  inspectedPaths: string[];
  unwrappedFrom: string | null;
  /** Diagnostics so a 0-scene preview always shows WHY extraction failed. */
  detectedKeys: string[];
  envelopePath: string | null;
  rawSceneType: string;
  missingSceneNumbers: number[];
  duplicateSceneNumbers: number[];
  outOfRangeSceneNumbers: number[];
}

export interface StorylineNormalizeResult {
  storyline: Record<string, unknown> | null;
  warnings: string[];
  inspectedPaths: string[];
  unwrappedFrom: string | null;
  sceneCount: number;
  detectedKeys: string[];
  envelopePath: string | null;
  rawSceneType: string;
}

export type ParseStorylineResult =
  | { ok: true; storyline: unknown }
  | { ok: false; error: string };

export function dialogueModeForName(
  name: unknown,
  explicit?: unknown
): DialogueMode {
  if (
    typeof explicit === "string" &&
    (DIALOGUE_MODES as readonly string[]).includes(explicit.trim().toUpperCase())
  ) {
    return explicit.trim().toUpperCase() as DialogueMode;
  }
  const clean = String(name ?? "").trim().toLowerCase();
  if (
    STRICT_NON_VERBAL_LOCK_NAMES.some((n) => n.toLowerCase() === clean)
  ) {
    return NON_VERBAL_ONLY;
  }
  return VERBAL_ALLOWED;
}

const LOCK_BY_LOWER = new Map<string, string>(
  STRICT_NON_VERBAL_LOCK_NAMES.map((n) => [n.toLowerCase(), n])
);

/** Canonical spelling for a strict-lock name, or null if not locked. */
export function canonicalLockSpelling(name: unknown): string | null {
  if (typeof name !== "string") return null;
  return LOCK_BY_LOWER.get(name.trim().toLowerCase()) ?? null;
}

/**
 * Resolve a character name to its canonical spelling (mirrors the
 * backend canonical_character_spelling). Strict-lock names always
 * resolve to the canonical lock spelling — a lowercase `ignis` entry
 * or roster row is casing drift — other names resolve to the roster
 * spelling on a case-insensitive match, else pass through verbatim.
 * Callers that rewrite a name record the verbatim original in a
 * warning, keeping the audit trail intact.
 */
export function canonicalCharacterSpelling(
  name: unknown,
  rosterNames?: readonly unknown[]
): string {
  const clean = String(name ?? "").trim();
  if (!clean) return clean;
  const lock = LOCK_BY_LOWER.get(clean.toLowerCase());
  if (lock) return lock;
  for (const rosterName of rosterNames ?? []) {
    const candidate = String(rosterName ?? "").trim();
    if (candidate && candidate.toLowerCase() === clean.toLowerCase()) {
      return candidate;
    }
  }
  return clean;
}

export function strictNonVerbalLockForRoster(rosterNames: unknown[]): {
  enabled: boolean;
  characters: string[];
  dialogue_mode: typeof NON_VERBAL_ONLY;
} {
  const roster = (rosterNames || [])
    .map((n) => String(n ?? "").trim())
    .filter(Boolean);
  const locked: string[] = [];
  for (const name of roster) {
    const lock = LOCK_BY_LOWER.get(name.toLowerCase());
    if (lock && !locked.includes(lock)) locked.push(lock);
  }
  return {
    enabled: locked.length > 0,
    characters: locked,
    dialogue_mode: NON_VERBAL_ONLY,
  };
}

function isRecord(value: unknown): value is Record<string, unknown> {
  return Boolean(value) && typeof value === "object" && !Array.isArray(value);
}

function firstPresentText(
  scene: Record<string, unknown>,
  ...keys: string[]
): string {
  for (const key of keys) {
    const value = scene[key];
    if (typeof value === "string" && value.trim()) return value.trim();
  }
  return "";
}

/**
 * Fill missing canonical scene fields from legacy export fields
 * (slugline, narrative_goal, dialogue, speaking_character,
 * transition_type, act_number). Only from real legacy sources — never
 * synthetic placeholders — so genuinely empty required fields still
 * fail preview/server validation instead of being masked.
 */
export function deriveCanonicalSceneFields(
  scene: unknown
): { scene: unknown; derived: boolean } {
  if (!isRecord(scene)) return { scene, derived: false };
  const out: Record<string, unknown> = { ...scene };
  let derived = false;
  const fill = (field: string, value: unknown) => {
    const current = out[field];
    if (typeof current === "string" && current.trim()) return;
    if (current !== undefined && current !== null && current !== "" && field !== "characters_present") {
      return;
    }
    if (value !== undefined && value !== null && value !== "" && !(Array.isArray(value) && value.length === 0)) {
      out[field] = value;
      derived = true;
    }
  };
  fill("act", out.act_number);
  fill("beat_goal", firstPresentText(out, "narrative_goal", "dramatic_objective", "goal"));
  fill(
    "plot_summary",
    firstPresentText(out, "summary", "information_revealed", "dialogue", "narrative_goal", "slugline")
  );
  fill("title", firstPresentText(out, "slugline"));
  fill("location", firstPresentText(out, "slugline"));
  fill("time_of_day", firstPresentText(out, "time"));
  const transition = firstPresentText(
    out,
    "transition_to_next_scene",
    "transition",
    "transition_type"
  );
  fill("transition_out", transition === "NONE" ? "" : transition);
  if (!Array.isArray(out.characters_present) || out.characters_present.length === 0) {
    const present = Array.isArray(out.characters) ? out.characters : null;
    const speaker = firstPresentText(out, "speaking_character");
    if (present) {
      fill(
        "characters_present",
        present.filter(
          (e): e is string => typeof e === "string" && Boolean(e.trim())
        ).map((e) => e.trim())
      );
    } else if (speaker) {
      fill("characters_present", [speaker]);
    }
  }
  return { scene: out, derived };
}

function flattenActScenes(container: unknown): unknown[] {
  if (!isRecord(container) || !Array.isArray(container.acts)) return [];
  const flattened: unknown[] = [];
  for (const act of container.acts) {
    if (isRecord(act) && Array.isArray(act.scenes)) {
      flattened.push(...act.scenes);
    }
  }
  return flattened;
}

function mergeChain(chain: Array<Record<string, unknown>>): Record<string, unknown> {
  const merged: Record<string, unknown> = {};
  for (let i = chain.length - 1; i >= 0; i -= 1) {
    for (const [key, value] of Object.entries(chain[i])) {
      if (["data", "storyline", "result", "output", "scenes"].includes(key)) continue;
      if (!(key in merged)) merged[key] = value;
    }
  }
  return merged;
}

/**
 * Deterministically unwrap known envelopes to canonical root scenes.
 * First non-empty candidate list wins (SCENE_CANDIDATE_PATHS order);
 * every inspected path is recorded for structured diagnostics.
 */
function rawSceneTypeOf(raw: unknown): string {
  if (!isRecord(raw)) return raw === null ? "null" : typeof raw;
  if (raw.scenes === undefined) return "missing";
  if (Array.isArray(raw.scenes)) return `array(${raw.scenes.length})`;
  return typeof raw.scenes;
}

export function normalizeStorylinePayload(raw: unknown): StorylineNormalizeResult {
  const warnings: string[] = [];
  const detectedKeys = isRecord(raw) ? Object.keys(raw).slice(0, 20) : [];
  const rawSceneType = rawSceneTypeOf(raw);
  if (!isRecord(raw)) {
    return {
      storyline: null,
      warnings,
      inspectedPaths: ["$"],
      unwrappedFrom: null,
      sceneCount: 0,
      detectedKeys,
      envelopePath: null,
      rawSceneType,
    };
  }
  const candidates: Array<{
    path: string;
    scenes: unknown;
    chain: Array<Record<string, unknown>>;
  }> = [];
  const add = (
    path: string,
    scenes: unknown,
    chain: Array<Record<string, unknown>>
  ) => candidates.push({ path, scenes, chain });

  const storylineBlock = isRecord(raw.storyline) ? raw.storyline : null;
  const dataBlock = isRecord(raw.data) ? raw.data : null;
  const dataStoryline =
    dataBlock && isRecord(dataBlock.storyline) ? dataBlock.storyline : null;
  const projectBlock = isRecord(raw.project) ? raw.project : null;
  const dataProject =
    dataBlock && isRecord(dataBlock.project) ? dataBlock.project : null;

  add("scenes", raw.scenes, [raw]);
  if (dataBlock && dataStoryline) {
    add("data.storyline.scenes", dataStoryline.scenes, [raw, dataBlock, dataStoryline]);
  }
  if (dataBlock) add("data.scenes", dataBlock.scenes, [raw, dataBlock]);
  if (storylineBlock) add("storyline.scenes", storylineBlock.scenes, [raw, storylineBlock]);
  for (const wrapper of ["result", "output"] as const) {
    const block = isRecord(raw[wrapper]) ? (raw[wrapper] as Record<string, unknown>) : null;
    if (block) add(`${wrapper}.scenes`, block.scenes, [raw, block]);
  }
  if (projectBlock) add("project.scenes", projectBlock.scenes, [raw, { project: projectBlock }]);
  if (dataBlock && dataProject) {
    add("data.project.scenes", dataProject.scenes, [raw, dataBlock, { project: dataProject }]);
  }
  add("acts[].scenes", flattenActScenes(raw), [raw]);
  if (dataBlock) add("data.acts[].scenes", flattenActScenes(dataBlock), [raw, dataBlock]);
  if (storylineBlock) {
    add("storyline.acts[].scenes", flattenActScenes(storylineBlock), [raw, storylineBlock]);
  }

  const inspectedPaths: string[] = [];
  for (const candidate of candidates) {
    inspectedPaths.push(candidate.path);
    if (Array.isArray(candidate.scenes) && candidate.scenes.length > 0) {
      const merged = mergeChain(candidate.chain);
      let derivedAny = false;
      merged.scenes = candidate.scenes.map((scene) => {
        const result = deriveCanonicalSceneFields(scene);
        derivedAny = derivedAny || result.derived;
        return result.scene;
      });
      if (candidate.path !== "scenes") {
        warnings.push(
          `Unwrapped storyline from legacy envelope '${candidate.path}': scenes found at ${candidate.path} ` +
            `(scene_count=${candidate.scenes.length}). Re-export will emit canonical root 'scenes'.`
        );
      }
      if (derivedAny) {
        warnings.push(
          "Derived canonical scene fields (beat_goal/plot_summary/title/location/" +
            "characters_present/transition_out) from legacy export field aliases " +
            "(narrative_goal/slugline/dialogue/speaking_character/transition_type) " +
            "where they were missing."
        );
      }
      return {
        storyline: merged,
        warnings,
        inspectedPaths,
        unwrappedFrom: candidate.path,
        sceneCount: candidate.scenes.length,
        detectedKeys,
        envelopePath: candidate.path,
        rawSceneType,
      };
    }
  }
  for (const path of SCENE_CANDIDATE_PATHS) {
    if (!inspectedPaths.includes(path)) inspectedPaths.push(path);
  }
  return {
    storyline: { ...raw },
    warnings,
    inspectedPaths,
    unwrappedFrom: null,
    sceneCount: 0,
    detectedKeys,
    envelopePath: null,
    rawSceneType,
  };
}

const REQUIRED_SCENE_FIELDS = ["title", "location", "beat_goal", "plot_summary"] as const;

/**
 * Client-side pre-validation preview (mirrors the backend rules in
 * storyline_template.validate_storyline): envelope unwrapping, legacy
 * field derivation, integer scene_number values, contiguous 1..N,
 * required scene text fields, and characters_present against the
 * project roster when known. Unknown roster names are WARNINGS (the
 * names are preserved; the user may auto-sync the roster on import).
 * Pure — unit-testable without the DOM.
 */
export function previewStoryline(
  storyline: unknown,
  rosterNames?: string[]
): StorylinePreview {
  const errors: string[] = [];
  const warnings: string[] = [];
  const roster = (rosterNames || []).filter((n) => n && n.trim());
  const rosterKnown = roster.length > 0;
  const rosterCanonical = new Set(
    roster.map((n) => canonicalCharacterSpelling(n, roster))
  );

  const empty = (
    inspectedPaths: string[],
    unwrappedFrom: string | null,
    diagnostics?: Pick<StorylinePreview, "detectedKeys" | "envelopePath" | "rawSceneType">
  ): StorylinePreview => ({
    sceneCount: 0,
    errors,
    warnings,
    matchedCharacters: [],
    unknownCharacters: [],
    unknownCharacterScenes: {},
    rosterKnown,
    inspectedPaths,
    unwrappedFrom,
    detectedKeys: diagnostics?.detectedKeys ?? [],
    envelopePath: diagnostics?.envelopePath ?? unwrappedFrom,
    rawSceneType: diagnostics?.rawSceneType ?? rawSceneTypeOf(storyline),
    missingSceneNumbers: [],
    duplicateSceneNumbers: [],
    outOfRangeSceneNumbers: [],
  });

  if (!storyline || typeof storyline !== "object" || Array.isArray(storyline)) {
    errors.push(
      "Storyline JSON must be an object with a \"scenes\" array (inspected_paths=['$'], scene_count=0)."
    );
    return empty(["$"], null);
  }

  const normalized = normalizeStorylinePayload(storyline);
  warnings.push(...normalized.warnings);
  const scenes = normalized.storyline?.scenes;
  if (!Array.isArray(scenes) || scenes.length === 0) {
    errors.push(
      "No scenes found: scenes must be a non-empty array at one of " +
        `${SCENE_CANDIDATE_PATHS.join(", ")} ` +
        `(scene_count=0, inspected_paths=${JSON.stringify(normalized.inspectedPaths)}). ` +
        "Upload the canonical storyline/template JSON or an Export JSON package."
    );
    return empty(normalized.inspectedPaths, normalized.unwrappedFrom, normalized);
  }

  // Declared-total parity with the backend validator (root total wins
  // over project.total_scenes; mismatch is a hard error on both sides).
  const normalizedStoryline = normalized.storyline as Record<string, unknown>;
  const projectBlock = isRecord(normalizedStoryline.project)
    ? normalizedStoryline.project
    : null;
  let declaredRaw: unknown;
  let declaredPresent = false;
  for (const container of [normalizedStoryline, projectBlock]) {
    if (container && "total_scenes" in container) {
      declaredRaw = container.total_scenes;
      declaredPresent = true;
      break;
    }
  }
  if (declaredPresent) {
    const declared =
      typeof declaredRaw === "number" && Number.isInteger(declaredRaw)
        ? declaredRaw
        : typeof declaredRaw === "string" && /^-?\d+$/.test(declaredRaw.trim())
          ? Number.parseInt(declaredRaw.trim(), 10)
          : null;
    if (declared === null) {
      errors.push(
        `declared total_scenes must be an integer (got ${JSON.stringify(declaredRaw)}).`
      );
    } else if (declared !== scenes.length) {
      errors.push(
        `declared total_scenes (${declared}) does not equal scenes length (${scenes.length}).`
      );
    }
  }

  const numbers: number[] = [];
  const present = new Set<string>();
  const unknownScenes = new Map<string, Set<number>>();

  scenes.forEach((rawScene, idx) => {
    if (!rawScene || typeof rawScene !== "object" || Array.isArray(rawScene)) {
      errors.push(`scene at position ${idx + 1}: must be an object.`);
      return;
    }
    const scene = rawScene as Record<string, unknown>;
    const n = scene.scene_number;
    const label =
      typeof n === "number" && Number.isInteger(n)
        ? `scene ${n}`
        : `scene at position ${idx + 1}`;
    if (typeof n !== "number" || !Number.isInteger(n)) {
      errors.push(`scene at position ${idx + 1}: scene_number must be an integer.`);
    } else {
      numbers.push(n);
    }
    for (const field of REQUIRED_SCENE_FIELDS) {
      const value = scene[field];
      if (typeof value !== "string" || !value.trim()) {
        errors.push(`${label}: field '${field}' must be a non-empty string.`);
      }
    }
    const chars = scene.characters_present;
    if (chars !== undefined && !Array.isArray(chars)) {
      errors.push(`${label}: 'characters_present' must be a list of character names.`);
    } else if (Array.isArray(chars)) {
      for (const entry of chars) {
        if (typeof entry !== "string" || !entry.trim()) {
          errors.push(`${label}: 'characters_present' entries must be non-empty strings.`);
          continue;
        }
        const name = entry.trim();
        const canonical = canonicalCharacterSpelling(name, roster);
        if (canonical !== name) {
          warnings.push(
            canonicalLockSpelling(name)
              ? `${label}: character '${name}' normalized to canonical lock spelling '${canonical}'.`
              : `${label}: character '${name}' normalized to roster spelling '${canonical}'.`
          );
        }
        if (!rosterKnown) {
          present.add(canonical);
        } else if (rosterCanonical.has(canonical)) {
          present.add(canonical);
        } else {
          const sceneNumber =
            typeof n === "number" && Number.isInteger(n) ? n : idx + 1;
          if (!unknownScenes.has(canonical)) unknownScenes.set(canonical, new Set());
          unknownScenes.get(canonical)?.add(sceneNumber);
        }
      }
    }
  });

  const total = scenes.length;
  const duplicates = [...new Set(numbers.filter((n, i) => numbers.indexOf(n) !== i))].sort(
    (a, b) => a - b
  );
  if (duplicates.length > 0) {
    errors.push(`duplicate scene_number(s): ${duplicates.join(", ")}.`);
  }
  const numberSet = new Set(numbers);
  const missing = Array.from({ length: total }, (_, i) => i + 1).filter(
    (n) => !numberSet.has(n)
  );
  if (missing.length > 0) {
    errors.push(
      `missing scene_number(s) ${missing.join(", ")}: scenes must be contiguous 1..${total} with no gaps.`
    );
  }
  const outOfRange = [...new Set(numbers.filter((n) => n < 1 || n > total))].sort(
    (a, b) => a - b
  );
  if (outOfRange.length > 0) {
    errors.push(`scene_number(s) out of range 1..${total}: ${outOfRange.join(", ")}.`);
  }

  const unknownCharacters = [...unknownScenes.keys()].sort();
  const unknownCharacterScenes: Record<string, number[]> = {};
  for (const name of unknownCharacters) {
    unknownCharacterScenes[name] = [...(unknownScenes.get(name) ?? [])].sort((a, b) => a - b);
  }
  if (!rosterKnown) {
    warnings.push(
      "Character roster unknown — matched/unknown preview is unavailable; the server will validate names on import."
    );
  } else if (unknownCharacters.length > 0) {
    const details = unknownCharacters
      .map((name) => `${name} (scenes [${unknownCharacterScenes[name].join(", ")}])`)
      .join("; ");
    warnings.push(
      `Unknown character(s) in characters_present (not in project roster): ${details}. ` +
        "Preserved verbatim on import — enable auto-sync roster to add them to the project cast, or fix the names in those scenes."
    );
  }

  return {
    sceneCount: scenes.length,
    errors,
    warnings,
    matchedCharacters: [...present].sort(),
    unknownCharacters,
    unknownCharacterScenes,
    rosterKnown,
    inspectedPaths: normalized.inspectedPaths,
    unwrappedFrom: normalized.unwrappedFrom,
    detectedKeys: normalized.detectedKeys,
    envelopePath: normalized.envelopePath,
    rawSceneType: normalized.rawSceneType,
    missingSceneNumbers: missing,
    duplicateSceneNumbers: duplicates,
    outOfRangeSceneNumbers: outOfRange,
  };
}

export type StorylinePreviewBannerTone = "pass" | "warning" | "error" | "idle";

export interface StorylinePreviewBanner {
  tone: StorylinePreviewBannerTone;
  text: string;
}

/**
 * Unambiguous Import Preview banner state derived from a preview:
 * scene-number failures are errors naming the exact missing /
 * duplicate / out-of-range numbers; other errors block import;
 * warnings-only previews pass scene numbering but flag warnings;
 * a clean preview is an explicit pass. Pure — unit-testable.
 */
export function storylinePreviewBanner(
  preview: StorylinePreview
): StorylinePreviewBanner {
  const total = preview.sceneCount;
  if (total === 0) {
    return { tone: "idle", text: "No scenes detected." };
  }
  const issues: string[] = [];
  if (preview.missingSceneNumbers.length > 0) {
    issues.push(`missing ${preview.missingSceneNumbers.join(", ")}`);
  }
  if (preview.duplicateSceneNumbers.length > 0) {
    issues.push(`duplicate ${preview.duplicateSceneNumbers.join(", ")}`);
  }
  if (preview.outOfRangeSceneNumbers.length > 0) {
    issues.push(`out of range ${preview.outOfRangeSceneNumbers.join(", ")}`);
  }
  if (preview.errors.length > 0) {
    return issues.length > 0
      ? {
          tone: "error",
          text:
            `Scene numbers must be contiguous 1..${total} with no gaps or duplicates ` +
            `(${issues.join("; ")}). Fix the errors below before importing.`,
        }
      : {
          tone: "error",
          text: "Validation failed — fix the errors below before importing.",
        };
  }
  if (preview.warnings.length > 0) {
    return {
      tone: "warning",
      text:
        `Scene numbers contiguous 1..${total} with no gaps or duplicates. ` +
        "Warnings below do not block import.",
    };
  }
  return {
    tone: "pass",
    text: `Scene numbers contiguous 1..${total} with no gaps or duplicates. Ready to import.`,
  };
}

/** Parse raw file text with an actionable JSON error (never throws). */
export function parseStorylineJson(text: string): ParseStorylineResult {
  try {
    return { ok: true, storyline: JSON.parse(text) as unknown };
  } catch (err) {
    const message = err instanceof Error ? err.message : "invalid JSON";
    return {
      ok: false,
      error: `Malformed JSON: ${message}. Fix the file and try again.`,
    };
  }
}
