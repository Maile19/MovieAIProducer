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
