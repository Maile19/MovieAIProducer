"use client";

import React, { useCallback, useEffect, useState } from "react";
import { WorkerPoolStatusBar } from "./WorkerPoolStatusBar";

export interface ChainSegment {
  segment_id: string;
  segment_index: number;
  assigned_worker_id?: string | null;
  provider_used?: string | null;
  compiled_prompt: string;
  negative_prompt: string;
  start_frame_path?: string | null;
  last_frame_extracted_path?: string | null;
  output_video_path?: string | null;
  audio_start_sec: number;
  audio_end_sec: number;
  status: string;
  skip_existing?: boolean;
}

export interface ContinuousFlowStudioProps {
  projectId: string;
  defaultPlacement?: string;
  customBgPath?: string | null;
}

export function ContinuousFlowStudio({
  projectId,
  defaultPlacement = "PRE_SCENE_1",
  customBgPath = null,
}: ContinuousFlowStudioProps) {
  const [placement, setPlacement] = useState(defaultPlacement);
  const [mode, setMode] = useState<"SEQUENTIAL" | "PARALLEL_BRIDGE">("SEQUENTIAL");
  const [totalSegments, setTotalSegments] = useState<number>(5);
  const [dialogueScript, setDialogueScript] = useState("");
  const [skipExisting, setSkipExisting] = useState(true);
  const [chainId, setChainId] = useState<string | null>(null);
  const [chainStatus, setChainStatus] = useState<string>("IDLE");
  const [segments, setSegments] = useState<ChainSegment[]>([]);
  const [finalVideoPath, setFinalVideoPath] = useState<string | null>(null);
  const [busy, setBusy] = useState(false);
  const [notice, setNotice] = useState<string | null>(null);
  const [promptStrategy, setPromptStrategy] = useState<"SEAMLESS_TEMPLATE" | "ISOLATED_TRAINING_DB">("SEAMLESS_TEMPLATE");
  const [strategyStatus, setStrategyStatus] = useState<any>(null);
  const [sourceMetadata, setSourceMetadata] = useState<any>(null);

  useEffect(() => {
    fetch("/api/v1/chains/strategy-status", { credentials: "include" })
      .then((res) => res.json())
      .then((data) => setStrategyStatus(data))
      .catch(() => {});
  }, []);

  const refreshChain = useCallback(async (cid: string) => {
    const res = await fetch(`/api/v1/chains/${cid}`, { cache: "no-store", credentials: "include" });
    if (res.ok) {
      const data = await res.json();
      setChainStatus(data.status);
      setSegments(data.segments || []);
      setFinalVideoPath(data.final_video_path || null);
    }
  }, []);

  useEffect(() => {
    if (!chainId || chainStatus !== "RUNNING") return;
    const timer = setInterval(() => {
      refreshChain(chainId);
    }, 4000);
    return () => clearInterval(timer);
  }, [chainId, chainStatus, refreshChain]);

  const handleCompile = async (presetSegments?: number) => {
    const segCount = presetSegments ?? totalSegments;
    setTotalSegments(segCount);
    setBusy(true);
    setNotice(null);
    try {
      const res = await fetch("/api/v1/chains/compile", {
        method: "POST",
        credentials: "include",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({
          project_id: projectId,
          placement,
          mode,
          total_segments: segCount,
          dialogue_script: dialogueScript,
          custom_bg_path: customBgPath,
          prompt_strategy: promptStrategy,
        }),
      });
      const data = await res.json();
      if (!res.ok) {
        setNotice(data.detail || "Compile failed.");
        return;
      }
      setChainId(data.chain_id);
      setChainStatus("PENDING");
      setSegments(data.segments || []);
      setSourceMetadata(data.source_metadata || null);
      setNotice(
        `Compiled ${data.total_segments} segments using ${promptStrategy} (WPS: ${data.audio_timeline?.wps ?? 0}).`
      );
    } finally {
      setBusy(false);
    }
  };

  const handleRunAutoChain = async () => {
    if (!chainId) return;
    setBusy(true);
    try {
      const res = await fetch(
        `/api/v1/chains/${chainId}/run?skip_existing=${skipExisting}`,
        { method: "POST", credentials: "include" }
      );
      if (res.ok) {
        setChainStatus("RUNNING");
        setNotice("Auto-Chain started in background.");
      }
    } finally {
      setBusy(false);
    }
  };

  const handleStitch = async () => {
    if (!chainId) return;
    setBusy(true);
    try {
      const res = await fetch(`/api/v1/chains/${chainId}/stitch`, {
        method: "POST",
        credentials: "include",
      });
      const data = await res.json();
      if (res.ok) {
        setFinalVideoPath(data.final_video_path);
        setChainStatus("DONE");
        setNotice("Final video stitched successfully.");
      } else {
        setNotice(data.detail || "Stitch failed.");
      }
    } finally {
      setBusy(false);
    }
  };

  const handleCopyAndDownloadStartFrame = async (seg: ChainSegment) => {
    await navigator.clipboard.writeText(seg.compiled_prompt);
    if (chainId && seg.start_frame_path) {
      const link = document.createElement("a");
      link.href = `/api/v1/chains/${chainId}/segments/${seg.segment_index}/start-frame`;
      link.download = `seg_${seg.segment_index}_start_frame.png`;
      document.body.appendChild(link);
      link.click();
      link.remove();
    }
    setNotice(`Copied prompt for Segment ${seg.segment_index}.`);
  };

  const handleManualOverrideUpload = async (
    segIndex: number,
    file: File | null
  ) => {
    if (!chainId || !file) return;
    setBusy(true);
    try {
      const formData = new FormData();
      formData.append("file", file);
      const res = await fetch(
        `/api/v1/chains/${chainId}/segments/${segIndex}/upload-override`,
        { method: "POST", body: formData, credentials: "include" }
      );
      const data = await res.json();
      if (res.ok) {
        setNotice(`Segment ${segIndex} overridden & Micro-QC passed.`);
        await refreshChain(chainId);
      } else {
        setNotice(data.detail || "Manual upload failed Micro-QC.");
      }
    } finally {
      setBusy(false);
    }
  };

  return (
    <div className="space-y-4 rounded-2xl border border-zinc-800 bg-zinc-950 p-5 text-zinc-100">
      <div className="flex flex-wrap items-center justify-between gap-3">
        <div>
          <h3 className="text-base font-semibold">Continuous Flow Chain Studio</h3>
          <p className="text-xs text-zinc-400">
            PRE_SCENE_1 & Scene 1-450 seamless chaining with Dual-Anchor DNA & Micro-QC
          </p>
        </div>
        <div className="flex flex-wrap gap-2">
          <button
            type="button"
            disabled={busy}
            onClick={() => {
              setPlacement("PRE_SCENE_1");
              handleCompile(5);
            }}
            className="rounded-lg border border-indigo-500/40 bg-indigo-500/10 px-3 py-1.5 text-xs font-medium text-indigo-300 hover:bg-indigo-500/20"
          >
            Preset: 50 Detik (5 Segmen)
          </button>
          <button
            type="button"
            disabled={busy}
            onClick={() => {
              setPlacement("PRE_SCENE_1");
              handleCompile(12);
            }}
            className="rounded-lg border border-amber-500/40 bg-amber-500/10 px-3 py-1.5 text-xs font-medium text-amber-300 hover:bg-amber-500/20"
          >
            Preset: 2 Menit Cold Open (12 Segmen)
          </button>
        </div>
      </div>

      <WorkerPoolStatusBar />

      {/* Prompt Strategy Selector */}
      <div className="grid grid-cols-1 md:grid-cols-2 gap-3 mb-2">
        <div
          onClick={() => setPromptStrategy("SEAMLESS_TEMPLATE")}
          className={`cursor-pointer rounded-xl border p-3 transition ${
            promptStrategy === "SEAMLESS_TEMPLATE"
              ? "border-indigo-500 bg-indigo-500/10"
              : "border-zinc-800 bg-zinc-900/40 hover:border-zinc-700"
          }`}
        >
          <div className="flex items-center justify-between">
            <span className="text-xs font-semibold text-zinc-100">
              Seamless AI Video Prompt Template
            </span>
            <span className="rounded bg-indigo-500/20 px-2 py-0.5 text-[10px] text-indigo-300">
              GitHub Format
            </span>
          </div>
          <p className="mt-1 text-[11px] text-zinc-400">
            Format one-take GitHub dengan aturan kesinambungan kamera, anchor state, dan motion handoff.
          </p>
        </div>

        <div
          onClick={() => setPromptStrategy("ISOLATED_TRAINING_DB")}
          className={`cursor-pointer rounded-xl border p-3 transition ${
            promptStrategy === "ISOLATED_TRAINING_DB"
              ? "border-emerald-500 bg-emerald-500/10"
              : "border-zinc-800 bg-zinc-900/40 hover:border-zinc-700"
          }`}
        >
          <div className="flex items-center justify-between">
            <span className="text-xs font-semibold text-zinc-100">
              Isolated Training DB (Continuous Shot)
            </span>
            {strategyStatus?.ISOLATED_TRAINING_DB?.trained_records_count > 0 ? (
              <span className="rounded bg-emerald-500/20 px-2 py-0.5 text-[10px] text-emerald-300">
                {strategyStatus.ISOLATED_TRAINING_DB.trained_records_count} video/URL terlatih aktif
              </span>
            ) : (
              <span className="rounded bg-amber-500/20 px-2 py-0.5 text-[10px] text-amber-300">
                Belum ada data latih — input URL di Isolated Training Continuous Flow
              </span>
            )}
          </div>
          <p className="mt-1 text-[11px] text-zinc-400">
            Murni dari hasil URL/video yang dilatih pengguna pada kategori CONTINUOUS_FLOW.
          </p>
        </div>
      </div>

      <div className="grid grid-cols-1 md:grid-cols-4 gap-3">
        <select
          value={mode}
          onChange={(e) =>
            setMode(e.target.value as "SEQUENTIAL" | "PARALLEL_BRIDGE")
          }
          className="rounded-lg border border-zinc-700 bg-zinc-900 px-3 py-2 text-xs"
        >
          <option value="SEQUENTIAL">Sequential Chaining (Round-Robin)</option>
          <option value="PARALLEL_BRIDGE">Parallel Keyframe Bridge</option>
        </select>

        <input
          value={placement}
          onChange={(e) => setPlacement(e.target.value)}
          placeholder="PRE_SCENE_1 or SCENE_1"
          className="rounded-lg border border-zinc-700 bg-zinc-900 px-3 py-2 text-xs"
        />

        <label className="flex items-center gap-2 rounded-lg border border-zinc-800 bg-zinc-900/60 px-3 py-2 text-xs">
          <input
            type="checkbox"
            checked={skipExisting}
            onChange={(e) => setSkipExisting(e.target.checked)}
          />
          <span>skip_existing (DONE &gt; 50KB)</span>
        </label>

        <div className="flex gap-2">
          <button
            type="button"
            disabled={busy}
            onClick={() => handleCompile()}
            className="flex-1 rounded-lg bg-indigo-600 px-3 py-2 text-xs font-semibold text-white hover:bg-indigo-500 disabled:opacity-50"
          >
            Compile Chain
          </button>
          <button
            type="button"
            disabled={busy || !chainId}
            onClick={handleRunAutoChain}
            className="flex-1 rounded-lg bg-emerald-600 px-3 py-2 text-xs font-semibold text-white hover:bg-emerald-500 disabled:opacity-50"
          >
            Run Auto-Chain
          </button>
          <button
            type="button"
            disabled={busy || !chainId}
            onClick={handleStitch}
            className="rounded-lg border border-zinc-700 bg-zinc-900 px-3 py-2 text-xs font-semibold hover:bg-zinc-800 disabled:opacity-50"
          >
            Stitch
          </button>
        </div>
      </div>

      <textarea
        value={dialogueScript}
        onChange={(e) => setDialogueScript(e.target.value)}
        rows={2}
        placeholder="Paste continuous dialogue script for 2.2-2.8 WPS audio timeline calibration..."
        className="w-full rounded-lg border border-zinc-800 bg-zinc-900 px-3 py-2 text-xs text-zinc-100"
      />

      {notice && (
        <div className="rounded-lg border border-zinc-700 bg-zinc-900 px-3 py-2 text-xs text-zinc-200">
          {notice}
        </div>
      )}

      {finalVideoPath && (
        <div className="rounded-lg border border-emerald-700/50 bg-emerald-950/30 p-3 text-xs text-emerald-300">
          Final Stitched Video: <span className="font-mono">{finalVideoPath}</span>
        </div>
      )}

      {segments.length > 0 && (
        <div className="space-y-2">
          <div className="flex flex-wrap items-center justify-between gap-2 rounded-lg border border-zinc-800 bg-zinc-900/50 px-3 py-2 text-xs">
            <div className="flex items-center gap-2">
              <span className="text-zinc-400">Active Strategy:</span>
              <span className="rounded bg-indigo-500/20 px-2 py-0.5 font-mono text-indigo-300">
                {promptStrategy}
              </span>
            </div>
            {sourceMetadata && (
              <div className="text-[11px] text-zinc-400">
                {promptStrategy === "ISOLATED_TRAINING_DB" ? (
                  sourceMetadata.training_warning ? (
                    <span className="text-amber-400">{sourceMetadata.training_warning}</span>
                  ) : (
                    <span>
                      Sources ({sourceMetadata.trained_records_count}):{" "}
                      {(sourceMetadata.sources || []).join(", ")}
                    </span>
                  )
                ) : (
                  <span>Template: {sourceMetadata.template_name}</span>
                )}
              </div>
            )}
          </div>
          <div className="grid grid-cols-1 md:grid-cols-2 gap-3">
          {segments.map((seg) => (
            <div
              key={seg.segment_id}
              className="rounded-xl border border-zinc-800 bg-zinc-900/70 p-3 space-y-2"
            >
              <div className="flex items-center justify-between">
                <span className="text-xs font-semibold">
                  Segment {seg.segment_index} ({seg.audio_start_sec}s -{" "}
                  {seg.audio_end_sec}s)
                </span>
                <span className="text-[11px] px-2 py-0.5 rounded bg-zinc-800 text-zinc-200">
                  {seg.status} {seg.provider_used ? `(${seg.provider_used})` : ""}
                </span>
              </div>

              <div className="flex flex-wrap gap-2">
                <button
                  type="button"
                  onClick={() => handleCopyAndDownloadStartFrame(seg)}
                  className="rounded-md border border-zinc-700 bg-zinc-950 px-2.5 py-1 text-[11px] hover:bg-zinc-800"
                >
                  1-Click Copy Prompt + Download start_frame
                </button>
                <label className="cursor-pointer rounded-md border border-indigo-500/40 bg-indigo-500/10 px-2.5 py-1 text-[11px] text-indigo-300 hover:bg-indigo-500/20">
                  Upload Manual Clip (.mp4)
                  <input
                    type="file"
                    accept="video/mp4"
                    className="hidden"
                    onChange={(e) =>
                      handleManualOverrideUpload(
                        seg.segment_index,
                        e.target.files?.[0] || null
                      )
                    }
                  />
                </label>
              </div>
            </div>
          ))}
        </div>
        </div>
      )}
    </div>
  );
}
