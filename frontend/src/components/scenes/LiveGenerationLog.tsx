"use client";

import React, { useEffect, useRef, useState } from "react";
import { Check, Copy, Terminal, Trash2 } from "lucide-react";
import { cn } from "@/lib/utils";
import { api, type BlueprintGenerationLogEntry } from "@/lib/api";

export interface LiveGenerationStatusInfo {
  status: string;
  kind: string | null;
  running: boolean;
}

interface LiveGenerationLogProps {
  projectId: string;
  /** Poll the backend status/log snapshot. Defaults to true while mounted. */
  pollEnabled?: boolean;
  /** Notified (on change only) when the backend generation status changes. */
  onStatusChange?: (info: LiveGenerationStatusInfo) => void;
}

const POLL_MS = 2000;

function badgeFor(status: string, running: boolean): { label: string; className: string } {
  if (running || status === "running") {
    return {
      label: "RUNNING",
      className: "bg-amber-500/20 text-amber-300 border-amber-500/40 animate-pulse",
    };
  }
  if (status === "completed") {
    return {
      label: "COMPLETED",
      className: "bg-emerald-500/20 text-emerald-300 border-emerald-500/40",
    };
  }
  if (status === "idle") {
    return {
      label: "IDLE",
      className: "bg-zinc-500/20 text-zinc-300 border-zinc-500/40",
    };
  }
  return {
    label: "ERROR",
    className: "bg-rose-500/20 text-rose-300 border-rose-500/40",
  };
}

function formatElapsed(totalSeconds: number): string {
  const s = Math.max(0, Math.floor(totalSeconds));
  const mm = String(Math.floor(s / 60)).padStart(2, "0");
  const ss = String(s % 60).padStart(2, "0");
  return `${mm}:${ss}`;
}

function entryLine(entry: BlueprintGenerationLogEntry): string {
  const time = entry.time || (entry.timestamp ? entry.timestamp.slice(11, 19) : "--:--:--");
  return `[${time}] [${entry.stage}] ${entry.message}`;
}

export default function LiveGenerationLog({
  projectId,
  pollEnabled = true,
  onStatusChange,
}: LiveGenerationLogProps) {
  const [entries, setEntries] = useState<BlueprintGenerationLogEntry[]>([]);
  const [status, setStatus] = useState<string>("idle");
  const [running, setRunning] = useState(false);
  const [startedAt, setStartedAt] = useState<string | null>(null);
  const [finishedAt, setFinishedAt] = useState<string | null>(null);
  const [backendElapsed, setBackendElapsed] = useState<number | null>(null);
  const [droppedEntries, setDroppedEntries] = useState(0);
  const [runId, setRunId] = useState<string | null>(null);
  const [clearedFor, setClearedFor] = useState<{ startedAt: string | null; seq: number }>({
    startedAt: null,
    seq: 0,
  });
  const [copied, setCopied] = useState(false);
  const [nowMs, setNowMs] = useState(() => Date.now());

  const scrollRef = useRef<HTMLDivElement>(null);
  const stickRef = useRef(true);
  const lastStatusRef = useRef<string>("");

  // Poll the authoritative backend snapshot: seeds on mount/refresh and
  // keeps entries + status in sync even if the long POST response is lost.
  useEffect(() => {
    if (!pollEnabled || !projectId) return;
    let cancelled = false;

    const fetchStatus = async () => {
      try {
        const res = await api.blueprint.getGenerationStatus(projectId);
        if (cancelled) return;
        const data = res?.data;
        if (!data) return;
        const log = data.log;
        setStatus(data.status || "idle");
        setRunning(Boolean(data.running));
        if (log) {
          setEntries(log.entries || []);
          setStartedAt(log.started_at ?? null);
          setFinishedAt(log.finished_at ?? null);
          setBackendElapsed(log.elapsed_seconds ?? null);
          setDroppedEntries(log.dropped_entries ?? 0);
          setRunId(log.run_id ?? null);
        }
        const sig = `${data.status}|${data.running}|${data.kind || ""}`;
        if (sig !== lastStatusRef.current) {
          lastStatusRef.current = sig;
          onStatusChange?.({
            status: data.status || "idle",
            kind: data.kind ?? null,
            running: Boolean(data.running),
          });
        }
      } catch {
        // Best-effort polling: keep last snapshot, retry on the next tick.
      }
    };

    void fetchStatus();
    const timer = setInterval(() => void fetchStatus(), POLL_MS);
    return () => {
      cancelled = true;
      clearInterval(timer);
    };
  }, [pollEnabled, projectId, onStatusChange]);

  // Elapsed-timer tick while running.
  useEffect(() => {
    if (!running) return;
    const timer = setInterval(() => setNowMs(Date.now()), 1000);
    return () => clearInterval(timer);
  }, [running]);

  const visibleEntries =
    clearedFor.startedAt === startedAt
      ? entries.filter((e) => e.seq > clearedFor.seq)
      : entries;

  // Auto-scroll to the newest line while the user is pinned to the bottom.
  useEffect(() => {
    const el = scrollRef.current;
    if (el && stickRef.current) {
      el.scrollTop = el.scrollHeight;
    }
  }, [visibleEntries.length]);

  const elapsedLabel = (() => {
    if (running && startedAt) {
      const startedMs = Date.parse(startedAt);
      if (!Number.isNaN(startedMs)) return formatElapsed((nowMs - startedMs) / 1000);
    }
    if (backendElapsed != null) return formatElapsed(backendElapsed);
    if (startedAt && finishedAt) {
      const diff = Date.parse(finishedAt) - Date.parse(startedAt);
      if (!Number.isNaN(diff)) return formatElapsed(diff / 1000);
    }
    return "00:00";
  })();

  const badge = badgeFor(status, running);

  const handleCopy = async () => {
    try {
      await navigator.clipboard.writeText(visibleEntries.map(entryLine).join("\n"));
      setCopied(true);
      setTimeout(() => setCopied(false), 1500);
    } catch {
      // Clipboard unavailable (permissions); leave the log untouched.
    }
  };

  const handleClearView = () => {
    const lastSeq = entries.length ? entries[entries.length - 1].seq : 0;
    setClearedFor({ startedAt, seq: lastSeq });
  };

  return (
    <div className="rounded-xl bg-canvas border border-border overflow-hidden">
      <div className="flex items-center justify-between gap-2 px-3 py-2 bg-elevated border-b border-border">
        <div className="flex items-center gap-2 min-w-0">
          <Terminal className="w-4 h-4 text-amber-400 shrink-0" />
          <span className="text-xs font-bold text-obsidian-primary truncate">
            Live Generation Log
          </span>
          <span
            className={cn(
              "text-[10px] px-2 py-0.5 rounded border font-bold shrink-0",
              badge.className
            )}
          >
            {badge.label}
          </span>
          <span className="text-[11px] font-mono text-obsidian-muted shrink-0">
            {elapsedLabel}
          </span>
        </div>
        <div className="flex items-center gap-1.5 shrink-0">
          <button
            type="button"
            onClick={() => void handleCopy()}
            disabled={visibleEntries.length === 0}
            title="Copy log"
            className="flex items-center gap-1 px-2 py-1 rounded bg-panel hover:bg-elevated border border-border text-obsidian-secondary text-[11px] font-bold disabled:opacity-40"
          >
            {copied ? <Check className="w-3.5 h-3.5 text-emerald-400" /> : <Copy className="w-3.5 h-3.5" />}
            {copied ? "Copied" : "Copy"}
          </button>
          <button
            type="button"
            onClick={handleClearView}
            disabled={visibleEntries.length === 0}
            title="Clear view (log backend tetap tersimpan)"
            className="flex items-center gap-1 px-2 py-1 rounded bg-panel hover:bg-elevated border border-border text-obsidian-secondary text-[11px] font-bold disabled:opacity-40"
          >
            <Trash2 className="w-3.5 h-3.5" />
            Clear
          </button>
        </div>
      </div>
      {(droppedEntries > 0 || runId) && (
        <div className="px-3 py-1.5 bg-amber-500/10 border-b border-amber-500/30 text-[11px] text-amber-300 font-mono">
          {runId ? `Run ${runId}` : ""}
          {droppedEntries > 0
            ? ` — log terpotong: ${droppedEntries} entri awal terbuang (buffer penuh)`
            : ""}
        </div>
      )}
      <div
        ref={scrollRef}
        onScroll={() => {
          const el = scrollRef.current;
          if (!el) return;
          stickRef.current =
            el.scrollHeight - el.scrollTop - el.clientHeight < 40;
        }}
        className="h-48 overflow-y-auto px-3 py-2 bg-black/40 font-mono text-[11px] leading-relaxed space-y-0.5"
      >
        {visibleEntries.length === 0 ? (
          <p className="text-obsidian-muted">
            Belum ada log generasi. Riwayat tahapan akan muncul di sini secara real-time
            setelah proses dimulai.
          </p>
        ) : (
          visibleEntries.map((entry) => (
            <p
              key={`${startedAt ?? "session"}-${entry.seq}`}
              className={cn(
                entry.level === "error" && "text-rose-300",
                entry.level === "warn" && "text-amber-300",
                entry.level !== "error" &&
                  entry.level !== "warn" &&
                  entry.level === "success" &&
                  "text-emerald-300",
                entry.level !== "error" &&
                  entry.level !== "warn" &&
                  entry.level !== "success" &&
                  "text-zinc-300"
              )}
            >
              <span className="text-obsidian-muted">[{entry.time || "--:--:--"}]</span>{" "}
              <span className="text-sky-300/80">[{entry.stage}]</span> {entry.message}
            </p>
          ))
        )}
      </div>
    </div>
  );
}
