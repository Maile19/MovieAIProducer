"use client";

import React, { useState, useEffect, useCallback, useMemo, useRef } from "react";
import { useParams } from "next/navigation";
import { useQueryClient } from "@tanstack/react-query";
import AppShell from "@/components/layout/AppShell";
import LeftNavPipeline from "@/components/studio/LeftNavPipeline";
import FullMovieExportWidget from "@/components/studio/FullMovieExportWidget";
import DualViewportPlayer, { AspectRatioType, PlaybackScope } from "@/components/studio/DualViewportPlayer";
import ScrubberTimeline from "@/components/studio/ScrubberTimeline";
import ApprovalGateModal from "@/components/studio/ApprovalGateModal";
import MatrixSelector, { SelectedMatrixState } from "@/components/studio/MatrixSelector";
import PromptTranspiler from "@/components/studio/PromptTranspiler";
import SavePresetModal from "@/components/presets/SavePresetModal";
import { ContinuousFlowStudio } from "@/components/studio/ContinuousFlowStudio";
import { api, Project, Character, PipelineStatusResponse, Scene, Shot, QCReport, ProjectQCSummary } from "@/lib/api";
import { Loader2, AlertCircle, ArrowLeft, RefreshCw, BookmarkPlus, Sparkles, Film } from "lucide-react";
import Link from "next/link";

export default function StudioPage() {
  const params = useParams();
  const queryClient = useQueryClient();
  const projectId = (params?.id as string) || "";

  const [project, setProject] = useState<Project | null>(null);
  const [pipelineStatus, setPipelineStatus] = useState<PipelineStatusResponse | null>(null);
  const [viewingStage, setViewingStage] = useState<number>(1);
  const [catalog, setCatalog] = useState<any>(null);
  const [isLoading, setIsLoading] = useState(true);
  const [errorMsg, setErrorMsg] = useState<string | null>(null);
  const [isSavePresetModalOpen, setIsSavePresetModalOpen] = useState(false);

  // 360p Preview state (Point 8 & Refinement 4)
  const [previewUrl, setPreviewUrl] = useState<string | null>(null);
  const [previewProvider, setPreviewProvider] = useState<string | null>(null);
  const [isLoadingPreview, setIsLoadingPreview] = useState<boolean>(false);
  const [previewError, setPreviewError] = useState<string | null>(null);

  // Characters for B-Roll DNA Master Lock continuity
  const [characters, setCharacters] = useState<Character[]>([]);
  const [activeCharacterId, setActiveCharacterId] = useState<string | null>(null);

  // Active Scene, Shots cache, Primary Shot, and real QC state
  const [scenes, setScenes] = useState<Scene[]>([]);
  const [activeSceneId, setActiveSceneId] = useState<string | null>(null);
  const [shotsByScene, setShotsByScene] = useState<Record<string, Shot[]>>({});
  const [playbackScope, setPlaybackScope] = useState<PlaybackScope>("scene");
  const [activeShot, setActiveShot] = useState<Shot | null>(null);
  const [qcSummary, setQcSummary] = useState<ProjectQCSummary | null>(null);
  const [activeSceneQc, setActiveSceneQc] = useState<QCReport | null>(null);
  const shotsBySceneRef = useRef<Record<string, Shot[]>>({});
  shotsBySceneRef.current = shotsByScene;
  const loadingAllShotsRef = useRef(false);

  // Studio viewport & matrix state
  const [aspectRatio, setAspectRatio] = useState<AspectRatioType>("2.39:1");
  const [selectedMatrix, setSelectedMatrix] = useState<SelectedMatrixState>({
    styleCode: "#Style 01",
    lightCode: "#Light 01",
    actCode: "#Act 01",
    camCode: "#Cam 01",
    lensCode: "#Lens 01",
    compCode: "#Comp 01",
    speedCode: "#Speed 01",
  });

  // Fetch project, matrix catalog, and characters
  const loadStudioData = useCallback(async () => {
    try {
      setIsLoading(true);
      setErrorMsg(null);

      // Fetch project, catalog, characters, scenes, and QC summary in parallel
      const [projRes, catalogRes, charsRes, scenesRes, qcRes] = await Promise.allSettled([
        api.projects.get(projectId),
        api.catalog.getMatrix(),
        api.bible.listCharacters(projectId),
        api.scenes.list(projectId),
        api.qc.getProjectSummary(projectId),
      ]);

      if (projRes.status === "fulfilled" && projRes.value?.data) {
        const p = projRes.value.data;
        setProject(p);
        if (p.pipeline_status) {
          setPipelineStatus(p.pipeline_status);
          const currentWorking = p.pipeline_status.header_metrics?.current_working_stage || p.operational_stage || 1;
          setViewingStage((prev) => prev || currentWorking);
        } else {
          setViewingStage((prev) => prev || p.operational_stage || 1);
        }
        if (p.aspect_ratio) {
          if (p.aspect_ratio === "2.39:1" || p.aspect_ratio === "16:9" || p.aspect_ratio === "9:16") {
            setAspectRatio(p.aspect_ratio as AspectRatioType);
          }
        }
        if (p.target_style_code) {
          setSelectedMatrix((prev) => ({ ...prev, styleCode: p.target_style_code }));
        }
        // Restore persistent preview across studio reloads
        if (p.settings && typeof p.settings.preview_url === "string") {
          setPreviewUrl(p.settings.preview_url);
        }
        if (p.settings && typeof p.settings.preview_provider === "string") {
          setPreviewProvider(p.settings.preview_provider);
        }
      } else {
        setErrorMsg("Failed to load project details from server.");
      }

      if (catalogRes.status === "fulfilled" && catalogRes.value?.data) {
        setCatalog(catalogRes.value.data);
      }

      if (charsRes.status === "fulfilled" && charsRes.value?.data) {
        const charList = charsRes.value.data;
        if (Array.isArray(charList)) {
          setCharacters(charList);
          setActiveCharacterId((prev) => prev || charList[0]?.id || null);
        }
      }

      if (scenesRes.status === "fulfilled" && scenesRes.value?.data) {
        const scList = scenesRes.value.data;
        setScenes(scList);
        setShotsByScene({});
        setActiveSceneId((prev) => (prev && scList.some((s) => s.id === prev) ? prev : scList[0]?.id || null));
      }

      if (qcRes.status === "fulfilled" && qcRes.value?.data) {
        setQcSummary(qcRes.value.data);
      }
    } catch (err: any) {
      setErrorMsg(err.message || "Failed to load studio project.");
    } finally {
      setIsLoading(false);
    }
  }, [projectId]);

  useEffect(() => {
    if (projectId) {
      loadStudioData();
    }
  }, [projectId, loadStudioData]);

  const applyShotToMatrix = useCallback((shot: Shot) => {
    setSelectedMatrix((prev) => ({
      ...prev,
      camCode: shot.camera_code || prev.camCode,
      lensCode: shot.lens_code || prev.lensCode,
      compCode: shot.comp_code || prev.compCode,
      lightCode: shot.light_code || shot.lighting_code || prev.lightCode,
      actCode: shot.act_code || prev.actCode,
      speedCode: shot.speed_code || prev.speedCode,
    }));
  }, []);

  // Hydrate all shots & real QC audit for active scene
  useEffect(() => {
    if (!activeSceneId) {
      setActiveShot(null);
      setActiveSceneQc(null);
      return;
    }
    let cancelled = false;
    Promise.allSettled([api.scenes.listShots(activeSceneId), api.qc.auditScene(activeSceneId)]).then(
      ([shotsRes, auditRes]) => {
        if (cancelled) return;
        if (shotsRes.status === "fulfilled" && Array.isArray(shotsRes.value?.data)) {
          const sortedShots = [...shotsRes.value.data].sort(
            (a, b) => (a.shot_number ?? 0) - (b.shot_number ?? 0)
          );
          setShotsByScene((prev) => ({ ...prev, [activeSceneId]: sortedShots }));
          if (sortedShots.length > 0) {
            setActiveShot((prevShot) => {
              const preserved =
                prevShot && prevShot.scene_id === activeSceneId
                  ? sortedShots.find((sh) => sh.id === prevShot.id)
                  : null;
              const chosen = preserved || sortedShots[0];
              applyShotToMatrix(chosen);
              return chosen;
            });
          } else {
            setActiveShot(null);
          }
        } else {
          setActiveShot(null);
        }
        if (auditRes.status === "fulfilled" && auditRes.value?.data) {
          setActiveSceneQc(auditRes.value.data);
        }
      }
    );
    return () => {
      cancelled = true;
    };
  }, [activeSceneId, applyShotToMatrix]);

  // Preload shots for remaining scenes when user enters "All Scenes" full-animatic mode
  const loadAllScenesShots = useCallback(async () => {
    if (loadingAllShotsRef.current || scenes.length === 0) return;
    const missingScenes = scenes.filter((sc) => !shotsBySceneRef.current[sc.id]);
    if (missingScenes.length === 0) return;

    loadingAllShotsRef.current = true;
    try {
      const batchSize = 6;
      for (let i = 0; i < missingScenes.length; i += batchSize) {
        const batch = missingScenes.slice(i, i + batchSize);
        const results = await Promise.allSettled(
          batch.map(async (sc) => {
            const res = await api.scenes.listShots(sc.id);
            const list = Array.isArray(res?.data)
              ? [...res.data].sort((a, b) => (a.shot_number ?? 0) - (b.shot_number ?? 0))
              : [];
            return { sceneId: sc.id, shots: list };
          })
        );
        const updates: Record<string, Shot[]> = {};
        for (const r of results) {
          if (r.status === "fulfilled") {
            updates[r.value.sceneId] = r.value.shots;
          }
        }
        if (Object.keys(updates).length > 0) {
          setShotsByScene((prev) => ({ ...prev, ...updates }));
        }
      }
    } finally {
      loadingAllShotsRef.current = false;
    }
  }, [scenes]);

  const handleActiveShotChange = useCallback(
    (shot: Shot | null) => {
      setActiveShot(shot);
      if (shot) {
        applyShotToMatrix(shot);
      }
    },
    [applyShotToMatrix]
  );

  const handlePlaybackScopeChange = useCallback((scope: PlaybackScope) => {
    setPlaybackScope(scope);
  }, []);

  useEffect(() => {
    if (playbackScope === "all" && scenes.length > 0) {
      void loadAllScenesShots();
    }
  }, [playbackScope, scenes, loadAllScenesShots]);

  const activeSceneShots = useMemo(
    () => (activeSceneId ? shotsByScene[activeSceneId] || [] : []),
    [activeSceneId, shotsByScene]
  );

  const handleUpdateMatrix = (updates: Partial<SelectedMatrixState>) => {
    setSelectedMatrix((prev) => ({ ...prev, ...updates }));
  };

  const handleStageSelect = (newStage: number) => {
    // Pure viewport navigation: strictly does NOT mutate database operational_stage
    setViewingStage(newStage);
  };

  const handleApproveGate = async (stageNum: number, notes?: string) => {
    try {
      const res = await api.projects.gateSignoff(projectId, {
        stage: stageNum,
        action: "APPROVE",
        notes: notes || `Showrunner Stage ${stageNum} signoff confirmed.`,
      });
      if (res?.data) {
        setPipelineStatus(res.data);
        await queryClient.invalidateQueries({ queryKey: ["projects"] });
        await loadStudioData();
      }
    } catch (err: any) {
      console.error("Failed to approve gate", err);
    }
  };

  const handleRevokeGate = async (stageNum: number, notes?: string) => {
    try {
      const res = await api.projects.gateSignoff(projectId, {
        stage: stageNum,
        action: "REVOKE",
        notes: notes || `Stage ${stageNum} gate revoked for revision.`,
      });
      if (res?.data) {
        setPipelineStatus(res.data);
        await queryClient.invalidateQueries({ queryKey: ["projects"] });
        await loadStudioData();
      }
    } catch (err: any) {
      console.error("Failed to revoke gate", err);
    }
  };

  const handleGeneratePreview = async () => {
    try {
      setIsLoadingPreview(true);
      setPreviewError(null);
      const res = await api.previews.generateProjectPreview(projectId, {
        aspect_ratio: aspectRatio,
      });
      if (res && res.preview_url) {
        setPreviewUrl(res.preview_url);
        if (res.provider) {
          setPreviewProvider(res.provider);
        }
        return;
      }
      const queuedJobId =
        res?.job_id || res?.data?.job_id || (res?.status === "queued" ? res?.data?.job_id : undefined);
      if (queuedJobId) {
        const deadline = Date.now() + 450_000;
        let lastStatus = "queued";
        while (Date.now() < deadline) {
          await new Promise((resolve) => setTimeout(resolve, 3000));
          const job = await api.flow.getJob(queuedJobId);
          lastStatus = job.status;
          if (job.status === "completed" && job.image_url) {
            setPreviewUrl(job.image_url);
            setPreviewProvider("google_flow");
            return;
          }
          if (job.status === "failed") {
            throw new Error(job.error_message || "Generasi Google Flow gagal.");
          }
        }
        throw new Error(`Waktu tunggu antrean Google Flow habis (status terakhir: ${lastStatus}).`);
      }
    } catch (err: any) {
      console.error("Failed to generate 360p preview", err);
      setPreviewError(err?.message || "Preview generation failed. Please try again.");
    } finally {
      setIsLoadingPreview(false);
    }
  };

  if (isLoading) {
    return (
      <AppShell activeProjectId={projectId}>
        <div className="flex flex-col items-center justify-center min-h-[60vh] gap-3">
          <Loader2 className="w-8 h-8 text-amber-500 animate-spin" />
          <p className="font-mono text-xs text-obsidian-secondary tracking-widest uppercase">
            Initializing Hollywood NLE 3-Pane Viewport...
          </p>
        </div>
      </AppShell>
    );
  }

  if (errorMsg && !project) {
    return (
      <AppShell activeProjectId={projectId}>
        <div className="max-w-md mx-auto my-16 p-6 rounded-2xl bg-panel border border-border text-center space-y-4">
          <AlertCircle className="w-10 h-10 text-rose-500 mx-auto" />
          <h2 className="font-cinzel text-lg font-bold text-obsidian-primary">
            Studio Initialization Error
          </h2>
          <p className="text-xs text-obsidian-secondary font-mono">{errorMsg}</p>
          <div className="pt-2 flex justify-center gap-2">
            <Link
              href="/dashboard"
              className="px-4 py-2 rounded-lg bg-canvas border border-border text-xs text-obsidian-secondary hover:text-obsidian-primary"
            >
              Return to Slate
            </Link>
            <button
              type="button"
              onClick={loadStudioData}
              className="px-4 py-2 rounded-lg bg-amber-500 text-canvas font-bold text-xs"
            >
              Retry
            </button>
          </div>
        </div>
      </AppShell>
    );
  }

  const currentWorkingStage = pipelineStatus?.header_metrics?.current_working_stage || project?.operational_stage || 1;
  const currentWorkingStep = pipelineStatus?.header_metrics?.current_working_step || 1;
  const activeViewingStage = viewingStage || currentWorkingStage;
  const viewingStageDef = pipelineStatus?.stages?.[`S${activeViewingStage.toString().padStart(2, "0")}`];
  const gateHistory = Array.isArray(project?.settings?.gate_history) ? project.settings.gate_history : [];
  const activeScene = scenes.find((s) => s.id === activeSceneId) || null;
  const activeCharacter = characters.find((c) => c.id === activeCharacterId) || characters[0] || null;
  const activeSceneTitle = activeScene
    ? `SCENE ${activeScene.scene_number.toString().padStart(2, "0")} — ${activeScene.slugline}`
    : viewingStageDef?.name
    ? `STAGE ${activeViewingStage}: ${viewingStageDef.name}`
    : "No Active Scene Selected";
  const resolvedPreviewUrl = activeScene?.preview_url || previewUrl;
  const resolvedPreviewProvider = activeScene?.preview_provider || previewProvider;
  const resolvedQcStatus = activeSceneQc?.status || (qcSummary && qcSummary.total_scenes > 0 ? qcSummary.status : null);
  const resolvedQcScore =
    activeSceneQc?.overall_score_100 ??
    (qcSummary && qcSummary.total_scenes > 0 ? qcSummary.continuum_score : null);

  return (
    <AppShell
      activeProjectId={projectId}
      activeProjectTitle={project?.title || "Production Studio"}
      currentStage={currentWorkingStage}
      stageName={project?.stage_name}
    >
      <div className="space-y-4">
        {/* =========================================================================
         * Studio Sub-Header & Quick Navigation (Vertical Hierarchy for Mobile & Desktop)
         * ========================================================================= */}
        <div className="flex flex-col sm:flex-row sm:items-start justify-between gap-4 border-b border-border/70 pb-4">
          <div className="space-y-1.5">
            {/* Baris 1: Standalone Slate Navigation */}
            <div>
              <Link
                href="/dashboard"
                className="text-obsidian-muted hover:text-obsidian-primary transition-colors text-xs inline-flex items-center gap-1.5 font-mono"
              >
                <ArrowLeft className="w-3.5 h-3.5" />
                <span>Slate</span>
              </Link>
            </div>

            {/* Baris 2: Judul Studio Penuh, Rata Kiri, break-words */}
            <h1 className="font-cinzel text-base sm:text-xl font-bold text-obsidian-primary uppercase tracking-wider break-words leading-snug flex items-center gap-2.5">
              <Film className="w-5 h-5 text-amber-500 shrink-0" />
              <span>{project?.title} &bull; NLE Dual-Viewport</span>
            </h1>

            {/* Baris 3: Pipeline & Engine Subtitle */}
            <p className="text-xs font-mono text-obsidian-muted pt-0.5">
              16-Stage Hollywood Pipeline &bull; 12-Step Framework &bull; DaVinci Obsidian Color Engine
            </p>
          </div>

          <div className="flex flex-wrap items-center gap-2">
            {scenes.length > 0 && (
              <select
                value={activeSceneId || ""}
                onChange={(e) => setActiveSceneId(e.target.value || null)}
                className="px-2.5 py-1.5 rounded-lg bg-canvas border border-border text-xs font-mono text-amber-300 max-w-[220px] truncate focus:outline-none focus:border-amber-500"
                title="Select Active Scene for Studio Viewport & Dual-RAG Transpiler"
              >
                {scenes.map((sc) => (
                  <option key={sc.id} value={sc.id}>
                    #{sc.scene_number.toString().padStart(2, "0")} {sc.slugline}
                  </option>
                ))}
              </select>
            )}
            {(project?.settings as any)?.preset_name && (
              <span className="hidden sm:flex px-2.5 py-1 rounded-lg bg-amber-500/10 border border-amber-500/30 text-amber-400 text-xs font-mono items-center gap-1.5">
                <Sparkles className="w-3.5 h-3.5" />
                <span>Preset: {(project?.settings as any).preset_name}</span>
              </span>
            )}
            <button
              type="button"
              onClick={() => setIsSavePresetModalOpen(true)}
              className="flex items-center gap-1.5 px-3 py-1.5 rounded-lg bg-amber-500/10 hover:bg-amber-500/20 border border-amber-500/30 text-amber-400 text-xs font-medium transition-colors"
            >
              <BookmarkPlus className="w-3.5 h-3.5" />
              <span>Save as Preset</span>
            </button>
            <Link
              href={`/projects/${projectId}/bible`}
              className="px-3 py-1.5 rounded-lg bg-canvas hover:bg-elevated border border-border text-obsidian-secondary hover:text-amber-400 text-xs font-medium transition-colors"
            >
              Production Bible
            </Link>
            <Link
              href={`/projects/${projectId}/scenes`}
              className="px-3 py-1.5 rounded-lg bg-canvas hover:bg-elevated border border-border text-obsidian-secondary hover:text-amber-400 text-xs font-medium transition-colors"
            >
              50-Scene Storyboard
            </Link>
            <button
              type="button"
              onClick={loadStudioData}
              title="Refresh Studio State"
              className="p-1.5 rounded-lg bg-canvas hover:bg-elevated border border-border text-obsidian-muted hover:text-obsidian-primary transition-colors"
            >
              <RefreshCw className="w-4 h-4" />
            </button>
          </div>
        </div>

        <div className="pt-1">
          <FullMovieExportWidget projectId={projectId} />
        </div>

        {/* =========================================================================
         * NLE 3-Pane Dual-Viewport Studio Grid (Left Nav | Center Stage | Right Inspector)
         * ========================================================================= */}
        <div className="grid grid-cols-1 lg:grid-cols-12 gap-4 items-start">
          {/* Left Pane: 16-Stage Pipeline & 12-Step Tree (Cols 3) */}
          <div className="lg:col-span-3 space-y-4">
            <LeftNavPipeline
              viewingStage={activeViewingStage}
              currentWorkingStage={currentWorkingStage}
              stages={pipelineStatus?.stages}
              steps={pipelineStatus?.steps}
              headerMetrics={pipelineStatus?.header_metrics}
              onSelectStage={handleStageSelect}
              onApproveGate={handleApproveGate}
              onRevokeGate={handleRevokeGate}
              isProjectLocked={project?.status === "LOCKED"}
            />
          </div>

          {/* Center Stage: Dual Viewport + 12-Step Scrubber + Approval Gate (Cols 6) */}
          <div className="lg:col-span-6 space-y-4">
            {/* Dual Viewport Player */}
            <DualViewportPlayer
              aspectRatio={aspectRatio}
              onChangeAspectRatio={setAspectRatio}
              currentSceneTitle={activeSceneTitle}
              styleCode={selectedMatrix.styleCode}
              cameraCode={selectedMatrix.camCode}
              lightingCode={selectedMatrix.lightCode}
              previewUrl={resolvedPreviewUrl}
              previewProvider={resolvedPreviewProvider}
              isLoadingPreview={isLoadingPreview}
              onGeneratePreview={handleGeneratePreview}
              characterList={characters}
              activeCharacterId={activeCharacterId}
              onSelectCharacter={setActiveCharacterId}
              projectId={projectId}
              previewError={previewError}
              qcStatus={resolvedQcStatus}
              qcScore={resolvedQcScore}
              scenes={scenes}
              activeSceneId={activeSceneId}
              shots={activeSceneShots}
              shotsByScene={shotsByScene}
              activeShotId={activeShot?.id ?? null}
              onSelectScene={(sceneId) => setActiveSceneId(sceneId)}
              onActiveShotChange={handleActiveShotChange}
              onPlaybackScopeChange={handlePlaybackScopeChange}
            />

            {/* 12-Step Timeline Scrubber */}
            <ScrubberTimeline
              viewingStep={Math.min(activeViewingStage, 12)}
              currentWorkingStep={currentWorkingStep}
              stepStatuses={pipelineStatus?.steps}
              onSelectStep={(step) => handleStageSelect(step)}
              maxCompletedStep={pipelineStatus?.header_metrics?.completed_steps_count || 1}
            />

            {/* Human Approval Gate Controls */}
            <ApprovalGateModal
              projectId={projectId}
              projectTitle={project?.title || "Production"}
              currentStage={activeViewingStage}
              projectStatus={project?.status}
              gateHistory={gateHistory}
              onGateProcessed={async () => {
                await queryClient.invalidateQueries({ queryKey: ["projects"] });
                await loadStudioData();
              }}
            />
          </div>

          {/* Right Inspector: Matrix Selector & Live Prompt Transpiler (Cols 3) */}
          <div className="lg:col-span-3 space-y-4">
            {/* Matrix Selector */}
            <MatrixSelector
              selectedMatrix={selectedMatrix}
              onChangeMatrix={handleUpdateMatrix}
              catalogData={catalog}
            />

            {/* Live Prompt Transpiler */}
            <PromptTranspiler
              projectId={projectId}
              sceneId={activeScene?.id}
              shotId={activeShot?.id}
              characterId={activeCharacter?.id}
              styleCode={selectedMatrix.styleCode}
              lightCode={selectedMatrix.lightCode}
              actCode={selectedMatrix.actCode}
              camCode={selectedMatrix.camCode}
              lensCode={selectedMatrix.lensCode}
              compCode={selectedMatrix.compCode}
              speedCode={selectedMatrix.speedCode}
              aspectRatio={aspectRatio}
              characterDna={activeCharacter?.base_prompt || ""}
              actionDescription={activeScene?.narrative_goal || ""}
              slugline={activeScene?.slugline || ""}
              dialogue={activeShot?.dialogue || activeScene?.dialogue || null}
              transitionType={activeShot?.transition_type || activeScene?.transition_type || "NONE"}
              audioLeadSeconds={
                typeof activeShot?.fg_bg_layers?.audio_lead_seconds === "number"
                  ? activeShot.fg_bg_layers.audio_lead_seconds
                  : activeScene?.audio_lead_seconds
              }
              presetRules={(project?.settings as any)?.preset_data?.transpiler_rules}
              isNonVerbal={
                !!(project?.settings as any)?.preset_data?.bible_blueprint?.world_rules?.visual_non_verbal_mode?.enabled ||
                (project?.settings as any)?.preset_slug === "youtube-global-kids-comedy-non-verbal"
              }
            />
          </div>
        </div>

        {/* Continuous Flow Chain Studio (PRE_SCENE_1 + Worker Pool) */}
        <div className="mt-6">
          <ContinuousFlowStudio
            projectId={projectId}
            defaultPlacement="PRE_SCENE_1"
          />
        </div>

        {/* Save as Preset Modal */}
        <SavePresetModal
          isOpen={isSavePresetModalOpen}
          onClose={() => setIsSavePresetModalOpen(false)}
          projectId={projectId}
          defaultTitle={project?.title || "Production"}
        />
      </div>
    </AppShell>
  );
}
