"use client";

import React, { useEffect, useId, useState } from "react";
import {
  AlertTriangle,
  CheckCircle2,
  Cpu,
  Eye,
  EyeOff,
  KeyRound,
  Loader2,
  PlugZap,
  RotateCcw,
} from "lucide-react";
import { cn } from "@/lib/utils";
import { api } from "@/lib/api";
import {
  clearLlmConfig,
  getLlmPreset,
  loadLlmConfig,
  LLM_PRESETS,
  matchLlmPreset,
  normalizeLlmConfig,
  saveLlmConfig,
  toRequestPayload,
  type LlmConfig,
} from "@/lib/llmConfig";

interface LlmConfigCardProps {
  projectId: string;
  onConfigChange?: (config: LlmConfig) => void;
  compact?: boolean;
}

type CheckState =
  | { status: "idle" }
  | { status: "checking" }
  | {
      status: "done";
      ok: boolean;
      message: string;
      latencyMs?: number;
      model?: string;
    };

const inputClass =
  "w-full px-2.5 py-1.5 rounded-lg bg-canvas border border-border text-xs text-obsidian-primary placeholder:text-obsidian-muted/60 focus:outline-none focus:border-amber-500/60";

export default function LlmConfigCard({
  projectId,
  onConfigChange,
  compact = false,
}: LlmConfigCardProps) {
  const uid = useId().replace(/[^a-zA-Z0-9]/g, "");
  const [config, setConfig] = useState<LlmConfig>(() => ({
    provider_name: "NineRouter",
    base_url: "http://127.0.0.1:8080/v1",
    api_key: "",
    model: "muse",
  }));
  const [presetId, setPresetId] = useState<string>("nine-router");
  const [showApiKey, setShowApiKey] = useState(false);
  const [checkState, setCheckState] = useState<CheckState>({ status: "idle" });
  const [clearedNotice, setClearedNotice] = useState(false);

  useEffect(() => {
    const loaded = loadLlmConfig();
    setConfig(loaded);
    setPresetId(matchLlmPreset(loaded));
    onConfigChange?.(toRequestPayload(loaded));
    // Load once on mount; parent callback identity is not tracked.
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, []);

  const applyConfig = (next: LlmConfig) => {
    const normalized = saveLlmConfig(next);
    setConfig(normalized);
    setClearedNotice(false);
    onConfigChange?.(toRequestPayload(normalized));
  };

  const handlePresetChange = (nextPresetId: string) => {
    setPresetId(nextPresetId);
    const preset = getLlmPreset(nextPresetId);
    if (preset.id === "custom") {
      applyConfig(normalizeLlmConfig({ ...config, provider_name: "" }));
      return;
    }
    applyConfig({
      provider_name: preset.provider_name,
      base_url: preset.base_url,
      api_key: config.api_key,
      model: preset.model || config.model,
    });
  };

  const handleClear = () => {
    clearLlmConfig();
    const empty = normalizeLlmConfig(null);
    setConfig(empty);
    setPresetId("custom");
    setCheckState({ status: "idle" });
    setClearedNotice(true);
    onConfigChange?.(toRequestPayload(empty));
  };

  const handleCheckConnection = async () => {
    if (checkState.status === "checking") return;
    setCheckState({ status: "checking" });
    setClearedNotice(false);
    try {
      const res = await api.blueprint.checkLlmConnection(
        projectId,
        toRequestPayload(config)
      );
      setCheckState({
        status: "done",
        ok: Boolean(res?.ok),
        message: res?.message || (res?.ok ? "Connected." : "Connection failed."),
        latencyMs: typeof res?.latency_ms === "number" ? res.latency_ms : undefined,
        model: res?.model || undefined,
      });
    } catch (err: any) {
      setCheckState({
        status: "done",
        ok: false,
        message: err?.message || "Connection check failed.",
      });
    }
  };

  const activePreset = getLlmPreset(presetId);
  const isCustom = presetId === "custom";

  return (
    <div
      className={cn(
        "rounded-xl border border-border bg-panel space-y-3",
        compact ? "p-3" : "p-4"
      )}
    >
      <div className="flex flex-wrap items-center justify-between gap-2">
        <span className="text-xs font-bold text-obsidian-primary flex items-center gap-1.5">
          <Cpu className="w-3.5 h-3.5 text-amber-400" />
          <span>AI Provider (LLM)</span>
        </span>
        <span className="text-[10px] text-obsidian-muted">
          LLM Connection Check · screenwriter only · Saved locally; empty fields use backend .env defaults
        </span>
      </div>

      <div className="grid grid-cols-1 sm:grid-cols-2 gap-3">
        <div className="space-y-1.5">
          <label
            htmlFor={`llm-provider-${uid}`}
            className="text-[11px] font-semibold text-obsidian-primary"
          >
            Provider Name
          </label>
          <select
            id={`llm-provider-${uid}`}
            value={presetId}
            onChange={(e) => handlePresetChange(e.target.value)}
            className={inputClass}
          >
            {LLM_PRESETS.map((preset) => (
              <option key={preset.id} value={preset.id}>
                {preset.label}
              </option>
            ))}
          </select>
          {isCustom && (
            <input
              type="text"
              aria-label="Custom provider name"
              value={config.provider_name}
              placeholder="Custom provider name"
              onChange={(e) =>
                applyConfig({ ...config, provider_name: e.target.value })
              }
              className={inputClass}
            />
          )}
        </div>

        <div className="space-y-1.5">
          <label
            htmlFor={`llm-base-url-${uid}`}
            className="text-[11px] font-semibold text-obsidian-primary"
          >
            Base URL
          </label>
          <input
            id={`llm-base-url-${uid}`}
            type="url"
            value={config.base_url}
            placeholder="http://127.0.0.1:8080/v1"
            onChange={(e) => applyConfig({ ...config, base_url: e.target.value })}
            className={inputClass}
          />
        </div>

        <div className="space-y-1.5">
          <label
            htmlFor={`llm-model-${uid}`}
            className="text-[11px] font-semibold text-obsidian-primary"
          >
            Model Name
          </label>
          <input
            id={`llm-model-${uid}`}
            type="text"
            value={config.model}
            placeholder="muse"
            list={activePreset.models.length ? `llm-models-${uid}` : undefined}
            onChange={(e) => applyConfig({ ...config, model: e.target.value })}
            className={inputClass}
          />
          {activePreset.models.length > 0 && (
            <datalist id={`llm-models-${uid}`}>
              {activePreset.models.map((model) => (
                <option key={model} value={model} />
              ))}
            </datalist>
          )}
        </div>

        <div className="space-y-1.5">
          <label
            htmlFor={`llm-api-key-${uid}`}
            className="text-[11px] font-semibold text-obsidian-primary flex items-center gap-1.5"
          >
            <KeyRound className="w-3 h-3 text-amber-400" />
            <span>API Key</span>
          </label>
          <div className="relative">
            <input
              id={`llm-api-key-${uid}`}
              type={showApiKey ? "text" : "password"}
              value={config.api_key}
              placeholder="Leave empty for backend .env key"
              autoComplete="off"
              onChange={(e) => applyConfig({ ...config, api_key: e.target.value })}
              className={cn(inputClass, "pr-9")}
            />
            <button
              type="button"
              onClick={() => setShowApiKey((v) => !v)}
              aria-label={showApiKey ? "Hide API key" : "Show API key"}
              className="absolute right-1.5 top-1/2 -translate-y-1/2 p-1 rounded text-obsidian-muted hover:text-obsidian-primary"
            >
              {showApiKey ? <EyeOff className="w-3.5 h-3.5" /> : <Eye className="w-3.5 h-3.5" />}
            </button>
          </div>
        </div>
      </div>

      <div className="flex flex-wrap items-center gap-2">
        <button
          type="button"
          onClick={handleCheckConnection}
          disabled={checkState.status === "checking"}
          className="flex items-center gap-1.5 px-3 py-1.5 rounded-lg bg-canvas hover:bg-elevated border border-amber-500/40 text-amber-300 text-xs font-bold transition-colors disabled:opacity-50"
        >
          {checkState.status === "checking" ? (
            <Loader2 className="w-3.5 h-3.5 animate-spin" />
          ) : (
            <PlugZap className="w-3.5 h-3.5" />
          )}
          <span>{checkState.status === "checking" ? "Checking..." : "Check Connection"}</span>
        </button>
        <button
          type="button"
          onClick={handleClear}
          className="flex items-center gap-1.5 px-3 py-1.5 rounded-lg bg-canvas hover:bg-elevated border border-border text-obsidian-secondary text-xs font-semibold transition-colors"
        >
          <RotateCcw className="w-3.5 h-3.5" />
          <span>Clear / Reset</span>
        </button>
        {clearedNotice && (
          <span className="text-[11px] text-obsidian-muted">
            Using backend .env defaults
          </span>
        )}
      </div>

      {checkState.status === "done" && checkState.ok && (
        <div
          role="status"
          className="flex items-center gap-2 px-3 py-2 rounded-lg bg-emerald-500/10 border border-emerald-500/30 text-xs text-emerald-300"
        >
          <CheckCircle2 className="w-4 h-4 shrink-0" />
          <span>
            Connected
            {typeof checkState.latencyMs === "number" ? ` · ${checkState.latencyMs} ms` : ""}
            {checkState.model ? ` · ${checkState.model}` : ""}
            {" — "}
            {checkState.message}
          </span>
        </div>
      )}
      {checkState.status === "done" && !checkState.ok && (
        <div
          role="alert"
          className="flex items-center gap-2 px-3 py-2 rounded-lg bg-rose-500/10 border border-rose-500/30 text-xs text-rose-300"
        >
          <AlertTriangle className="w-4 h-4 shrink-0" />
          <span>{checkState.message}</span>
        </div>
      )}
    </div>
  );
}
