// Helpers for the Auto-Run generation-run claim (see backend
// `_claim_generation_run` in scenes.py). A batch POST rejected because a
// previous run still holds the claim returns HTTP 409 with the active
// run's id in the detail message; the modal releases that run and retries
// once instead of leaving the user stuck until the claim TTL expires.

const ACTIVE_GENERATION_RUN_PATTERN = /Generation run (\S+) is active/;

export function parseActiveGenerationRunId(err: unknown): string | null {
  if (!err || typeof err !== "object") return null;
  const status = (err as { status?: unknown }).status;
  if (typeof status === "number" && status !== 409) return null;
  const message = (err as { message?: unknown }).message;
  if (typeof message !== "string") return null;
  const match = ACTIVE_GENERATION_RUN_PATTERN.exec(message);
  return match ? match[1] : null;
}
