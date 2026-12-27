"use client";

import React, { useCallback, useEffect, useRef, useState } from "react";
import {
  AlertTriangle,
  CheckCircle2,
  Download,
  Loader2,
  RotateCw,
  X,
} from "lucide-react";
import { cn } from "@/lib/utils";
import { api } from "@/lib/api";
import {
  EXPORT_PIPELINE_VARIANTS,
  canDownloadDraftPipelineResult,
  canDownloadPipelineResult,
  getPipelineGateState,
  type BlueprintPipelineResult,
  type ExportPipelineVariant,
} from "@/lib/exportPipeline";

interface ExportPipelineModalProps {
  projectId: string;
  variant: ExportPipelineVariant;
  onClose: () => void;
  loadPayload: (variant: ExportPipelineVariant) => Promise<unknown>;
  getVerificationSidecar?: (variant: ExportPipelineVariant) => Record<string, unknown> | undefined;
}

type Phase = "loading" | "running" | "done" | "error";
type StageState = "pending" | "active" | "succeeded" | "failed" | "skipped";

export default function ExportPipelineModal({
  projectId,
  variant,
  onClose,
  loadPayload,
  getVerificationSidecar,
}: ExportPipelineModalProps) {
  const [phase, setPhase] = useState<Phase>("loading");
  const [result, setResult] = useState<BlueprintPipelineResult | null>(null);
  const [errorMessage, setErrorMessage] = useState<string | null>(null);
  const runSeq = useRef(0);

  const run = useCallback(async () => {
    const seq = ++runSeq.current;
    setPhase("loading");
    setResult(null);
    setErrorMessage(null);
    try {
      const payload = await loadPayload(variant);
      if (seq !== runSeq.current) return;
      setPhase("running");
      const sidecar = getVerificationSidecar?.(variant);
      const res = await api.export.runBlueprintPipeline(
        projectId,
        payload,
        variant,
        sidecar
      );
      if (seq !== runSeq.current) return;
      setResult(res.data);
      setPhase("done");
    } catch (err: any) {
      if (seq !== runSeq.current) return;
      setErrorMessage(err?.message || "Export pipeline failed.");
      setPhase("error");
    }
  }, [getVerificationSidecar, loadPayload, projectId, variant]);

  useEffect(() => {
    void run();
    return () => {
      runSeq.current += 1;
    };
  }, [run]);

  const busy = phase === "loading" || phase === "running";
  const canDownload = canDownloadPipelineResult(result);
  const canDownloadDraft = canDownloadDraftPipelineResult(result);
  const gateState = result ? getPipelineGateState(result) : null;
  const variantLabel =
    EXPORT_PIPELINE_VARIANTS.find((v) => v.value === variant)?.title ?? variant;

  const stageState = (name: string): StageState => {
    const stage = result?.stages.find((s) => s.name === name);
    if (stage) {
      if (stage.status === "succeeded") return "succeeded";
      if (stage.status === "skipped") return "skipped";
      return "failed";
    }
    if (phase === "running" && name === "optimizer") return "active";
    if (phase === "error" && name === "optimizer") return "failed";
    return "pending";
  };

  const handleDownload = (asDraft = false) => {
    if (!result || !result.result_payload) return;
    if (!asDraft && !canDownload) return;
    const blob = new Blob([JSON.stringify(result.result_payload, null, 2)], {
      type: "application/json",
    });
    const url = URL.createObjectURL(blob);
    const link = document.createElement("a");
    link.href = url;
    link.download = asDraft
      ? `storyline-${variant}-${projectId}-draft.json`
      : `storyline-${variant}-${projectId}.json`;
    document.body.appendChild(link);
    link.click();
    link.remove();
    URL.revokeObjectURL(url);
  };

  const renderStage = (name: string, label: string) => {
    const state = stageState(name);
    return (
      <div className="flex items-center gap-2 text-xs">
        {state === "active" ? (
          <Loader2 className="w-4 h-4 shrink-0 animate-spin text-amber-400" />
        ) : state === "succeeded" ? (
          <CheckCircle2 className="w-4 h-4 shrink-0 text-emerald-400" />
        ) : state === "failed" ? (
          <AlertTriangle className="w-4 h-4 shrink-0 text-rose-400" />
        ) : (
          <span className="w-4 h-4 shrink-0 rounded-full border border-border" />
        )}
        <span
          className={cn(
            "font-semibold",
            state === "pending" || state === "skipped"
              ? "text-obsidian-muted"
              : "text-obsidian-primary"
          )}
        >
          {label}
        </span>
        <span className="text-obsidian-muted capitalize">{state}</span>
        {name === "validator" && result && (
          <span
            className={cn(
              "ml-auto font-mono font-bold",
              result.certified
                ? "text-emerald-300"
                : gateState === "draft_gate"
                ? "text-amber-300"
                : "text-rose-300"
            )}
          >
            {result.score}/100
          </span>
        )}
      </div>
    );
  };

  return (
    <div
      className="fixed inset-0 z-50 flex items-center justify-center bg-black/60 p-4"
      role="dialog"
      aria-modal="true"
      aria-label={`Export pipeline: ${variantLabel}`}
      onClick={(e) => {
        if (e.target === e.currentTarget) onClose();
      }}
    >
      <div className="w-full max-w-lg rounded-2xl border border-border bg-panel p-4 shadow-xl">
        <div className="flex items-center justify-between gap-2">
          <span className="text-sm font-bold text-obsidian-primary">
            Export JSON — {variantLabel}
          </span>
          <button
            type="button"
            onClick={onClose}
            aria-label="Close export pipeline"
            className="p-1 rounded text-obsidian-muted hover:text-obsidian-primary hover:bg-elevated"
          >
            <X className="w-4 h-4" />
          </button>
        </div>

        <div className="mt-3 space-y-2 rounded-lg bg-canvas border border-border p-3">
          {renderStage("optimizer", "Optimizer")}
          {renderStage("validator", "Validator")}
          {phase === "loading" && (
            <p className="text-[11px] text-obsidian-muted">Loading export payload…</p>
          )}
        </div>

        {phase === "error" && (
          <div
            role="alert"
            className="mt-3 flex items-start gap-2 px-3 py-2 rounded-lg bg-rose-500/10 border border-rose-500/30 text-xs text-rose-300"
          >
            <AlertTriangle className="w-4 h-4 shrink-0 mt-0.5" />
            <span>{errorMessage}</span>
          </div>
        )}

        {result && !result.certified && (
          <div className="mt-3 space-y-1">
            <p className="text-xs font-bold text-amber-300">
              {gateState === "draft_gate"
                ? `Structural validation passed (${result.score}/100) — Draft / Unverified gate active. Certified download requires a complete, judge-evaluated project; draft download remains available.`
                : `Validation failed — score ${result.score}/100. Certified download is blocked; draft download remains available.`}
            </p>
            {result.validator.issues.length > 0 && (
              <div className="max-h-48 overflow-y-auto overscroll-contain rounded-lg bg-canvas border border-border p-2 space-y-1">
                {result.validator.issues.map((issue, idx) => (
                  <div
                    key={`${issue.code}-${idx}`}
                    className={cn(
                      "text-[11px]",
                      issue.severity === "warning" ? "text-amber-200" : "text-rose-200"
                    )}
                  >
                    <span className="font-mono font-bold">{issue.code}</span>{" "}
                    <span className="text-obsidian-muted">({issue.path})</span> — {issue.message}
                  </div>
                ))}
              </div>
            )}
          </div>
        )}

        {result && result.certified && (
          <div
            role="status"
            className="mt-3 flex items-center gap-2 px-3 py-2 rounded-lg bg-emerald-500/10 border border-emerald-500/30 text-xs text-emerald-300"
          >
            <CheckCircle2 className="w-4 h-4 shrink-0" />
            <span>
              Certified {result.score}/100 — {result.validator.scene_count} scene
              {result.validator.scene_count === 1 ? "" : "s"} ready to download.
            </span>
          </div>
        )}

        <div className="mt-4 flex items-center justify-end gap-2">
          <button
            type="button"
            onClick={() => void run()}
            disabled={busy}
            className="flex items-center gap-1.5 px-3 py-1.5 rounded-lg bg-canvas hover:bg-elevated border border-border text-obsidian-secondary text-xs font-semibold transition-colors disabled:opacity-50"
          >
            <RotateCw className="w-3.5 h-3.5" />
            <span>Retry</span>
          </button>
          <button
            type="button"
            onClick={onClose}
            className="px-3 py-1.5 rounded-lg bg-canvas hover:bg-elevated border border-border text-obsidian-secondary text-xs font-semibold transition-colors"
          >
            Close
          </button>
          {canDownloadDraft && !canDownload && (
            <button
              type="button"
              onClick={() => handleDownload(true)}
              title="Download unverified draft JSON"
              className="flex items-center gap-1.5 px-3 py-1.5 rounded-lg bg-canvas hover:bg-elevated border border-amber-500/40 text-amber-300 text-xs font-bold transition-colors"
            >
              <Download className="w-3.5 h-3.5" />
              <span>Download Draft</span>
            </button>
          )}
          <button
            type="button"
            onClick={() => handleDownload(false)}
            disabled={!canDownload}
            title={
              canDownload
                ? "Download certified optimized JSON"
                : "Enabled only after Optimizer succeeds, Validator passes (100/100), and independent evaluation is certified"
            }
            className="flex items-center gap-1.5 px-3 py-1.5 rounded-lg bg-amber-500 hover:bg-amber-600 text-canvas text-xs font-bold transition-colors disabled:opacity-50 disabled:cursor-not-allowed"
          >
            <Download className="w-3.5 h-3.5" />
            <span>Download Certified</span>
          </button>
        </div>
      </div>
    </div>
  );
}
