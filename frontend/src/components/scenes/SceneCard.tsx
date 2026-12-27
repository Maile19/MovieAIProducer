"use client";

import React, { useCallback, useEffect, useState } from "react";
import Link from "next/link";
import {
  api,
  sanitizeSceneKeyframeUrl,
  CloudProviderInfo,
  ProvidersCatalog,
  Scene,
  Shot,
  VideoEngineCatalog,
  VideoRenderStatus,
} from "@/lib/api";
import {
  DEFAULT_RENDER_CONFIG,
  loadSceneRenderConfig,
  saveSceneRenderConfig,
  SceneRenderConfig,
} from "@/lib/videoRenderConfig";
import { Film, Clock, ArrowUpRight, AlertTriangle, MessageSquareText, Lock, Loader2, Download, RotateCcw, CheckCircle2, Volume2, ChevronDown, ChevronUp, ExternalLink } from "lucide-react";
import { cn } from "@/lib/utils";

interface SceneCardProps {
  scene: Scene;
  isSelected: boolean;
  onSelect: (scene: Scene) => void;
  structureType?: string;
  totalActs?: number;
  projectId: string;
  catalog: ProvidersCatalog | null;
  defaultConfig?: SceneRenderConfig;
  projectAspectRatio?: string;
  onDefaultsChanged?: (config: SceneRenderConfig) => void;
}

const ACT_COLOR_PALETTE = [
  {
    badgeClass: "bg-emerald-500/10 text-emerald-400 border-emerald-500/30",
    cardAccent: "group-hover:border-emerald-500/50",
    numberColor: "text-emerald-400",
  },
  {
    badgeClass: "bg-blue-500/10 text-blue-400 border-blue-500/30",
    cardAccent: "group-hover:border-blue-500/50",
    numberColor: "text-blue-400",
  },
  {
    badgeClass: "bg-violet-500/10 text-violet-400 border-violet-500/30",
    cardAccent: "group-hover:border-violet-500/50",
    numberColor: "text-violet-400",
  },
  {
    badgeClass: "bg-rose-500/10 text-rose-400 border-rose-500/30",
    cardAccent: "group-hover:border-rose-500/50",
    numberColor: "text-rose-400",
  },
  {
    badgeClass: "bg-amber-500/10 text-amber-400 border-amber-500/30",
    cardAccent: "group-hover:border-amber-500/50",
    numberColor: "text-amber-400",
  },
];

const STRUCTURE_ACT_LABELS: Record<string, string[]> = {
  "3_act": ["ACT I • SETUP", "ACT II • CONFRONTATION", "ACT III • RESOLUTION"],
  "4_act": ["ACT I • SETUP", "ACT II-A • RISING", "ACT II-B • DESCENT", "ACT III • CLIMAX"],
  "5_act": [
    "ACT I • EXPOSITION",
    "ACT II • RISING ACTION",
    "ACT III • CLIMAX",
    "ACT IV • FALLING ACTION",
    "ACT V • DENOUEMENT",
  ],
  "youtube_viral": ["ACT I • HOOK", "ACT II • ESCALATION", "ACT III • REVERSAL", "ACT IV • PAYOFF"],
};

const STATUS_LABELS: Record<string, string> = {
  queued: "Antrean",
  generating_audio: "Membuat audio ElevenLabs…",
  submitting_cloud: "Mengirim job ke cloud…",
  cloud_rendering: "Render cloud berjalan…",
  downloading: "Mengunduh MP4 dari cloud…",
  completed: "Selesai",
  failed: "Gagal",
};

function shotPreviewUrl(shot: Shot): string | null {
  if (shot.preview_url) return sanitizeSceneKeyframeUrl(shot.preview_url);
  const layers = shot.fg_bg_layers as { preview_url?: string } | null | undefined;
  return sanitizeSceneKeyframeUrl(layers?.preview_url || null);
}

export default function SceneCard({
  scene,
  isSelected,
  onSelect,
  structureType,
  totalActs,
  projectId,
  catalog,
  defaultConfig,
  projectAspectRatio,
  onDefaultsChanged,
}: SceneCardProps) {
  const [panelOpen, setPanelOpen] = useState(false);
  const [config, setConfig] = useState<SceneRenderConfig>(() => ({
    ...(defaultConfig || loadSceneRenderConfig(projectId)),
    aspectRatio: (["16:9", "9:16", "2.39:1"].includes(projectAspectRatio || "")
      ? projectAspectRatio
      : DEFAULT_RENDER_CONFIG.aspectRatio) as SceneRenderConfig["aspectRatio"],
  }));
  const [applyToAll, setApplyToAll] = useState(false);
  const [shots, setShots] = useState<Shot[] | null>(null);
  const [renderStatus, setRenderStatus] = useState<VideoRenderStatus | null>(null);
  const [polling, setPolling] = useState(false);
  const [rendering, setRendering] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const [failedPreviewUrl, setFailedPreviewUrl] = useState<string | null>(null);

  const actNum = Math.max(
    1,
    Math.min(5, scene.act_number || (scene.scene_number <= 12 ? 1 : scene.scene_number <= 25 ? 2 : scene.scene_number <= 38 ? 3 : 4))
  );
  const resolvedStructure =
    structureType || (totalActs === 5 || actNum === 5 ? "5_act" : totalActs === 3 ? "3_act" : "4_act");
  const labels = STRUCTURE_ACT_LABELS[resolvedStructure] || STRUCTURE_ACT_LABELS["4_act"];
  const label = labels[actNum - 1] || `ACT ${actNum} • BEAT`;
  const palette = ACT_COLOR_PALETTE[Math.min(actNum - 1, ACT_COLOR_PALETTE.length - 1)];
  const dialoguePreview = (scene.dialogue || "").trim();
  const normalizedStatus = (scene.status || "PLANNED").trim().toUpperCase();

  const engines = Object.entries(catalog || {}).filter(
    ([key, value]) => key !== "audio_providers" && Array.isArray((value as VideoEngineCatalog).providers)
  ) as Array<[string, VideoEngineCatalog]>;
  const activeEngine = engines.find(([key]) => key === config.engine)?.[1];
  const orderedProviders = [...(activeEngine?.providers || [])].sort((a, b) => {
    if (a.tier !== b.tier) return a.tier === "official" ? -1 : 1;
    return a.estimated_cost_per_10s - b.estimated_cost_per_10s;
  });
  const dropdownProviders = [
    ...orderedProviders.filter((provider) => provider.tier === "official"),
    ...orderedProviders.filter((provider) => provider.tier === "aggregator").slice(0, 3),
  ];
  const selectedProvider = dropdownProviders.find((provider) => provider.key === config.providerKey);
  const noConfiguredProvider = orderedProviders.every((provider) => !provider.configured);
  const audioConfigured = Boolean(
    (catalog?.audio_providers as { elevenlabs?: { configured?: boolean } } | undefined)?.elevenlabs?.configured
  );

  const loadShots = useCallback(async () => {
    try {
      const response = await api.scenes.listShots(scene.id);
      setShots(response.data || []);
    } catch {
      setShots([]);
    }
  }, [scene.id]);

  useEffect(() => {
    if (panelOpen && shots === null) void loadShots();
  }, [panelOpen, shots, loadShots]);

  useEffect(() => {
    if (!polling) return;
    let cancelled = false;
    let timer: ReturnType<typeof setTimeout>;
    let attempts = 0;

    const poll = async () => {
      if (cancelled) return;
      try {
        const next = await api.video.status(projectId, scene.id);
        if (cancelled) return;
        setRenderStatus(next);
        if (next.status === "completed" || next.status === "failed") {
          setPolling(false);
          return;
        }
      } catch (pollError) {
        if (cancelled) return;
        setError(pollError instanceof Error ? pollError.message : "Gagal memeriksa status render");
        setPolling(false);
        return;
      }
      attempts += 1;
      if (attempts >= 150) {
        setError("Polling dihentikan setelah 5 menit. Cek status secara manual.");
        setPolling(false);
        return;
      }
      timer = setTimeout(poll, 2000);
    };

    void poll();
    return () => {
      cancelled = true;
      clearTimeout(timer);
    };
  }, [polling, projectId, scene.id]);

  const updateConfig = (patch: Partial<SceneRenderConfig>) => {
    setConfig((prev) => ({ ...prev, ...patch }));
  };

  const handleRender = async () => {
    setError(null);
    setRendering(true);
    setRenderStatus(null);
    try {
      const flowImages: Record<string, string> = {};
      [1, 2, 3].forEach((index) => {
        const shot = shots?.find((item) => item.shot_number === index);
        const preview = shot ? shotPreviewUrl(shot) : null;
        if (preview) flowImages[`shot${index}_image_url`] = preview;
      });
      const payload = {
        engine: config.engine,
        provider_key: config.providerKey,
        resolution: config.resolution,
        aspect_ratio: config.aspectRatio,
        fps: config.fps,
        duration: 10,
        use_elevenlabs_audio: config.useElevenlabsAudio,
        prompt: scene.narrative_goal || scene.slugline,
        dialogue: scene.dialogue,
        flow_images: flowImages,
      };
      const started = await api.video.render(projectId, scene.id, payload);
      setRenderStatus({
        id: Number(started.id || 0),
        project_id: projectId,
        scene_id: scene.id,
        engine: config.engine,
        provider_key: config.providerKey,
        status: "queued",
        progress: 0,
        cloud_job_id: String(started.cloud_job_id || ""),
        error_message: null,
        video_path: null,
        stream_url: `/api/v1/projects/${projectId}/scenes/${scene.id}/video/stream`,
      });
      setPolling(true);
      if (applyToAll) {
        saveSceneRenderConfig(projectId, config);
        onDefaultsChanged?.(config);
      }
    } catch (renderError) {
      setError(renderError instanceof Error ? renderError.message : "Gagal memulai render");
    } finally {
      setRendering(false);
    }
  };

  const isCompleted = renderStatus?.status === "completed";
  const isFailed = renderStatus?.status === "failed";
  const isBusy = rendering || (polling && !isCompleted && !isFailed);

  return (
    <div
      onClick={() => onSelect(scene)}
      className={cn(
        "group p-3.5 rounded-xl bg-panel border transition-all text-left flex flex-col justify-between min-h-[160px] shadow-sm relative overflow-hidden",
        isSelected ? "border-amber-500 bg-panel/90 shadow-glow" : cn("border-border hover:bg-elevated/70", palette.cardAccent)
      )}
    >
      <div className="flex items-center justify-between gap-2">
        <div className="flex items-center gap-1.5">
          <span className={cn("font-mono text-xs font-bold px-1.5 py-0.5 rounded bg-canvas border border-border", palette.numberColor)}>
            #{scene.scene_number.toString().padStart(scene.scene_number >= 100 ? 3 : 2, "0")}
          </span>
          <span className={cn("text-[9px] font-mono px-1.5 py-0.5 rounded border font-semibold", palette.badgeClass)}>
            {label}
          </span>
        </div>
        <div className="flex items-center gap-1">
          <span
            className={cn(
              "text-[9px] font-mono px-1.5 py-0.5 rounded uppercase font-bold flex items-center gap-1 shrink-0",
              normalizedStatus === "FALLBACK"
                ? "bg-amber-500/20 text-amber-300 border border-amber-500/40"
                : normalizedStatus === "LOCKED"
                ? "bg-violet-500/20 text-violet-300 border border-violet-500/40"
                : normalizedStatus === "COMPLETED" || normalizedStatus === "APPROVED"
                ? "bg-emerald-500/20 text-emerald-300 border border-emerald-500/40"
                : normalizedStatus === "QC_PASSED"
                ? "bg-cyan-500/15 text-cyan-300 border border-cyan-500/40"
                : normalizedStatus === "GENERATING" || normalizedStatus === "IN_PROGRESS"
                ? "bg-amber-500/15 text-amber-400 border border-amber-500/35"
                : "bg-canvas text-obsidian-muted border border-border/80"
            )}
          >
            {normalizedStatus === "FALLBACK" && <AlertTriangle className="w-2.5 h-2.5" />}
            {normalizedStatus === "LOCKED" && <Lock className="w-2.5 h-2.5" />}
            <span>{normalizedStatus}</span>
          </span>
          <ArrowUpRight className="w-3.5 h-3.5 text-obsidian-muted group-hover:text-amber-400 transition-colors" />
        </div>
      </div>

      {sanitizeSceneKeyframeUrl(scene.preview_url) && (
        <div className="relative w-full aspect-video rounded-lg overflow-hidden border border-border my-2 bg-canvas group/img">
          {failedPreviewUrl === sanitizeSceneKeyframeUrl(scene.preview_url) ? (
            <div className="w-full h-full flex flex-col items-center justify-center gap-1 p-2 text-center bg-rose-500/5 border border-rose-500/20">
              <AlertTriangle className="w-4 h-4 text-rose-400" />
              <span className="text-[10px] font-mono text-rose-300">
                Preview gagal dimuat (403/404)
              </span>
            </div>
          ) : (
            <>
              {/* eslint-disable-next-line @next/next/no-img-element */}
              <img
                src={sanitizeSceneKeyframeUrl(scene.preview_url) || undefined}
                alt={`Scene ${scene.scene_number} Preview`}
                className="w-full h-full object-cover transition-transform duration-300 group-hover:scale-105"
                loading="lazy"
                onError={() => setFailedPreviewUrl(sanitizeSceneKeyframeUrl(scene.preview_url))}
              />
              {scene.preview_provider && (
                <span className="absolute bottom-1 right-1 px-1.5 py-0.5 rounded bg-black/80 text-[8px] font-mono text-amber-400 font-bold uppercase backdrop-blur-xs border border-white/10">
                  {scene.preview_provider === "google_flow" ? "FLOW" : scene.preview_provider}
                </span>
              )}
            </>
          )}
        </div>
      )}

      <div className="my-2.5 space-y-1">
        <div className="font-mono text-xs font-bold text-obsidian-primary truncate group-hover:text-amber-400 transition-colors">
          {scene.slugline || `SCENE ${scene.scene_number.toString().padStart(2, "0")}`}
        </div>
        <p className="text-[11px] text-obsidian-secondary line-clamp-2 leading-tight font-sans">
          {scene.narrative_goal || "Dramatic progression beat for Hollywood narrative curve."}
        </p>
        {dialoguePreview && (
          <div className="flex items-center gap-1 pt-0.5 text-[10px] font-mono text-amber-300/90 truncate">
            <MessageSquareText className="w-3 h-3 text-amber-400 shrink-0" />
            <span className="truncate">{dialoguePreview}</span>
          </div>
        )}
      </div>

      <div className="grid grid-cols-2 gap-2 mt-3 pt-3 border-t border-border/60">
        {engines.length === 0 ? (
          <div className="col-span-2 text-[10px] font-mono text-obsidian-muted">Memuat engine…</div>
        ) : (
          engines.map(([engineKey, engine]) => (
            <button
              key={engineKey}
              type="button"
              onClick={(event) => {
                event.stopPropagation();
                updateConfig({ engine: engineKey, providerKey: "auto_best" });
                setPanelOpen(true);
              }}
              className={cn(
                "flex items-center justify-center gap-1 py-1.5 px-3 rounded-lg border text-[11px] font-bold transition-colors",
                config.engine === engineKey
                  ? "bg-amber-500/15 text-amber-400 border-amber-500/40"
                  : "bg-emerald-500/10 text-emerald-400 border-emerald-500/30 hover:bg-emerald-500/20"
              )}
            >
              {config.engine === engineKey ? <ChevronUp className="w-3 h-3" /> : <ChevronDown className="w-3 h-3" />}
              [{engine.name}]
            </button>
          ))
        )}
      </div>

      {panelOpen && (
        <div
          className="mt-3 p-3 rounded-lg bg-canvas border border-border space-y-3"
          onClick={(event) => event.stopPropagation()}
        >
          <div className="flex items-center justify-between">
            <span className="text-[10px] font-mono font-bold uppercase text-obsidian-primary">
              {activeEngine?.name || "Cloud Render"} · 10s
            </span>
            <button
              type="button"
              onClick={() => setPanelOpen(false)}
              className="text-[10px] font-mono text-obsidian-muted hover:text-obsidian-primary"
            >
              Tutup
            </button>
          </div>

          <label className="block text-[10px] font-mono text-obsidian-muted">
            Provider
            <select
              value={config.providerKey}
              onChange={(event) => updateConfig({ providerKey: event.target.value })}
              className="mt-1 w-full px-2 py-1.5 rounded bg-panel border border-border text-[11px] text-obsidian-primary"
            >
              <option value="auto_best">Auto (Terbaik &amp; Hemat)</option>
              {dropdownProviders.map((provider: CloudProviderInfo) => (
                <option key={provider.key} value={provider.key}>
                  {provider.name} · {provider.tier === "official" ? "Official" : "Aggregator"}
                  {provider.discount_badge ? ` · ${provider.discount_badge}` : ""}
                  {provider.configured ? " ✓" : " (belum diisi)"}
                </option>
              ))}
            </select>
          </label>

          {(noConfiguredProvider || (selectedProvider && !selectedProvider.configured)) && (
            <div className="flex flex-wrap items-center gap-2 p-2 rounded bg-amber-500/10 border border-amber-500/30 text-[10px] text-amber-300">
              <AlertTriangle className="w-3 h-3 shrink-0" />
              <span>API key belum terisi.</span>
              <Link href="/settings" className="underline hover:text-amber-200">
                Buka Settings
              </Link>
              {selectedProvider && (
                <a href={selectedProvider.portal_url} target="_blank" rel="noreferrer" className="inline-flex items-center gap-1 underline">
                  Ambil API Key <ExternalLink className="w-2.5 h-2.5" />
                </a>
              )}
            </div>
          )}

          <div className="grid grid-cols-2 gap-2">
            <label className="block text-[10px] font-mono text-obsidian-muted">
              Resolusi
              <select
                value={config.resolution}
                onChange={(event) => updateConfig({ resolution: event.target.value as SceneRenderConfig["resolution"] })}
                className="mt-1 w-full px-2 py-1 rounded bg-panel border border-border text-[11px] text-obsidian-primary"
              >
                <option value="720p">720p</option>
                <option value="1080p">1080p</option>
              </select>
            </label>
            <label className="block text-[10px] font-mono text-obsidian-muted">
              Aspect Ratio
              <select
                value={config.aspectRatio}
                onChange={(event) => updateConfig({ aspectRatio: event.target.value as SceneRenderConfig["aspectRatio"] })}
                className="mt-1 w-full px-2 py-1 rounded bg-panel border border-border text-[11px] text-obsidian-primary"
              >
                <option value="16:9">16:9</option>
                <option value="9:16">9:16</option>
                <option value="2.39:1">2.39:1</option>
              </select>
            </label>
            <label className="block text-[10px] font-mono text-obsidian-muted">
              Durasi
              <div className="mt-1 px-2 py-1 rounded bg-panel border border-border text-[11px] text-obsidian-primary">
                10 detik (Shot 1 + 2 + 3)
              </div>
            </label>
            <label className="block text-[10px] font-mono text-obsidian-muted">
              FPS
              <select
                value={config.fps}
                onChange={(event) => updateConfig({ fps: Number(event.target.value) as 24 | 30 })}
                className="mt-1 w-full px-2 py-1 rounded bg-panel border border-border text-[11px] text-obsidian-primary"
              >
                <option value={24}>24</option>
                <option value={30}>30</option>
              </select>
            </label>
          </div>

          <label className="flex items-center gap-2 text-[10px] font-mono text-obsidian-secondary">
            <input
              type="checkbox"
              checked={config.useElevenlabsAudio}
              onChange={(event) => updateConfig({ useElevenlabsAudio: event.target.checked })}
              className="accent-amber-500"
            />
            Audio ElevenLabs {audioConfigured ? "(key aktif)" : "(key belum diisi)"}
          </label>

          <label className="flex items-center gap-2 text-[10px] font-mono text-obsidian-secondary">
            <input
              type="checkbox"
              checked={applyToAll}
              onChange={(event) => setApplyToAll(event.target.checked)}
              className="accent-amber-500"
            />
            Terapkan konfigurasi ini sebagai default semua scene
          </label>

          <div className="flex flex-wrap gap-2 pt-1 border-t border-border/60">
            {[1, 2, 3].map((index) => {
              const shot = shots?.find((item) => item.shot_number === index);
              const preview = shot ? shotPreviewUrl(shot) : null;
              return (
                <span
                  key={index}
                  className={cn(
                    "inline-flex items-center gap-1 text-[9px] font-mono px-1.5 py-0.5 rounded border",
                    preview
                      ? "bg-emerald-500/10 text-emerald-400 border-emerald-500/30"
                      : "bg-amber-500/10 text-amber-400 border-amber-500/30"
                  )}
                >
                  {preview ? <CheckCircle2 className="w-2.5 h-2.5" /> : <AlertTriangle className="w-2.5 h-2.5" />}
                  Shot {index} {preview ? "Siap" : "Belum ada frame"}
                </span>
              );
            })}
            <span
              className={cn(
                "inline-flex items-center gap-1 text-[9px] font-mono px-1.5 py-0.5 rounded border",
                audioConfigured
                  ? "bg-emerald-500/10 text-emerald-400 border-emerald-500/30"
                  : "bg-amber-500/10 text-amber-400 border-amber-500/30"
              )}
            >
              <Volume2 className="w-2.5 h-2.5" /> Dialog {audioConfigured ? "Siap" : "Belum ada key"}
            </span>
          </div>

          {isBusy && (
            <div className="space-y-1">
              <div className="flex items-center gap-1.5 text-[10px] font-mono text-amber-400">
                <Loader2 className="w-3 h-3 animate-spin" />
                {STATUS_LABELS[renderStatus?.status || "queued"]}
              </div>
              {renderStatus && (
                <div className="h-1 w-full rounded bg-canvas overflow-hidden border border-border">
                  <div className="h-full bg-amber-500 transition-all" style={{ width: `${renderStatus.progress}%` }} />
                </div>
              )}
            </div>
          )}

          {error && (
            <div className="flex items-start gap-1.5 p-2 rounded bg-red-500/10 border border-red-500/30 text-[10px] text-red-300">
              <AlertTriangle className="w-3 h-3 shrink-0 mt-0.5" /> {error}
            </div>
          )}
          {isFailed && renderStatus?.error_message && (
            <div className="p-2 rounded bg-red-500/10 border border-red-500/30 text-[10px] text-red-300">
              {renderStatus.error_message}
            </div>
          )}

          <div className="flex flex-wrap gap-2">
            <button
              type="button"
              disabled={isBusy}
              onClick={() => void handleRender()}
              className="inline-flex items-center gap-1 px-3 py-1.5 rounded bg-emerald-500 hover:bg-emerald-600 text-canvas font-bold text-[10px] disabled:opacity-40"
            >
              {isBusy ? <Loader2 className="w-3 h-3 animate-spin" /> : <Film className="w-3 h-3" />}
              Render .MP4 (10s)
            </button>
            {isCompleted && (
              <>
                <a
                  href={api.video.streamUrl(projectId, scene.id, true)}
                  download
                  className="inline-flex items-center gap-1 px-3 py-1.5 rounded bg-amber-500 hover:bg-amber-600 text-canvas font-bold text-[10px]"
                >
                  <Download className="w-3 h-3" /> Download .MP4
                </a>
                <button
                  type="button"
                  onClick={() => void handleRender()}
                  className="inline-flex items-center gap-1 px-3 py-1.5 rounded bg-canvas border border-border text-[10px] text-obsidian-secondary hover:text-obsidian-primary"
                >
                  <RotateCcw className="w-3 h-3" /> Re-render
                </button>
              </>
            )}
          </div>

          {isCompleted && (
            <video
              controls
              playsInline
              preload="metadata"
              src={api.video.streamUrl(projectId, scene.id)}
              className="w-full rounded-lg border border-border bg-black"
            />
          )}
        </div>
      )}

      <div className="pt-2 mt-2 border-t border-border/60 flex items-center justify-between text-[10px] font-mono text-obsidian-muted">
        <div className="flex items-center gap-1">
          <Clock className="w-3 h-3 text-amber-500" />
          <span>{scene.duration_target || 10.0}s target</span>
        </div>
        <div className="flex items-center gap-1 px-1.5 py-0.5 rounded bg-canvas border border-border">
          <Film className="w-3 h-3 text-obsidian-secondary" />
          <span>{scene.shots_count || 1} Shots</span>
        </div>
      </div>
    </div>
  );
}
