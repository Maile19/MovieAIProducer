"use client";

import React, { useState, useEffect, useCallback, useRef } from "react";
import { useParams } from "next/navigation";
import Link from "next/link";
import AppShell from "@/components/layout/AppShell";
import ActFilterBar, { ActFilterType } from "@/components/scenes/ActFilterBar";
import CanonDriftBanner from "@/components/scenes/CanonDriftBanner";
import SceneCard from "@/components/scenes/SceneCard";
import SceneDetailDrawer from "@/components/scenes/SceneDetailDrawer";
import FullMovieExportWidget from "@/components/studio/FullMovieExportWidget";
import BlueprintModal from "@/components/scenes/BlueprintModal";
import ExportPipelineModal from "@/components/export/ExportPipelineModal";
import {
  buildExportVariantPayload,
  extractVerificationSidecar,
  type ExportPipelineVariant,
} from "@/lib/exportPipeline";
import { normalizeStorylinePayload } from "@/lib/storylineImport";
import LlmConfigCard from "@/components/scenes/LlmConfigCard";
import ContinuityAuditPanel from "@/components/scenes/ContinuityAuditPanel";
import { ContinuousFlowStudio } from "@/components/studio/ContinuousFlowStudio";
import AIRenderProviderCard from "@/components/AIRenderProviderCard";
import { api, Project, Scene, ProjectQCSummary, SceneRenderBatchStatus, ProvidersCatalog } from "@/lib/api";
import { loadSceneRenderConfig, SceneRenderConfig } from "@/lib/videoRenderConfig";
import {
  STORYBOARD_SCALES,
  isStoryboardScale,
  parseStoredStoryboardScale,
  storyboardScaleStorageKey,
} from "@/lib/storyboardScale";
import {
  Grid,
  Layers,
  Film,
  BookOpen,
  ArrowLeft,
  Loader2,
  RefreshCw,
  ChevronLeft,
  ChevronRight,
  AlertTriangle,
  Sparkles,
  ShieldCheck,
  Play,
  Square,
  RotateCcw,
  CheckCircle2,
  Cpu,
  FileJson,
  Upload,
  Wifi,
  WifiOff,
} from "lucide-react";

export default function ScenesStoryboardPage() {
  const params = useParams();
  const projectId = (params?.id as string) || "";

  const [project, setProject] = useState<Project | null>(null);
  const [scenes, setScenes] = useState<Scene[]>([]);
  const [selectedScene, setSelectedScene] = useState<Scene | null>(null);
  const [currentFilter, setCurrentFilter] = useState<ActFilterType>("ALL");
  const [isLoading, setIsLoading] = useState(true);
  const [error, setError] = useState<string | null>(null);
  const [isBlueprintModalOpen, setIsBlueprintModalOpen] = useState(false);
  const [exportVariant, setExportVariant] = useState<ExportPipelineVariant | null>(null);
  // Storyboard scale must be confirmed BEFORE entering Blueprint Config so
  // the blueprint initializes at the exact scale (no stale 50-scene retrofit).
  const [pendingStoryboardScale, setPendingStoryboardScale] = useState<number | null>(null);
  const storyboardScaleRef = useRef<HTMLDivElement | null>(null);

  // Persist the confirmed scale per project so a reload/visit keeps the
  // same selection (previously picker-only state reset to the saved
  // treatment total or null). Storage failures (SSR/private mode) are
  // non-fatal: the picker simply falls back to in-memory state.
  const handleSelectStoryboardScale = useCallback(
    (count: number) => {
      setPendingStoryboardScale(count);
      if (projectId) {
        try {
          localStorage.setItem(storyboardScaleStorageKey(projectId), String(count));
        } catch {
          // Storage unavailable — in-memory selection still applies.
        }
      }
    },
    [projectId]
  );

  useEffect(() => {
    if (!projectId) return;
    try {
      const stored = parseStoredStoryboardScale(
        localStorage.getItem(storyboardScaleStorageKey(projectId))
      );
      if (stored != null) {
        // Never override an explicit pick made before hydration finished.
        setPendingStoryboardScale((prev) => prev ?? stored);
      }
    } catch {
      // Storage unavailable — fall back to saved treatment total below.
    }
  }, [projectId]);
  const [currentPage, setCurrentPage] = useState<number>(1);
  const [qcSummary, setQcSummary] = useState<ProjectQCSummary | null>(null);
  const [showContinuityAudit, setShowContinuityAudit] = useState(false);
  const [batchStatus, setBatchStatus] = useState<SceneRenderBatchStatus | null>(null);
  const [isBatchActionLoading, setIsBatchActionLoading] = useState(false);
  const [isMuseBatchLoading, setIsMuseBatchLoading] = useState(false);
  const [batchActionError, setBatchActionError] = useState<string | null>(null);
  const [confirmStartModalOpen, setConfirmStartModalOpen] = useState(false);
  const [confirmMuseModalOpen, setConfirmMuseModalOpen] = useState(false);
  const [providerCatalog, setProviderCatalog] = useState<ProvidersCatalog | null>(null);
  const [defaultRenderConfig, setDefaultRenderConfig] = useState<SceneRenderConfig>(() =>
    loadSceneRenderConfig(projectId)
  );
  const prevBatchProgressRef = useRef<{
    shots: number;
    scenes: number;
    status: string;
  }>({ shots: 0, scenes: 0, status: "idle" });

  // Optimistically patch a scene in the grid & active drawer selection
  const handleScenePatched = useCallback((patched: Partial<Scene> & { id: string }) => {
    setScenes((prev) =>
      prev.map((item) => (item.id === patched.id ? { ...item, ...patched } : item))
    );
    setSelectedScene((prev) =>
      prev && prev.id === patched.id ? { ...prev, ...patched } : prev
    );
  }, []);

  useEffect(() => {
    let active = true;
    api.settings
      .getProviders()
      .then((catalog) => {
        if (active) setProviderCatalog(catalog);
      })
      .catch(() => {
        if (active) setProviderCatalog({});
      });
    return () => {
      active = false;
    };
  }, []);

  // Load project & scenes
  const loadScenesData = useCallback(async (options?: { silent?: boolean }) => {
    try {
      if (!options?.silent) {
        setIsLoading(true);
        setError(null);
      }
      const [projRes, scenesRes, qcRes] = await Promise.allSettled([
        api.projects.get(projectId),
        api.scenes.list(projectId),
        api.qc.getProjectSummary(projectId),
      ]);

      if (projRes.status === "fulfilled" && projRes.value?.data) {
        setProject(projRes.value.data);
      }

      if (qcRes.status === "fulfilled" && qcRes.value?.data) {
        setQcSummary(qcRes.value.data);
      }

      if (scenesRes.status === "fulfilled" && scenesRes.value?.data) {
        const newScenes = scenesRes.value.data;
        setScenes(newScenes);
        setSelectedScene((prev) => {
          if (!prev) return null;
          const found = newScenes.find((s) => s.id === prev.id);
          return found || prev;
        });
      } else if (scenesRes.status === "rejected" && !options?.silent) {
        throw new Error(scenesRes.reason?.message || "Failed to load scenes from server");
      }
    } catch (err: any) {
      console.error(err);
      if (!options?.silent) {
        setError(err?.message || "Failed to load scenes. Please check your connection and retry.");
      }
    } finally {
      if (!options?.silent) {
        setIsLoading(false);
      }
    }
  }, [projectId]);

  const fetchBatchStatus = useCallback(async () => {
    if (!projectId) return;
    try {
      const res = await api.scenes.getRenderAllStatus(projectId);
      const next = res?.data;
      if (!next) return;

      const prev = prevBatchProgressRef.current;
      const progressed =
        next.completed_shots > prev.shots ||
        next.completed_scenes > prev.scenes ||
        (prev.status === "running" && next.status !== "running");

      prevBatchProgressRef.current = {
        shots: next.completed_shots || 0,
        scenes: next.completed_scenes || 0,
        status: next.status,
      };
      setBatchStatus(next);

      if (progressed) {
        loadScenesData({ silent: true });
      }
    } catch (err) {
      console.error("Failed to fetch render batch status:", err);
    }
  }, [projectId, loadScenesData]);

  useEffect(() => {
    if (projectId) {
      loadScenesData();
      fetchBatchStatus();
    }
  }, [projectId, loadScenesData, fetchBatchStatus]);

  useEffect(() => {
    if (!projectId || batchStatus?.status !== "running") return;
    const timer = setInterval(() => {
      fetchBatchStatus();
    }, 3000);
    return () => clearInterval(timer);
  }, [projectId, batchStatus?.status, fetchBatchStatus]);

  const handleStartRenderAll = async (provider: 'google_flow' | 'muse_image' = 'google_flow') => {
    if (!projectId) return;
    if (provider === "muse_image") {
      setIsMuseBatchLoading(true);
    } else {
      setIsBatchActionLoading(true);
    }
    setBatchActionError(null);
    try {
      const res = await api.scenes.startRenderAll(projectId, provider);
      if (res?.data) {
        prevBatchProgressRef.current = {
          shots: res.data.completed_shots || 0,
          scenes: res.data.completed_scenes || 0,
          status: res.data.status,
        };
        setBatchStatus(res.data);
      }
      setConfirmStartModalOpen(false);
      setConfirmMuseModalOpen(false);
      loadScenesData({ silent: true });
    } catch (err: any) {
      setBatchActionError(
        err?.message ||
          (provider === "muse_image"
            ? "Gagal memulai Render All Scenes (Muse Image)."
            : "Gagal memulai Render All Scenes (Google Flow).")
      );
      setConfirmStartModalOpen(false);
      setConfirmMuseModalOpen(false);
      fetchBatchStatus();
    } finally {
      setIsBatchActionLoading(false);
      setIsMuseBatchLoading(false);
    }
  };

  const handleResumeRenderAll = async () => {
    if (!projectId) return;
    setIsBatchActionLoading(true);
    setBatchActionError(null);
    try {
      const res = await api.scenes.resumeRenderAll(projectId);
      if (res?.data) {
        prevBatchProgressRef.current = {
          shots: res.data.completed_shots || 0,
          scenes: res.data.completed_scenes || 0,
          status: res.data.status,
        };
        setBatchStatus(res.data);
      }
      loadScenesData({ silent: true });
    } catch (err: any) {
      setBatchActionError(err?.message || "Gagal melanjutkan batch render.");
      fetchBatchStatus();
    } finally {
      setIsBatchActionLoading(false);
    }
  };

  const handleCancelRenderAll = async () => {
    if (!projectId) return;
    setIsBatchActionLoading(true);
    setBatchActionError(null);
    try {
      const res = await api.scenes.cancelRenderAll(projectId);
      if (res?.data) {
        setBatchStatus(res.data);
      }
      loadScenesData({ silent: true });
    } catch (err: any) {
      setBatchActionError(err?.message || "Gagal membatalkan batch render.");
    } finally {
      setIsBatchActionLoading(false);
    }
  };

  // Confirmed scale: explicit picker choice, else the saved treatment total
  // when it is one of the supported scales.
  const savedScale = ((project?.settings as any)?.treatment?.total_scenes as number | undefined) ?? null;
  const confirmedStoryboardScale =
    pendingStoryboardScale ??
    (savedScale != null && isStoryboardScale(Number(savedScale))
      ? Number(savedScale)
      : null);
  const needsStoryboardScale = confirmedStoryboardScale == null;

  // Handle blueprint modal trigger (gated on pre-Blueprint scale selection)
  const handleOpenBlueprintModal = () => {
    if (needsStoryboardScale) {
      storyboardScaleRef.current?.scrollIntoView({ behavior: "smooth", block: "center" });
      return;
    }
    setIsBlueprintModalOpen(true);
  };

  // Load the storyline payload for one Export JSON variant. The
  // template variant comes from the template endpoint; every other
  // variant is shaped client-side from the full Export JSON package.
  // The payload then runs Optimizer -> Validator in the pipeline modal;
  // download stays gated on certification (no direct-download path).
  const lastExportSidecarRef = React.useRef<Record<string, unknown> | undefined>(undefined);

  const loadExportVariantPayload = useCallback(
    async (variant: ExportPipelineVariant) => {
      if (variant === "template") {
        lastExportSidecarRef.current = undefined;
        const template = await api.blueprint.getStorylineTemplate(
          projectId,
          confirmedStoryboardScale ?? undefined
        );
        return normalizeStorylinePayload(template).storyline ?? template;
      }
      const fullExport = await api.export.getProjectPackage(projectId, "json");
      lastExportSidecarRef.current = extractVerificationSidecar(fullExport, variant);
      return buildExportVariantPayload(fullExport, variant);
    },
    [projectId, confirmedStoryboardScale]
  );

  const handleFilterChange = (filter: ActFilterType) => {
    setCurrentFilter(filter);
    setCurrentPage(1);
  };

  // Narrative structure metadata from project settings / treatment
  const treatment = (project?.settings as any)?.treatment;
  const structureType: string = treatment?.structure_type || "4_act";
  const structureName: string = treatment?.structure_name || "";
  const treatmentActs: Array<any> | undefined = treatment?.acts;

  // Determine total acts dynamically: treatment acts length, or by structure type, or max scene act
  const maxSceneAct = scenes.reduce((max, s) => Math.max(max, s.act_number || 1), 1);
  const totalActs =
    treatmentActs?.length ||
    (structureType === "3_act"
      ? 3
      : structureType === "5_act"
      ? 5
      : Math.max(4, maxSceneAct));

  // Count scenes dynamically per act (1..totalActs)
  const actCountMap: Record<number, number> = {};
  for (let a = 1; a <= totalActs; a++) {
    actCountMap[a] = scenes.filter((s) => (s.act_number || 1) === a).length;
  }

  // Saved blueprint-contract act ratios (backend freytag distribution);
  // the filter bar scales these to the planned total for act previews
  // instead of inventing proportions. Null when no contract is saved.
  const contractActRatios: number[] | null = (() => {
    const dist = (project?.settings as any)?.blueprint_contract?.screenwriter_config
      ?.freytag_act_distribution;
    if (!Array.isArray(dist) || dist.length === 0) return null;
    const ratios = dist.map((item: any) => Number(item?.ratio));
    return ratios.every((r: number) => Number.isFinite(r) && r > 0) ? ratios : null;
  })();

  // Filter scenes dynamically
  const filteredScenes = scenes.filter((s) => {
    if (currentFilter === "ALL") return true;
    const act = s.act_number || 1;
    if (typeof currentFilter === "number") return act === currentFilter;
    if (currentFilter === "ACT_I") return act === 1;
    if (currentFilter === "ACT_II_A") return act === 2;
    if (currentFilter === "ACT_II_B") return act === 3;
    if (currentFilter === "ACT_III") return act === 4;
    if (currentFilter === "ACT_IV") return act === 4;
    if (currentFilter === "ACT_V") return act === 5;
    const parsedNum = Number(currentFilter);
    if (!isNaN(parsedNum)) return act === parsedNum;
    return true;
  });

  const PAGE_SIZE = 60;
  const totalPages = Math.max(1, Math.ceil(filteredScenes.length / PAGE_SIZE));
  const displayedScenes = filteredScenes.slice(
    (currentPage - 1) * PAGE_SIZE,
    currentPage * PAGE_SIZE
  );

  const totalRuntimeSeconds = scenes.reduce(
    (acc, s) => acc + (s.duration_target || 10.0),
    0
  );
  const runtimeMinutes = Math.floor(totalRuntimeSeconds / 60);
  const runtimeSecs = Math.round(totalRuntimeSeconds % 60);

  // Live scene production status counts for summary badges & progress indicator
  const statusCounts = scenes.reduce(
    (acc, s) => {
      const st = (s.status || "PLANNED").toUpperCase();
      if (st === "COMPLETED" || st === "APPROVED" || st === "LOCKED") {
        acc.completed += 1;
      } else if (st === "QC_PASSED") {
        acc.qcPassed += 1;
      } else if (st === "GENERATING" || st === "IN_PROGRESS") {
        acc.generating += 1;
      } else if (st === "FALLBACK") {
        acc.fallback += 1;
      } else {
        acc.planned += 1;
      }
      return acc;
    },
    { completed: 0, qcPassed: 0, generating: 0, planned: 0, fallback: 0 }
  );
  const doneOrQcCount = statusCounts.completed + statusCounts.qcPassed;
  const completionPct = scenes.length > 0 ? Math.round((doneOrQcCount / scenes.length) * 100) : 0;

  if (isLoading) {
    return (
      <AppShell activeProjectId={projectId}>
        <div className="flex flex-col items-center justify-center min-h-[60vh] gap-3">
          <Loader2 className="w-8 h-8 text-amber-500 animate-spin" />
          <p className="font-mono text-xs text-obsidian-secondary tracking-widest uppercase">
            Loading Storyboard Grid...
          </p>
        </div>
      </AppShell>
    );
  }

  return (
    <AppShell
      activeProjectId={projectId}
      activeProjectTitle={project?.title || "Storyboard"}
      currentStage={project?.operational_stage}
      stageName={project?.stage_name}
    >
      <div className="space-y-5">
        {/* =========================================================================
         * Header: Dynamic Storyboard Title & Metrics
         * ========================================================================= */}
        <div className="flex flex-col sm:flex-row sm:items-start justify-between gap-4 border-b border-border/70 pb-4">
          <div className="space-y-1.5">
            <div>
              <Link
                href="/dashboard"
                className="text-obsidian-muted hover:text-obsidian-primary transition-colors text-xs inline-flex items-center gap-1.5 font-mono"
              >
                <ArrowLeft className="w-3.5 h-3.5" />
                <span>Slate</span>
              </Link>
            </div>
            <h1 className="font-cinzel text-lg sm:text-xl font-bold text-obsidian-primary uppercase tracking-wider flex items-start gap-2.5 leading-snug">
              <Grid className="w-5 h-5 text-amber-500 shrink-0 mt-0.5" />
              <span className="break-words">
                {scenes.length > 0 ? `${scenes.length}-Scene ` : ""}
                {structureName || (totalActs === 3 ? "3-Act" : totalActs === 5 ? "5-Act" : "4-Act")} Visual Storyboard
              </span>
            </h1>
            <div className="text-xs font-mono text-obsidian-muted flex flex-wrap items-center gap-x-2 gap-y-1.5 pt-0.5">
              <span className="text-obsidian-secondary">{scenes.length} Scenes Total</span>
              <span>&bull;</span>
              <span className="text-obsidian-secondary">{totalRuntimeSeconds.toFixed(1)}s Runtime (~{runtimeMinutes}m {runtimeSecs}s)</span>
              <span>&bull;</span>
              <span
                className={
                  qcSummary?.status === "FAIL"
                    ? "inline-flex items-center gap-1 px-2 py-0.5 rounded bg-rose-500/10 border border-rose-500/25 text-rose-400 font-semibold shrink-0"
                    : qcSummary?.status === "PASS"
                    ? "inline-flex items-center gap-1 px-2 py-0.5 rounded bg-emerald-500/10 border border-emerald-500/25 text-emerald-400 font-semibold shrink-0"
                    : qcSummary?.status === "WARN"
                    ? "inline-flex items-center gap-1 px-2 py-0.5 rounded bg-amber-500/10 border border-amber-500/25 text-amber-400 font-semibold shrink-0"
                    : "inline-flex items-center gap-1 px-2 py-0.5 rounded bg-panel border border-border text-obsidian-muted font-semibold shrink-0"
                }
                title={
                  qcSummary && qcSummary.top_gaps?.length > 0
                    ? `Top gap: ${qcSummary.top_gaps[0].message}`
                    : "Real project-wide QC Continuum score"
                }
              >
                <span
                  className={
                    qcSummary?.status === "FAIL"
                      ? "w-1.5 h-1.5 rounded-full bg-rose-500"
                      : qcSummary?.status === "PASS"
                      ? "w-1.5 h-1.5 rounded-full bg-emerald-500"
                      : qcSummary?.status === "WARN"
                      ? "w-1.5 h-1.5 rounded-full bg-amber-500"
                      : "w-1.5 h-1.5 rounded-full bg-obsidian-muted"
                  }
                />
                {qcSummary && qcSummary.total_scenes > 0
                  ? `QC Continuum: ${Math.round(qcSummary.continuum_score)}%`
                  : "QC Continuum: Pending"}
              </span>

              {scenes.length > 0 && (
                <div className="inline-flex flex-wrap items-center gap-1.5 pl-1">
                  <span
                    className="inline-flex items-center gap-1.5 px-2 py-0.5 rounded bg-panel border border-border text-[10px] font-semibold text-obsidian-secondary"
                    title={`${doneOrQcCount} of ${scenes.length} scenes QC Passed, Completed, Approved, or Locked (${completionPct}%)`}
                  >
                    <span className="w-12 h-1.5 rounded-full bg-canvas overflow-hidden border border-border/80">
                      <span
                        className="block h-full bg-emerald-500 transition-all duration-300"
                        style={{ width: `${completionPct}%` }}
                      />
                    </span>
                    <span className="text-emerald-400 tabular-nums">{statusCounts.completed}</span>
                    <span className="text-obsidian-muted">Done</span>
                    <span className="text-obsidian-muted/80 tabular-nums">({completionPct}%)</span>
                  </span>
                  {statusCounts.qcPassed > 0 && (
                    <span className="px-2 py-0.5 rounded bg-cyan-500/10 border border-cyan-500/30 text-cyan-300 text-[10px] font-semibold tabular-nums">
                      {statusCounts.qcPassed} QC Passed
                    </span>
                  )}
                  {statusCounts.generating > 0 && (
                    <span className="px-2 py-0.5 rounded bg-amber-500/10 border border-amber-500/30 text-amber-300 text-[10px] font-semibold tabular-nums">
                      {statusCounts.generating} Active
                    </span>
                  )}
                  {statusCounts.planned > 0 && (
                    <span className="px-2 py-0.5 rounded bg-panel border border-border text-obsidian-muted text-[10px] font-semibold tabular-nums">
                      {statusCounts.planned} Planned
                    </span>
                  )}
                  {statusCounts.fallback > 0 && (
                    <span className="px-2 py-0.5 rounded bg-rose-500/10 border border-rose-500/30 text-rose-300 text-[10px] font-semibold tabular-nums">
                      {statusCounts.fallback} Fallback
                    </span>
                  )}
                </div>
              )}
            </div>
          </div>

          <div className="flex flex-wrap items-center gap-2 pt-1 sm:pt-0">
            <button
              type="button"
              onClick={handleOpenBlueprintModal}
              title="AI Provider settings (opens Blueprint studio)"
              className="flex items-center gap-1.5 px-3 py-1.5 rounded-lg bg-canvas hover:bg-elevated border border-border text-obsidian-secondary hover:text-amber-400 text-xs font-medium transition-colors"
            >
              <Cpu className="w-3.5 h-3.5" />
              <span>AI Provider</span>
            </button>
            <button
              type="button"
              onClick={handleOpenBlueprintModal}
              title="Storyline JSON template (opens Blueprint studio)"
              className="flex items-center gap-1.5 px-3 py-1.5 rounded-lg bg-canvas hover:bg-elevated border border-border text-obsidian-secondary hover:text-amber-400 text-xs font-medium transition-colors"
            >
              <FileJson className="w-3.5 h-3.5" />
              <span>Storyline Template</span>
            </button>
            <button
              type="button"
              onClick={handleOpenBlueprintModal}
              title="Import storyline JSON (opens Blueprint studio)"
              className="flex items-center gap-1.5 px-3 py-1.5 rounded-lg bg-canvas hover:bg-elevated border border-border text-obsidian-secondary hover:text-amber-400 text-xs font-medium transition-colors"
            >
              <Upload className="w-3.5 h-3.5" />
              <span>Import JSON</span>
            </button>
            <button
              type="button"
              onClick={() => setShowContinuityAudit((v) => !v)}
              className="flex items-center gap-1.5 px-3 py-1.5 rounded-lg bg-canvas hover:bg-elevated border border-amber-500/40 text-amber-400 text-xs font-medium transition-colors"
            >
              <ShieldCheck className="w-3.5 h-3.5" />
              <span>{showContinuityAudit ? "Hide Continuity Audit" : "Continuity Audit"}</span>
            </button>
            <Link
              href={`/projects/${projectId}/studio`}
              className="flex items-center gap-1.5 px-3 py-1.5 rounded-lg bg-canvas hover:bg-elevated border border-border text-obsidian-secondary hover:text-amber-400 text-xs font-medium transition-colors"
            >
              <Film className="w-3.5 h-3.5" />
              <span>NLE Studio</span>
            </Link>
            <Link
              href={`/projects/${projectId}/bible`}
              className="flex items-center gap-1.5 px-3 py-1.5 rounded-lg bg-canvas hover:bg-elevated border border-border text-obsidian-secondary hover:text-amber-400 text-xs font-medium transition-colors"
            >
              <BookOpen className="w-3.5 h-3.5" />
              <span>Production Bible</span>
            </Link>
            <button
              type="button"
              onClick={() => loadScenesData()}
              title="Refresh Storyboard"
              className="p-1.5 rounded-lg bg-canvas hover:bg-elevated border border-border text-obsidian-muted hover:text-obsidian-primary transition-colors"
            >
              <RefreshCw className="w-4 h-4" />
            </button>
          </div>
        </div>

        <div className="pt-4">
          <FullMovieExportWidget projectId={projectId} />
        </div>

        <div className="pt-4">
          <LlmConfigCard projectId={projectId} compact />
        </div>

        {/* =========================================================================
         * AI Render Provider Card (Global Acuan SQLite)
         * ========================================================================= */}
        <AIRenderProviderCard projectId={projectId} />

        {showContinuityAudit && (
          <>
            <div className="mb-4">
              <ContinuousFlowStudio
                projectId={projectId}
                defaultPlacement={selectedScene ? `SCENE_${selectedScene.scene_number}` : "SCENE_1"}
              />
            </div>

            <ContinuityAuditPanel
              projectId={projectId}
              onClose={() => setShowContinuityAudit(false)}
            />
          </>
        )}

        {/* =========================================================================
         * Storyboard Scale — must be confirmed BEFORE Blueprint Config
         * ========================================================================= */}
        <div
          ref={storyboardScaleRef}
          className="p-3.5 rounded-xl bg-panel border border-border/90 space-y-2.5 shadow-sm"
        >
          <div className="flex flex-wrap items-center justify-between gap-2">
            <div className="flex items-center gap-2">
              <Layers className="w-4 h-4 text-amber-400 shrink-0" />
              <h2 className="font-cinzel text-xs sm:text-sm font-bold text-obsidian-primary uppercase tracking-wider">
                Storyboard Scale
              </h2>
              <span className="text-[11px] text-obsidian-muted">
                Select before Blueprint Config — the blueprint initializes at this exact scene count.
              </span>
            </div>
            {confirmedStoryboardScale != null ? (
              <span className="text-[11px] font-semibold text-emerald-300">
                {confirmedStoryboardScale} scenes confirmed
              </span>
            ) : (
              <span className="text-[11px] font-semibold text-amber-300">
                Choose a scale to unlock Blueprint Config
              </span>
            )}
          </div>
          <div className="grid grid-cols-3 sm:grid-cols-6 gap-2">
            {STORYBOARD_SCALES.map((count) => (
              <button
                key={count}
                type="button"
                onClick={() => handleSelectStoryboardScale(count)}
                className={
                  confirmedStoryboardScale === count
                    ? "px-3 py-2 rounded-lg bg-amber-500/15 border border-amber-500 text-amber-300 text-xs font-bold transition-colors"
                    : "px-3 py-2 rounded-lg bg-canvas border border-border text-obsidian-secondary hover:border-amber-500/40 text-xs font-bold transition-colors"
                }
              >
                {count} Scenes
              </button>
            ))}
          </div>
        </div>

        {/* Canon & Preset Drift warning — before generation/export (v6.1) */}
        <CanonDriftBanner projectId={projectId} />

        {/* =========================================================================
         * Act Filter Bar & Blueprint Generation
         * ========================================================================= */}
        <ActFilterBar
          currentFilter={currentFilter}
          onChangeFilter={handleFilterChange}
          totalScenes={scenes.length}
          plannedScenes={confirmedStoryboardScale}
          contractActRatios={contractActRatios}
          actCounts={actCountMap}
          totalActs={totalActs}
          actsData={treatmentActs}
          structureType={structureType}
          onGenerateBlueprint={handleOpenBlueprintModal}
          isGeneratingBlueprint={false}
          onExportJsonVariant={(variant) => setExportVariant(variant)}
        />

        {/* =========================================================================
         * Render All Scenes (Google Flow / Muse Image) Sequential Batch Bar
         * ========================================================================= */}
        {scenes.length > 0 && (
          <div className="p-3.5 rounded-xl bg-panel border border-border/90 space-y-3 shadow-sm">
            <div className="flex flex-col md:flex-row md:items-center justify-between gap-3">
              <div className="space-y-1">
                <div className="flex flex-wrap items-center gap-2">
                  <Sparkles className="w-4 h-4 text-amber-400 shrink-0" />
                  <h2 className="font-cinzel text-xs sm:text-sm font-bold text-obsidian-primary uppercase tracking-wider">
                    Render All Scenes (Multi-Provider Batch)
                  </h2>
                  {batchStatus && batchStatus.provider !== "muse_image" && (
                    <span
                      className={`inline-flex items-center gap-1 px-2 py-0.5 rounded text-[10px] font-mono border ${
                        batchStatus.proxy_online
                          ? "bg-emerald-500/10 border-emerald-500/30 text-emerald-300"
                          : "bg-rose-500/10 border-rose-500/30 text-rose-300"
                      }`}
                      title={batchStatus.proxy_detail || undefined}
                    >
                      {batchStatus.proxy_online ? (
                        <Wifi className="w-3 h-3" />
                      ) : (
                        <WifiOff className="w-3 h-3" />
                      )}
                      <span>{batchStatus.proxy_online ? "SOCKS5 Online" : "SOCKS5 Offline"}</span>
                    </span>
                  )}
                </div>
                <p className="text-[11px] font-mono text-obsidian-muted">
                  Render seluruh shot di setiap scene secara berurutan dari Scene #1 &bull; Overwrite &amp; hapus gambar lama otomatis.
                </p>
              </div>

              <div className="flex flex-wrap items-center gap-2">
                {batchStatus?.status === "running" ? (
                  <button
                    type="button"
                    onClick={handleCancelRenderAll}
                    disabled={isBatchActionLoading}
                    className="px-3.5 py-2 rounded-lg bg-rose-500/15 hover:bg-rose-500/25 border border-rose-500/40 text-rose-300 font-bold text-xs flex items-center gap-1.5 transition-colors disabled:opacity-50"
                  >
                    {isBatchActionLoading ? (
                      <Loader2 className="w-3.5 h-3.5 animate-spin" />
                    ) : (
                      <Square className="w-3.5 h-3.5" />
                    )}
                    <span>Cancel</span>
                  </button>
                ) : (batchStatus?.status === "failed" || batchStatus?.status === "cancelled") &&
                  batchStatus.has_batch ? (
                  <>
                    <button
                      type="button"
                      onClick={handleResumeRenderAll}
                      disabled={isBatchActionLoading}
                      className="px-3.5 py-2 rounded-lg bg-amber-500 hover:bg-amber-600 text-canvas font-bold text-xs flex items-center gap-1.5 transition-colors shadow-glow disabled:opacity-50"
                    >
                      {isBatchActionLoading ? (
                        <Loader2 className="w-3.5 h-3.5 animate-spin" />
                      ) : (
                        <RotateCcw className="w-3.5 h-3.5" />
                      )}
                      <span>
                        Resume dari Scene #{batchStatus.current_scene_number ?? 1} Shot #
                        {batchStatus.current_shot_number ?? 1}
                      </span>
                    </button>
                    <button
                      type="button"
                      onClick={() => setConfirmStartModalOpen(true)}
                      disabled={isBatchActionLoading}
                      className="px-3 py-2 rounded-lg bg-canvas hover:bg-elevated border border-border text-obsidian-secondary hover:text-amber-400 font-bold text-xs flex items-center gap-1.5 transition-colors disabled:opacity-50"
                    >
                      <Play className="w-3.5 h-3.5" />
                      <span>Render Ulang Semua dari Awal</span>
                    </button>
                  </>
                ) : (
                  <button
                    type="button"
                    onClick={() => setConfirmStartModalOpen(true)}
                    disabled={isBatchActionLoading || scenes.length === 0}
                    className="px-3.5 py-2 rounded-lg bg-amber-500 hover:bg-amber-600 text-canvas font-bold text-xs flex items-center gap-1.5 transition-colors shadow-glow disabled:opacity-50"
                  >
                    {isBatchActionLoading ? (
                      <Loader2 className="w-3.5 h-3.5 animate-spin" />
                    ) : (
                      <Play className="w-3.5 h-3.5" />
                    )}
                    <span>
                      {batchStatus?.status === "completed"
                        ? "Render Ulang Semua dari Awal"
                        : "Render All Scenes (Google Flow)"}
                    </span>
                  </button>
                )}
                <button
                  type="button"
                  onClick={() => setConfirmMuseModalOpen(true)}
                  disabled={isMuseBatchLoading || scenes.length === 0}
                  className="px-3.5 py-2 rounded-lg bg-purple-600 hover:bg-purple-700 text-white font-bold text-xs flex items-center gap-1.5 transition-colors shadow-glow disabled:opacity-50"
                >
                  {isMuseBatchLoading ? (
                    <Loader2 className="w-3.5 h-3.5 animate-spin" />
                  ) : (
                    <Sparkles className="w-3.5 h-3.5" />
                  )}
                  <span>Render All Scenes (Muse Image)</span>
                </button>
              </div>
            </div>

            {/* Inline Confirmation Prompt */}
            {confirmStartModalOpen && (
              <div className="p-3 rounded-lg bg-amber-500/10 border border-amber-500/35 flex flex-col sm:flex-row sm:items-center justify-between gap-3">
                <div className="text-xs text-amber-200 space-y-0.5">
                  <p className="font-bold">Konfirmasi Render All Scenes (Google Flow)</p>
                  <p className="text-[11px] text-amber-200/85">
                    Seluruh {scenes.length} scene &amp; seluruh shot di dalamnya akan di-render ulang berurutan dari Scene #1. Gambar lama akan ditimpa dan file lamanya dihapus dari disk setelah gambar baru tersimpan.
                  </p>
                </div>
                <div className="flex items-center gap-2 shrink-0">
                  <button
                    type="button"
                    onClick={() => setConfirmStartModalOpen(false)}
                    disabled={isBatchActionLoading}
                    className="px-3 py-1.5 rounded-lg bg-canvas hover:bg-elevated border border-border text-xs text-obsidian-secondary font-medium"
                  >
                    Batal
                  </button>
                  <button
                    type="button"
                    onClick={() => handleStartRenderAll("google_flow")}
                    disabled={isBatchActionLoading}
                    className="px-3 py-1.5 rounded-lg bg-amber-500 hover:bg-amber-600 text-canvas text-xs font-bold flex items-center gap-1.5"
                  >
                    {isBatchActionLoading && <Loader2 className="w-3.5 h-3.5 animate-spin" />}
                    <span>Ya, Mulai Render Semua</span>
                  </button>
                </div>
              </div>
            )}

            {/* Inline Confirmation Prompt (Muse Image) */}
            {confirmMuseModalOpen && (
              <div className="p-3 rounded-lg bg-purple-500/10 border border-purple-500/35 flex flex-col sm:flex-row sm:items-center justify-between gap-3">
                <div className="text-xs text-purple-200 space-y-0.5">
                  <p className="font-bold">Konfirmasi Render All Scenes (Muse Image)</p>
                  <p className="text-[11px] text-purple-200/85">
                    Seluruh {scenes.length} scene &amp; seluruh shot di dalamnya akan di-render ulang berurutan dari Scene #1 memakai konfigurasi Muse Image tersimpan pada AI Render Provider (Global Acuan). Gambar lama akan ditimpa dan file lamanya dihapus dari disk setelah gambar baru tersimpan.
                  </p>
                </div>
                <div className="flex items-center gap-2 shrink-0">
                  <button
                    type="button"
                    onClick={() => setConfirmMuseModalOpen(false)}
                    disabled={isMuseBatchLoading}
                    className="px-3 py-1.5 rounded-lg bg-canvas hover:bg-elevated border border-border text-xs text-obsidian-secondary font-medium"
                  >
                    Batal
                  </button>
                  <button
                    type="button"
                    onClick={() => handleStartRenderAll("muse_image")}
                    disabled={isMuseBatchLoading}
                    className="px-3 py-1.5 rounded-lg bg-purple-600 hover:bg-purple-700 text-white text-xs font-bold flex items-center gap-1.5"
                  >
                    {isMuseBatchLoading && <Loader2 className="w-3.5 h-3.5 animate-spin" />}
                    <span>Ya, Mulai Render Semua</span>
                  </button>
                </div>
              </div>
            )}

            {/* Running Progress Bar */}
            {batchStatus?.status === "running" && (
              <div className="space-y-1.5 pt-1">
                {(() => {
                  const totalShots = Math.max(1, batchStatus.total_shots || 1);
                  const doneShots = Math.min(totalShots, batchStatus.completed_shots || 0);
                  const pct = Math.round((doneShots / totalShots) * 100);
                  return (
                    <>
                      <div className="flex flex-wrap items-center justify-between gap-2 text-[11px] font-mono">
                        <div className="flex items-center gap-2 text-amber-300 font-semibold">
                          <Loader2 className="w-3.5 h-3.5 animate-spin shrink-0" />
                          <span>
                            Rendering Scene {batchStatus.current_scene_number ?? batchStatus.completed_scenes + 1} /{" "}
                            {batchStatus.total_scenes} &bull; Shot {doneShots + (doneShots < totalShots ? 1 : 0)} /{" "}
                            {batchStatus.total_shots}
                            {batchStatus.current_shot_number ? ` (Shot #${batchStatus.current_shot_number})` : ""}
                          </span>
                        </div>
                        <div className="flex items-center gap-2 text-obsidian-secondary">
                          {batchStatus.active_account_id && (
                            <span className="px-2 py-0.5 rounded bg-canvas border border-border text-[10px] text-amber-300">
                              {batchStatus.active_account_label || `Akun #${batchStatus.active_account_id}`}
                            </span>
                          )}
                          <span className="font-bold text-amber-400 tabular-nums">{pct}%</span>
                        </div>
                      </div>
                      <div className="w-full h-2 rounded-full bg-canvas border border-border overflow-hidden">
                        <div
                          className="h-full bg-amber-500 transition-all duration-500"
                          style={{ width: `${pct}%` }}
                        />
                      </div>
                    </>
                  );
                })()}
              </div>
            )}

            {/* Completed Banner */}
            {batchStatus?.status === "completed" && batchStatus.has_batch && (
              <div className="p-2.5 rounded-lg bg-emerald-500/10 border border-emerald-500/30 flex items-center gap-2 text-xs text-emerald-300 font-mono">
                <CheckCircle2 className="w-4 h-4 text-emerald-400 shrink-0" />
                <span>
                  Render All Scenes selesai: {batchStatus.completed_scenes}/{batchStatus.total_scenes} scenes &bull;{" "}
                  {batchStatus.completed_shots}/{batchStatus.total_shots} shots ter-render.
                </span>
              </div>
            )}

            {/* Partial Success Banner */}
            {batchStatus?.status === "partial_success" && batchStatus.has_batch && (
              <div className="p-2.5 rounded-lg bg-amber-500/10 border border-amber-500/30 flex items-start gap-2 text-xs text-amber-300 font-mono">
                <AlertTriangle className="w-4 h-4 text-amber-400 shrink-0 mt-0.5" />
                <div className="space-y-0.5">
                  <p>
                    Render All Scenes selesai sebagian: {batchStatus.completed_scenes}/{batchStatus.total_scenes}{" "}
                    scenes &bull; {batchStatus.completed_shots}/{batchStatus.total_shots} shots berhasil,{" "}
                    {batchStatus.failed_shots ?? Math.max(0, batchStatus.total_shots - batchStatus.completed_shots)}{" "}
                    gagal.
                  </p>
                  {batchStatus.last_error && <p className="text-[11px] text-amber-200/80">{batchStatus.last_error}</p>}
                </div>
              </div>
            )}

            {/* Failed / Cancelled / Action Error Banner */}
            {(batchActionError ||
              ((batchStatus?.status === "failed" || batchStatus?.status === "cancelled") &&
                batchStatus.last_error)) && (
              <div className="p-2.5 rounded-lg bg-rose-500/10 border border-rose-500/30 flex items-start justify-between gap-2 text-xs text-rose-300 font-mono">
                <div className="flex items-start gap-2">
                  <AlertTriangle className="w-4 h-4 text-rose-400 shrink-0 mt-0.5" />
                  <div className="space-y-0.5">
                    {batchActionError && <p>{batchActionError}</p>}
                    {batchStatus?.last_error && (
                      <p>
                        Batch berhenti di Scene #{batchStatus.current_scene_number ?? 1} Shot #
                        {batchStatus.current_shot_number ?? 1} ({batchStatus.completed_shots}/{batchStatus.total_shots}{" "}
                        shots): {batchStatus.last_error}
                      </p>
                    )}
                  </div>
                </div>
                {batchActionError && (
                  <button
                    type="button"
                    onClick={() => setBatchActionError(null)}
                    className="text-rose-400 hover:text-rose-200 font-bold px-1"
                  >
                    &times;
                  </button>
                )}
              </div>
            )}
          </div>
        )}

        {/* Error Notification Banner */}
        {error && (
          <div className="p-4 rounded-xl bg-rose-500/10 border border-rose-500/30 flex items-center justify-between text-xs text-rose-300">
            <div className="flex items-center gap-2">
              <AlertTriangle className="w-4 h-4 text-rose-400 shrink-0" />
              <span>{error}</span>
            </div>
            <div className="flex items-center gap-2">
              <button
                type="button"
                onClick={() => loadScenesData()}
                className="px-3 py-1 rounded bg-rose-500/20 hover:bg-rose-500/30 text-rose-200 font-bold border border-rose-500/40 transition-colors"
              >
                Retry
              </button>
              <button
                type="button"
                onClick={() => setError(null)}
                className="text-rose-400 hover:text-rose-200 text-sm font-bold px-1"
              >
                &times;
              </button>
            </div>
          </div>
        )}

        {/* =========================================================================
         * 4-Act Visual Storyboard Grid (Virtualized / Paginated)
         * ========================================================================= */}
        {scenes.length === 0 ? (
          <div className="flex flex-col items-center justify-center py-16 px-4 border border-dashed border-border rounded-2xl bg-panel/50 text-center space-y-4">
            <div className="w-12 h-12 rounded-full bg-amber-500/10 flex items-center justify-center text-amber-400">
              <Grid className="w-6 h-6" />
            </div>
            <div className="space-y-1">
              <h3 className="font-cinzel text-base font-bold text-obsidian-primary uppercase">No Storyboard Scenes Yet</h3>
              <p className="text-xs text-obsidian-muted max-w-md">
                Launch the Polya AI Screenplay Writer Blueprint generator to create 50 to 450 calibrated scenes with character cast and dramatic beats.
              </p>
            </div>
            <button
              type="button"
              onClick={handleOpenBlueprintModal}
              disabled={needsStoryboardScale}
              title={needsStoryboardScale ? "Select a storyboard scale above first" : undefined}
              className="px-4 py-2 rounded-lg bg-amber-500 hover:bg-amber-600 text-canvas font-bold text-xs flex items-center gap-2 transition-colors shadow-glow disabled:opacity-40 disabled:cursor-not-allowed"
            >
              <Sparkles className="w-4 h-4" />
              <span>{needsStoryboardScale ? "Select Storyboard Scale First" : "Generate Blueprint"}</span>
            </button>
          </div>
        ) : (
          <div className="grid grid-cols-1 sm:grid-cols-2 md:grid-cols-3 xl:grid-cols-4 gap-3.5">
            {displayedScenes.map((scene) => (
              <SceneCard
                key={scene.id}
                scene={scene}
                isSelected={selectedScene?.id === scene.id}
                onSelect={(s) => setSelectedScene(s)}
                structureType={structureType}
                totalActs={totalActs}
                projectId={projectId}
                catalog={providerCatalog}
                defaultConfig={defaultRenderConfig}
                projectAspectRatio={project?.aspect_ratio}
                onDefaultsChanged={setDefaultRenderConfig}
              />
            ))}
          </div>
        )}

        {/* Pagination Bar for Large Scene Counts (>60 scenes) */}
        {totalPages > 1 && (
          <div className="flex flex-col sm:flex-row items-center justify-between gap-3 p-3 rounded-xl bg-panel border border-border text-xs font-mono">
            <span className="text-obsidian-muted">
              Showing scenes {(currentPage - 1) * PAGE_SIZE + 1}–{Math.min(currentPage * PAGE_SIZE, filteredScenes.length)} of {filteredScenes.length}
            </span>
            <div className="flex items-center gap-2">
              <button
                type="button"
                onClick={() => setCurrentPage((p) => Math.max(1, p - 1))}
                disabled={currentPage === 1}
                className="px-2.5 py-1.5 rounded-lg bg-canvas hover:bg-elevated border border-border text-obsidian-secondary disabled:opacity-40 transition-colors flex items-center gap-1"
              >
                <ChevronLeft className="w-3.5 h-3.5" />
                <span>Prev</span>
              </button>
              <span className="px-2 font-bold text-obsidian-primary">
                Page {currentPage} / {totalPages}
              </span>
              <button
                type="button"
                onClick={() => setCurrentPage((p) => Math.min(totalPages, p + 1))}
                disabled={currentPage === totalPages}
                className="px-2.5 py-1.5 rounded-lg bg-canvas hover:bg-elevated border border-border text-obsidian-secondary disabled:opacity-40 transition-colors flex items-center gap-1"
              >
                <span>Next</span>
                <ChevronRight className="w-3.5 h-3.5" />
              </button>
            </div>
          </div>
        )}

        {/* =========================================================================
         * Slide-In Scene Detail Drawer / Sheet
         * ========================================================================= */}
        {selectedScene && (
          <SceneDetailDrawer
            scene={selectedScene}
            onClose={() => setSelectedScene(null)}
            onSceneUpdated={loadScenesData}
            onScenePatched={handleScenePatched}
            styleCode={project?.target_style_code || "#Style 01"}
            isNonVerbal={
              (project?.settings as any)?.blueprint_contract?.screenwriter_config?.dialogue_calibration?.spoken_dialogue_allowed === false ||
              !!(project?.settings as any)?.preset_data?.bible_blueprint?.world_rules?.visual_non_verbal_mode?.enabled ||
              (project?.settings as any)?.preset_slug === "youtube-global-kids-comedy-non-verbal"
            }
          />
        )}

        {/* =========================================================================
         * Blueprint Configuration Modal (Polya Dual-Agent Master Control Plane)
         * ========================================================================= */}
        <BlueprintModal
          isOpen={isBlueprintModalOpen}
          onClose={() => setIsBlueprintModalOpen(false)}
          projectId={projectId}
          onRefreshScenes={() => loadScenesData({ silent: true })}
          existingScenesCount={scenes.length}
          presetDefaults={(project?.settings as any)?.preset_data?.storyboard_defaults}
          projectStyleCode={project?.target_style_code}
          initialTotalScenes={confirmedStoryboardScale ?? undefined}
          storyboardScale={confirmedStoryboardScale ?? undefined}
          onStoryboardScaleChange={handleSelectStoryboardScale}
        />
        {exportVariant && (
          <ExportPipelineModal
            projectId={projectId}
            variant={exportVariant}
            onClose={() => setExportVariant(null)}
            loadPayload={loadExportVariantPayload}
            getVerificationSidecar={() => lastExportSidecarRef.current}
          />
        )}
      </div>
    </AppShell>
  );
}
