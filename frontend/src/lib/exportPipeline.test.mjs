// Unit tests for Export JSON variants + pipeline download gate.
// Run: node --test src/lib/exportPipeline.test.mjs   (from frontend/)
import { describe, it } from "node:test";
import assert from "node:assert/strict";
import {
  EXPORT_PIPELINE_VARIANTS,
  buildExportVariantPayload,
  canDownloadDraftPipelineResult,
  canDownloadPipelineResult,
  extractVerificationSidecar,
  getPipelineGateState,
} from "./exportPipeline.ts";

function fullExport() {
  const storyline = {
    template_version: "1.0",
    kind: "movieai_blue_screen_storyline",
    total_scenes: 2,
    project: { id: "p-1", title: "Film", total_scenes: 2, structure_type: "4_act" },
    master_blueprint: { version: "6.1.0" },
    characters: [{ name: "Ignis", dialogue_mode: "NON_VERBAL_ONLY" }],
    plant_and_payoff_map: [],
    director_sync: [],
    anti_loop_markers: [],
    strict_non_verbal_lock: { enabled: true, characters: ["Ignis"], dialogue_mode: "NON_VERBAL_ONLY" },
    render_pipeline_policy: { render_pipeline: "X" },
    scenes: [{ scene_number: 1 }, { scene_number: 2 }],
  };
  return {
    ...storyline,
    export_status: { status: "DRAFT_UNVERIFIED" },
    export_manifest: { manifest_version: "1.0" },
    data: {
      storyline,
      export_status: { status: "DRAFT_UNVERIFIED" },
      project: { id: "p-1", slug: "film" },
      treatment: { total_scenes: 2 },
      bible: { version: 1 },
      characters: [{ id: "c1", name: "Ignis" }],
      scenes: [{ scene_number: 1, shots: [] }],
      total_scenes: 2,
    },
  };
}

describe("EXPORT_PIPELINE_VARIANTS", () => {
  it("offers exactly the 5 JSON variants", () => {
    assert.deepEqual(
      EXPORT_PIPELINE_VARIANTS.map((v) => v.value),
      ["canonical_root", "data_storyline", "legacy_data", "full_package", "template"]
    );
  });
});

describe("buildExportVariantPayload", () => {
  it("full_package returns the whole export unchanged", () => {
    const full = fullExport();
    assert.equal(buildExportVariantPayload(full, "full_package"), full);
  });

  it("canonical_root keeps only canonical storyline keys", () => {
    const root = buildExportVariantPayload(fullExport(), "canonical_root");
    assert.equal(root.kind, "movieai_blue_screen_storyline");
    assert.equal(root.scenes.length, 2);
    assert.ok(!("data" in root));
    assert.ok(!("export_status" in root));
    assert.ok(!("export_manifest" in root));
  });

  it("data_storyline returns the nested canonical block", () => {
    const full = fullExport();
    assert.equal(buildExportVariantPayload(full, "data_storyline"), full.data.storyline);
  });

  it("legacy_data returns data package without the storyline block", () => {
    const legacy = buildExportVariantPayload(fullExport(), "legacy_data");
    assert.ok(!("storyline" in legacy.data));
    assert.equal(legacy.data.scenes[0].shots.length, 0);
    assert.equal(legacy.data.bible.version, 1);
    assert.equal(legacy.data.total_scenes, 2);
  });

  it("template passes the fetched template through unchanged", () => {
    const template = { scenes: [{ scene_number: 1 }] };
    assert.equal(buildExportVariantPayload(template, "template"), template);
  });
});

describe("canDownloadPipelineResult gate", () => {
  const certified = {
    certified: true,
    score: 100,
    result_payload: { scenes: [] },
  };

  it("enables download only for certified 100/100 with payload", () => {
    assert.equal(canDownloadPipelineResult(certified), true);
  });

  it("keeps download disabled before/without certification", () => {
    assert.equal(canDownloadPipelineResult(null), false);
    assert.equal(canDownloadPipelineResult(undefined), false);
    assert.equal(canDownloadPipelineResult({ ...certified, score: 90 }), false);
    assert.equal(canDownloadPipelineResult({ ...certified, certified: false }), false);
    assert.equal(canDownloadPipelineResult({ ...certified, result_payload: null }), false);
  });
});

describe("canDownloadDraftPipelineResult gate", () => {
  it("allows draft download whenever result_payload is non-null", () => {
    assert.equal(
      canDownloadDraftPipelineResult({ certified: false, score: 95, result_payload: { scenes: [] } }),
      true
    );
    assert.equal(
      canDownloadDraftPipelineResult({ certified: false, score: 0, result_payload: null }),
      false
    );
    assert.equal(canDownloadDraftPipelineResult(null), false);
  });
});

describe("extractVerificationSidecar & getPipelineGateState", () => {
  it("extracts sidecar export_status only for stripped canonical variants", () => {
    const pkg = fullExport();
    assert.deepEqual(extractVerificationSidecar(pkg, "canonical_root"), { status: "DRAFT_UNVERIFIED" });
    assert.deepEqual(extractVerificationSidecar(pkg, "data_storyline"), { status: "DRAFT_UNVERIFIED" });
    assert.equal(extractVerificationSidecar(pkg, "full_package"), undefined);
    assert.equal(extractVerificationSidecar(pkg, "legacy_data"), undefined);
    assert.equal(extractVerificationSidecar(pkg, "template"), undefined);
  });

  it("distinguishes certified, draft_gate (100/100 structural), and validation_failed", () => {
    assert.equal(
      getPipelineGateState({
        variant: "canonical_root",
        status: "pass",
        certified: true,
        certification_status: "certified",
        score: 100,
        stages: [
          { name: "optimizer", status: "succeeded" },
          { name: "validator", status: "succeeded", score: 100, certified: true },
        ],
        optimizer: { status: "succeeded" },
        validator: { score: 100, certified: true, status: "pass", issues: [], scene_count: 5 },
        result_payload: { scenes: [] },
      }),
      "certified"
    );
    assert.equal(
      getPipelineGateState({
        variant: "canonical_root",
        status: "fail",
        certified: false,
        certification_status: "draft_unverified",
        score: 100,
        stages: [
          { name: "optimizer", status: "succeeded" },
          { name: "validator", status: "succeeded", score: 100, certified: false },
        ],
        optimizer: { status: "succeeded" },
        validator: {
          score: 100,
          certified: false,
          status: "fail",
          issues: [
            {
              severity: "warning",
              code: "export_status_not_evaluated",
              message: "Draft / unverified: incomplete screenplay",
              path: "$.export_status",
            },
          ],
          scene_count: 5,
        },
        result_payload: { scenes: [] },
      }),
      "draft_gate"
    );
    assert.equal(
      getPipelineGateState({
        variant: "canonical_root",
        status: "fail",
        certified: false,
        certification_status: "failed",
        score: 85,
        stages: [
          { name: "optimizer", status: "succeeded" },
          { name: "validator", status: "failed", score: 85, certified: false },
        ],
        optimizer: { status: "succeeded" },
        validator: {
          score: 85,
          certified: false,
          status: "fail",
          issues: [
            {
              severity: "error",
              code: "missing_scene_numbers",
              message: "[-10] Scene numbers gap",
              path: "$",
            },
          ],
          scene_count: 5,
        },
        result_payload: { scenes: [] },
      }),
      "validation_failed"
    );
  });
});
