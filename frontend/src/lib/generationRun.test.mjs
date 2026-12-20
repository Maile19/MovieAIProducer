// Unit tests for the Auto-Run claim-conflict error parser.
// Run: node --test src/lib/generationRun.test.mjs   (from frontend/)
import { describe, it } from "node:test";
import assert from "node:assert/strict";
import { parseActiveGenerationRunId } from "./generationRun.ts";

const RUN_ID = "4e31b431-987c-4343-8cb1-cef8d1d95462";
const DETAIL =
  `Generation run ${RUN_ID} is active for project 501536d6-2e65-44d9-be3d-a27cc7500afd; ` +
  "a second Auto-Run may not interleave batches. Release the active run first.";

describe("parseActiveGenerationRunId", () => {
  it("extracts the active run id from a 409 claim conflict", () => {
    assert.equal(parseActiveGenerationRunId({ status: 409, message: DETAIL }), RUN_ID);
  });

  it("extracts the id from a plain Error carrying the backend detail", () => {
    assert.equal(parseActiveGenerationRunId(new Error(DETAIL)), RUN_ID);
  });

  it("ignores non-409 errors even if the wording matches", () => {
    assert.equal(parseActiveGenerationRunId({ status: 500, message: DETAIL }), null);
    assert.equal(parseActiveGenerationRunId({ status: 422, message: DETAIL }), null);
  });

  it("ignores other 409 conflicts", () => {
    assert.equal(
      parseActiveGenerationRunId({
        status: 409,
        message: "Generation already in progress for project x",
      }),
      null
    );
  });

  it("ignores missing or malformed errors", () => {
    assert.equal(parseActiveGenerationRunId(null), null);
    assert.equal(parseActiveGenerationRunId(undefined), null);
    assert.equal(parseActiveGenerationRunId("boom"), null);
    assert.equal(parseActiveGenerationRunId({ status: 409 }), null);
    assert.equal(parseActiveGenerationRunId({ status: 409, message: 42 }), null);
  });
});
