/**
 * Export JSON variants + Blueprint pipeline (Optimizer -> Validator)
 * client contract. Pure helpers (no React/DOM) so the variant payload
 * shaping and the download gate are unit-testable with `node --test`.
 *
 * Backend counterpart: POST /projects/{id}/export/blueprint-pipeline
 * (backend/app/domain/blueprint_pipeline.py), which runs
 * universal_blueprint_optimizer then universal_blueprint_validator.
 * Download is enabled only when the validator certifies the optimized
 * payload (certified === true && score === 100); there is no override.
 */

export const EXPORT_PIPELINE_VARIANTS = [
  {
    value: "canonical_root",
    title: "Canonical Root",
    description: "Canonical storyline at the document root",
    badge: "JSON",
  },
  {
    value: "data_storyline",
    title: "data.storyline Only",
    description: "Canonical block nested under data.storyline",
    badge: "JSON",
  },
  {
    value: "legacy_data",
    title: "Legacy Package",
    description: "data.* production package (shots, bible, treatment)",
    badge: "JSON",
  },
  {
    value: "full_package",
    title: "Full Package",
    description: "Canonical root + export_manifest + legacy data",
    badge: "JSON",
  },
  {
    value: "template",
    title: "Storyline Template",
    description: "Fill-in canonical storyline template",
    badge: "JSON",
  },
] as const;

export type ExportPipelineVariant =
  (typeof EXPORT_PIPELINE_VARIANTS)[number]["value"];

export interface BlueprintPipelineIssue {
  severity: string;
  code: string;
  message: string;
  path: string;
}

export interface BlueprintPipelineStage {
  name: string;
  status: string;
  duration_ms?: number;
  score?: number;
  certified?: boolean;
  message?: string;
}

export interface BlueprintPipelineResult {
  variant: string;
  status: string;
  certified: boolean;
  certification_status?: "certified" | "draft_unverified" | "failed" | string;
  score: number;
  stages: BlueprintPipelineStage[];
  optimizer: { status: string };
  validator: {
    score: number;
    certified: boolean;
    status: string;
    issues: BlueprintPipelineIssue[];
    scene_count: number;
  };
  result_payload: unknown;
}

export type PipelineGateState = "certified" | "draft_gate" | "validation_failed";

/** Distinguish structural validation failure from an unverified/partial draft gate. */
export function getPipelineGateState(
  result: BlueprintPipelineResult | null | undefined
): PipelineGateState {
  if (!result) return "validation_failed";
  if (canDownloadPipelineResult(result)) return "certified";
  if (result.certification_status === "draft_unverified") return "draft_gate";
  const validatorStage = result.stages.find((s) => s.name === "validator");
  const hasErrorIssue = result.validator.issues.some(
    (issue) => issue.severity === "error"
  );
  if (
    result.score === 100 &&
    validatorStage?.status === "succeeded" &&
    !hasErrorIssue
  ) {
    return "draft_gate";
  }
  return "validation_failed";
}

/** Certified download gate: only a certified 100/100 result with a payload passes. */
export function canDownloadPipelineResult(
  result: BlueprintPipelineResult | null | undefined
): boolean {
  return Boolean(
    result &&
      result.certified === true &&
      result.score === 100 &&
      result.result_payload !== null &&
      result.result_payload !== undefined
  );
}

/** Draft download gate: any non-null result payload may be downloaded as an unverified draft. */
export function canDownloadDraftPipelineResult(
  result: BlueprintPipelineResult | null | undefined
): boolean {
  return Boolean(
    result &&
      result.result_payload !== null &&
      result.result_payload !== undefined
  );
}

function isRecord(value: unknown): value is Record<string, unknown> {
  return Boolean(value) && typeof value === "object" && !Array.isArray(value);
}

const CANONICAL_ROOT_KEYS = [
  "template_version",
  "kind",
  "total_scenes",
  "project",
  "master_blueprint",
  "characters",
  "plant_and_payoff_map",
  "director_sync",
  "anti_loop_markers",
  "strict_non_verbal_lock",
  "render_pipeline_policy",
  "scenes",
] as const;

const LEGACY_DATA_KEYS = [
  "export_status",
  "project",
  "treatment",
  "bible",
  "characters",
  "scenes",
  "total_scenes",
] as const;

/**
 * Shape a fetched full Export JSON package into one pipeline variant.
 * The `template` variant is fetched separately by the caller (it is not
 * part of the export package) and returned unchanged here.
 */
export function buildExportVariantPayload(
  fullExport: unknown,
  variant: ExportPipelineVariant
): unknown {
  if (variant === "full_package" || variant === "template") {
    return fullExport;
  }
  if (!isRecord(fullExport)) {
    return fullExport;
  }
  const data = isRecord(fullExport.data) ? fullExport.data : {};
  if (variant === "data_storyline") {
    return isRecord(data.storyline) ? data.storyline : fullExport;
  }
  if (variant === "legacy_data") {
    const legacy: Record<string, unknown> = {};
    for (const key of LEGACY_DATA_KEYS) {
      if (key in data) legacy[key] = data[key];
    }
    return { data: legacy };
  }
  const root: Record<string, unknown> = {};
  for (const key of CANONICAL_ROOT_KEYS) {
    if (key in fullExport) root[key] = fullExport[key];
  }
  return root;
}

/**
 * Extract sidecar export_status for variants that intentionally strip
 * export_status from the downloaded payload (canonical_root, data_storyline),
 * so certified full-project exports can pass strict certification without
 * polluting the downloaded file.
 */
export function extractVerificationSidecar(
  fullExport: unknown,
  variant: ExportPipelineVariant
): Record<string, unknown> | undefined {
  if (variant !== "canonical_root" && variant !== "data_storyline") {
    return undefined;
  }
  if (!isRecord(fullExport)) return undefined;
  if (isRecord(fullExport.export_status)) {
    return fullExport.export_status;
  }
  const data = isRecord(fullExport.data) ? fullExport.data : undefined;
  if (data && isRecord(data.export_status)) {
    return data.export_status;
  }
  return undefined;
}
