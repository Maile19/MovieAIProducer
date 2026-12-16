/**
 * Per-user LLM provider overrides, persisted in localStorage.
 *
 * Empty/missing fields mean "use backend .env defaults" — the backend
 * resolves effective values server-side. The api_key is only ever sent
 * to our own backend in request bodies; it is never logged or displayed
 * back by the server.
 */

export interface LlmConfig {
  provider_name: string;
  base_url: string;
  api_key: string;
  model: string;
}

export interface LlmPreset {
  id: string;
  label: string;
  provider_name: string;
  base_url: string;
  /** Default model applied when the preset is picked ("" = leave blank). */
  model: string;
  /** Suggested model names offered as input suggestions. */
  models: string[];
}

export const LLM_PRESETS: LlmPreset[] = [
  {
    id: "nine-router",
    label: "NineRouter (local)",
    provider_name: "NineRouter",
    base_url: "http://127.0.0.1:8080/v1",
    model: "muse",
    models: ["muse", "geminis"],
  },
  {
    id: "openai-compatible",
    label: "OpenAI-compatible",
    provider_name: "OpenAI",
    base_url: "https://api.openai.com/v1",
    model: "",
    models: [],
  },
  {
    id: "custom",
    label: "Custom",
    provider_name: "",
    base_url: "",
    model: "",
    models: [],
  },
];

export const LLM_CONFIG_STORAGE_KEY = "movieai:llm-config";

export const EMPTY_LLM_CONFIG: LlmConfig = {
  provider_name: "",
  base_url: "",
  api_key: "",
  model: "",
};

const MASK_ONLY_PATTERN = /^[\s•*·\-_]+$/;

/** Trim every field; a mask-only api_key (e.g. pasted "••••") counts as empty. */
export function normalizeLlmConfig(
  input?: Partial<LlmConfig> | null
): LlmConfig {
  if (!input) return { ...EMPTY_LLM_CONFIG };
  const apiKey = String(input.api_key ?? "").trim();
  return {
    provider_name: String(input.provider_name ?? "").trim(),
    base_url: String(input.base_url ?? "").trim().replace(/\/+$/, ""),
    api_key: MASK_ONLY_PATTERN.test(apiKey) && /[•*·]/.test(apiKey) ? "" : apiKey,
    model: String(input.model ?? "").trim(),
  };
}

/**
 * Request payload for the backend. Empty strings are sent as-is on purpose:
 * the backend treats them as None and falls back to .env defaults.
 */
export function toRequestPayload(config?: Partial<LlmConfig> | null): LlmConfig {
  return normalizeLlmConfig(config);
}

type StorageLike = Pick<Storage, "getItem" | "setItem" | "removeItem">;

function defaultStorage(): StorageLike | null {
  if (typeof window === "undefined") return null;
  try {
    return window.localStorage;
  } catch {
    return null;
  }
}

export function loadLlmConfig(storage: StorageLike | null = defaultStorage()): LlmConfig {
  if (!storage) return { ...EMPTY_LLM_CONFIG };
  try {
    const raw = storage.getItem(LLM_CONFIG_STORAGE_KEY);
    if (!raw) return { ...EMPTY_LLM_CONFIG };
    return normalizeLlmConfig(JSON.parse(raw) as Partial<LlmConfig>);
  } catch {
    return { ...EMPTY_LLM_CONFIG };
  }
}

export function saveLlmConfig(
  config: Partial<LlmConfig>,
  storage: StorageLike | null = defaultStorage()
): LlmConfig {
  const normalized = normalizeLlmConfig(config);
  if (storage) {
    try {
      storage.setItem(LLM_CONFIG_STORAGE_KEY, JSON.stringify(normalized));
    } catch {
      // Storage unavailable (private mode / quota) — config still applies in-memory.
    }
  }
  return normalized;
}

export function clearLlmConfig(storage: StorageLike | null = defaultStorage()): void {
  if (!storage) return;
  try {
    storage.removeItem(LLM_CONFIG_STORAGE_KEY);
  } catch {
    // Ignore — nothing else to clean up.
  }
}

/** Preset id matching this config ("custom" when nothing matches). */
export function matchLlmPreset(config: Partial<LlmConfig>): string {
  const normalized = normalizeLlmConfig(config);
  const match = LLM_PRESETS.find(
    (preset) =>
      preset.id !== "custom" &&
      preset.base_url === normalized.base_url &&
      preset.provider_name === normalized.provider_name
  );
  return match ? match.id : "custom";
}

export function getLlmPreset(presetId: string): LlmPreset {
  return LLM_PRESETS.find((preset) => preset.id === presetId) || LLM_PRESETS[LLM_PRESETS.length - 1];
}
