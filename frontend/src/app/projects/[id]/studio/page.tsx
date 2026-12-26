"use client";

import React, { useState, useEffect, useCallback, useMemo, useRef } from "react";
import { useParams } from "next/navigation";
import { useQueryClient } from "@tanstack/react-query";
import AppShell from "@/components/layout/AppShell";
import LeftNavPipeline from "@/components/studio/LeftNavPipeline";
import FullMovieExportWidget from "@/components/studio/FullMovieExportWidget";
import CanonDriftBanner from "@/components/scenes/CanonDriftBanner";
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
  const [previewNotice, setPreviewNotice] = useState<string | null>(null);
  const [previewProgress, setPreviewProgress] = useState<{
    status: string;
    label: string;
    elapsedSec: number;
    jobId?: string;
    accountId?: number | null;
  } | null>(null);
  const [liveStatus, setLiveStatus] = useState<{
    workerStatus: string;
    workerHealthy: boolean;
    socksHealthy: boolean;
    socksLatencyMs?: number | null;
    socksDetail?: string;
  } | null>(null);
  const [previewOverride, setPreviewOverride] = useState<{ key: string; url: string; provider: string } | null>(null);
  const previewInFlightRef = useRef(false);
  const previewRunIdRef = useRef(0);
  const mountedRef = useRef(true);
  const progressTimerRef = useRef<number | null>(null);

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
  const loadStudioData = useCallback(async (opts?: { silent?: boolean }) => {
    try {
      if (!opts?.silent) {
        setIsLoading(true);
        setPreviewOverride(null);
      }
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
        if (!opts?.silent) {
          setShotsByScene({});
        }
        setActiveSceneId((prev) => (prev && scList.some((s) => s.id === prev) ? prev : scList[0]?.id || null));
      }

      if (qcRes.status === "fulfilled" && qcRes.value?.data) {
        setQcSummary(qcRes.value.data);
      }
    } catch (err: any) {
      setErrorMsg(err.message || "Failed to load studio project.");
    } finally {
      if (!opts?.silent) {
        setIsLoading(false);
      }
    }
  }, [projectId]);

  useEffect(() => {
    if (projectId) {
      loadStudioData();
    }
  }, [projectId, loadStudioData]);

  // Unmount guard for preview polling loops (no setState after unmount).
  useEffect(() => {
    mountedRef.current = true;
    return () => {
      mountedRef.current = false;
      previewRunIdRef.current += 1;
      if (progressTimerRef.current !== null) {
        window.clearInterval(progressTimerRef.current);
        progressTimerRef.current = null;
      }
    };
  }, []);

  // Live Worker Service + SOCKS5 status for the studio header (10s polling,
  // same cadence as the Settings page; completely separate from the stored
  // provider badge shown on the preview itself).
  useEffect(() => {
    let cancelled = false;
    const fetchLiveStatus = async () => {
      try {
        const [accRes, proxyRes] = await Promise.allSettled([
          api.flow.getAccounts(),
          api.flow.getProxyStatus(),
        ]);
        if (cancelled) return;
        const ws = accRes.status === "fulfilled" ? accRes.value?.worker_service : undefined;
        const px = proxyRes.status === "fulfilled" ? proxyRes.value : undefined;
        setLiveStatus({
          workerStatus: ws?.status || "unknown",
          workerHealthy: Boolean(ws?.healthy),
          socksHealthy: Boolean(px?.healthy),
          socksLatencyMs: px?.latency_ms ?? null,
          socksDetail: px?.detail || px?.proxy_url || undefined,
        });
      } catch {
        if (!cancelled) {
          setLiveStatus((prev) => prev ?? { workerStatus: "unknown", workerHealthy: false, socksHealthy: false });
        }
      }
    };
    fetchLiveStatus();
    const timer = setInterval(fetchLiveStatus, 10000);
    return () => {
      cancelled = true;
      clearInterval(timer);
    };
  }, []);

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
        const newCurrent = res.data.header_metrics?.current_working_stage;
        if (newCurrent) {
          setViewingStage(newCurrent);
        }
        const stageInfo = res.data.stages?.[`S${stageNum.toString().padStart(2, "0")}`];
        if (stageInfo && stageInfo.status !== "completed") {
          const detail = Object.entries(stageInfo.metrics || {})
            .map(([k, v]) => `${k}=${v}`)
            .join(", ");
          setPreviewNotice(
            `Stage ${stageNum} tercatat, tetapi belum DONE (${stageInfo.status})${detail ? `: ${detail}` : ""}. Lengkapi artefak stage lalu approve ulang.`
          );
        } else {
          setPreviewNotice(null);
        }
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

  const handleGeneratePreview = useCallback(
    async (target?: { sceneId?: string | null; shotId?: string | null }) => {
      if (previewInFlightRef.current) return;
      const runId = ++previewRunIdRef.current;
      previewInFlightRef.current = true;
      const isCurrent = () => mountedRef.current && previewRunIdRef.current === runId;
      const startedAt = Date.now();
      const startProgressTimer = () => {
        if (progressTimerRef.current !== null) window.clearInterval(progressTimerRef.current);
        progressTimerRef.current = window.setInterval(() => {
          if (isCurrent()) {
            setPreviewProgress((prev) =>
              prev ? { ...prev, elapsedSec: Math.floor((Date.now() - startedAt) / 1000) } : prev
            );
          }
        }, 1000);
      };
      const patchProgress = (patch: { status?: string; label?: string; jobId?: string; accountId?: number | null }) => {
        if (!isCurrent()) return;
        setPreviewProgress((prev) => ({
          status: patch.status || prev?.status || "processing",
          label: patch.label || prev?.label || "Generating…",
          elapsedSec: Math.floor((Date.now() - startedAt) / 1000),
          jobId: patch.jobId || prev?.jobId,
          accountId: patch.accountId ?? prev?.accountId ?? null,
        }));
      };
      const cleanError = (err: any): string => {
        const raw = err?.message || String(err || "error tidak diketahui");
        return raw.length > 480 ? `${raw.slice(0, 480)}…` : raw;
      };
      const isSocks5OfflineError = (err: any): boolean => {
        const code = err?.code || err?.detail?.error_code || err?.detail?.code || "";
        const msg = String(err?.message || err || "");
        return code === "SOCKS5_PROXY_OFFLINE" || msg.includes("SOCKS5_PROXY_OFFLINE");
      };
      const targetKey = target?.shotId || target?.sceneId || projectId;

      const applySuccess = async (url: string, provider: string, fromFallback: boolean) => {
        setPreviewUrl(url);
        setPreviewProvider(provider);
        setPreviewOverride({ key: targetKey, url, provider });
        if (fromFallback) {
          setPreviewNotice("Muse Image gagal, gambar dihasilkan via fallback Google Flow.");
        }
        await loadStudioData({ silent: true });
      };

      const runAttempt = async (provider: "muse_image" | "google_flow"): Promise<{ url: string; provider: string }> => {
        patchProgress({
          status: "processing",
          label: provider === "muse_image" ? "Generating via Muse Image…" : "Mengantre di Google Flow…",
        });
        const payloadBase = {
          aspect_ratio: aspectRatio,
          provider,
          respect_provider_override: true,
          timeoutMs: provider === "muse_image" ? 180_000 : 60_000,
        };
        let res: any;
        try {
          if (target?.shotId) {
            res = await api.scenes.generateShotPreview(target.shotId, payloadBase);
          } else if (target?.sceneId) {
            res = await api.scenes.generatePreview(target.sceneId, payloadBase);
          } else {
            res = await api.previews.generateProjectPreview(projectId, payloadBase);
          }
        } catch (enqueueErr: any) {
          if (provider === "google_flow" && isSocks5OfflineError(enqueueErr)) {
            const proxyDetail =
              enqueueErr?.detail?.proxy_detail ||
              enqueueErr?.detail?.message ||
              cleanError(enqueueErr);
            setLiveStatus((prev) =>
              prev
                ? { ...prev, socksHealthy: false, socksDetail: proxyDetail }
                : { workerStatus: "unknown", workerHealthy: false, socksHealthy: false, socksDetail: proxyDetail }
            );
            const socksErr = new Error(
              `[SOCKS5_PROXY_OFFLINE] Tunnel SOCKS5 Android offline (${proxyDetail}). Pastikan aplikasi SOCKS5 / reverse tunnel di HP Android aktif.`
            );
            (socksErr as any).code = "SOCKS5_PROXY_OFFLINE";
            throw socksErr;
          }
          throw enqueueErr;
        }
        if (!isCurrent()) throw new Error("__aborted__");

        const directUrl: string | undefined = res?.data?.preview_url || res?.preview_url;
        if (directUrl) {
          return { url: directUrl, provider: res?.data?.provider || res?.provider || provider };
        }

        const queuedJobId: string | undefined = res?.job_id || res?.data?.job_id;
        if (!queuedJobId) {
          throw new Error(
            provider === "muse_image"
              ? "Muse Image tidak mengembalikan URL gambar maupun respons yang valid."
              : "Respons generate preview tidak berisi preview_url maupun job_id antrean."
          );
        }
        if (provider === "muse_image") {
          throw new Error(`Muse Image mengembalikan job antrean tak terduga (job_id: ${queuedJobId}).`);
        }

        patchProgress({ status: "queued", label: "Mengantre di Google Flow…", jobId: queuedJobId });
        const pollStartedAt = Date.now();
        const deadline = pollStartedAt + 600_000;
        let lastStatus = "queued";
        let lastRetryCount = 0;
        let processingSeen = false;
        let consecutiveErrors = 0;
        while (Date.now() < deadline) {
          await new Promise((resolve) => setTimeout(resolve, 3000));
          if (!isCurrent()) throw new Error("__aborted__");
          let job;
          try {
            job = await api.flow.getJob(queuedJobId);
            consecutiveErrors = 0;
          } catch (pollErr) {
            consecutiveErrors += 1;
            if (consecutiveErrors >= 3) throw pollErr;
            patchProgress({
              status: lastStatus,
              label: `Menghubungi ulang antrean Google Flow… (percobaan ${consecutiveErrors + 1})`,
              jobId: queuedJobId,
            });
            continue;
          }
          if (!isCurrent()) throw new Error("__aborted__");
          lastStatus = job.status;
          lastRetryCount = typeof job.retry_count === "number" ? job.retry_count : lastRetryCount;
          if (job.status === "completed" && job.image_url) {
            return { url: job.image_url, provider: "google_flow" };
          }
          if (job.status === "completed") {
            throw new Error(`Google Flow selesai tanpa image_url (job_id: ${queuedJobId}).`);
          }
          if (job.status === "failed") {
            const terminalReason = job.error_message || "Generasi Google Flow gagal";
            const retryTag = `retry ${job.retry_count ?? 0}/${job.max_retries ?? 0}`;
            if (terminalReason.includes("SOCKS5_PROXY_OFFLINE")) {
              setLiveStatus((prev) =>
                prev
                  ? { ...prev, socksHealthy: false, socksDetail: terminalReason }
                  : { workerStatus: "unknown", workerHealthy: false, socksHealthy: false, socksDetail: terminalReason }
              );
              const socksErr = new Error(
                `[SOCKS5_PROXY_OFFLINE] Proxy SOCKS5 Android terputus saat render (${retryTag}, job_id: ${queuedJobId}): ${terminalReason}`
              );
              (socksErr as any).code = "SOCKS5_PROXY_OFFLINE";
              throw socksErr;
            }
            throw new Error(`${terminalReason} (${retryTag}, job_id: ${queuedJobId})`);
          }
          if (job.status === "cancelled") {
            throw new Error(
              `Google Flow dibatalkan (${job.error_message || "cancelled"}, retry ${job.retry_count ?? 0}/${job.max_retries ?? 0}, job_id: ${queuedJobId}).`
            );
          }
          if (job.status === "processing") {
            processingSeen = true;
          } else if (!processingSeen && job.status === "queued" && Date.now() - pollStartedAt > 120_000) {
            await api.flow.cancelJob(queuedJobId).catch(() => undefined);
            throw new Error(
              `Google Flow masih queued setelah 120 detik tanpa diproses dan dibatalkan (retry ${lastRetryCount}, job_id: ${queuedJobId}, status: ${lastStatus}).`
            );
          }
          const retryProgressSuffix =
            typeof job.retry_count === "number" && job.retry_count > 0
              ? ` • retry ${job.retry_count}/${job.max_retries ?? "?"}`
              : "";
          patchProgress({
            status: job.status,
            label:
              job.status === "processing"
                ? `Render Google Flow di akun #${job.assigned_account_id ?? "…"}${retryProgressSuffix}…`
                : `Mengantre di Google Flow${retryProgressSuffix}…`,
            jobId: queuedJobId,
            accountId: job.assigned_account_id ?? null,
          });
        }
        await api.flow.cancelJob(queuedJobId).catch(() => undefined);
        throw new Error(
          `Waktu tunggu antrean Google Flow habis setelah 600 detik dan job dibatalkan (retry ${lastRetryCount}, job_id: ${queuedJobId}, status terakhir: ${lastStatus}). ` +
            `Salin job_id ini untuk memeriksa status manual via endpoint GET /api/flow/images/jobs/${queuedJobId} atau halaman Settings.`
        );
      };

      try {
        setIsLoadingPreview(true);
        setPreviewError(null);
        setPreviewNotice(null);
        setPreviewProgress({ status: "processing", label: "Memeriksa konfigurasi provider…", elapsedSec: 0 });
        startProgressTimer();

        let shouldTryMuse = false;
        let museSkipReason: string | null = null;
        try {
          const [renderCfgRes, providersRes] = await Promise.allSettled([
            fetch(`/api/v1/projects/${projectId}/render-provider`, {
              credentials: "include",
              headers: { Accept: "application/json" },
            }).then((r) => (r.ok ? r.json() : null)),
            fetch("/api/v1/previews/providers", {
              credentials: "include",
              headers: { Accept: "application/json" },
            }).then((r) => (r.ok ? r.json() : null)),
          ]);
          const renderCfg = renderCfgRes.status === "fulfilled" ? renderCfgRes.value : null;
          const providersPayload = providersRes.status === "fulfilled" ? providersRes.value : null;
          const rawActive = renderCfg?.configured ? String(renderCfg.activeProviderId || "").trim().toLowerCase() : "";
          const normActive =
            rawActive === "google-flow" || rawActive === "google_flow"
              ? "google_flow"
              : rawActive === "muse_image" || rawActive === "meta-muse" || rawActive === "meta_muse"
                ? "muse_image"
                : null;
          const projectMuseKey = Boolean(
            renderCfg?.configs?.muse_image?.apiKey || renderCfg?.configs?.["meta-muse"]?.apiKey
          );
          const providerList: any[] = Array.isArray(providersPayload?.data?.providers)
            ? providersPayload.data.providers
            : [];
          const globalMuseConfigured = Boolean(
            providerList.find((p) => p?.id === "muse_image")?.configured
          );
          const museConfigured = projectMuseKey || globalMuseConfigured;

          if (normActive === "google_flow") {
            shouldTryMuse = false;
          } else if (museConfigured) {
            shouldTryMuse = true;
          } else if (normActive === "muse_image") {
            shouldTryMuse = false;
            museSkipReason = "Muse Image belum dikonfigurasi (API key kosong), langsung menggunakan Google Flow.";
          } else {
            shouldTryMuse = false;
          }
        } catch {
          shouldTryMuse = false;
        }
        if (!isCurrent()) return;

        let museError = "";
        if (shouldTryMuse) {
          patchProgress({ status: "processing", label: "Generating via Muse Image…" });
          try {
            const outcome = await runAttempt("muse_image");
            if (!isCurrent()) return;
            await applySuccess(outcome.url, outcome.provider, false);
            return;
          } catch (err: any) {
            if (!isCurrent()) return;
            museError = cleanError(err);
            patchProgress({ status: "fallback", label: "Muse Image gagal, mencoba Google Flow…" });
          }
        } else if (museSkipReason) {
          setPreviewNotice(museSkipReason);
        }

        try {
          const outcome = await runAttempt("google_flow");
          if (!isCurrent()) return;
          await applySuccess(outcome.url, "google_flow", Boolean(museError));
          if (museSkipReason) {
            setPreviewNotice(museSkipReason);
          }
        } catch (err: any) {
          if (isCurrent()) {
            if (isSocks5OfflineError(err)) {
              setPreviewError(
                museError
                  ? `SOCKS5_PROXY_OFFLINE — ${cleanError(err)} | Muse Image: ${museError}`
                  : `SOCKS5_PROXY_OFFLINE — ${cleanError(err)}`
              );
            } else {
              setPreviewError(
                museError
                  ? `Muse Image gagal: ${museError} | Google Flow gagal: ${cleanError(err)}`
                  : `Google Flow gagal: ${cleanError(err)}`
              );
            }
          }
        }
      } finally {
        if (progressTimerRef.current !== null) {
          window.clearInterval(progressTimerRef.current);
          progressTimerRef.current = null;
        }
        if (previewRunIdRef.current === runId) {
          previewInFlightRef.current = false;
          if (mountedRef.current) {
            setIsLoadingPreview(false);
            setPreviewProgress(null);
          }
        }
      }
    },
    [aspectRatio, loadStudioData, projectId]
  );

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
              onClick={() => loadStudioData()}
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
  const activeOverride =
    previewOverride && previewOverride.key === (activeShot?.id || activeScene?.id || projectId)
      ? previewOverride
      : null;
  const resolvedPreviewUrl = activeOverride?.url || activeScene?.preview_url || previewUrl;
  const resolvedPreviewProvider = activeOverride?.provider || activeScene?.preview_provider || previewProvider;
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
              onClick={() => loadStudioData()}
              title="Refresh Studio State"
              className="p-1.5 rounded-lg bg-canvas hover:bg-elevated border border-border text-obsidian-muted hover:text-obsidian-primary transition-colors"
            >
              <RefreshCw className="w-4 h-4" />
            </button>
          </div>
        </div>

        {/* Canon & Preset Drift warning — before full-movie export (v6.1) */}
        <CanonDriftBanner projectId={projectId} />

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
              previewNotice={previewNotice}
              previewProgress={previewProgress}
              previewOverride={activeOverride}
              liveStatus={liveStatus}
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
              currentStage={currentWorkingStage}
              projectStatus={project?.status}
              gateHistory={gateHistory}
              onGateProcessed={async (info) => {
                if (info?.newCurrentStage) {
                  setViewingStage(info.newCurrentStage);
                }
                if (info?.blocker) {
                  setPreviewNotice(info.blocker);
                }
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
