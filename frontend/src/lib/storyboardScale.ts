// Single source of truth for Storyboard Scale selection shared by the
// scenes page picker, ActFilterBar labels, and BlueprintModal.
// Pure helpers only (erasable TS) so they stay unit-testable with node:test.

export const STORYBOARD_SCALES = [50, 100, 200, 300, 400, 450] as const;
export type StoryboardScale = (typeof STORYBOARD_SCALES)[number];

export function isStoryboardScale(value: unknown): value is StoryboardScale {
  return (
    typeof value === "number" &&
    (STORYBOARD_SCALES as readonly number[]).includes(value)
  );
}

export function storyboardScaleStorageKey(projectId: string): string {
  return `storyboardScale:${projectId}`;
}

/** Parse a persisted scale; only exact supported scales are honored. */
export function parseStoredStoryboardScale(
  raw: string | null | undefined
): number | null {
  if (raw == null) return null;
  const parsed = Number(raw);
  return isStoryboardScale(parsed) ? parsed : null;
}

export type ActFilterAllMode = "actual" | "planned" | "empty";

export interface ActFilterAllDisplay {
  mode: ActFilterAllMode;
  /** Number driving range/bounds previews: actuals, else plan, else 0. */
  displayCount: number;
  label: string;
  sublabel: string;
  /** Mobile dropdown description line. */
  description: string;
  badgeCount: number;
  badgeLabel: string;
}

function padWidth(count: number): number {
  return count >= 100 ? 3 : 2;
}

function formatSceneNum(n: number, count: number): string {
  return n.toString().padStart(padWidth(count), "0");
}

/**
 * Resolve the "ALL" act-filter tab display from actual loaded scenes and
 * the planned/confirmed storyboard scale. Actuals always win over the
 * plan; with neither, an honest empty state replaces any fake count.
 */
export function resolveActFilterAllDisplay(
  totalScenes: number,
  plannedScenes?: number | null
): ActFilterAllDisplay {
  const actual =
    Number.isFinite(totalScenes) && totalScenes > 0
      ? Math.floor(totalScenes)
      : 0;
  const planned =
    plannedScenes != null &&
    Number.isFinite(plannedScenes) &&
    plannedScenes > 0
      ? Math.floor(Number(plannedScenes))
      : null;

  if (actual > 0) {
    const range = `Scenes ${formatSceneNum(1, actual)}–${formatSceneNum(actual, actual)}`;
    // Plan differs from what is loaded (e.g. 50 stored scenes, 450 just
    // picked): surface both numbers immediately so the tab never reads
    // as stuck at the old count. Badge/count stay truthful to loaded
    // scenes, which is what the ALL filter actually shows.
    if (planned != null && planned !== actual) {
      const sublabel = `${range} • ${planned} planned`;
      return {
        mode: "actual",
        displayCount: actual,
        label:
          actual < planned
            ? `All ${actual} of ${planned} Scenes`
            : `All ${actual} Scenes`,
        sublabel,
        description: `${range} loaded • ${planned} planned`,
        badgeCount: actual,
        badgeLabel: `${actual} SCENES`,
      };
    }
    return {
      mode: "actual",
      displayCount: actual,
      label: `All ${actual} Scenes`,
      sublabel: range,
      description: `${range} • ${actual} Scenes`,
      badgeCount: actual,
      badgeLabel: `${actual} SCENES`,
    };
  }
  if (planned != null) {
    const sublabel = `Scenes ${formatSceneNum(1, planned)}–${formatSceneNum(planned, planned)}`;
    return {
      mode: "planned",
      displayCount: planned,
      label: `All ${planned} Planned Scenes`,
      sublabel,
      description: `${sublabel} • ${planned} planned`,
      badgeCount: planned,
      badgeLabel: `${planned} PLANNED`,
    };
  }
  return {
    mode: "empty",
    displayCount: 0,
    label: "No Scenes Yet",
    sublabel: "Pick a scale to generate",
    description: "Pick a scale to generate",
    badgeCount: 0,
    badgeLabel: "0 SCENES",
  };
}

export interface ActWindow {
  start: number;
  end: number;
  count: number;
}

/** Python-style round-half-to-even (backend int(round(...)) semantics). */
function roundHalfEven(x: number): number {
  const floor = Math.floor(x);
  const diff = x - floor;
  if (diff < 0.5) return floor;
  if (diff > 0.5) return floor + 1;
  return floor % 2 === 0 ? floor : floor + 1;
}

/**
 * Replicates backend compute_scaled_act_bounds (blueprint_presets.py):
 * normalize ratios, cumulative boundaries with round-half-even, each
 * act guaranteed at least one scene, exact sum, zero gaps/overlaps.
 * Default contract ratios are equal (0.25 x4): 50 -> 12/13/13/12.
 */
export function computeScaledActBounds(
  totalScenes: number,
  ratios: number[]
): ActWindow[] {
  const valid = ratios.filter((r) => Number.isFinite(r) && r > 0);
  const numActs = valid.length;
  if (numActs === 0) return [];
  const safeTotal = Math.max(
    numActs,
    Number.isFinite(totalScenes) && totalScenes > 0
      ? Math.floor(totalScenes)
      : 50
  );
  const sum = valid.reduce((acc, r) => acc + r, 0) || 1;
  const bounds: ActWindow[] = [];
  let cum = 0;
  let prevEnd = 0;
  valid.forEach((rawRatio, idx) => {
    cum += rawRatio / sum;
    let end: number;
    if (idx === numActs - 1) {
      end = safeTotal;
    } else {
      end = Math.max(prevEnd + 1, roundHalfEven(safeTotal * cum));
      const remainingActs = numActs - 1 - idx;
      if (end > safeTotal - remainingActs) end = safeTotal - remainingActs;
    }
    bounds.push({ start: prevEnd + 1, end, count: end - prevEnd });
    prevEnd = end;
  });
  return bounds;
}

export interface ActTabDisplay {
  start: number;
  end: number;
  /** Planned scenes in this act window, or null when showing actuals only. */
  plannedCount: number | null;
  sublabel: string;
  description: string;
  badgeCount: number;
  badgeLabel: string;
}

/**
 * Per-act tab display. When a planned scale differs from loaded scenes
 * (or nothing is loaded yet), ranges/counts project the *planned*
 * scale using backend act proportions (saved contract ratios when
 * they match the act count, else equal partition), while badges stay
 * truthful: loaded counts when scenes exist, planned counts when
 * nothing is loaded yet. When plan matches loaded (or no plan), the
 * caller's existing bounds (saved treatment ranges) are preserved.
 */
export function resolveActTabDisplay(args: {
  actNumber: number;
  numActs: number;
  loadedCount: number;
  totalScenes: number;
  plannedScenes?: number | null;
  contractActRatios?: number[] | null;
  fallbackRange: { start: number; end: number };
}): ActTabDisplay {
  const actual =
    Number.isFinite(args.totalScenes) && args.totalScenes > 0
      ? Math.floor(args.totalScenes)
      : 0;
  const loaded =
    Number.isFinite(args.loadedCount) && args.loadedCount > 0
      ? Math.floor(args.loadedCount)
      : 0;
  const planned =
    args.plannedScenes != null &&
    Number.isFinite(args.plannedScenes) &&
    args.plannedScenes > 0
      ? Math.floor(Number(args.plannedScenes))
      : null;

  const usePlanned = planned != null && (actual === 0 || planned !== actual);
  if (!usePlanned) {
    const { start, end } = args.fallbackRange;
    if (actual === 0) {
      return {
        start,
        end,
        plannedCount: null,
        sublabel: "Awaiting scale",
        description: "Awaiting scale",
        badgeCount: 0,
        badgeLabel: "0 SCENES",
      };
    }
    const sublabel = `Scenes ${formatSceneNum(start, actual)}–${formatSceneNum(end, actual)}`;
    return {
      start,
      end,
      plannedCount: null,
      sublabel,
      description: `${sublabel} • ${loaded} Scenes`,
      badgeCount: loaded,
      badgeLabel: `${loaded} SCENES`,
    };
  }

  const ratios =
    args.contractActRatios &&
    args.contractActRatios.length === args.numActs &&
    args.contractActRatios.every((r) => Number.isFinite(r) && r > 0)
      ? args.contractActRatios
      : Array.from({ length: args.numActs }, () => 1 / args.numActs);
  const windows = computeScaledActBounds(planned, ratios);
  const win = windows[args.actNumber - 1] ??
    windows[windows.length - 1] ?? { start: 1, end: planned, count: planned };
  const range = `${formatSceneNum(win.start, planned)}–${formatSceneNum(win.end, planned)}`;
  if (actual > 0) {
    return {
      start: win.start,
      end: win.end,
      plannedCount: win.count,
      sublabel: `Planned ${range} • ${loaded} loaded`,
      description: `Planned ${range} (${win.count} planned) • ${loaded} loaded`,
      badgeCount: loaded,
      badgeLabel: `${loaded} SCENES`,
    };
  }
  const sublabel = `Scenes ${range}`;
  return {
    start: win.start,
    end: win.end,
    plannedCount: win.count,
    sublabel,
    description: `${sublabel} • ${win.count} planned`,
    badgeCount: win.count,
    badgeLabel: `${win.count} PLANNED`,
  };
}

/**
 * Decide whether BlueprintModal.open should overwrite its local
 * selectedScenes from props. Returns the target count, or null for
 * "no change" (generating, no prop target, or already in sync).
 */
export function resolveSyncedSelectedScenes(args: {
  storyboardScale?: number | null;
  initialTotalScenes?: number | null;
  currentSelectedScenes: number;
  isGenerating: boolean;
}): number | null {
  if (args.isGenerating) return null;
  const target = args.storyboardScale ?? args.initialTotalScenes ?? null;
  if (target == null) return null;
  const n = Number(target);
  if (!Number.isFinite(n) || n <= 0) return null;
  const rounded = Math.floor(n);
  return rounded === args.currentSelectedScenes ? null : rounded;
}

export interface ScaleMismatch {
  mismatch: boolean;
  /** Resume (continue at existing+1) only makes sense below the target. */
  canResume: boolean;
  /** Replace is offered only as the explicit choice on a mismatch. */
  canReplace: boolean;
}

export function resolveScaleMismatch(
  existingScenesCount: number,
  selectedScenes: number
): ScaleMismatch {
  const existing =
    Number.isFinite(existingScenesCount) && existingScenesCount > 0
      ? Math.floor(existingScenesCount)
      : 0;
  if (existing === 0) {
    return { mismatch: false, canResume: false, canReplace: false };
  }
  const mismatch = selectedScenes !== existing;
  return {
    mismatch,
    canResume: mismatch && existing < selectedScenes,
    canReplace: mismatch,
  };
}

// ---------------------------------------------------------------------------
// Scale & Duration Feasibility (mirror of backend scale_feasibility.py)
// Pure helpers only so they stay unit-testable with node:test. The backend
// evaluator is the authority (its 409 gate re-evaluates with the locked
// cast registry); this mirror powers the instant preflight card.
// ---------------------------------------------------------------------------

export type ScaleFormatTier =
  | "short_feature"
  | "standard_feature"
  | "extended_cut"
  | "limited_series"
  | "multi_arc_saga";

export type ScalePaddingRisk = "LOW" | "MEDIUM" | "HIGH" | "CRITICAL";

export interface ScaleFeasibilityInput {
  totalScenes: number;
  durationMode?: string;
  durationSeconds?: number | null;
  /** Registered cast depth; undefined/0 = unknown (2 threads assumed). */
  castCount?: number;
  premise?: string;
  subplotCount?: number;
  factionCount?: number;
  locationCount?: number;
  /** Direct capacity override in narrative threads (wins when given). */
  capacityThreads?: number | null;
  structureType?: string;
  presetTotalScenes?: number | null;
  acknowledged?: boolean;
  hasArcManifest?: boolean;
}

export interface ScaleFeasibilityWarning {
  code: string;
  message: string;
}

export interface ScaleFeasibility {
  totalScenes: number;
  estimatedRuntimeSec: number;
  estimatedRuntimeMin: number;
  durationSecondsPerScene: number;
  durationMode: string;
  formatTier: ScaleFormatTier;
  feasibilityScore: number;
  paddingRisk: ScalePaddingRisk;
  capacityThreads: number;
  requiredThreads: number;
  capacityRatio: number;
  castCount: number;
  castThreadsAssumed: boolean;
  premiseMarkerCount: number;
  scenesPerThread: number;
  actBounds: ActWindow[];
  coldOpenSceneRange: [number, number];
  beatSheetBudget: { mode: "single_call" | "per_act_fill"; chunkCount: number };
  warnings: ScaleFeasibilityWarning[];
  recommendedAdjustments: string[];
  recommendedTotalScenes: number | null;
  requiresArcManifest: boolean;
  hasExplicitArcManifest: boolean;
  presetTotalScenes: number | null;
  presetScaleOverridden: boolean;
  acknowledged: boolean;
  /** Backend will 409 without acknowledgement / arc manifest. */
  requiresAcknowledgement: boolean;
  isBlocked: boolean;
}

const SCALE_COMPLEXITY_MARKERS = [
  "kingdom", "empire", "war", "battle", "family", "dynasty", "romance",
  "mystery", "conspiracy", "ensemble", "generations", "rival", "faction",
  "court", "guild", "prophecy", "journey", "quest", "revenge", "betrayal",
] as const;

const SCALE_EPIC_MARKERS = ["epic", "war", "kingdom", "empire", "dragon", "invasion"] as const;

const SCALE_ACT_DURATION_BASES = [7.0, 8.0, 8.5, 9.0, 9.0] as const;

const SCALE_TIER_ORDER: ScaleFormatTier[] = [
  "short_feature",
  "standard_feature",
  "extended_cut",
  "limited_series",
  "multi_arc_saga",
];

function scaleNumActs(structureType?: string): number {
  const st = (structureType || "4_act").toLowerCase();
  if (st.startsWith("3")) return 3;
  if (st.startsWith("5") || st === "five_act") return 5;
  return 4;
}

function scaleSceneTier(total: number): ScaleFormatTier {
  if (total >= 400) return "multi_arc_saga";
  if (total >= 301) return "limited_series";
  if (total >= 176) return "extended_cut";
  if (total >= 76) return "standard_feature";
  return "short_feature";
}

function scaleRuntimeTier(runtimeSec: number): ScaleFormatTier {
  if (runtimeSec >= 10800) return "multi_arc_saga";
  if (runtimeSec >= 5400) return "limited_series";
  if (runtimeSec >= 3000) return "extended_cut";
  if (runtimeSec >= 1500) return "standard_feature";
  return "short_feature";
}

function scaleMarkerPresent(marker: string, textLower: string): boolean {
  return new RegExp(`\\b${marker}(?:s|es)?\\b`).test(textLower);
}

function clampColdOpenRange(
  range: [number, number],
  act1End: number
): [number, number] {
  const end = Math.max(1, Math.min(range[1], act1End));
  const start = Math.max(1, Math.min(range[0], end));
  return [start, end];
}

/**
 * Deterministic mirror of backend evaluate_scale_feasibility: capacity in
 * narrative threads (cast + premise markers + subplots/factions), demand
 * = totalScenes/50 threads, score bands LOW>=75 / MEDIUM>=55 / HIGH>=35.
 */
export function evaluateScaleFeasibility(
  input: ScaleFeasibilityInput
): ScaleFeasibility {
  const rawTotal = Number.isFinite(input.totalScenes)
    ? Math.floor(input.totalScenes)
    : 50;
  const total = Math.max(1, Math.min(500, rawTotal || 50));
  const numActs = scaleNumActs(input.structureType);
  const actBounds = computeScaledActBounds(
    total,
    Array.from({ length: numActs }, () => 1 / numActs)
  );

  const text = String(input.premise || "");
  const textLower = text.toLowerCase();
  const markerCount = SCALE_COMPLEXITY_MARKERS.filter((m) =>
    scaleMarkerPresent(m, textLower)
  ).length;
  const epic = SCALE_EPIC_MARKERS.some((m) => scaleMarkerPresent(m, textLower));
  const wordCount = text.split(/\s+/).filter(Boolean).length;
  const lengthBonus = wordCount >= 120 ? 2 : wordCount >= 60 ? 1 : 0;
  const premiseContribution = Math.min(6, markerCount) + (epic ? 2 : 0) + lengthBonus;

  const suppliedCast =
    input.castCount != null && Number.isFinite(input.castCount)
      ? Math.max(0, Math.floor(input.castCount))
      : 0;
  const castAssumed = suppliedCast === 0;
  let capacity: number;
  if (input.capacityThreads != null && Number.isFinite(input.capacityThreads)) {
    capacity = Math.max(0, input.capacityThreads);
  } else {
    capacity =
      (castAssumed ? 2 : suppliedCast) +
      premiseContribution +
      Math.min(8, Math.max(0, Math.floor(input.subplotCount || 0))) +
      Math.min(6, Math.max(0, Math.floor(input.factionCount || 0))) +
      Math.min(4, Math.floor(Math.max(0, input.locationCount || 0) / 5)) +
      (numActs === 5 ? 1 : 0);
  }

  const required = total / 50;
  const capacityRatio = required > 0 ? capacity / required : 0;
  let deduction: number;
  if (capacity >= required) {
    deduction = (total / 500) * 10;
  } else {
    const deficitRatio = 1 - capacityRatio;
    deduction = deficitRatio * 55 * (1 + total / 250);
  }
  const feasibilityScore = Math.max(
    0,
    Math.min(100, roundHalfEven(100 - deduction))
  );
  const paddingRisk: ScalePaddingRisk =
    feasibilityScore >= 75
      ? "LOW"
      : feasibilityScore >= 55
      ? "MEDIUM"
      : feasibilityScore >= 35
      ? "HIGH"
      : "CRITICAL";
  const scenesPerThread = total / Math.max(capacity, 1);

  // Duration contract / runtime estimate (mirrors backend bases).
  const rawMode = String(input.durationMode || "dynamic").trim().toLowerCase();
  const flatMatch = rawMode.match(/^flat_?(\d+(?:\.\d+)?)s?$/);
  const warnings: ScaleFeasibilityWarning[] = [];
  let perScene = 0;
  let effectiveMode = "dynamic";
  if (
    input.durationSeconds != null &&
    Number.isFinite(Number(input.durationSeconds)) &&
    Number(input.durationSeconds) > 0
  ) {
    perScene = Number(input.durationSeconds);
    effectiveMode = rawMode || "dynamic";
    if (perScene >= 10) {
      warnings.push({
        code: "duration_seconds_above_dynamic_ceiling",
        message:
          "Requested per-scene duration exceeds the dynamic <10s generation ceiling; the runtime estimate uses the requested contract duration.",
      });
    }
  } else if (flatMatch) {
    perScene = Number(flatMatch[1]);
    effectiveMode = `flat_${perScene}s`;
    warnings.push({
      code: "legacy_flat_duration_mode",
      message:
        "Legacy flat duration mode normalizes to dynamic (strictly <10s/scene) in generation; this estimate uses the requested flat pacing.",
    });
  }
  if (perScene <= 0) {
    const weighted = actBounds.reduce(
      (sum, w, idx) => sum + (SCALE_ACT_DURATION_BASES[idx] ?? 8.0) * w.count,
      0
    );
    perScene = weighted / Math.max(1, total);
    effectiveMode = "dynamic";
  }
  const estimatedRuntimeSec = Math.round(perScene * total * 10) / 10;
  const sceneTier = scaleSceneTier(total);
  const runtimeTier = scaleRuntimeTier(estimatedRuntimeSec);
  const formatTier =
    SCALE_TIER_ORDER.indexOf(sceneTier) >= SCALE_TIER_ORDER.indexOf(runtimeTier)
      ? sceneTier
      : runtimeTier;

  const hasExplicitArcManifest = Boolean(input.hasArcManifest);
  const requiresArcManifest = total >= 400;
  const presetTotalScenes =
    input.presetTotalScenes != null &&
    Number.isFinite(Number(input.presetTotalScenes)) &&
    Number(input.presetTotalScenes) >= 1
      ? Math.floor(Number(input.presetTotalScenes))
      : null;

  if (castAssumed && !(input.capacityThreads != null)) {
    warnings.push({
      code: "capacity_assumed_from_missing_cast",
      message:
        "No registered cast supplied; capacity assumes 2 threads (lead + counterpart).",
    });
  }
  if (capacity < required) {
    warnings.push({
      code: "thin_narrative_capacity",
      message: `Narrative capacity ~${capacity} thread(s) sustains about ${Math.floor(capacity * 50)} scenes, below the requested ${total}.`,
    });
  }
  if (required > 0 && capacity < required * 0.75) {
    warnings.push({
      code: "escalation_budget_shortfall",
      message:
        "Escalation/midpoint budget is short for this scale: add cast depth, subplots, or factions, or compress the scene count.",
    });
  }
  if (scenesPerThread > 50) {
    warnings.push({
      code: "repetition_budget_risk",
      message: `~${Math.round(scenesPerThread)} scenes per narrative thread exceeds the 50-scene anti-repetition budget.`,
    });
  }
  if (paddingRisk === "HIGH" || paddingRisk === "CRITICAL") {
    warnings.push({
      code: `padding_risk_${paddingRisk.toLowerCase()}`,
      message: `Padding risk is ${paddingRisk} (feasibility score ${feasibilityScore}/100).`,
    });
  }
  if (presetTotalScenes !== null && presetTotalScenes !== total) {
    warnings.push({
      code: "preset_scale_mismatch",
      message: `Stale preset scale ${presetTotalScenes} scenes differs from the requested ${total}; act bounds, retention anchors, and cold-open span are recalibrated to the requested total.`,
    });
  }
  if (requiresArcManifest && !hasExplicitArcManifest) {
    warnings.push({
      code: "arc_manifest_required",
      message: `${total} scenes is saga scale: supply an explicit arc/episode manifest or acknowledge the scale stretch.`,
    });
  }

  let recommendedTotalScenes: number | null = null;
  const recommendedAdjustments: string[] = [];
  if (capacity < required) {
    recommendedTotalScenes =
      total > 12
        ? Math.max(12, Math.min(Math.floor(capacity * 50), total - 1))
        : total;
    recommendedAdjustments.push(
      `Compress from ${total} to ~${recommendedTotalScenes} scenes (~${capacity} narrative thread(s) x 50 scenes/thread), or add subplots/factions/cast depth to sustain the requested scale.`
    );
  }
  if (requiresArcManifest) {
    recommendedAdjustments.push(
      "Split into an explicit multi-episode/arc manifest (proposed 50-scene episodes in scale_contract.arc_manifest) or acknowledge the scale stretch."
    );
  } else if (total >= 200 && !hasExplicitArcManifest) {
    recommendedAdjustments.push(
      "Attach an explicit arc/episode manifest for this extended scale, or keep the single-arc contract with anti-looping directives."
    );
  }
  if (flatMatch && effectiveMode.startsWith("flat_")) {
    recommendedAdjustments.push(
      "Legacy flat duration mode normalizes to dynamic (<10s/scene) in generation; re-estimate runtime on the dynamic contract."
    );
  }

  const acknowledged = Boolean(input.acknowledged);
  const isBlocked = Boolean(
    ((paddingRisk === "HIGH" || paddingRisk === "CRITICAL") && !acknowledged) ||
      (requiresArcManifest && !acknowledged && !hasExplicitArcManifest)
  );

  const chunkCount = actBounds.reduce(
    (sum, w) => sum + Math.ceil(w.count / 25),
    0
  );
  const act1End = actBounds[0]?.end ?? total;

  return {
    totalScenes: total,
    estimatedRuntimeSec,
    estimatedRuntimeMin: Math.round((estimatedRuntimeSec / 60) * 10) / 10,
    durationSecondsPerScene: Math.round(perScene * 100) / 100,
    durationMode: effectiveMode,
    formatTier,
    feasibilityScore,
    paddingRisk,
    capacityThreads: Math.round(capacity * 10) / 10,
    requiredThreads: Math.round(required * 100) / 100,
    capacityRatio: Math.round(capacityRatio * 100) / 100,
    castCount: suppliedCast,
    castThreadsAssumed: castAssumed,
    premiseMarkerCount: markerCount,
    scenesPerThread: Math.round(scenesPerThread * 10) / 10,
    actBounds,
    coldOpenSceneRange: clampColdOpenRange([1, 3], act1End),
    beatSheetBudget: {
      mode: total <= 60 ? "single_call" : "per_act_fill",
      chunkCount,
    },
    warnings,
    recommendedAdjustments,
    recommendedTotalScenes,
    requiresArcManifest,
    hasExplicitArcManifest,
    presetTotalScenes,
    presetScaleOverridden:
      presetTotalScenes !== null && presetTotalScenes !== total,
    acknowledged,
    requiresAcknowledgement: isBlocked,
    isBlocked,
  };
}

export function formatScaleTierLabel(tier: ScaleFormatTier): string {
  return tier
    .split("_")
    .map((part) => part.charAt(0).toUpperCase() + part.slice(1))
    .join(" ");
}
