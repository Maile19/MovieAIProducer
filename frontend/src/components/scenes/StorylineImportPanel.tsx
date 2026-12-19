"use client";

import React, { useId, useMemo, useState } from "react";
import {
  AlertTriangle,
  CheckCircle2,
  Download,
  FileJson,
  Loader2,
  Upload,
  UploadCloud,
  X,
} from "lucide-react";
import { cn } from "@/lib/utils";
import { api } from "@/lib/api";
import {
  normalizeStorylinePayload,
  parseStorylineJson,
  previewStoryline,
  storylinePreviewBanner,
  type StorylinePreview,
} from "@/lib/storylineImport";

interface StorylineImportPanelProps {
  projectId: string;
  totalScenes?: number;
  rosterNames?: string[];
  onImported?: () => void | Promise<void>;
}

export type { StorylinePreview } from "@/lib/storylineImport";
export { previewStoryline } from "@/lib/storylineImport";

type PanelState =
  | { status: "idle" }
  | { status: "downloading" }
  | { status: "ready"; storyline: unknown; fileName: string; preview: StorylinePreview }
  | { status: "importing"; storyline: unknown; fileName: string; preview: StorylinePreview }
  | { status: "done"; totalScenes: number; matched: string[]; warnings: string[]; rosterSynced?: string[] }
  | { status: "error"; message: string; storyline?: unknown; fileName?: string; preview?: StorylinePreview };

export default function StorylineImportPanel({
  projectId,
  totalScenes,
  rosterNames,
  onImported,
}: StorylineImportPanelProps) {
  const uid = useId().replace(/[^a-zA-Z0-9]/g, "");
  const [state, setState] = useState<PanelState>({ status: "idle" });
  const [dragActive, setDragActive] = useState(false);
  const [downloadError, setDownloadError] = useState<string | null>(null);
  const [autoSyncRoster, setAutoSyncRoster] = useState(false);

  const preview = useMemo<StorylinePreview | null>(() => {
    if (state.status === "ready" || state.status === "importing") return state.preview;
    if (state.status === "error" && state.preview) return state.preview;
    return null;
  }, [state]);

  const pendingStoryline =
    state.status === "ready" || state.status === "importing" || state.status === "error"
      ? state.storyline ?? null
      : null;

  const handleDownloadTemplate = async () => {
    setDownloadError(null);
    setState((prev) => (prev.status === "downloading" ? prev : { status: "downloading" }));
    try {
      const template = await api.blueprint.getStorylineTemplate(projectId, totalScenes);
      // Download the canonical root shape even if the API ever wraps it.
      const downloadable =
        normalizeStorylinePayload(template).storyline ?? template;
      const blob = new Blob([JSON.stringify(downloadable, null, 2)], {
        type: "application/json",
      });
      const url = URL.createObjectURL(blob);
      const anchor = document.createElement("a");
      anchor.href = url;
      anchor.download = `movieai-storyline-template-${projectId}.json`;
      document.body.appendChild(anchor);
      anchor.click();
      anchor.remove();
      URL.revokeObjectURL(url);
      setState({ status: "idle" });
    } catch (err: any) {
      setDownloadError(err?.message || "Failed to download storyline template.");
      setState({ status: "idle" });
    }
  };

  const readStorylineFile = async (file: File) => {
    setDownloadError(null);
    setAutoSyncRoster(false);
    let text: string;
    try {
      text = await file.text();
    } catch {
      setState({ status: "error", message: `Could not read file "${file.name}".` });
      return;
    }
    const parsedResult = parseStorylineJson(text);
    if (!parsedResult.ok) {
      setState({
        status: "error",
        message: `Malformed JSON in "${file.name}": ${parsedResult.error}`,
      });
      return;
    }
    const parsed = parsedResult.storyline;
    const filePreview = previewStoryline(parsed, rosterNames);
    if (process.env.NODE_ENV === "development") {
      console.debug("[storyline-import] preview", {
        sceneCount: filePreview.sceneCount,
        detectedKeys: filePreview.detectedKeys,
        envelopePath: filePreview.envelopePath,
        rawSceneType: filePreview.rawSceneType,
        inspectedPaths: filePreview.inspectedPaths,
        errors: filePreview.errors,
      });
    }
    // Send the normalized (unwrapped, canonically derived) storyline so
    // the server validates exactly what the preview showed.
    const normalized = normalizeStorylinePayload(parsed);
    setState({
      status: "ready",
      storyline: normalized.storyline ?? parsed,
      fileName: file.name,
      preview: filePreview,
    });
  };

  const handleDrop = (e: React.DragEvent) => {
    e.preventDefault();
    setDragActive(false);
    const file = e.dataTransfer.files?.[0];
    if (file) void readStorylineFile(file);
  };

  const handleConfirmImport = async () => {
    if (!pendingStoryline || !preview || preview.errors.length > 0) return;
    setState({
      status: "importing",
      storyline: pendingStoryline,
      fileName: state.status === "ready" || state.status === "importing" || state.status === "error" ? state.fileName || "storyline.json" : "storyline.json",
      preview,
    });
    try {
      const res = await api.blueprint.importStoryline(projectId, pendingStoryline, {
        autoSyncRoster,
      });
      const data = res?.data;
      setState({
        status: "done",
        totalScenes: data?.total_scenes ?? preview.sceneCount,
        matched: data?.characters_matched ?? preview.matchedCharacters,
        warnings: data?.warnings ?? [],
        rosterSynced: data?.roster_synced ?? [],
      });
      await onImported?.();
    } catch (err: any) {
      const detail = err?.detail;
      const serverErrors: string[] = Array.isArray(detail?.errors)
        ? detail.errors
        : err?.message
          ? [err.message]
          : ["Import failed."];
      setState({
        status: "error",
        message: serverErrors.join(" "),
        storyline: pendingStoryline,
        fileName: "storyline.json",
        preview: {
          ...preview,
          errors: serverErrors,
          warnings: Array.isArray(detail?.warnings) ? detail.warnings : preview.warnings,
        },
      });
    }
  };

  const handleReset = () => {
    setState({ status: "idle" });
    setDownloadError(null);
    setAutoSyncRoster(false);
  };

  const isBusy = state.status === "downloading" || state.status === "importing";
  const canConfirm = Boolean(pendingStoryline) && preview !== null && preview.errors.length === 0 && !isBusy;
  const banner = preview ? storylinePreviewBanner(preview) : null;

  return (
    <div className="rounded-xl border border-border bg-panel p-4 space-y-3">
      <div className="flex flex-wrap items-center justify-between gap-2">
        <span className="text-xs font-bold text-obsidian-primary flex items-center gap-1.5">
          <FileJson className="w-3.5 h-3.5 text-amber-400" />
          <span>Storyline JSON Template &amp; Import</span>
        </span>
        <button
          type="button"
          onClick={handleDownloadTemplate}
          disabled={isBusy}
          className="flex items-center gap-1.5 px-3 py-1.5 rounded-lg bg-canvas hover:bg-elevated border border-amber-500/40 text-amber-300 text-xs font-bold transition-colors disabled:opacity-50"
        >
          {state.status === "downloading" ? (
            <Loader2 className="w-3.5 h-3.5 animate-spin" />
          ) : (
            <Download className="w-3.5 h-3.5" />
          )}
          <span>Download Storyline JSON Template</span>
        </button>
      </div>

      {downloadError && (
        <div role="alert" className="flex items-center gap-2 px-3 py-2 rounded-lg bg-rose-500/10 border border-rose-500/30 text-xs text-rose-300">
          <AlertTriangle className="w-4 h-4 shrink-0" />
          <span>{downloadError}</span>
        </div>
      )}

      <div
        onDragOver={(e) => {
          e.preventDefault();
          setDragActive(true);
        }}
        onDragLeave={() => setDragActive(false)}
        onDrop={handleDrop}
        className={cn(
          "rounded-xl border-2 border-dashed p-4 text-center space-y-2 transition-colors",
          dragActive
            ? "border-amber-500/70 bg-amber-500/10"
            : "border-border bg-canvas/60"
        )}
      >
        <UploadCloud className="w-6 h-6 mx-auto text-amber-400" />
        <p className="text-xs text-obsidian-secondary">
          Drag &amp; drop a filled storyline JSON file here, or
        </p>
        <label
          htmlFor={`storyline-file-${uid}`}
          className="inline-flex items-center gap-1.5 px-3 py-1.5 rounded-lg bg-amber-500 hover:bg-amber-600 text-canvas text-xs font-bold cursor-pointer transition-colors"
        >
          <Upload className="w-3.5 h-3.5" />
          <span>Upload / Import JSON</span>
        </label>
        <input
          id={`storyline-file-${uid}`}
          type="file"
          accept=".json,application/json"
          className="hidden"
          onChange={(e) => {
            const file = e.target.files?.[0];
            if (file) void readStorylineFile(file);
            e.target.value = "";
          }}
        />
      </div>

      {state.status === "error" && (
        <div role="alert" className="flex items-start gap-2 px-3 py-2 rounded-lg bg-rose-500/10 border border-rose-500/30 text-xs text-rose-300">
          <AlertTriangle className="w-4 h-4 shrink-0 mt-0.5" />
          <span>{state.message}</span>
        </div>
      )}

      {preview && (
        <div className="rounded-lg bg-canvas border border-border p-3 space-y-2 text-xs">
          <div className="flex items-center justify-between gap-2">
            <span className="font-bold text-obsidian-primary">
              Import Preview — {preview.sceneCount} scene{preview.sceneCount === 1 ? "" : "s"} detected
            </span>
            {(state.status === "ready" || state.status === "error") && (
              <button
                type="button"
                onClick={handleReset}
                aria-label="Clear selected storyline file"
                className="p-1 rounded text-obsidian-muted hover:text-obsidian-primary hover:bg-elevated"
              >
                <X className="w-3.5 h-3.5" />
              </button>
            )}
          </div>
          {banner &&
            (banner.tone === "idle" ? (
              <p className="text-obsidian-muted">{banner.text}</p>
            ) : (
              <div
                role={banner.tone === "error" ? "alert" : "status"}
                className={cn(
                  "flex items-start gap-1.5 rounded-md px-2 py-1.5",
                  banner.tone === "pass" && "bg-emerald-500/10 text-emerald-300",
                  banner.tone === "warning" && "bg-amber-500/10 text-amber-300",
                  banner.tone === "error" && "bg-rose-500/10 text-rose-300"
                )}
              >
                {banner.tone === "pass" ? (
                  <CheckCircle2 className="w-3.5 h-3.5 shrink-0 mt-0.5" />
                ) : (
                  <AlertTriangle className="w-3.5 h-3.5 shrink-0 mt-0.5" />
                )}
                <span>{banner.text}</span>
              </div>
            ))}
          {preview.sceneCount === 0 && (
            <p className="text-obsidian-muted font-mono text-[11px] break-all">
              Diagnostics — keys: [{preview.detectedKeys.join(", ") || "none"}] · envelope:{" "}
              {preview.envelopePath ?? "none"} · scenes: {preview.rawSceneType} · inspected:{" "}
              {preview.inspectedPaths.join(" → ")}
            </p>
          )}
          {preview.rosterKnown ? (
            <p className="text-obsidian-secondary">
              Characters matched: {preview.matchedCharacters.length > 0 ? preview.matchedCharacters.join(", ") : "none"}
              {preview.unknownCharacters.length > 0 && (
                <span className="text-rose-300">
                  {" · "}Unknown: {preview.unknownCharacters.join(", ")}
                </span>
              )}
            </p>
          ) : (
            <p className="text-amber-300">
              Character roster unknown — preview shows scene count only; the server validates names on import.
            </p>
          )}
          {preview.unknownCharacters.length > 0 && (
            <label className="flex items-start gap-2 text-amber-200 cursor-pointer">
              <input
                type="checkbox"
                checked={autoSyncRoster}
                onChange={(e) => setAutoSyncRoster(e.target.checked)}
                disabled={isBusy}
                className="mt-0.5"
              />
              <span>
                Auto-sync roster: add {preview.unknownCharacters.join(", ")} to the
                project cast on import (otherwise the names are kept in scenes as-is).
              </span>
            </label>
          )}
          {preview.errors.map((error) => (
            <div key={error} className="flex items-start gap-1.5 text-rose-300">
              <AlertTriangle className="w-3.5 h-3.5 shrink-0 mt-0.5" />
              <span>{error}</span>
            </div>
          ))}
          {preview.warnings.map((warning) => (
            <div key={warning} className="flex items-start gap-1.5 text-amber-300">
              <AlertTriangle className="w-3.5 h-3.5 shrink-0 mt-0.5" />
              <span>{warning}</span>
            </div>
          ))}
        </div>
      )}

      {state.status === "done" && (
        <div role="status" className="space-y-1.5">
          <div className="flex items-center gap-2 px-3 py-2 rounded-lg bg-emerald-500/10 border border-emerald-500/30 text-xs text-emerald-300">
            <CheckCircle2 className="w-4 h-4 shrink-0" />
            <span>
              Imported {state.totalScenes} scene{state.totalScenes === 1 ? "" : "s"}.
              {state.matched.length > 0 ? ` Matched: ${state.matched.join(", ")}.` : ""}
              {state.rosterSynced && state.rosterSynced.length > 0
                ? ` Roster synced: ${state.rosterSynced.join(", ")}.`
                : ""}
            </span>
          </div>
          {state.warnings.map((warning) => (
            <div key={warning} className="flex items-start gap-1.5 px-3 text-xs text-amber-300">
              <AlertTriangle className="w-3.5 h-3.5 shrink-0 mt-0.5" />
              <span>{warning}</span>
            </div>
          ))}
        </div>
      )}

      <div className="flex items-center justify-end gap-2">
        {pendingStoryline && (
          <button
            type="button"
            onClick={handleReset}
            disabled={isBusy}
            className="px-3 py-1.5 rounded-lg bg-canvas hover:bg-elevated border border-border text-obsidian-secondary text-xs font-semibold transition-colors disabled:opacity-50"
          >
            Cancel
          </button>
        )}
        <button
          type="button"
          onClick={handleConfirmImport}
          disabled={!canConfirm}
          className="flex items-center gap-1.5 px-4 py-1.5 rounded-lg bg-amber-500 hover:bg-amber-600 text-canvas text-xs font-bold transition-colors disabled:opacity-50"
        >
          {state.status === "importing" ? (
            <Loader2 className="w-3.5 h-3.5 animate-spin" />
          ) : (
            <Upload className="w-3.5 h-3.5" />
          )}
          <span>{state.status === "importing" ? "Importing..." : "Confirm Import"}</span>
        </button>
      </div>
    </div>
  );
}
