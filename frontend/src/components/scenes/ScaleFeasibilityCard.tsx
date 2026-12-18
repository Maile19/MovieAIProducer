"use client";

import React from "react";
import { AlertTriangle, CheckCircle2, Clock, Film, Gauge } from "lucide-react";
import { cn } from "@/lib/utils";
import {
  formatScaleTierLabel,
  type ScaleFeasibility,
  type ScalePaddingRisk,
} from "@/lib/storyboardScale";

interface ScaleFeasibilityCardProps {
  report: ScaleFeasibility;
  acknowledged: boolean;
  onAcknowledgedChange: (value: boolean) => void;
  disabled?: boolean;
}

const RISK_STYLES: Record<ScalePaddingRisk, string> = {
  LOW: "bg-emerald-500/15 text-emerald-300 border-emerald-500/30",
  MEDIUM: "bg-amber-500/15 text-amber-300 border-amber-500/30",
  HIGH: "bg-orange-500/15 text-orange-300 border-orange-500/30",
  CRITICAL: "bg-rose-500/15 text-rose-300 border-rose-500/30",
};

function formatRuntime(report: ScaleFeasibility): string {
  const sec = report.estimatedRuntimeSec;
  if (sec >= 60) {
    const min = Math.floor(sec / 60);
    const rem = Math.round(sec % 60);
    return `~${min} min ${rem}s (${Math.round(sec)}s)`;
  }
  return `~${Math.round(sec)}s`;
}

/**
 * Scale & Duration Feasibility Card (pre-generation preflight).
 *
 * Shows estimated runtime, format tier, feasibility score, and padding
 * risk for the selected scale BEFORE treatment/scene generation. The
 * explicit acknowledgement checkbox appears only when the backend gate
 * would block (HIGH/CRITICAL padding risk, or 400+ saga scale without an
 * arc manifest). Stale preset-scale mismatches are surfaced here as an
 * audit note; generation recalibrates act bounds/retention/cold-open to
 * the requested total and persists the scale_contract on the treatment.
 */
export default function ScaleFeasibilityCard({
  report,
  acknowledged,
  onAcknowledgedChange,
  disabled,
}: ScaleFeasibilityCardProps) {
  const blocked = report.isBlocked;
  const needsConfirmation = report.requiresAcknowledgement;
  const showWarnings = report.warnings.slice(0, 3);
  const showAdjustments = report.recommendedAdjustments.slice(0, 2);

  return (
    <div
      className={cn(
        "p-4 rounded-xl border space-y-3",
        blocked
          ? "bg-rose-500/5 border-rose-500/40"
          : report.paddingRisk === "MEDIUM"
          ? "bg-amber-500/5 border-amber-500/30"
          : "bg-canvas border-border"
      )}
      data-testid="scale-feasibility-card"
    >
      <div className="flex items-center justify-between gap-2 flex-wrap">
        <span className="text-xs font-semibold text-obsidian-primary flex items-center gap-1.5">
          <Gauge className="w-3.5 h-3.5 text-amber-400" />
          <span>Scale &amp; Duration Feasibility</span>
          <span className="text-obsidian-muted font-normal">
            ({report.totalScenes} scenes)
          </span>
        </span>
        <span
          className={cn(
            "text-[10px] px-2 py-0.5 rounded-full border font-bold",
            RISK_STYLES[report.paddingRisk]
          )}
        >
          {report.paddingRisk} padding risk
        </span>
      </div>

      <div className="grid grid-cols-2 md:grid-cols-4 gap-2 text-center">
        <div className="p-2 rounded-lg bg-panel border border-border">
          <div className="flex items-center justify-center gap-1 text-[10px] text-obsidian-muted">
            <Clock className="w-3 h-3" /> Estimated runtime
          </div>
          <div className="text-xs font-bold text-obsidian-primary mt-0.5">
            {formatRuntime(report)}
          </div>
        </div>
        <div className="p-2 rounded-lg bg-panel border border-border">
          <div className="flex items-center justify-center gap-1 text-[10px] text-obsidian-muted">
            <Film className="w-3 h-3" /> Format tier
          </div>
          <div className="text-xs font-bold text-obsidian-primary mt-0.5">
            {formatScaleTierLabel(report.formatTier)}
          </div>
        </div>
        <div className="p-2 rounded-lg bg-panel border border-border">
          <div className="text-[10px] text-obsidian-muted">Feasibility score</div>
          <div className="text-xs font-bold text-obsidian-primary mt-0.5">
            {report.feasibilityScore}/100
          </div>
          <div className="h-1.5 mt-1 rounded-full bg-elevated overflow-hidden">
            <div
              className={cn(
                "h-full rounded-full",
                report.feasibilityScore >= 75
                  ? "bg-emerald-400"
                  : report.feasibilityScore >= 55
                  ? "bg-amber-400"
                  : "bg-rose-400"
              )}
              style={{ width: `${report.feasibilityScore}%` }}
            />
          </div>
        </div>
        <div className="p-2 rounded-lg bg-panel border border-border">
          <div className="text-[10px] text-obsidian-muted">Narrative capacity</div>
          <div className="text-xs font-bold text-obsidian-primary mt-0.5">
            {report.capacityThreads} / {report.requiredThreads} threads
          </div>
          <div className="text-[9px] text-obsidian-muted">
            {report.castThreadsAssumed
              ? "cast not registered yet (assumed)"
              : `${report.castCount} cast`}
          </div>
        </div>
      </div>

      {report.presetScaleOverridden && report.presetTotalScenes != null && (
        <div className="flex items-start gap-2 px-3 py-2 rounded-lg bg-amber-500/10 border border-amber-500/30 text-[11px] text-amber-200">
          <AlertTriangle className="w-3.5 h-3.5 shrink-0 mt-0.5" />
          <span>
            Preset scale {report.presetTotalScenes} scenes overridden by the
            requested {report.totalScenes} — act bounds, retention anchors,
            and the cold-open span are recalibrated to {report.totalScenes}{" "}
            scenes (audited in scale_contract).
          </span>
        </div>
      )}

      {showWarnings.length > 0 && (
        <ul className="space-y-1">
          {showWarnings.map((warning) => (
            <li
              key={warning.code}
              className="text-[11px] text-obsidian-secondary flex items-start gap-1.5"
            >
              <AlertTriangle className="w-3 h-3 shrink-0 mt-0.5 text-amber-400" />
              <span>{warning.message}</span>
            </li>
          ))}
        </ul>
      )}

      {showAdjustments.length > 0 && (
        <ul className="space-y-1">
          {showAdjustments.map((adjustment) => (
            <li key={adjustment} className="text-[11px] text-obsidian-secondary">
              • {adjustment}
            </li>
          ))}
        </ul>
      )}

      {needsConfirmation && (
        <label className="flex items-start gap-2 px-3 py-2 rounded-lg bg-rose-500/10 border border-rose-500/30 cursor-pointer">
          <input
            type="checkbox"
            checked={acknowledged}
            disabled={disabled}
            onChange={(e) => onAcknowledgedChange(e.target.checked)}
            className="mt-0.5 accent-rose-400"
            data-testid="scale-stretch-acknowledgement"
          />
          <span className="text-[11px] text-rose-200">
            {report.requiresArcManifest && report.paddingRisk === "LOW"
              ? `Acknowledge this ${report.totalScenes}-scene saga scale (explicit arc/episode manifest auto-proposed in the scale contract) and the anti-padding / anti-looping directives.`
              : `Acknowledge the ${report.paddingRisk} padding risk of stretching this story to ${report.totalScenes} scenes, with anti-padding / anti-looping directives injected into treatment and scene prompts.`}
          </span>
        </label>
      )}

      {!needsConfirmation && acknowledged && report.paddingRisk !== "LOW" && (
        <div className="flex items-center gap-1.5 text-[11px] text-emerald-300">
          <CheckCircle2 className="w-3.5 h-3.5" />
          Scale stretch acknowledged — anti-looping directives apply.
        </div>
      )}

      <p className="text-[10px] text-obsidian-muted">
        The backend re-evaluates this contract with the locked cast registry
        before treatment, act, and scene generation (409
        SCALE_FEASIBILITY_RISK without acknowledgement).
      </p>
    </div>
  );
}
