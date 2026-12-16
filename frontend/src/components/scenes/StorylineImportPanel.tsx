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

interface StorylineImportPanelProps {
  projectId: string;
  totalScenes?: number;
  rosterNames?: string[];
  onImported?: () => void | Promise<void>;
}

export interface StorylinePreview {
  sceneCount: number;
  errors: string[];
  warnings: string[];
  matchedCharacters: string[];
  unknownCharacters: string[];
  rosterKnown: boolean;
}

/**
 * Client-side pre-validation preview (mirrors the backend rules in
 * storyline_template.validate_storyline): scenes array, integer
 * scene_number values, contiguous 1..N, and characters_present against
 * the project roster when known. Pure — unit-testable without the DOM.
 */
export function previewStoryline(
  storyline: unknown,
  rosterNames?: string[]
): StorylinePreview {
  const errors: string[] = [];
  const warnings: string[] = [];
  const roster = (rosterNames || []).filter((n) => n && n.trim());
  const rosterKnown = roster.length > 0;
  const rosterByLower = new Map(roster.map((n) => [n.trim().toLowerCase(), n.trim()]));

  if (!storyline || typeof storyline !== "object" || Array.isArray(storyline)) {
    return {
      sceneCount: 0,
      errors: ["Storyline JSON must be an object with a \"scenes\" array."],
      warnings,
      matchedCharacters: [],
      unknownCharacters: [],
      rosterKnown,
    };
  }

  const scenes = (storyline as Record<string, unknown>).scenes;
  if (!Array.isArray(scenes) || scenes.length === 0) {
    return {
      sceneCount: 0,
      errors: ["No scenes found: \"scenes\" must be a non-empty array."],
      warnings,
      matchedCharacters: [],
      unknownCharacters: [],
      rosterKnown,
    };
  }

  const numbers: number[] = [];
  const present = new Set<string>();
  const unknown = new Set<string>();

  scenes.forEach((rawScene, idx) => {
    if (!rawScene || typeof rawScene !== "object" || Array.isArray(rawScene)) {
      errors.push(`scene at position ${idx + 1}: must be an object.`);
      return;
    }
    const scene = rawScene as Record<string, unknown>;
    const n = scene.scene_number;
    if (typeof n !== "number" || !Number.isInteger(n)) {
      errors.push(`scene at position ${idx + 1}: scene_number must be an integer.`);
    } else {
      numbers.push(n);
    }
    const chars = scene.characters_present;
    if (chars !== undefined && !Array.isArray(chars)) {
      errors.push(`scene ${typeof n === "number" ? n : idx + 1}: 'characters_present' must be a list of character names.`);
    } else if (Array.isArray(chars)) {
      for (const entry of chars) {
        if (typeof entry !== "string" || !entry.trim()) {
          errors.push(`scene ${typeof n === "number" ? n : idx + 1}: 'characters_present' entries must be non-empty strings.`);
          continue;
        }
        const name = entry.trim();
        if (!rosterKnown) {
          present.add(name);
        } else if (rosterByLower.has(name.toLowerCase())) {
          present.add(rosterByLower.get(name.toLowerCase()) as string);
        } else {
          unknown.add(name);
        }
      }
    }
  });

  const total = scenes.length;
  const duplicates = [...new Set(numbers.filter((n, i) => numbers.indexOf(n) !== i))].sort(
    (a, b) => a - b
  );
  if (duplicates.length > 0) {
    errors.push(`duplicate scene_number(s): ${duplicates.join(", ")}.`);
  }
  const numberSet = new Set(numbers);
  const missing = Array.from({ length: total }, (_, i) => i + 1).filter(
    (n) => !numberSet.has(n)
  );
  if (missing.length > 0) {
    errors.push(
      `missing scene_number(s) ${missing.join(", ")}: scenes must be contiguous 1..${total} with no gaps.`
    );
  }
  const outOfRange = [...new Set(numbers.filter((n) => n < 1 || n > total))].sort(
    (a, b) => a - b
  );
  if (outOfRange.length > 0) {
    errors.push(`scene_number(s) out of range 1..${total}: ${outOfRange.join(", ")}.`);
  }

  if (!rosterKnown) {
    warnings.push(
      "Character roster unknown — matched/unknown preview is unavailable; the server will validate names on import."
    );
  } else if (unknown.size > 0) {
    errors.push(
      `Unknown character(s) in characters_present (not in project roster): ${[...unknown].sort().join(", ")}.`
    );
  }

  return {
    sceneCount: scenes.length,
    errors,
    warnings,
    matchedCharacters: [...present].sort(),
    unknownCharacters: [...unknown].sort(),
    rosterKnown,
  };
}

type PanelState =
  | { status: "idle" }
  | { status: "downloading" }
  | { status: "ready"; storyline: unknown; fileName: string; preview: StorylinePreview }
  | { status: "importing"; storyline: unknown; fileName: string; preview: StorylinePreview }
  | { status: "done"; totalScenes: number; matched: string[]; warnings: string[] }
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
      const blob = new Blob([JSON.stringify(template, null, 2)], {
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
    let text: string;
    try {
      text = await file.text();
    } catch {
      setState({ status: "error", message: `Could not read file "${file.name}".` });
      return;
    }
    let parsed: unknown;
    try {
      parsed = JSON.parse(text);
    } catch (err: any) {
      setState({
        status: "error",
        message: `Malformed JSON in "${file.name}": ${err?.message || "invalid JSON"}. Fix the file and try again.`,
      });
      return;
    }
    const filePreview = previewStoryline(parsed, rosterNames);
    setState({
      status: "ready",
      storyline: parsed,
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
      const res = await api.blueprint.importStoryline(projectId, pendingStoryline);
      const data = res?.data;
      setState({
        status: "done",
        totalScenes: data?.total_scenes ?? preview.sceneCount,
        matched: data?.characters_matched ?? preview.matchedCharacters,
        warnings: data?.warnings ?? [],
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
  };

  const isBusy = state.status === "downloading" || state.status === "importing";
  const canConfirm = Boolean(pendingStoryline) && preview !== null && preview.errors.length === 0 && !isBusy;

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
          <p className="text-obsidian-muted">
            {preview.sceneCount > 0
              ? `Scene numbers must be contiguous 1..${preview.sceneCount} with no gaps or duplicates.`
              : "No scenes detected."}
          </p>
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
