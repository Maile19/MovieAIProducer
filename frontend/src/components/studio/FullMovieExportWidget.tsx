"use client";

import React, { useCallback, useEffect, useState } from "react";
import { api, FullMovieExportStatus } from "@/lib/api";
import { AlertTriangle, CheckCircle2, Download, Film, Loader2 } from "lucide-react";

interface FullMovieExportWidgetProps {
  projectId: string;
}

export default function FullMovieExportWidget({ projectId }: FullMovieExportWidgetProps) {
  const [readiness, setReadiness] = useState<{ ready: number; total: number } | null>(null);
  const [exportStatus, setExportStatus] = useState<FullMovieExportStatus | null>(null);
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState<string | null>(null);

  const loadReadiness = useCallback(async () => {
    try {
      setReadiness(await api.exports.readiness(projectId));
    } catch (loadError) {
      setError(loadError instanceof Error ? loadError.message : "Gagal memuat kesiapan scene");
    }
  }, [projectId]);

  useEffect(() => {
    void loadReadiness();
  }, [loadReadiness]);

  const handleExport = async () => {
    setBusy(true);
    setError(null);
    setExportStatus(null);
    try {
      await api.exports.start(projectId);
      for (let attempt = 0; attempt < 40; attempt += 1) {
        const status = await api.exports.status(projectId);
        setExportStatus(status);
        if (status.status === "completed" || status.status === "failed") {
          await loadReadiness();
          break;
        }
        await new Promise((resolve) => setTimeout(resolve, 1500));
      }
    } catch (exportError) {
      setError(exportError instanceof Error ? exportError.message : "Gagal mengekspor film");
    } finally {
      setBusy(false);
    }
  };

  const ready = readiness?.ready ?? 0;
  const total = readiness?.total ?? 0;

  return (
    <div className="flex flex-col gap-2 p-3 rounded-xl bg-panel border border-border shadow-studio min-w-[240px]">
      <div className="flex items-center justify-between gap-3">
        <div className="flex items-center gap-2">
          <Film className="w-4 h-4 text-amber-400" />
          <span className="text-xs font-bold text-obsidian-primary">Export Full Movie</span>
        </div>
        <span className="text-[10px] font-mono text-obsidian-muted">
          {ready} / {total} Scenes Ready
        </span>
      </div>

      {exportStatus && (
        <div className="space-y-1 text-[10px] font-mono">
          <div className="flex items-center gap-1.5 text-emerald-400">
            <CheckCircle2 className="w-3 h-3" />
            <span>Export {exportStatus.status} · {exportStatus.export_mode}</span>
          </div>
          <div className="text-obsidian-muted">
            {exportStatus.scene_count} scene · stream-copy tanpa re-encoding
          </div>
        </div>
      )}

      {error && (
        <div className="flex items-start gap-1.5 text-[10px] text-red-300">
          <AlertTriangle className="w-3 h-3 shrink-0 mt-0.5" /> {error}
        </div>
      )}

      <div className="flex flex-wrap gap-2">
        <button
          type="button"
          disabled={busy || ready === 0}
          onClick={() => void handleExport()}
          className="inline-flex items-center gap-1.5 px-3 py-1.5 rounded bg-amber-500 hover:bg-amber-600 text-canvas font-bold text-[10px] disabled:opacity-40"
        >
          {busy ? <Loader2 className="w-3 h-3 animate-spin" /> : <Film className="w-3 h-3" />}
          Export Full Movie
        </button>
        {exportStatus?.status === "completed" && (
          <a
            href={api.exports.downloadUrl(projectId, exportStatus.export_id)}
            download
            className="inline-flex items-center gap-1.5 px-3 py-1.5 rounded bg-emerald-500 hover:bg-emerald-600 text-canvas font-bold text-[10px]"
          >
            <Download className="w-3 h-3" />
            {exportStatus.export_mode === "manifest_fallback" ? "Download Manifest" : "Download Full Movie"}
          </a>
        )}
      </div>
      {ready === 0 && (
        <span className="text-[9px] font-mono text-obsidian-muted">
          Selesaikan render video minimal satu scene terlebih dahulu.
        </span>
      )}
    </div>
  );
}
