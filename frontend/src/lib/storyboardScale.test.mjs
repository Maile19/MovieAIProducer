// Unit tests for storyboard scale persistence/labels/sync/mismatch helpers.
// Run: node --test src/lib/storyboardScale.test.mjs   (from frontend/)
import { describe, it } from "node:test";
import assert from "node:assert/strict";
import {
  isStoryboardScale,
  storyboardScaleStorageKey,
  parseStoredStoryboardScale,
  resolveActFilterAllDisplay,
  resolveSyncedSelectedScenes,
  resolveScaleMismatch,
  computeScaledActBounds,
  resolveActTabDisplay,
  evaluateScaleFeasibility,
  formatScaleTierLabel,
} from "./storyboardScale.ts";

describe("scale persistence helpers", () => {
  it("scopes the storage key by project", () => {
    assert.equal(storyboardScaleStorageKey("abc-123"), "storyboardScale:abc-123");
  });

  it("accepts only exact supported scales from storage", () => {
    assert.equal(parseStoredStoryboardScale("450"), 450);
    assert.equal(parseStoredStoryboardScale("50"), 50);
    assert.equal(parseStoredStoryboardScale("75"), null);
    assert.equal(parseStoredStoryboardScale("abc"), null);
    assert.equal(parseStoredStoryboardScale(""), null);
    assert.equal(parseStoredStoryboardScale(null), null);
    assert.equal(parseStoredStoryboardScale(undefined), null);
  });

  it("validates scale membership", () => {
    assert.equal(isStoryboardScale(100), true);
    assert.equal(isStoryboardScale(101), false);
    assert.equal(isStoryboardScale("100"), false);
  });
});

describe("resolveActFilterAllDisplay", () => {
  it("empty project with no scale shows an honest empty state, never 50", () => {
    const d = resolveActFilterAllDisplay(0, null);
    assert.equal(d.mode, "empty");
    assert.equal(d.displayCount, 0);
    assert.equal(d.label, "No Scenes Yet");
    assert.equal(d.badgeLabel, "0 SCENES");
    assert.ok(!d.label.includes("50"));
  });

  it("empty project with planned 450 shows planned wording", () => {
    const d = resolveActFilterAllDisplay(0, 450);
    assert.equal(d.mode, "planned");
    assert.equal(d.displayCount, 450);
    assert.equal(d.label, "All 450 Planned Scenes");
    assert.equal(d.sublabel, "Scenes 001–450");
    assert.equal(d.description, "Scenes 001–450 • 450 planned");
    assert.equal(d.badgeLabel, "450 PLANNED");
  });

  it("loaded scenes win over the plan (actuals + matching badge)", () => {
    const d450 = resolveActFilterAllDisplay(450, 450);
    assert.equal(d450.label, "All 450 Scenes");
    assert.equal(d450.sublabel, "Scenes 001–450");
    assert.equal(d450.badgeLabel, "450 SCENES");

    const d50match = resolveActFilterAllDisplay(50, 50);
    assert.equal(d50match.mode, "actual");
    assert.equal(d50match.label, "All 50 Scenes");
    assert.equal(d50match.sublabel, "Scenes 01–50");
    assert.equal(d50match.description, "Scenes 01–50 • 50 Scenes");
    assert.equal(d50match.badgeCount, 50);
  });

  it("plan mismatch surfaces immediately (50 loaded, 450 just picked)", () => {
    const d = resolveActFilterAllDisplay(50, 450);
    assert.equal(d.mode, "actual");
    assert.equal(d.displayCount, 50);
    assert.equal(d.label, "All 50 of 450 Scenes");
    assert.equal(d.sublabel, "Scenes 01–50 • 450 planned");
    assert.equal(d.description, "Scenes 01–50 loaded • 450 planned");
    // Badge/count stay truthful to what the ALL filter actually shows.
    assert.equal(d.badgeCount, 50);
    assert.equal(d.badgeLabel, "50 SCENES");
  });

  it("loaded count above plan keeps actual label plus planned sublabel", () => {
    const d = resolveActFilterAllDisplay(450, 50);
    assert.equal(d.label, "All 450 Scenes");
    assert.equal(d.sublabel, "Scenes 001–450 • 50 planned");
    assert.equal(d.description, "Scenes 001–450 loaded • 50 planned");
    assert.equal(d.badgeCount, 450);
  });
});

describe("resolveSyncedSelectedScenes (BlueprintModal open-sync)", () => {
  it("syncs page-picked 450 into a modal stuck at 50", () => {
    assert.equal(
      resolveSyncedSelectedScenes({
        storyboardScale: 450,
        initialTotalScenes: 450,
        currentSelectedScenes: 50,
        isGenerating: false,
      }),
      450
    );
  });

  it("never overwrites an active generation run", () => {
    assert.equal(
      resolveSyncedSelectedScenes({
        storyboardScale: 450,
        initialTotalScenes: 450,
        currentSelectedScenes: 50,
        isGenerating: true,
      }),
      null
    );
  });

  it("falls back to initialTotalScenes and no-ops when already in sync", () => {
    assert.equal(
      resolveSyncedSelectedScenes({
        storyboardScale: undefined,
        initialTotalScenes: 100,
        currentSelectedScenes: 50,
        isGenerating: false,
      }),
      100
    );
    assert.equal(
      resolveSyncedSelectedScenes({
        storyboardScale: 100,
        initialTotalScenes: 100,
        currentSelectedScenes: 100,
        isGenerating: false,
      }),
      null
    );
    assert.equal(
      resolveSyncedSelectedScenes({
        storyboardScale: null,
        initialTotalScenes: null,
        currentSelectedScenes: 50,
        isGenerating: false,
      }),
      null
    );
  });
});

describe("resolveScaleMismatch (replace vs resume guard)", () => {
  it("no existing scenes -> no mismatch, no choices needed", () => {
    assert.deepEqual(resolveScaleMismatch(0, 450), {
      mismatch: false,
      canResume: false,
      canReplace: false,
    });
  });

  it("matching counts -> no mismatch", () => {
    assert.deepEqual(resolveScaleMismatch(50, 50), {
      mismatch: false,
      canResume: false,
      canReplace: false,
    });
  });

  it("50 existing vs 450 selected -> mismatch, resume or replace", () => {
    const m = resolveScaleMismatch(50, 450);
    assert.equal(m.mismatch, true);
    assert.equal(m.canResume, true);
    assert.equal(m.canReplace, true);
  });

  it("450 existing vs 50 selected -> mismatch, replace only (resume past end)", () => {
    const m = resolveScaleMismatch(450, 50);
    assert.equal(m.mismatch, true);
    assert.equal(m.canResume, false);
    assert.equal(m.canReplace, true);
  });
});

describe("computeScaledActBounds (backend compute_scaled_act_bounds parity)", () => {
  const eq4 = [0.25, 0.25, 0.25, 0.25];

  it("equal quarters match backend defaults incl. 50 -> 12/13/13/12", () => {
    assert.deepEqual(computeScaledActBounds(50, eq4).map((w) => w.count), [12, 13, 13, 12]);
    assert.deepEqual(computeScaledActBounds(100, eq4).map((w) => w.count), [25, 25, 25, 25]);
    assert.deepEqual(computeScaledActBounds(200, eq4).map((w) => w.count), [50, 50, 50, 50]);
    assert.deepEqual(computeScaledActBounds(300, eq4).map((w) => w.count), [75, 75, 75, 75]);
    assert.deepEqual(computeScaledActBounds(400, eq4).map((w) => w.count), [100, 100, 100, 100]);
  });

  it("450 equal quarters -> 112/113/113/112 with contiguous ranges", () => {
    const w = computeScaledActBounds(450, eq4);
    assert.deepEqual(w.map((x) => x.count), [112, 113, 113, 112]);
    assert.deepEqual(w.map((x) => [x.start, x.end]), [[1, 112], [113, 225], [226, 338], [339, 450]]);
  });

  it("3-act and 5-act equal partitions sum exactly with no gaps", () => {
    const w3 = computeScaledActBounds(200, [1 / 3, 1 / 3, 1 / 3]);
    assert.deepEqual(w3.map((x) => x.count), [67, 66, 67]);
    const w5 = computeScaledActBounds(450, [0.2, 0.2, 0.2, 0.2, 0.2]);
    assert.deepEqual(w5.map((x) => x.count), [90, 90, 90, 90, 90]);
    assert.equal(w5.reduce((s, x) => s + x.count, 0), 450);
  });

  it("custom ratios partition proportionally", () => {
    const w = computeScaledActBounds(200, [0.4, 0.3, 0.2, 0.1]);
    assert.deepEqual(w.map((x) => x.count), [80, 60, 40, 20]);
    assert.deepEqual(w.map((x) => [x.start, x.end]), [[1, 80], [81, 140], [141, 180], [181, 200]]);
  });
});

describe("resolveActTabDisplay (loaded vs planned act tabs)", () => {
  const base = { numActs: 4, fallbackRange: { start: 1, end: 12 } };

  it("50 loaded + 450 planned: Act 1 projects planned range, badge stays loaded", () => {
    const d = resolveActTabDisplay({
      ...base, actNumber: 1, loadedCount: 12, totalScenes: 50, plannedScenes: 450,
    });
    assert.equal(d.plannedCount, 112);
    assert.equal(d.sublabel, "Planned 001–112 • 12 loaded");
    assert.equal(d.description, "Planned 001–112 (112 planned) • 12 loaded");
    assert.equal(d.badgeCount, 12);
    assert.equal(d.badgeLabel, "12 SCENES");
  });

  it("50 loaded + 200 planned: Act 2 range tracks the 200 scale", () => {
    const d = resolveActTabDisplay({
      numActs: 4, actNumber: 2, loadedCount: 13, totalScenes: 50, plannedScenes: 200,
      fallbackRange: { start: 13, end: 25 },
    });
    assert.equal(d.plannedCount, 50);
    assert.equal(d.sublabel, "Planned 051–100 • 13 loaded");
    assert.equal(d.badgeCount, 13);
  });

  it("0 loaded + 450 planned: planned counts drive badge and range", () => {
    const d = resolveActTabDisplay({
      ...base, actNumber: 1, loadedCount: 0, totalScenes: 0, plannedScenes: 450,
    });
    assert.equal(d.plannedCount, 112);
    assert.equal(d.sublabel, "Scenes 001–112");
    assert.equal(d.description, "Scenes 001–112 • 112 planned");
    assert.equal(d.badgeCount, 112);
    assert.equal(d.badgeLabel, "112 PLANNED");
  });

  it("plan matching loaded preserves saved treatment ranges (no regression)", () => {
    const d = resolveActTabDisplay({
      ...base, actNumber: 1, loadedCount: 12, totalScenes: 50, plannedScenes: 50,
    });
    assert.equal(d.plannedCount, null);
    assert.equal(d.sublabel, "Scenes 01–12");
    assert.equal(d.description, "Scenes 01–12 • 12 Scenes");
    assert.equal(d.badgeCount, 12);
  });

  it("no plan with loaded scenes preserves saved ranges", () => {
    const d = resolveActTabDisplay({
      ...base, actNumber: 4, loadedCount: 12, totalScenes: 50, plannedScenes: null,
      fallbackRange: { start: 39, end: 50 },
    });
    assert.equal(d.plannedCount, null);
    assert.equal(d.sublabel, "Scenes 39–50");
  });

  it("saved contract ratios drive planned windows when act count matches", () => {
    const d = resolveActTabDisplay({
      ...base, actNumber: 1, loadedCount: 12, totalScenes: 50, plannedScenes: 200,
      contractActRatios: [0.4, 0.3, 0.2, 0.1],
    });
    assert.equal(d.plannedCount, 80);
    assert.equal(d.sublabel, "Planned 001–080 • 12 loaded");
  });

  it("contract ratios with wrong act count fall back to equal partition", () => {
    const d = resolveActTabDisplay({
      ...base, actNumber: 1, loadedCount: 12, totalScenes: 50, plannedScenes: 200,
      contractActRatios: [0.5, 0.5],
    });
    assert.equal(d.plannedCount, 50);
  });

  it("empty with no plan keeps the awaiting-scale state", () => {
    const d = resolveActTabDisplay({
      ...base, actNumber: 1, loadedCount: 0, totalScenes: 0, plannedScenes: null,
    });
    assert.equal(d.sublabel, "Awaiting scale");
    assert.equal(d.badgeCount, 0);
  });
});

describe("evaluateScaleFeasibility (backend mirror)", () => {
  const THIN =
    "A lone guard escorts a courier across the desert to deliver one sealed letter.";
  const RICH =
    "Across a kingdom torn by war and empire, rival factions of a dynasty court " +
    "conspire around a prophecy of betrayal. An ensemble of heirs journeys through " +
    "generations of revenge and romance, as guilds and armies collide in a quest " +
    "for the crown. ".repeat(3);

  it("classifies format tiers across 50/100/150/200/400", () => {
    const tiers = {
      50: "short_feature",
      100: "standard_feature",
      150: "standard_feature",
      200: "extended_cut",
      400: "multi_arc_saga",
      450: "multi_arc_saga",
    };
    for (const [total, tier] of Object.entries(tiers)) {
      const r = evaluateScaleFeasibility({
        totalScenes: Number(total), castCount: 8, premise: RICH,
        subplotCount: 4, factionCount: 3,
      });
      assert.equal(r.formatTier, tier, `total=${total}`);
      assert.equal(r.paddingRisk, "LOW", `total=${total}`);
      assert.ok(r.estimatedRuntimeSec > 0);
    }
    assert.equal(formatScaleTierLabel("multi_arc_saga"), "Multi Arc Saga");
  });

  it("thin single-escort premise: LOW at 50/100, MEDIUM 150, HIGH 200, CRITICAL 400", () => {
    const at = (n) =>
      evaluateScaleFeasibility({ totalScenes: n, castCount: 2, premise: THIN });
    assert.equal(at(50).paddingRisk, "LOW");
    assert.equal(at(100).paddingRisk, "LOW");
    assert.equal(at(150).paddingRisk, "MEDIUM");
    assert.equal(at(200).paddingRisk, "HIGH");
    assert.equal(at(200).isBlocked, true);
    assert.equal(at(200).requiresAcknowledgement, true);
    assert.equal(at(200).recommendedTotalScenes, 100);
    assert.equal(at(400).paddingRisk, "CRITICAL");
    assert.ok(at(50).feasibilityScore > at(200).feasibilityScore);
  });

  it("one-lead 100-scene feature warns (MEDIUM) but does not block", () => {
    const r = evaluateScaleFeasibility({
      totalScenes: 100, castCount: 1,
      premise: "A rogue operative seeks to liberate an imprisoned synthetic mind.",
    });
    assert.equal(r.paddingRisk, "MEDIUM");
    assert.equal(r.isBlocked, false);
  });

  it("flat and explicit duration modes drive runtime/tier", () => {
    const flat = evaluateScaleFeasibility({
      totalScenes: 50, durationMode: "flat_15s", castCount: 8, premise: RICH,
    });
    assert.equal(flat.durationSecondsPerScene, 15);
    assert.equal(flat.estimatedRuntimeSec, 750);
    assert.ok(flat.warnings.some((w) => w.code === "legacy_flat_duration_mode"));

    const explicit = evaluateScaleFeasibility({
      totalScenes: 50, durationSeconds: 90, castCount: 8, premise: RICH,
    });
    assert.equal(explicit.estimatedRuntimeSec, 4500);
    assert.equal(explicit.formatTier, "extended_cut");
  });

  it("400+ rich premise still requires acknowledgement or arc manifest", () => {
    const base = { totalScenes: 400, castCount: 8, premise: RICH };
    const blocked = evaluateScaleFeasibility(base);
    assert.equal(blocked.paddingRisk, "LOW");
    assert.equal(blocked.requiresArcManifest, true);
    assert.equal(blocked.isBlocked, true);
    const acked = evaluateScaleFeasibility({ ...base, acknowledged: true });
    assert.equal(acked.isBlocked, false);
    const manifested = evaluateScaleFeasibility({ ...base, hasArcManifest: true });
    assert.equal(manifested.isBlocked, false);
  });

  it("preset mismatch is flagged, bounds/cold-open recalibrate per total", () => {
    const r = evaluateScaleFeasibility({
      totalScenes: 200, castCount: 8, premise: RICH, presetTotalScenes: 50,
    });
    assert.equal(r.presetScaleOverridden, true);
    assert.ok(r.warnings.some((w) => w.code === "preset_scale_mismatch"));
    assert.equal(r.actBounds[0].start, 1);
    assert.equal(r.actBounds[r.actBounds.length - 1].end, 200);
    assert.ok(r.coldOpenSceneRange[1] <= r.actBounds[0].end);
    assert.equal(r.beatSheetBudget.mode, "per_act_fill");
    const r50 = evaluateScaleFeasibility({ totalScenes: 50, castCount: 8, premise: RICH });
    assert.equal(r50.beatSheetBudget.mode, "single_call");
  });

  it("unknown cast/premise at 50 does not hard-block", () => {
    const r = evaluateScaleFeasibility({ totalScenes: 50 });
    assert.equal(r.isBlocked, false);
    assert.equal(r.castThreadsAssumed, true);
  });
});
