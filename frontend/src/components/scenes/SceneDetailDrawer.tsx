"use client";

import React, { useState, useEffect, useRef, useCallback } from "react";
import {
  X,
  Save,
  Check,
  Cpu,
  ChevronDown,
  ChevronRight,
  Copy,
  Clock,
  Layers,
  Sparkles,
  Image as ImageIcon,
  Loader2,
  AlertTriangle,
  ExternalLink,
  RefreshCw,
  Wand2,
  Compass,
  Lock,
  Download,
} from "lucide-react";
import {
  Scene,
  Shot,
  api,
  getErrorMessage,
  sanitizeSceneKeyframeUrl,
  ManualFlowPackage,
  FlowProxyStatus,
  DirectorPolishResult,
  DirectorPolishTake,
  DirectorAdvisorResult,
  DirectorAdvisorRecommendation,
} from "@/lib/api";
import DialogueCalibrator from "./DialogueCalibrator";
import ShotListManager, { BatchShotRenderStatus } from "./ShotListManager";
import QcScorecard from "./QcScorecard";
import FreeGenerateVideoPortals from "./FreeGenerateVideoPortals";
import { cn } from "@/lib/utils";
import {
  copyTextToClipboard,
  downloadMultipleImages,
  resolveSceneAllDownloadTargets,
} from "@/lib/media-download";
import ObsidianDropdown, { ObsidianDropdownOption } from "@/components/ui/ObsidianDropdown";

const normalizeSceneStatus = (status?: string | null): string => {
  const normalized = (status || "PLANNED").trim().toUpperCase();
  return normalized || "PLANNED";
};

const BASE_SCENE_STATUS_OPTIONS: ObsidianDropdownOption[] = [
  { value: "PLANNED", title: "Planned", description: "Scene structured and queued", badge: "Stage 01" },
  { value: "IN_PROGRESS", title: "In Progress", description: "Scene actively in production", badge: "Active" },
  { value: "GENERATING", title: "Generating", description: "Inference actively rendering", badge: "Stage 02" },
  { value: "QC_PASSED", title: "QC Passed", description: "Biometric and continuity passed", badge: "Stage 03" },
  { value: "COMPLETED", title: "Completed", description: "Completed and ready for timeline", badge: "Stage 04" },
  { value: "APPROVED", title: "Approved", description: "Showrunner approved for timeline", badge: "Approved" },
  { value: "LOCKED", title: "Locked", description: "Locked against further edits", badge: "Locked" },
];

const EXTRA_SCENE_STATUS_OPTIONS: Record<string, ObsidianDropdownOption> = {
  FALLBACK: {
    value: "FALLBACK",
    title: "Fallback",
    description: "Procedural fallback — review or retry blueprint",
    badge: "Fallback",
  },
};

function getHeaderStatusPillClass(status: string): string {
  switch (status) {
    case "FALLBACK":
      return "bg-amber-500/20 text-amber-300 border-amber-500/40";
    case "LOCKED":
      return "bg-violet-500/20 text-violet-300 border-violet-500/40";
    case "COMPLETED":
    case "APPROVED":
      return "bg-emerald-500/20 text-emerald-300 border-emerald-500/40";
    case "QC_PASSED":
      return "bg-cyan-500/15 text-cyan-300 border-cyan-500/40";
    case "GENERATING":
    case "IN_PROGRESS":
      return "bg-amber-500/15 text-amber-400 border-amber-500/35";
    default:
      return "bg-canvas text-obsidian-secondary border-border";
  }
}

export type CompileMode = "single_block" | "timecoded";
export type CompileScope = "scene" | "shot";

export interface CompiledTimeSegment {
  start_sec: number;
  end_sec: number;
  action?: string;
  camera_motion?: string | null;
  speed_code?: string | null;
  camera_code?: string | null;
  lens_code?: string | null;
  dialogue?: string | null;
  transition_type?: string | null;
  shot_number?: number | null;
  atmosphere?: string | null;
  fg_description?: string | null;
  bg_description?: string | null;
  framing?: string | null;
  sfx?: string | null;
  ambience?: string | null;
  foley?: string | null;
  dialogue_start_sec?: number | null;
  dialogue_end_sec?: number | null;
  continuity_delta?: string | null;
}

function formatSegmentTimestamp(sec: number): string {
  const totalTenths = Math.round((Number(sec) || 0) * 10);
  const mm = Math.floor(totalTenths / 600).toString().padStart(2, "0");
  const ss = Math.floor((totalTenths % 600) / 10).toString().padStart(2, "0");
  const tenth = Math.abs(totalTenths % 10);
  return `${mm}:${ss}.${tenth}`;
}

function formatSegmentRange(seg: CompiledTimeSegment): string {
  return `[${formatSegmentTimestamp(seg.start_sec)}-${formatSegmentTimestamp(seg.end_sec)}]`;
}

function segmentCopyText(seg: CompiledTimeSegment): string {
  const lanes: string[] = [];
  if (seg.action?.trim()) lanes.push(`VISUAL: ${seg.action.trim()}`);
  const atmos: string[] = [];
  if (seg.atmosphere?.trim()) atmos.push(seg.atmosphere.trim());
  if (seg.fg_description?.trim()) atmos.push(`foreground: ${seg.fg_description.trim()}`);
  if (seg.bg_description?.trim()) atmos.push(`background: ${seg.bg_description.trim()}`);
  if (atmos.length) lanes.push(`ATMOS: ${atmos.join("; ")}`);
  const camera: string[] = [];
  if (seg.camera_motion?.trim()) camera.push(seg.camera_motion.trim());
  if (seg.framing?.trim()) camera.push(seg.framing.trim());
  if (seg.camera_code) camera.push(`camera: ${seg.camera_code}`);
  if (seg.lens_code) camera.push(`lens: ${seg.lens_code}`);
  if (seg.speed_code) camera.push(`speed: ${seg.speed_code}`);
  if (camera.length) lanes.push(`CAMERA: ${camera.join("; ")}`);
  const audio: string[] = [];
  if (seg.ambience?.trim()) audio.push(seg.ambience.trim());
  if (seg.foley?.trim()) audio.push(`foley: ${seg.foley.trim()}`);
  if (seg.sfx?.trim()) audio.push(`SFX: ${seg.sfx.trim()}`);
  if (seg.dialogue?.trim()) {
    const segDur = seg.end_sec - seg.start_sec;
    const ds = seg.dialogue_start_sec;
    const de = seg.dialogue_end_sec;
    if (ds != null && de != null && 0 <= ds && ds < de && de <= segDur + 0.1) {
      audio.push(
        `dialogue "${seg.dialogue.trim()}" @${formatSegmentTimestamp(seg.start_sec + ds)}-${formatSegmentTimestamp(seg.start_sec + de)}`
      );
    } else {
      audio.push(`dialogue "${seg.dialogue.trim()}"`);
    }
  }
  if (audio.length) lanes.push(`AUDIO: ${audio.join("; ")}`);
  if (seg.continuity_delta?.trim()) lanes.push(`CONTINUITY_DELTA: ${seg.continuity_delta.trim()}`);
  if (seg.transition_type && seg.transition_type !== "NONE") {
    lanes.push(`TRANSITION: ${seg.transition_type}`);
  }
  return `${formatSegmentRange(seg)} ${lanes.join(" | ")}`.trim();
}

interface SceneDetailDrawerProps {
  scene: Scene | null;
  onClose: () => void;
  onSceneUpdated: (options?: { silent?: boolean }) => void;
  onScenePatched?: (patched: Partial<Scene> & { id: string }) => void;
  styleCode?: string;
  isNonVerbal?: boolean;
}

export default function SceneDetailDrawer({
  scene,
  onClose,
  onSceneUpdated,
  onScenePatched,
  styleCode = "#Style 01",
  isNonVerbal = false,
}: SceneDetailDrawerProps) {
  const [slugline, setSlugline] = useState(scene?.slugline || "");
  const [narrativeGoal, setNarrativeGoal] = useState(scene?.narrative_goal || "");
  const [sceneDialogue, setSceneDialogue] = useState(scene?.dialogue || "");
  const [durationTarget, setDurationTarget] = useState(scene?.duration_target || 10.0);
  const [sceneStatus, setSceneStatus] = useState(() => normalizeSceneStatus(scene?.status));
  const [cameraCode, setCameraCode] = useState(scene?.camera_code || "#Cam 01");
  const [lightingCode, setLightingCode] = useState(scene?.lighting_code || "#Light 01");
  const [transitionType, setTransitionType] = useState(scene?.transition_type || "J_CUT");
  const [audioLeadSeconds, setAudioLeadSeconds] = useState<number>(scene?.audio_lead_seconds ?? 1.0);
  const [coverageStyle, setCoverageStyle] = useState<string>("classic_coverage");
  const [shotsRefreshKey, setShotsRefreshKey] = useState<number>(0);
  const [isSaving, setIsSaving] = useState(false);
  const [isUpdatingStatus, setIsUpdatingStatus] = useState(false);
  const [statusSyncState, setStatusSyncState] = useState<"synced" | "saving" | "error">("synced");
  const [statusErrorMsg, setStatusErrorMsg] = useState<string | null>(null);
  const [saveSuccess, setSaveSuccess] = useState(false);
  const [isSplitting, setIsSplitting] = useState(false);
  const [isPolishing, setIsPolishing] = useState(false);
  const [polishResult, setPolishResult] = useState<DirectorPolishResult | null>(null);
  const [selectedTakeIndex, setSelectedTakeIndex] = useState<number>(0);

  // Polya AI Director Advisor state
  const [sceneShots, setSceneShots] = useState<Shot[]>([]);
  const [advisorShotId, setAdvisorShotId] = useState<string>("");
  const [advisorFocus, setAdvisorFocus] = useState<"all" | "optics" | "staging" | "lighting" | "continuity">("all");
  const [isAdvising, setIsAdvising] = useState(false);
  const [advisorResult, setAdvisorResult] = useState<DirectorAdvisorResult | null>(null);
  const [applyingRecId, setApplyingRecId] = useState<string | null>(null);

  // Visual preview state (Strict image providers: Google Flow / Muse Image)
  const [previewUrl, setPreviewUrl] = useState<string | null>(sanitizeSceneKeyframeUrl(scene?.preview_url || null));
  const [previewProvider, setPreviewProvider] = useState<string>(scene?.preview_provider || "google_flow");
  const [selectedProvider, setSelectedProvider] = useState<"google_flow" | "muse_image" | string>("google_flow");
  const [selectedModel, setSelectedModel] = useState<string>("muse-image-1.0");
  const [previewAspectRatio, setPreviewAspectRatio] = useState<string>(scene?.aspect_ratio || "16:9");
  const [characterMatchNotice, setCharacterMatchNotice] = useState<string | null>(null);
  const [isGeneratingPreview, setIsGeneratingPreview] = useState(false);
  const [previewError, setPreviewError] = useState<string | null>(null);
  const [failedPreviewUrl, setFailedPreviewUrl] = useState<string | null>(null);
  const [previewPromptOverride, setPreviewPromptOverride] = useState("");
  const [showPromptOverride, setShowPromptOverride] = useState(false);

  // Polling guard and live progress
  const pollingIntervalRef = useRef<NodeJS.Timeout | null>(null);
  const elapsedIntervalRef = useRef<NodeJS.Timeout | null>(null);
  const toastTimeoutRef = useRef<NodeJS.Timeout | null>(null);
  const copyTimeoutRef = useRef<NodeJS.Timeout | null>(null);
  const copyAllTimeoutRef = useRef<NodeJS.Timeout | null>(null);
  const batchCancelledRef = useRef<boolean>(false);
  const activeBatchJobIdsRef = useRef<string[]>([]);
  const isMountedRef = useRef<boolean>(true);
  const loadedSceneIdRef = useRef<string | null>(null);
  const isGeneratingPreviewRef = useRef<boolean>(false);
  const isUpdatingStatusRef = useRef<boolean>(false);

  const [elapsedSec, setElapsedSec] = useState<number>(0);
  const [activeJob, setActiveJob] = useState<{
    id: string;
    status: string;
    account_id?: number | null;
    account_pool?: {
      active: number;
      busy: number;
      cooldown: number;
      need_relogin: number;
      disabled: number;
      total: number;
    } | null;
  } | null>(null);
  const [batchProgress, setBatchProgress] = useState<{
    total: number;
    completed: number;
    failed: number;
    phaseLabel: string;
  } | null>(null);
  const [batchShotStatuses, setBatchShotStatuses] = useState<
    Record<string, BatchShotRenderStatus>
  >({});
  const [batchShotErrors, setBatchShotErrors] = useState<Record<string, string>>({});
  const [toast, setToast] = useState<{
    type: "queued" | "completed" | "error";
    message: string;
  } | null>(null);

  const showToast = (type: "queued" | "completed" | "error", message: string) => {
    if (toastTimeoutRef.current) clearTimeout(toastTimeoutRef.current);
    setToast({ type, message });
    toastTimeoutRef.current = setTimeout(() => {
      setToast(null);
    }, 5000);
  };

  const noteCharacterMatch = (res: any) => {
    const match = res?.character_match || res?.data?.character_match;
    if (!match) return;
    if (match.fallback_first_char) {
      const msg =
        "Karakter tidak terdeteksi dari naskah scene — fallback ke karakter pertama (fallback_first_char). Periksa cast/dialog scene ini.";
      setCharacterMatchNotice(msg);
      showToast("error", msg);
    } else if (match.establishing) {
      setCharacterMatchNotice("Scene establishing/lingkungan: tidak ada karakter yang di-inject ke prompt.");
    }
  };

  const stopPolling = () => {
    if (pollingIntervalRef.current) {
      clearInterval(pollingIntervalRef.current);
      pollingIntervalRef.current = null;
    }
    if (elapsedIntervalRef.current) {
      clearInterval(elapsedIntervalRef.current);
      elapsedIntervalRef.current = null;
    }
  };

  useEffect(() => {
    isMountedRef.current = true;
    batchCancelledRef.current = false;
    return () => {
      isMountedRef.current = false;
      batchCancelledRef.current = true;
      stopPolling();
      if (toastTimeoutRef.current) clearTimeout(toastTimeoutRef.current);
      if (copyTimeoutRef.current) clearTimeout(copyTimeoutRef.current);
    };
  }, [scene?.id]);

  // SOCKS5 Android Proxy Live Status
  const [proxyStatus, setProxyStatus] = useState<FlowProxyStatus | null>(null);
  const [isCheckingProxy, setIsCheckingProxy] = useState(false);
  const [proxyOfflineAlert, setProxyOfflineAlert] = useState(false);

  const handleCheckProxy = async () => {
    try {
      setIsCheckingProxy(true);
      const res = await api.flow.getProxyStatus();
      setProxyStatus(res);
      if (res.healthy) {
        setProxyOfflineAlert(false);
      }
      return res;
    } catch (err: any) {
      const fallback: FlowProxyStatus = {
        healthy: false,
        status: "offline",
        host: "127.0.0.1",
        port: 10808,
        proxy_url: "socks5://127.0.0.1:10808",
        detail: err?.message || "Gagal menghubungkan ke service proxy",
      };
      setProxyStatus(fallback);
      return fallback;
    } finally {
      setIsCheckingProxy(false);
    }
  };

  useEffect(() => {
    if (selectedProvider === "google_flow") {
      handleCheckProxy();
    }
  }, [selectedProvider]);

  // Multi-engine live Dual-RAG prompt compiler inside drawer
  const [compilerEngine, setCompilerEngine] = useState<
    "9router" | "flux" | "sd35" | "google_flow" | "veo" | "kling" | "seedance" | "runway" | "sora" | "comfyui"
  >("veo");
  const [compilerAccordionOpen, setCompilerAccordionOpen] = useState(true);
  const [copiedPrompt, setCopiedPrompt] = useState(false);
  const [copyFeedback, setCopyFeedback] = useState<string | null>(null);
  const [isDownloadingCopy, setIsDownloadingCopy] = useState(false);
  // "Copy All" copies every compile variant (Single Block + both Time-Coded
  // scopes) and downloads the scene/shot images in one action.
  const [copiedAllPrompt, setCopiedAllPrompt] = useState(false);
  const [copyAllFeedback, setCopyAllFeedback] = useState<string | null>(null);
  const [isCopyingAll, setIsCopyingAll] = useState(false);
  const [compiledPromptText, setCompiledPromptText] = useState<string>("");
  const [flowDryRun, setFlowDryRun] = useState<{ prompt: string; aspect_ratio: string; anchor_status: string } | null>(null);
  const [isCompilingPrompt, setIsCompilingPrompt] = useState<boolean>(false);
  const [compiledMeta, setCompiledMeta] = useState<{
    tokens?: number;
    characterName?: string | null;
    stateCode?: string;
    dirHits?: number;
    swHits?: number;
    compileMode?: string;
    segmentCount?: number;
    timeSegments?: CompiledTimeSegment[];
  } | null>(null);
  const [compileTrigger, setCompileTrigger] = useState<number>(0);
  const [compileMode, setCompileMode] = useState<CompileMode>("single_block");
  const [compileScope, setCompileScope] = useState<CompileScope>("scene");
  const [copiedSegmentIndex, setCopiedSegmentIndex] = useState<number | null>(null);
  const [manualFlowPkg, setManualFlowPkg] = useState<ManualFlowPackage | null>(null);
  const [isLoadingManualFlow, setIsLoadingManualFlow] = useState(false);
  const [manualFlowTab, setManualFlowTab] = useState<"visual" | "audio">("visual");
  const [isDownloadingManualBundle, setIsDownloadingManualBundle] = useState(false);
  const [manualBundleFeedback, setManualBundleFeedback] = useState<string | null>(null);

  useEffect(() => {
    if (!scene?.id || !scene?.project_id || !compilerAccordionOpen) return;
    let cancelled = false;
    setIsLoadingManualFlow(true);
    api.export
      .getManualFlowPackage(scene.project_id, scene.id)
      .then((res) => {
        if (!cancelled && res?.data) setManualFlowPkg(res.data);
      })
      .catch(() => {
        if (!cancelled) setManualFlowPkg(null);
      })
      .finally(() => {
        if (!cancelled) setIsLoadingManualFlow(false);
      });
    return () => {
      cancelled = true;
    };
  }, [scene?.id, scene?.project_id, compilerAccordionOpen, shotsRefreshKey]);

  const handleCopyAndDownloadManualFlow = async () => {
    if (!manualFlowPkg || !scene?.project_id || isDownloadingManualBundle) return;
    setIsDownloadingManualBundle(true);
    setManualBundleFeedback(null);
    let copied = false;
    try {
      await copyTextToClipboard(manualFlowPkg.visual_prompt);
      copied = true;
    } catch {
      copied = false;
    }
    try {
      const zipName = await api.export.downloadManualFlowBundle(
        scene.project_id,
        scene.id,
        scene.scene_number
      );
      const msg = copied
        ? `Visual prompt copied & ${zipName} downloaded`
        : `Downloaded ${zipName} (clipboard copy blocked)`;
      setManualBundleFeedback(msg);
      showToast(copied ? "completed" : "error", msg);
    } catch (err) {
      const msg = getErrorMessage(err, "Manual Flow bundle download failed");
      setManualBundleFeedback(msg);
      showToast("error", msg);
    } finally {
      setIsDownloadingManualBundle(false);
    }
  };

  useEffect(() => {
    isGeneratingPreviewRef.current = isGeneratingPreview;
  }, [isGeneratingPreview]);

  useEffect(() => {
    if (!scene) {
      loadedSceneIdRef.current = null;
      return;
    }

    const isSameScene = loadedSceneIdRef.current === scene.id;
    if (isSameScene) {
      // Silent parent refreshes during batch generation must NOT wipe batch state or unsaved edits
      if (!isGeneratingPreviewRef.current) {
        if (scene.preview_url) setPreviewUrl(sanitizeSceneKeyframeUrl(scene.preview_url));
        if (scene.preview_provider) setPreviewProvider(scene.preview_provider);
      }
      if (!isUpdatingStatusRef.current && scene.status) {
        setSceneStatus(normalizeSceneStatus(scene.status));
      }
      return;
    }

    loadedSceneIdRef.current = scene.id;
    setSlugline(scene.slugline || "");
    setNarrativeGoal(scene.narrative_goal || "");
    setSceneDialogue(scene.dialogue || "");
    setDurationTarget(scene.duration_target || 10.0);
    setSceneStatus(normalizeSceneStatus(scene.status));
    setStatusSyncState("synced");
    setStatusErrorMsg(null);
    setCameraCode(scene.camera_code || "#Cam 01");
    setLightingCode(scene.lighting_code || "#Light 01");
    setTransitionType(scene.transition_type || "J_CUT");
    setAudioLeadSeconds(scene.audio_lead_seconds ?? 1.0);
    setPreviewUrl(sanitizeSceneKeyframeUrl(scene.preview_url || null));
    setPreviewAspectRatio(scene.aspect_ratio || "16:9");
    if (scene.preview_provider) {
      setPreviewProvider(scene.preview_provider);
    }
    setPreviewError(null);
    setIsGeneratingPreview(false);
    isGeneratingPreviewRef.current = false;
    setActiveJob(null);
    setBatchProgress(null);
    setBatchShotStatuses({});
    setBatchShotErrors({});
    activeBatchJobIdsRef.current = [];
    setPolishResult(null);
    setSelectedTakeIndex(0);
    setAdvisorResult(null);
    setAdvisorShotId("");
    setCopiedPrompt(false);
    setCopyFeedback(null);
    setCopiedAllPrompt(false);
    setCopyAllFeedback(null);
    setCopiedSegmentIndex(null);

    api.scenes
      .listShots(scene.id)
      .then((res) => {
        const shotsList = res?.data || [];
        setSceneShots(shotsList);
        const prim = shotsList[0];
        if (prim) {
          setAdvisorShotId(prim.id);
          const primPreview = sanitizeSceneKeyframeUrl(
            prim.preview_url ||
              (typeof prim.fg_bg_layers?.preview_url === "string" ? prim.fg_bg_layers.preview_url : null)
          );
          if (!sanitizeSceneKeyframeUrl(scene.preview_url) && primPreview) {
            setPreviewUrl(primPreview);
          }
          if (prim.camera_code) setCameraCode(prim.camera_code);
          if (prim.light_code || prim.lighting_code) {
            setLightingCode(prim.light_code || prim.lighting_code || "#Light 01");
          }
          if (prim.transition_type && prim.transition_type !== "NONE") {
            setTransitionType(prim.transition_type);
          }
          const savedLead = prim.fg_bg_layers?.audio_lead_seconds;
          if (typeof savedLead === "number") {
            setAudioLeadSeconds(savedLead);
          }
        }
      })
      .catch(() => setSceneShots([]));
  }, [scene]);

  const syncSceneShots = useCallback(async (): Promise<Shot[]> => {
    if (!scene?.id) return [];
    try {
      const res = await api.scenes.listShots(scene.id);
      const shotsList = res?.data || [];
      setSceneShots(shotsList);
      if (shotsList.length > 0 && !shotsList.some((s) => s.id === advisorShotId)) {
        setAdvisorShotId(shotsList[0].id);
      }
      return shotsList;
    } catch {
      return [];
    }
  }, [scene?.id, advisorShotId]);

  useEffect(() => {
    if (!scene?.id || shotsRefreshKey === 0) return;
    syncSceneShots();
  }, [scene?.id, shotsRefreshKey, syncSceneShots]);

  useEffect(() => {
    if (!scene?.id || !compilerAccordionOpen) return;
    let cancelled = false;
    const timer = setTimeout(async () => {
      try {
        setIsCompilingPrompt(true);
        const targetShot =
          sceneShots.find((s) => s.id === advisorShotId) || sceneShots[0];
        // Time-coded scene scope spans the full scene target (no shot_id);
        // shot scope and single-block keep the explicit target shot.
        const sceneScopeTimecoded = compileMode === "timecoded" && compileScope === "scene";
        const res = await api.transpile.transpilePrompt({
          provider_target: compilerEngine,
          project_id: scene.project_id,
          scene_id: scene.id,
          ...(!sceneScopeTimecoded && targetShot?.id ? { shot_id: targetShot.id } : {}),
          duration_seconds: sceneScopeTimecoded
            ? durationTarget
            : (targetShot?.duration_seconds ?? durationTarget),
          compile_mode: compileMode,
          style_code: styleCode,
          camera_code: cameraCode,
          light_code: lightingCode,
          slugline,
          narrative_goal: narrativeGoal,
          action_description: narrativeGoal,
          dialogue: sceneDialogue || undefined,
          transition_type: transitionType,
          audio_lead_seconds: audioLeadSeconds,
          is_non_verbal: isNonVerbal,
        });
        if (!cancelled && res?.data) {
          const d = res.data as any;
          const compiled = d.positive || d.positive_prompt || "";
          setCompiledPromptText(compiled);
          if (compilerEngine === "google_flow" || compilerEngine === "flux") {
            try {
              const preview = await api.transpile.flowDryRun({ raw_prompt: compiled, negative_prompt: d.negative || d.negative_prompt || "", scope_mode: compileMode, aspect_ratio: previewAspectRatio, scene_id: scene.id, shot_id: targetShot?.id });
              if (!cancelled) setFlowDryRun(preview.data);
            } catch {
              if (!cancelled) setFlowDryRun(null);
            }
          } else setFlowDryRun(null);
          setCompiledMeta({
            tokens: d.metadata?.prompt_tokens_est,
            characterName: d.metadata?.continuity_sources?.character_name,
            stateCode: d.metadata?.continuity_sources?.state_code,
            dirHits: d.metadata?.continuity_sources?.director_rag_hits,
            swHits: d.metadata?.continuity_sources?.screenwriter_rag_hits,
            compileMode: d.metadata?.compile_mode,
            segmentCount: d.metadata?.segment_count,
            timeSegments: Array.isArray(d.metadata?.time_segments)
              ? d.metadata.time_segments
              : undefined,
          });
        }
      } catch {
        if (!cancelled) {
          setCompiledPromptText("Compiler unavailable");
          setCompiledMeta(null);
        }
      } finally {
        if (!cancelled) setIsCompilingPrompt(false);
      }
    }, 280);
    return () => {
      cancelled = true;
      clearTimeout(timer);
    };
  }, [
    scene?.id,
    scene?.project_id,
    compilerAccordionOpen,
    compilerEngine,
    styleCode,
    cameraCode,
    lightingCode,
    slugline,
    narrativeGoal,
    sceneDialogue,
    transitionType,
    audioLeadSeconds,
    isNonVerbal,
    compileTrigger,
    sceneShots,
    advisorShotId,
    durationTarget,
    compileMode,
    compileScope,
  ]);

  const statusDropdownOptions = React.useMemo<ObsidianDropdownOption[]>(() => {
    const normalized = normalizeSceneStatus(sceneStatus);
    const knownExtra = EXTRA_SCENE_STATUS_OPTIONS[normalized];
    if (knownExtra) {
      return [...BASE_SCENE_STATUS_OPTIONS, knownExtra];
    }
    const isInBase = BASE_SCENE_STATUS_OPTIONS.some((opt) => opt.value === normalized);
    if (!isInBase && normalized) {
      return [
        ...BASE_SCENE_STATUS_OPTIONS,
        {
          value: normalized,
          title: normalized,
          description: "Current custom scene status",
          badge: "Custom",
        },
      ];
    }
    return BASE_SCENE_STATUS_OPTIONS;
  }, [sceneStatus]);

  if (!scene) return null;

  const isSceneLocked = normalizeSceneStatus(sceneStatus) === "LOCKED";

  const handleStatusChange = async (nextStatus: string) => {
    const normalizedNext = normalizeSceneStatus(nextStatus);
    const currentNormalized = normalizeSceneStatus(sceneStatus);
    if (!normalizedNext || normalizedNext === currentNormalized || isUpdatingStatusRef.current || isSaving) {
      return;
    }

    const previousStatus = currentNormalized;
    isUpdatingStatusRef.current = true;
    setIsUpdatingStatus(true);
    setStatusSyncState("saving");
    setStatusErrorMsg(null);
    setSceneStatus(normalizedNext);
    onScenePatched?.({ id: scene.id, status: normalizedNext });

    try {
      const res = await api.scenes.update(scene.id, { status: normalizedNext });
      const persistedStatus = normalizeSceneStatus(res?.data?.status || normalizedNext);
      if (isMountedRef.current) {
        setSceneStatus(persistedStatus);
        setStatusSyncState("synced");
        setStatusErrorMsg(null);
        onScenePatched?.({
          ...(res?.data || {}),
          id: scene.id,
          status: persistedStatus,
        });
        onSceneUpdated({ silent: true });
        const statusLabel =
          [...BASE_SCENE_STATUS_OPTIONS, ...Object.values(EXTRA_SCENE_STATUS_OPTIONS)].find(
            (o) => o.value === persistedStatus
          )?.title || persistedStatus;
        showToast("completed", `Scene status updated to ${statusLabel}.`);
      }
    } catch (err) {
      if (isMountedRef.current) {
        const errMsg = getErrorMessage(err, "Failed to update scene status. Changes reverted.");
        setSceneStatus(previousStatus);
        setStatusSyncState("error");
        setStatusErrorMsg(errMsg);
        onScenePatched?.({ id: scene.id, status: previousStatus });
        showToast("error", errMsg);
      }
    } finally {
      isUpdatingStatusRef.current = false;
      if (isMountedRef.current) {
        setIsUpdatingStatus(false);
      }
    }
  };

  const handleSaveScene = async () => {
    if (isUpdatingStatusRef.current || isSaving) return;
    try {
      setIsSaving(true);
      const normalizedStatus = normalizeSceneStatus(sceneStatus);
      const res = await api.scenes.update(scene.id, {
        slugline,
        narrative_goal: narrativeGoal,
        duration_target: durationTarget,
        status: normalizedStatus,
        dialogue: sceneDialogue,
        camera_code: cameraCode,
        lighting_code: lightingCode,
        transition_type: transitionType,
        audio_lead_seconds: audioLeadSeconds,
      });
      const persistedStatus = normalizeSceneStatus(res?.data?.status || normalizedStatus);
      setSceneStatus(persistedStatus);
      setStatusSyncState("synced");
      setStatusErrorMsg(null);
      setSaveSuccess(true);
      setTimeout(() => {
        if (isMountedRef.current) setSaveSuccess(false);
      }, 2000);
      onScenePatched?.({
        ...(res?.data || {}),
        id: scene.id,
        slugline,
        narrative_goal: narrativeGoal,
        duration_target: durationTarget,
        status: persistedStatus,
        dialogue: sceneDialogue,
        camera_code: cameraCode,
        lighting_code: lightingCode,
        transition_type: transitionType,
        audio_lead_seconds: audioLeadSeconds,
      });
      setShotsRefreshKey((k) => k + 1);
      onSceneUpdated({ silent: true });
      showToast("completed", "Scene changes saved.");
    } catch (err) {
      console.error(err);
      showToast("error", getErrorMessage(err, "Failed to save scene changes."));
    } finally {
      setIsSaving(false);
    }
  };

  const handleAutoSplit = async (targetSec: number) => {
    try {
      setIsSplitting(true);
      await api.scenes.autoSplit(scene.id, targetSec, coverageStyle);
      setDurationTarget(targetSec);
      setShotsRefreshKey((k) => k + 1);
      onSceneUpdated({ silent: true });
      showToast("completed", `Shots decomposed via ${coverageStyle.replace("_", " ")} plan.`);
    } catch (err) {
      console.error(err);
    } finally {
      setIsSplitting(false);
    }
  };

  const handleDirectorPolish = async () => {
    if (!scene) return;
    try {
      setIsPolishing(true);
      const res = await api.scenes.directorPolish(scene.id, {
        slugline,
        narrative_goal: narrativeGoal,
        dialogue: sceneDialogue,
        style_code: styleCode,
        camera_code: cameraCode,
        lighting_code: lightingCode,
      });
      if (res?.data) {
        setPolishResult(res.data);
        setSelectedTakeIndex(0);
      }
    } catch (err: any) {
      console.error(err);
      showToast("error", err?.message || "Gagal mendapatkan saran Director Polish.");
    } finally {
      setIsPolishing(false);
    }
  };

  const polishTakes: DirectorPolishTake[] = polishResult?.options?.length
    ? polishResult.options
    : polishResult
    ? [
        {
          take_id: "recommended",
          label: "Recommended Cut",
          slugline: polishResult.suggestions.slugline,
          narrative_goal: polishResult.suggestions.narrative_goal,
          dialogue: polishResult.suggestions.dialogue,
          camera_code: polishResult.suggestions.camera_code || cameraCode,
          lighting_code: polishResult.suggestions.lighting_code || lightingCode,
          transition_type: polishResult.suggestions.transition_type || transitionType,
          director_notes: polishResult.suggestions.director_notes,
        },
      ]
    : [];

  const handleApplyPolish = async (takeOverride?: DirectorPolishTake) => {
    const selectedTake = takeOverride || polishTakes[selectedTakeIndex] || polishTakes[0];
    if (!selectedTake || !scene) return;
    const nextSlug = selectedTake.slugline;
    const nextGoal = selectedTake.narrative_goal;
    const nextDlg = selectedTake.dialogue ?? sceneDialogue;
    const nextCam = selectedTake.camera_code || cameraCode;
    const nextLight = selectedTake.lighting_code || lightingCode;
    const nextCut = selectedTake.transition_type || transitionType;

    setSlugline(nextSlug);
    setNarrativeGoal(nextGoal);
    setSceneDialogue(nextDlg || "");
    setCameraCode(nextCam);
    setLightingCode(nextLight);
    setTransitionType(nextCut);

    try {
      await api.scenes.update(scene.id, {
        slugline: nextSlug,
        narrative_goal: nextGoal,
        dialogue: nextDlg || "",
        camera_code: nextCam,
        lighting_code: nextLight,
        transition_type: nextCut,
      });
      setShotsRefreshKey((k) => k + 1);
      onSceneUpdated({ silent: true });
      showToast("completed", `Take '${selectedTake.label}' diterapkan & disinkronkan ke primary shot (${nextCam} / ${nextLight} / ${nextCut}).`);
    } catch {
      showToast("completed", `Take '${selectedTake.label}' diterapkan ke draft; klik Save Changes untuk menyimpan.`);
    }
    setPolishResult(null);
  };

  const handleAskDirectorAdvisor = async () => {
    if (!scene) return;
    try {
      setIsAdvising(true);
      const res = await api.scenes.directorAdvisor(scene.project_id, scene.id, {
        shot_id: advisorShotId || null,
        focus: advisorFocus,
        include_rag: true,
      });
      if (res?.data) {
        setAdvisorResult(res.data);
      }
    } catch (err: any) {
      showToast("error", err?.message || "Gagal memuat rekomendasi Director Advisor.");
    } finally {
      setIsAdvising(false);
    }
  };

  const handleApplyAdvisorOptics = async (rec: DirectorAdvisorRecommendation) => {
    if (!scene) return;
    setApplyingRecId(rec.recommendation_id);
    const targetShotId = advisorShotId || sceneShots[0]?.id || "";
    try {
      if (targetShotId) {
        await api.scenes.updateShot(targetShotId, {
          camera_code: rec.camera_code,
          lens_code: rec.lens_code,
          comp_code: rec.comp_code,
          light_code: rec.light_code,
          act_code: rec.act_code,
          speed_code: rec.speed_code,
          transition_type: rec.transition_type,
        });
      } else {
        await api.scenes.update(scene.id, {
          camera_code: rec.camera_code,
          lighting_code: rec.light_code,
          transition_type: rec.transition_type,
        });
      }
      if (!targetShotId || targetShotId === sceneShots[0]?.id) {
        setCameraCode(rec.camera_code);
        setLightingCode(rec.light_code);
        setTransitionType(rec.transition_type);
      }
      setShotsRefreshKey((k) => k + 1);
      onSceneUpdated({ silent: true });
      showToast(
        "completed",
        `Optics '${rec.title}' diterapkan (${rec.camera_code} · ${rec.lens_code} · ${rec.light_code}).`
      );
    } catch (err: any) {
      showToast("error", err?.message || "Gagal menerapkan optik Director Advisor.");
    } finally {
      setApplyingRecId(null);
    }
  };

  const extractPreviewErrorMessage = (err: any, fallback: string): string => {
    const rawErr =
      err?.response?.data?.detail ||
      err?.response?.data?.error?.message ||
      (typeof err?.message === "string" && err.message !== "[object Object]" ? err.message : null) ||
      (typeof err?.detail === "string" ? err.detail : null) ||
      fallback;
    if (typeof rawErr === "object") {
      return rawErr.message || rawErr.detail || JSON.stringify(rawErr);
    }
    return String(rawErr || fallback);
  };

  const isSocks5OfflineError = (errMsg: string): boolean =>
    errMsg.includes("SOCKS5_PROXY_OFFLINE") ||
    errMsg.includes("ERR_PROXY_") ||
    errMsg.includes("Proxy SOCKS5 Android");

  const handleCancelBatchGeneration = async () => {
    batchCancelledRef.current = true;
    stopPolling();
    const jobsToCancel = [...activeBatchJobIdsRef.current];
    activeBatchJobIdsRef.current = [];

    if (jobsToCancel.length > 0) {
      await Promise.allSettled(jobsToCancel.map((jobId) => api.flow.cancelJob(jobId)));
    }

    if (!isMountedRef.current) return;
    isGeneratingPreviewRef.current = false;
    setIsGeneratingPreview(false);
    setActiveJob(null);
    setBatchProgress(null);
    setBatchShotStatuses((prev) => {
      const next = { ...prev };
      for (const [k, st] of Object.entries(next)) {
        if (st === "queued" || st === "processing") {
          delete next[k];
        }
      }
      return next;
    });
    await syncSceneShots();
    setShotsRefreshKey((k) => k + 1);
    onSceneUpdated({ silent: true });
    showToast("error", "Generasi visual batch dibatalkan oleh pengguna.");
  };

  const waitForFlowJobs = async (
    jobs: Array<{ shotId: string; shotNumber: number; jobId: string }>,
    options: { isPhase1: boolean }
  ): Promise<{ completed: number; failed: number; proxyOffline: boolean; primaryUrl: string | null }> => {
    const pending = new Map(jobs.map((j) => [j.jobId, j]));
    const prevStatuses = new Map<string, string>();
    let lastProgressAt = Date.now();
    const batchStartAt = Date.now();
    let consecutivePollErrors = 0;
    let completed = 0;
    let failed = 0;
    let proxyOffline = false;
    let primaryUrl: string | null = null;

    while (pending.size > 0 && !batchCancelledRef.current && isMountedRef.current) {
      const now = Date.now();
      if (now - lastProgressAt >= 300_000 || now - batchStartAt >= 900_000) {
        const timedOutItems = Array.from(pending.values());
        await Promise.allSettled(
          timedOutItems.map((item) => api.flow.cancelJob(item.jobId))
        );
        for (const item of timedOutItems) {
          failed++;
          activeBatchJobIdsRef.current = activeBatchJobIdsRef.current.filter((id) => id !== item.jobId);
          setBatchShotStatuses((prev) => ({ ...prev, [item.shotId]: "failed" }));
          setBatchShotErrors((prev) => ({
            ...prev,
            [item.shotId]: "Timeout menunggu antrean Google Flow (job dibatalkan).",
          }));
        }
        setBatchProgress((prev) =>
          prev ? { ...prev, failed: prev.failed + pending.size } : prev
        );
        pending.clear();
        break;
      }

      await new Promise((resolve) => setTimeout(resolve, pending.size === 1 ? 2000 : 3000));
      if (batchCancelledRef.current || !isMountedRef.current) break;

      const currentBatch = Array.from(pending.values());
      const settled = await Promise.allSettled(
        currentBatch.map((item) => api.flow.getJob(item.jobId))
      );

      let anyPollSucceeded = false;
      for (let i = 0; i < currentBatch.length; i++) {
        const item = currentBatch[i];
        const res = settled[i];
        if (res.status === "rejected") {
          continue;
        }
        anyPollSucceeded = true;
        consecutivePollErrors = 0;
        const job = res.value;

        if (prevStatuses.get(item.jobId) !== job.status) {
          prevStatuses.set(item.jobId, job.status);
          lastProgressAt = Date.now();
        }

        if (job.status === "processing" || job.status === "queued") {
          setActiveJob({
            id: item.jobId,
            status: job.status,
            account_id: job.assigned_account_id,
            account_pool: job.account_pool ?? null,
          });
          setBatchShotStatuses((prev) => ({
            ...prev,
            [item.shotId]: job.status === "processing" ? "processing" : "queued",
          }));
        } else if (job.status === "completed" && job.image_url) {
          pending.delete(item.jobId);
          activeBatchJobIdsRef.current = activeBatchJobIdsRef.current.filter((id) => id !== item.jobId);
          completed++;
          lastProgressAt = Date.now();
          const safeUrl = sanitizeSceneKeyframeUrl(job.image_url);

          if (options.isPhase1 && safeUrl) {
            primaryUrl = safeUrl;
            try {
              await api.scenes.attachPreview(scene.id, {
                preview_url: safeUrl,
                preview_provider: "google_flow",
                job_id: item.jobId,
              });
            } catch (attachErr) {
              console.warn("attachPreview warning:", attachErr);
            }
            if (isMountedRef.current) {
              setPreviewUrl(safeUrl);
              setPreviewProvider("google_flow");
            }
          }

          if (isMountedRef.current) {
            setBatchShotStatuses((prev) => ({ ...prev, [item.shotId]: "completed" }));
            setBatchProgress((prev) =>
              prev ? { ...prev, completed: prev.completed + 1 } : prev
            );
            await syncSceneShots();
            // Avoid full-project scene list refetch on intermediate shots while Shot N+1 is still rendering.
            if (options.isPhase1 || pending.size === 0) {
              onSceneUpdated({ silent: true });
            }
          }
        } else if (job.status === "completed") {
          pending.delete(item.jobId);
          activeBatchJobIdsRef.current = activeBatchJobIdsRef.current.filter((id) => id !== item.jobId);
          failed++;
          lastProgressAt = Date.now();
          if (isMountedRef.current) {
            setBatchShotStatuses((prev) => ({ ...prev, [item.shotId]: "failed" }));
            setBatchShotErrors((prev) => ({
              ...prev,
              [item.shotId]: "Google Flow selesai tanpa file gambar yang valid.",
            }));
            setBatchProgress((prev) =>
              prev ? { ...prev, failed: prev.failed + 1 } : prev
            );
          }
        } else if (job.status === "failed" || job.status === "cancelled") {
          pending.delete(item.jobId);
          activeBatchJobIdsRef.current = activeBatchJobIdsRef.current.filter((id) => id !== item.jobId);
          failed++;
          lastProgressAt = Date.now();
          const errMsg = job.error_message || "Generasi Google Flow gagal.";
          if (isSocks5OfflineError(errMsg)) {
            proxyOffline = true;
            setProxyOfflineAlert(true);
          }
          if (isMountedRef.current) {
            setBatchShotStatuses((prev) => ({ ...prev, [item.shotId]: "failed" }));
            setBatchShotErrors((prev) => ({ ...prev, [item.shotId]: errMsg }));
            setBatchProgress((prev) =>
              prev ? { ...prev, failed: prev.failed + 1 } : prev
            );
          }
        }
      }

      if (!anyPollSucceeded) {
        consecutivePollErrors++;
        if (consecutivePollErrors >= 5) {
          for (const item of Array.from(pending.values())) {
            failed++;
            activeBatchJobIdsRef.current = activeBatchJobIdsRef.current.filter((id) => id !== item.jobId);
            setBatchShotStatuses((prev) => ({ ...prev, [item.shotId]: "failed" }));
            setBatchShotErrors((prev) => ({
              ...prev,
              [item.shotId]: "Koneksi terputus saat memeriksa status render Google Flow.",
            }));
          }
          setBatchProgress((prev) =>
            prev ? { ...prev, failed: prev.failed + pending.size } : prev
          );
          pending.clear();
          break;
        }
      }
    }

    return { completed, failed, proxyOffline, primaryUrl };
  };

  const handleGeneratePreview = async () => {
    if (isGeneratingPreview || isGeneratingPreviewRef.current) return;

    stopPolling();
    batchCancelledRef.current = false;
    activeBatchJobIdsRef.current = [];
    isGeneratingPreviewRef.current = true;
    setIsGeneratingPreview(true);
    setPreviewError(null);
    setBatchShotErrors({});
    setBatchShotStatuses({});
    setBatchProgress(null);

    try {
      if (selectedProvider === "google_flow") {
        const proxy = await handleCheckProxy();
        if (!proxy.healthy) {
          setProxyOfflineAlert(true);
          const offlineMsg =
            "Proxy SOCKS5 Android Offline. Pastikan reverse tunnel di HP Android sudah aktif.";
          setPreviewError(offlineMsg);
          showToast("error", offlineMsg);
          setIsGeneratingPreview(false);
          return;
        }
      }

      const fetchedShots = await syncSceneShots();
      const latestShots = fetchedShots.length > 0 ? fetchedShots : sceneShots;
      const totalTargets = Math.max(1, latestShots.length);

      if (latestShots.length > 0) {
        const initStatuses: Record<string, BatchShotRenderStatus> = {};
        latestShots.forEach((sh, idx) => {
          initStatuses[sh.id] = idx === 0 ? "processing" : "queued";
        });
        setBatchShotStatuses(initStatuses);
      }

      setBatchProgress({
        total: totalTargets,
        completed: 0,
        failed: 0,
        phaseLabel:
          latestShots.length > 1
            ? `Fase 1: Keyframe & Shot #1 (1/${totalTargets})`
            : "Generating Visual Concept Keyframe",
      });

      const startTime = Date.now();
      setElapsedSec(0);
      elapsedIntervalRef.current = setInterval(() => {
        if (isMountedRef.current) {
          setElapsedSec(Math.floor((Date.now() - startTime) / 1000));
        }
      }, 1000);

      setCharacterMatchNotice(null);
      const trimmedOverride = previewPromptOverride.trim() || undefined;
      if (trimmedOverride) {
        setCharacterMatchNotice(
          "Prompt override aktif: deskripsi aksi kustom dipakai menggantikan slugline/narrative goal. DNA karakter & state tetap di-inject dari cast scene."
        );
      }
      let totalCompleted = 0;
      let totalFailed = 0;
      let phase1ProxyOffline = false;

      // FASE 1: Generate Shot #1 via /shots/{shot1.id}/generate-preview (atau /scenes/{sceneId}/generate-preview jika shots kosong)
      if (latestShots.length === 0) {
        try {
          const res = await api.scenes.generatePreview(scene.id, {
            prompt: trimmedOverride,
            aspect_ratio: previewAspectRatio,
            provider: selectedProvider,
            model: selectedProvider === "muse_image" ? selectedModel : undefined,
            respect_provider_override: true,
            enable_fallback: false,
          });
          noteCharacterMatch(res);
          const jobId = res?.job_id || res?.data?.job_id;
          if (selectedProvider === "google_flow" && jobId) {
            activeBatchJobIdsRef.current.push(jobId);
            setActiveJob({ id: jobId, status: "queued" });
            showToast("queued", `Job preview #${jobId.slice(0, 8)} masuk ke antrean Google Flow pool.`);
            const p1 = await waitForFlowJobs(
              [{ shotId: "__scene_primary__", shotNumber: 1, jobId }],
              { isPhase1: true }
            );
            totalCompleted += p1.completed;
            totalFailed += p1.failed;
            phase1ProxyOffline = p1.proxyOffline;
          } else if (res?.data?.preview_url) {
            setPreviewUrl(sanitizeSceneKeyframeUrl(res.data.preview_url));
            setPreviewProvider(res.data.provider || selectedProvider);
            totalCompleted += 1;
            setBatchProgress((prev) => (prev ? { ...prev, completed: 1 } : prev));
            await syncSceneShots();
            onSceneUpdated({ silent: true });
          }
        } catch (err: any) {
          totalFailed += 1;
          const msg = extractPreviewErrorMessage(err, "Gagal generate visual preview scene.");
          if (isSocks5OfflineError(msg)) {
            phase1ProxyOffline = true;
            setProxyOfflineAlert(true);
          }
          setPreviewError(msg);
          setBatchProgress((prev) => (prev ? { ...prev, failed: 1 } : prev));
        }
      } else {
        const firstShot = latestShots[0];
        try {
          const res = await api.scenes.generateShotPreview(firstShot.id, {
            prompt: trimmedOverride,
            aspect_ratio: previewAspectRatio,
            provider: selectedProvider,
            model: selectedProvider === "muse_image" ? selectedModel : undefined,
            respect_provider_override: true,
            enable_fallback: false,
          });
          noteCharacterMatch(res);
          const jobId = res?.job_id || res?.data?.job_id;
          if (selectedProvider === "google_flow" && jobId) {
            activeBatchJobIdsRef.current.push(jobId);
            setActiveJob({ id: jobId, status: "queued" });
            showToast(
              "queued",
              latestShots.length > 1
                ? `Fase 1 (Shot #1/${totalTargets}) masuk ke antrean Google Flow pool...`
                : `Job preview #${jobId.slice(0, 8)} masuk ke antrean Google Flow pool.`
            );
            const p1 = await waitForFlowJobs(
              [{ shotId: firstShot.id, shotNumber: firstShot.shot_number || 1, jobId }],
              { isPhase1: true }
            );
            totalCompleted += p1.completed;
            totalFailed += p1.failed;
            phase1ProxyOffline = p1.proxyOffline;
          } else if (res?.data?.preview_url) {
            setPreviewUrl(sanitizeSceneKeyframeUrl(res.data.preview_url));
            setPreviewProvider(res.data.provider || selectedProvider);
            setBatchShotStatuses((prev) => ({ ...prev, [firstShot.id]: "completed" }));
            totalCompleted += 1;
            setBatchProgress((prev) => (prev ? { ...prev, completed: 1 } : prev));
            await syncSceneShots();
            onSceneUpdated({ silent: true });
          }
        } catch (err: any) {
          totalFailed += 1;
          const msg = extractPreviewErrorMessage(err, "Gagal generate Shot #1.");
          if (isSocks5OfflineError(msg)) {
            phase1ProxyOffline = true;
            setProxyOfflineAlert(true);
          }
          setBatchShotStatuses((prev) => ({ ...prev, [firstShot.id]: "failed" }));
          setBatchShotErrors((prev) => ({ ...prev, [firstShot.id]: msg }));
          setPreviewError(msg);
          setBatchProgress((prev) => (prev ? { ...prev, failed: 1 } : prev));
        }
      }

      // FASE 2: Generate Shot #2..N (menggunakan keyframe Shot #1 yang baru sebagai continuity anchor)
      const remainingShots = latestShots.slice(1);
      if (
        remainingShots.length > 0 &&
        !batchCancelledRef.current &&
        isMountedRef.current &&
        !phase1ProxyOffline
      ) {
        setBatchProgress((prev) =>
          prev
            ? {
                ...prev,
                phaseLabel: `Fase 2: Render ${remainingShots.length} Shot Lanjutan (Continuity Anchor Aktif)`,
              }
            : prev
        );

        if (selectedProvider === "google_flow") {
          const enqueuedRemaining: Array<{ shotId: string; shotNumber: number; jobId: string }> = [];
          for (const shot of remainingShots) {
            if (batchCancelledRef.current || !isMountedRef.current) break;
            try {
              const res = await api.scenes.generateShotPreview(shot.id, {
                aspect_ratio: previewAspectRatio,
                provider: "google_flow",
                respect_provider_override: true,
                enable_fallback: false,
              });
              noteCharacterMatch(res);
              const jobId = res?.job_id || res?.data?.job_id;
              if (jobId) {
                activeBatchJobIdsRef.current.push(jobId);
                enqueuedRemaining.push({
                  shotId: shot.id,
                  shotNumber: shot.shot_number,
                  jobId,
                });
                setBatchShotStatuses((prev) => ({ ...prev, [shot.id]: "queued" }));
              } else {
                totalFailed++;
                setBatchShotStatuses((prev) => ({ ...prev, [shot.id]: "failed" }));
                setBatchShotErrors((prev) => ({
                  ...prev,
                  [shot.id]: "Server tidak mengembalikan job_id Google Flow.",
                }));
              }
            } catch (err: any) {
              totalFailed++;
              const msg = extractPreviewErrorMessage(err, `Gagal enqueue Shot #${shot.shot_number}.`);
              setBatchShotStatuses((prev) => ({ ...prev, [shot.id]: "failed" }));
              setBatchShotErrors((prev) => ({ ...prev, [shot.id]: msg }));
              setBatchProgress((prev) => (prev ? { ...prev, failed: prev.failed + 1 } : prev));
            }
          }

          if (enqueuedRemaining.length > 0 && !batchCancelledRef.current && isMountedRef.current) {
            setActiveJob({ id: enqueuedRemaining[0].jobId, status: "queued" });
            showToast(
              "queued",
              `Fase 2: ${enqueuedRemaining.length} shot lanjutan masuk ke antrean Google Flow pool.`
            );
            const p2 = await waitForFlowJobs(enqueuedRemaining, { isPhase1: false });
            totalCompleted += p2.completed;
            totalFailed += p2.failed;
          }
        } else {
          for (const shot of remainingShots) {
            if (batchCancelledRef.current || !isMountedRef.current) break;
            setBatchShotStatuses((prev) => ({ ...prev, [shot.id]: "processing" }));
            try {
              const res = await api.scenes.generateShotPreview(shot.id, {
                aspect_ratio: previewAspectRatio,
                provider: selectedProvider,
                model: selectedProvider === "muse_image" ? selectedModel : undefined,
                respect_provider_override: true,
                enable_fallback: false,
              });
              noteCharacterMatch(res);
              if (res?.data?.preview_url) {
                totalCompleted++;
                setBatchShotStatuses((prev) => ({ ...prev, [shot.id]: "completed" }));
                setBatchProgress((prev) =>
                  prev ? { ...prev, completed: prev.completed + 1 } : prev
                );
                await syncSceneShots();
                setShotsRefreshKey((k) => k + 1);
                onSceneUpdated({ silent: true });
              }
            } catch (err: any) {
              totalFailed++;
              const msg = extractPreviewErrorMessage(err, `Gagal generate Shot #${shot.shot_number}.`);
              setBatchShotStatuses((prev) => ({ ...prev, [shot.id]: "failed" }));
              setBatchShotErrors((prev) => ({ ...prev, [shot.id]: msg }));
              setBatchProgress((prev) => (prev ? { ...prev, failed: prev.failed + 1 } : prev));
            }
          }
        }
      }

      if (batchCancelledRef.current || !isMountedRef.current) return;

      await syncSceneShots();
      setShotsRefreshKey((k) => k + 1);
      onSceneUpdated({ silent: true });

      if (totalFailed === 0 && totalCompleted > 0) {
        showToast(
          "completed",
          totalTargets > 1
            ? `Visual Keyframe & seluruh ${totalCompleted} shot berhasil di-generate!`
            : `Preview visual scene berhasil di-generate!`
        );
      } else if (totalCompleted > 0 && totalFailed > 0) {
        showToast(
          "error",
          `${totalCompleted}/${totalTargets} shot selesai, ${totalFailed} shot gagal.`
        );
      } else if (totalFailed > 0) {
        const fallbackErr = phase1ProxyOffline
          ? "Proxy SOCKS5 Android Offline. Pastikan reverse tunnel di HP Android sudah aktif."
          : "Gagal meng-generate visual preview shot.";
        setPreviewError((prev) => prev || fallbackErr);
        showToast("error", fallbackErr);
      }
    } catch (err: any) {
      if (!batchCancelledRef.current && isMountedRef.current) {
        console.error("Preview generation error:", err);
        const msg = extractPreviewErrorMessage(err, "Failed to generate visual preview");
        setPreviewError(msg);
        showToast("error", msg);
      }
    } finally {
      stopPolling();
      activeBatchJobIdsRef.current = [];
      if (isMountedRef.current) {
        isGeneratingPreviewRef.current = false;
        setIsGeneratingPreview(false);
        setActiveJob(null);
      }
    }
  };

  const getEngineCompiledPrompt = () => {
    return (
      compiledPromptText ||
      `${slugline}. ${narrativeGoal}. ${styleCode}, ${cameraCode}, ${lightingCode}.`
    );
  };

  const handleCopySegment = async (seg: CompiledTimeSegment, index: number) => {
    try {
      await copyTextToClipboard(segmentCopyText(seg));
    } catch (err) {
      console.error("Clipboard copy failed:", err);
    }
    setCopiedSegmentIndex(index);
    window.setTimeout(() => setCopiedSegmentIndex(null), 1600);
  };

  const handleCopyPrompt = async () => {
    const promptText = getEngineCompiledPrompt();
    try {
      await copyTextToClipboard(promptText);
    } catch (err) {
      console.error("Clipboard copy failed:", err);
    }

    setCopiedPrompt(true);
    if (copyTimeoutRef.current) clearTimeout(copyTimeoutRef.current);

    const resolution = resolveSceneAllDownloadTargets({
      sceneNumber: scene.scene_number,
      scenePreviewUrl: previewUrl,
      shots: sceneShots,
    });

    if (resolution.targets.length === 0) {
      const message = "Prompt copied (no shot images generated yet)";
      setCopyFeedback(message);
      showToast("completed", message);
      copyTimeoutRef.current = setTimeout(() => {
        setCopiedPrompt(false);
        setCopyFeedback(null);
      }, 2500);
      return;
    }

    setIsDownloadingCopy(true);
    try {
      const result = await downloadMultipleImages(resolution.targets, {
        staggerMs: 450,
      });

      let message = "Prompt copied";
      if (result.downloadedCount > 0) {
        const unitLabel = result.downloadedCount === 1 ? "shot image" : "shot images";
        const countDisplay =
          resolution.totalShots > 0 && resolution.missingShotsCount > 0
            ? `${result.downloadedCount}/${resolution.totalShots}`
            : `${result.downloadedCount}`;
        message = `Prompt copied & ${countDisplay} ${unitLabel} downloaded`;
        if (resolution.missingShotsCount > 0) {
          message += ` (${resolution.missingShotsCount} pending)`;
        }
        if (result.failedCount > 0) {
          message += ` (${result.failedCount} failed)`;
        }
      } else if (result.failedCount > 0) {
        message = "Prompt copied (image download failed — check browser permissions)";
      }

      setCopyFeedback(message);
      showToast(result.downloadedCount > 0 ? "completed" : "error", message);
    } catch (err) {
      console.warn("Shot images auto-download failed:", err);
      const message = "Prompt copied (image download failed)";
      setCopyFeedback(message);
      showToast("error", message);
    } finally {
      setIsDownloadingCopy(false);
      copyTimeoutRef.current = setTimeout(() => {
        setCopiedPrompt(false);
        setCopyFeedback(null);
      }, 3500);
    }
  };

  // Copies all three compile variants in one action: Single Block,
  // Time-Coded (Scene Scope) and Time-Coded (Shot Scope). Only the
  // currently selected variant lives in `compiledPromptText` state, so
  // all three are re-fetched fresh via the same transpile payload the
  // compile effect above uses (scene scope omits `shot_id` and spans the
  // full scene; the other two target the advisor/first shot). Variants
  // that fail or come back empty are labelled, never silently dropped.
  // Afterwards the scene/shot preview images download with the same
  // staggered blob helper as "1-Click Copy" (plus a direct-link fallback
  // for CORS-blocked hosts).
  const handleCopyAllPrompt = async () => {
    if (isCopyingAll || isDownloadingCopy) return;
    setIsCopyingAll(true);
    setCopyAllFeedback(null);
    if (copyAllTimeoutRef.current) clearTimeout(copyAllTimeoutRef.current);

    try {
      const targetShot =
        sceneShots.find((s) => s.id === advisorShotId) || sceneShots[0];
      const shotLabel = targetShot
        ? `Shot ${targetShot.shot_number}`
        : "first shot";

      type CopyAllVariant = {
        label: string;
        compileMode: CompileMode;
        scope: CompileScope | null;
      };
      const variants: CopyAllVariant[] = [
        { label: "Single Block", compileMode: "single_block", scope: null },
        {
          label: "Time-Coded — Scene Scope",
          compileMode: "timecoded",
          scope: "scene",
        },
        {
          label: `Time-Coded — Shot Scope (${shotLabel})`,
          compileMode: "timecoded",
          scope: "shot",
        },
      ];

      // Same payload fields as the compile effect, per variant.
      const basePayload = {
        provider_target: compilerEngine,
        project_id: scene.project_id,
        scene_id: scene.id,
        style_code: styleCode,
        camera_code: cameraCode,
        light_code: lightingCode,
        slugline,
        narrative_goal: narrativeGoal,
        action_description: narrativeGoal,
        dialogue: sceneDialogue || undefined,
        transition_type: transitionType,
        audio_lead_seconds: audioLeadSeconds,
        is_non_verbal: isNonVerbal,
      };

      const settled = await Promise.allSettled(
        variants.map((variant) => {
          const sceneScopeTimecoded =
            variant.compileMode === "timecoded" && variant.scope === "scene";
          return api.transpile.transpilePrompt({
            ...basePayload,
            ...(!sceneScopeTimecoded && targetShot?.id
              ? { shot_id: targetShot.id }
              : {}),
            duration_seconds: sceneScopeTimecoded
              ? durationTarget
              : (targetShot?.duration_seconds ?? durationTarget),
            compile_mode: variant.compileMode,
          });
        })
      );

      const sections = variants.map((variant, index) => {
        const res = settled[index];
        let text =
          res.status === "fulfilled"
            ? (res.value?.data?.positive ||
                res.value?.data?.positive_prompt ||
                "")
            : "";
        // If the fetch for the currently displayed variant failed, fall
        // back to the in-state compiled text instead of losing it.
        const isCurrentVariant =
          variant.compileMode === compileMode &&
          (variant.scope === null || variant.scope === compileScope);
        if (!text.trim() && isCurrentVariant) {
          text = compiledPromptText || getEngineCompiledPrompt();
        }
        return {
          label: variant.label,
          text: text.trim() || "(no prompt generated yet)",
        };
      });
      const readyCount = sections.filter(
        (s) => s.text !== "(no prompt generated yet)"
      ).length;

      const sceneHeading = `Scene #${scene.scene_number
        .toString()
        .padStart(2, "0")} — ${slugline || `Scene ${scene.scene_number}`}`;
      const combinedText = [
        sceneHeading,
        ...sections.map((s) => `===== ${s.label} =====\n${s.text}`),
      ].join("\n\n");

      let clipboardOk = true;
      try {
        await copyTextToClipboard(combinedText);
      } catch (err) {
        clipboardOk = false;
        console.error("Copy All clipboard write failed:", err);
      }

      // Images: every shot preview (ordered), plus the scene keyframe
      // when it is a distinct URL not already covered by a shot.
      const resolution = resolveSceneAllDownloadTargets({
        sceneNumber: scene.scene_number,
        scenePreviewUrl: previewUrl,
        shots: sceneShots,
      });
      const targets = [...resolution.targets];
      const sceneUrl = previewUrl?.trim() || "";
      if (sceneUrl && !targets.some((t) => t.url === sceneUrl)) {
        targets.unshift({
          url: sceneUrl,
          filenameBase: `scene_${scene.scene_number}_preview`,
        });
      }
      const uniqueTargets = targets.filter(
        (t, idx, arr) => arr.findIndex((x) => x.url === t.url) === idx
      );

      let downloadedCount = 0;
      let failedCount = 0;
      if (uniqueTargets.length > 0) {
        const result = await downloadMultipleImages(uniqueTargets, {
          staggerMs: 450,
          fallbackDirectLink: true,
        });
        downloadedCount = result.downloadedCount;
        failedCount = result.failedCount;
      }

      let message = clipboardOk
        ? `Copied All (${readyCount}/3 prompt variants)`
        : "Prompts compiled, but clipboard copy failed — check browser permissions";
      if (downloadedCount > 0) {
        message += ` & ${downloadedCount} image${downloadedCount === 1 ? "" : "s"} downloaded`;
      } else if (uniqueTargets.length > 0) {
        message += " (image download failed — check browser permissions)";
      } else {
        message += " (no scene/shot images generated yet)";
      }
      if (failedCount > 0) {
        message += ` (${failedCount} failed)`;
      }

      setCopyAllFeedback(message);
      setCopiedAllPrompt(clipboardOk);
      showToast(
        clipboardOk && failedCount === 0 ? "completed" : "error",
        message
      );
    } catch (err) {
      console.warn("Copy All failed:", err);
      const message = "Copy All failed — please try again";
      setCopyAllFeedback(message);
      showToast("error", message);
    } finally {
      setIsCopyingAll(false);
      copyAllTimeoutRef.current = setTimeout(() => {
        setCopiedAllPrompt(false);
        setCopyAllFeedback(null);
      }, 4000);
    }
  };

  return (
    <div className="fixed inset-y-0 right-0 z-50 w-full max-w-2xl lg:max-w-3xl bg-panel border-l border-border shadow-2xl flex flex-col font-sans animate-in slide-in-from-right duration-300">
      {/* Drawer Header */}
      <div className="p-4 border-b border-border bg-elevated/40 flex items-center justify-between gap-3">
        <div className="flex items-center gap-2.5 min-w-0">
          <div className="w-8 h-8 rounded-lg bg-amber-500/10 border border-amber-500/30 flex items-center justify-center font-mono font-bold text-amber-400 text-xs shrink-0">
            #{scene.scene_number.toString().padStart(2, "0")}
          </div>
          <div className="min-w-0">
            <h3 className="font-cinzel text-sm font-bold text-obsidian-primary truncate uppercase tracking-wider">
              {slugline || `Scene ${scene.scene_number}`}
            </h3>
            <div className="flex flex-wrap items-center gap-2 mt-0.5">
              <p className="text-[10px] font-mono text-obsidian-muted">
                Act {scene.act_number || 1} &bull; Scene Detail Sheet
              </p>
              <span
                className={cn(
                  "inline-flex items-center gap-1 px-1.5 py-0.2 rounded border text-[9px] font-mono font-bold uppercase",
                  getHeaderStatusPillClass(normalizeSceneStatus(sceneStatus))
                )}
              >
                {isSceneLocked && <Lock className="w-2.5 h-2.5" />}
                <span>{normalizeSceneStatus(sceneStatus)}</span>
              </span>
            </div>
          </div>
        </div>

        <div className="flex items-center gap-2 shrink-0">
          <button
            type="button"
            onClick={handleSaveScene}
            disabled={isSaving || isUpdatingStatus}
            className="flex items-center gap-1.5 px-3 py-1.5 rounded-lg bg-amber-500 hover:bg-amber-600 text-canvas font-bold text-xs shadow-glow transition-all disabled:opacity-50"
          >
            {saveSuccess ? (
              <>
                <Check className="w-3.5 h-3.5" />
                <span>Saved</span>
              </>
            ) : (
              <>
                <Save className="w-3.5 h-3.5" />
                <span>{isSaving ? "Saving..." : "Save Scene"}</span>
              </>
            )}
          </button>

          <button
            type="button"
            onClick={onClose}
            className="p-1.5 rounded-lg text-obsidian-muted hover:text-obsidian-primary hover:bg-canvas transition-colors"
          >
            <X className="w-5 h-5" />
          </button>
        </div>
      </div>

      {/* Drawer-wide Sticky Toast Banner (always visible regardless of scroll position) */}
      {toast && (
        <div className="px-4 pt-3 shrink-0">
          <div
            role={toast.type === "error" ? "alert" : "status"}
            className={cn(
              "p-3 rounded-lg border text-xs font-mono flex items-center justify-between gap-2 transition-all animate-in fade-in duration-150",
              toast.type === "completed"
                ? "bg-emerald-500/15 border-emerald-500/40 text-emerald-300"
                : toast.type === "error"
                ? "bg-rose-500/15 border-rose-500/40 text-rose-300"
                : "bg-amber-500/15 border-amber-500/40 text-amber-300"
            )}
          >
            <div className="flex items-center gap-2 min-w-0">
              {toast.type === "completed" ? (
                <Check className="w-4 h-4 text-emerald-400 shrink-0" />
              ) : toast.type === "error" ? (
                <AlertTriangle className="w-4 h-4 text-rose-400 shrink-0" />
              ) : (
                <Sparkles className="w-4 h-4 text-amber-400 shrink-0 animate-pulse" />
              )}
              <span className="break-words">{toast.message}</span>
            </div>
            <button
              type="button"
              onClick={() => setToast(null)}
              aria-label="Dismiss notification"
              className="text-[10px] opacity-70 hover:opacity-100 p-0.5 text-obsidian-muted hover:text-obsidian-primary shrink-0"
            >
              <X className="w-3.5 h-3.5" />
            </button>
          </div>
        </div>
      )}

      {/* Drawer Body Scroll Area */}
      <div className="flex-1 overflow-y-auto p-4 space-y-5">
        {/* Scene Metadata & Beat Goal Editor */}
        <div className="p-4 rounded-xl bg-canvas border border-border space-y-3 font-mono text-xs">
          {isSceneLocked && (
            <div className="px-3 py-2 rounded-lg bg-violet-500/10 border border-violet-500/30 text-violet-300 text-[11px] flex items-center gap-2">
              <Lock className="w-3.5 h-3.5 text-violet-400 shrink-0" />
              <span>Scene is currently marked <strong>LOCKED</strong>. Change Scene Status to unlock or update production stage.</span>
            </div>
          )}

          <div className="grid grid-cols-1 sm:grid-cols-2 gap-3 items-start">
            <div className="space-y-1">
              <label className="text-[10px] text-obsidian-muted uppercase">Slugline / Header</label>
              <input
                type="text"
                value={slugline}
                onChange={(e) => setSlugline(e.target.value)}
                className="w-full px-3 py-1.5 rounded-lg bg-panel border border-border text-obsidian-primary focus:border-amber-500 focus:outline-none text-xs"
              />
            </div>

            <div className="space-y-1">
              <div className="flex items-center justify-between gap-2 min-h-[16px]">
                <span className="text-[10px] text-obsidian-muted uppercase">Status Persistence</span>
                {statusSyncState === "saving" || isUpdatingStatus ? (
                  <span className="inline-flex items-center gap-1 text-[10px] text-amber-400">
                    <Loader2 className="w-2.5 h-2.5 animate-spin" />
                    <span>Saving...</span>
                  </span>
                ) : statusSyncState === "error" ? (
                  <span
                    className="inline-flex items-center gap-1 text-[10px] text-rose-400"
                    title={statusErrorMsg || "Failed to save scene status"}
                  >
                    <AlertTriangle className="w-2.5 h-2.5 shrink-0" />
                    <span>Save failed — reverted</span>
                  </span>
                ) : (
                  <span className="text-[10px] text-emerald-400/90">Auto-synced</span>
                )}
              </div>
              <ObsidianDropdown
                label="Scene Status"
                size="sm"
                disabled={isUpdatingStatus || isSaving}
                options={statusDropdownOptions}
                value={normalizeSceneStatus(sceneStatus)}
                onChange={handleStatusChange}
              />
            </div>
          </div>

          <div className="space-y-1">
            <div className="flex items-center justify-between">
              <label className="text-[10px] text-obsidian-muted uppercase">Narrative Goal &amp; Dramatic Beat</label>
              <button
                type="button"
                onClick={handleDirectorPolish}
                disabled={isPolishing}
                className="flex items-center gap-1 text-[10px] text-amber-400 hover:text-amber-300 transition-colors disabled:opacity-50 cursor-pointer"
                title="Get AI Director suggestions without overwriting manual inputs"
              >
                {isPolishing ? (
                  <>
                    <Loader2 className="w-3 h-3 animate-spin" />
                    <span>Polishing...</span>
                  </>
                ) : (
                  <>
                    <Wand2 className="w-3 h-3" />
                    <span>Director Polish</span>
                  </>
                )}
              </button>
            </div>
            <textarea
              value={narrativeGoal}
              onChange={(e) => setNarrativeGoal(e.target.value)}
              rows={2}
              className="w-full px-3 py-2 rounded-lg bg-panel border border-border text-obsidian-primary focus:border-amber-500 focus:outline-none text-xs resize-none"
            />
          </div>

          {/* Multi-Option Director Polish Preview Cards (3 Selectable Takes) */}
          {polishResult && polishTakes.length > 0 && (
            <div className="p-3.5 rounded-xl bg-elevated/80 border border-amber-500/40 space-y-3 font-mono text-xs animate-in fade-in duration-200">
              <div className="flex items-center justify-between gap-2 flex-wrap">
                <div className="flex items-center gap-1.5 text-amber-400 font-bold text-[11px]">
                  <Sparkles className="w-3.5 h-3.5" />
                  <span>Director Polish — Select Creative Take ({polishTakes.length} Options)</span>
                </div>
                <span className="text-[9px] text-obsidian-muted">Non-destructive until Apply</span>
              </div>

              {/* 3 Selectable Take Tabs / Cards */}
              <div className="space-y-2">
                {polishTakes.map((take, idx) => {
                  const isActiveTake = idx === selectedTakeIndex;
                  return (
                    <div
                      key={take.take_id || idx}
                      onClick={() => setSelectedTakeIndex(idx)}
                      className={cn(
                        "p-3 rounded-lg border cursor-pointer transition-all space-y-2",
                        isActiveTake
                          ? "bg-amber-500/10 border-amber-500/70 shadow-sm"
                          : "bg-canvas/70 border-border hover:border-amber-500/30"
                      )}
                    >
                      <div className="flex items-center justify-between gap-2 flex-wrap">
                        <div className="flex items-center gap-1.5">
                          <span className={cn("font-bold text-xs", isActiveTake ? "text-amber-300" : "text-obsidian-primary")}>
                            Take {idx + 1}: {take.label}
                          </span>
                          {take.word_count !== undefined && (
                            <span className="px-1.5 py-0.2 rounded text-[9px] bg-panel border border-border text-obsidian-muted">
                              {take.word_count}w ({take.estimated_duration_seconds}s)
                            </span>
                          )}
                        </div>
                        <div className="flex items-center gap-1 text-[9px] font-bold">
                          <span className="px-1.5 py-0.5 rounded bg-blue-500/15 text-blue-300 border border-blue-500/30">
                            {take.camera_code}
                          </span>
                          <span className="px-1.5 py-0.5 rounded bg-violet-500/15 text-violet-300 border border-violet-500/30">
                            {take.lighting_code}
                          </span>
                          <span className="px-1.5 py-0.5 rounded bg-emerald-500/15 text-emerald-300 border border-emerald-500/30">
                            {take.transition_type}
                          </span>
                        </div>
                      </div>

                      {take.angle_rationale && (
                        <div className="text-[10px] text-obsidian-muted">{take.angle_rationale}</div>
                      )}
                      <div className="text-[11px] text-emerald-400 font-semibold">{take.slugline}</div>
                      <div className="text-[11px] text-obsidian-primary font-sans">{take.narrative_goal}</div>
                      {take.dialogue && (
                        <div className="text-[11px] text-purple-300 italic">&ldquo;{take.dialogue}&rdquo;</div>
                      )}
                      <div className="text-[10px] text-obsidian-secondary border-t border-border/50 pt-1">
                        <span className="text-amber-400 font-bold">Rationale: </span>
                        {take.director_notes}
                      </div>
                    </div>
                  );
                })}
              </div>

              {/* Actions */}
              <div className="flex items-center justify-end gap-2 pt-1 border-t border-border/60">
                <button
                  type="button"
                  onClick={() => setPolishResult(null)}
                  className="px-3 py-1 rounded bg-panel hover:bg-elevated border border-border text-obsidian-secondary hover:text-rose-400 transition-colors text-[11px]"
                >
                  Discard
                </button>
                <button
                  type="button"
                  onClick={() => handleApplyPolish()}
                  className="flex items-center gap-1.5 px-3.5 py-1 rounded bg-amber-500 hover:bg-amber-600 text-canvas font-bold transition-all shadow-glow text-[11px]"
                >
                  <Check className="w-3.5 h-3.5" />
                  <span>Apply Selected Take</span>
                </button>
              </div>
            </div>
          )}

          {/* Duration Selector (5s | 10s | 15s disabled) & Dual-Brain Coverage Auto-Split */}
          <div className="pt-2 border-t border-border flex flex-wrap items-center justify-between gap-2">
            <div className="flex flex-wrap items-center gap-1.5">
              <Clock className="w-3.5 h-3.5 text-amber-500" />
              <label className="text-[10px] text-obsidian-muted uppercase font-bold">
                Scene Duration:
              </label>
              <div className="flex items-center p-0.5 bg-panel rounded-lg border border-border">
                {[5.0, 10.0, 15.0].map((sec) => {
                  const isUnsupported = sec === 15.0;
                  return (
                    <button
                      key={sec}
                      type="button"
                      disabled={isUnsupported}
                      onClick={() => {
                        if (!isUnsupported) setDurationTarget(sec);
                      }}
                      title={
                        isUnsupported
                          ? "15s tidak didukung provider video"
                          : `Set scene duration to ${sec}s`
                      }
                      className={cn(
                        "px-2.5 py-1 rounded-md text-[11px] font-semibold transition-all flex items-center gap-1",
                        isUnsupported
                          ? "text-obsidian-muted/45 cursor-not-allowed line-through"
                          : durationTarget === sec
                          ? "bg-amber-500 text-canvas font-bold shadow-sm"
                          : "text-obsidian-muted hover:text-obsidian-primary"
                      )}
                    >
                      <span>{sec}s</span>
                      {isUnsupported && (
                        <span className="text-[8px] font-mono uppercase no-underline px-1 py-0.2 rounded bg-rose-500/15 text-rose-400 border border-rose-500/30">
                          N/A
                        </span>
                      )}
                    </button>
                  );
                })}
              </div>
              {durationTarget > 10.0 && (
                <span className="text-[9px] font-mono px-1.5 py-0.5 rounded bg-rose-500/15 text-rose-300 border border-rose-500/30">
                  15s tidak didukung provider video — pilih 10s
                </span>
              )}
            </div>

            <div className="flex items-center gap-1.5 flex-wrap">
              <select
                value={coverageStyle}
                onChange={(e) => setCoverageStyle(e.target.value)}
                className="px-2 py-1 rounded-lg bg-panel border border-border text-[10px] font-mono text-obsidian-primary focus:outline-none focus:border-amber-500"
                title="Select Screenwriter + Director Shot Coverage Strategy"
              >
                <option value="classic_coverage">Classic Coverage</option>
                <option value="visceral_oner">Visceral Oner</option>
                <option value="rapid_montage">Rapid Montage</option>
                <option value="intimate_subtext">Intimate Subtext</option>
              </select>

              <button
                type="button"
                onClick={() => handleAutoSplit(durationTarget)}
                disabled={isSplitting}
                className="flex items-center gap-1.5 px-2.5 py-1 rounded-lg bg-elevated hover:bg-elevated/80 border border-amber-500/40 text-amber-400 text-[10px] font-semibold transition-all disabled:opacity-50"
                title={`Dual-Brain Auto-Split (${coverageStyle}) for ${durationTarget}s scene`}
              >
                <Layers className="w-3 h-3" />
                <span>
                  {isSplitting
                    ? "Splitting..."
                    : coverageStyle === "visceral_oner"
                    ? `Auto-Split (Oner ${durationTarget}s)`
                    : `Auto-Split (${durationTarget <= 5.0 ? "1" : durationTarget <= 10.0 ? (coverageStyle === "rapid_montage" ? "3" : "2") : (coverageStyle === "rapid_montage" ? "4" : "3")} Shots)`}
                </span>
              </button>
            </div>
          </div>
        </div>

        {/* Visual Preview */}
        <div className="p-4 rounded-xl bg-panel border border-border space-y-3 font-mono text-xs">
          <div className="flex items-center justify-between">
            <div className="flex items-center gap-2">
              <Sparkles className="w-4 h-4 text-amber-500" />
              <h4 className="font-cinzel text-xs font-bold uppercase tracking-wider text-obsidian-primary">
                Visual Concept Preview
              </h4>
            </div>
            <div className="flex items-center gap-2">
              <span className="px-2 py-0.5 rounded text-[9px] font-bold uppercase bg-amber-500/10 text-amber-400 border border-amber-500/30">
                Visual AI
              </span>
              <button
                type="button"
                onClick={() => setShowPromptOverride(!showPromptOverride)}
                className="text-[10px] text-obsidian-muted hover:text-amber-400 transition-colors underline"
              >
                {showPromptOverride ? "Hide Prompt" : "Edit Prompt"}
              </button>
            </div>
          </div>

          {showPromptOverride && (
            <div className="space-y-1 animate-in fade-in duration-150">
              <label className="text-[10px] text-obsidian-muted uppercase">Prompt Override (Optional)</label>
              <textarea
                value={previewPromptOverride}
                onChange={(e) => setPreviewPromptOverride(e.target.value)}
                placeholder="Leave blank to use auto-compiled Hollywood cinematic prompt..."
                rows={2}
                className="w-full px-3 py-1.5 rounded-lg bg-canvas border border-border text-obsidian-primary focus:border-amber-500 focus:outline-none text-xs resize-none"
              />
            </div>
          )}

          {/* Provider Selection Matrix for Dynamic Switching */}
          <div className="flex flex-wrap items-center justify-between gap-2 p-2 rounded-lg bg-canvas border border-border">
            <div className="flex items-center gap-1.5">
              <span className="text-[10px] uppercase font-bold text-obsidian-muted">Provider:</span>
              <div className="flex items-center gap-1">
                {(["google_flow", "muse_image"] as const).map((prov) => (
                  <button
                    key={prov}
                    type="button"
                    disabled={isGeneratingPreview}
                    onClick={() => setSelectedProvider(prov)}
                    className={`px-2 py-0.5 rounded text-[10px] font-mono font-bold transition-all disabled:opacity-50 ${
                      selectedProvider === prov
                        ? "bg-amber-500 text-canvas shadow-sm"
                        : "bg-panel text-obsidian-muted hover:text-obsidian-primary"
                    }`}
                  >
                    {prov === "google_flow" ? "Google Flow (Free)" : "Muse Image"}
                  </button>
                ))}
              </div>
            </div>

            {selectedProvider === "muse_image" && (
              <div className="flex items-center gap-1">
                <span className="text-[10px] text-obsidian-muted">Model:</span>
                <select
                  value={selectedModel}
                  disabled={isGeneratingPreview}
                  onChange={(e) => setSelectedModel(e.target.value)}
                  className="px-2 py-0.5 rounded bg-panel border border-border text-obsidian-primary text-[10px] font-mono focus:outline-none focus:border-amber-500 disabled:opacity-50"
                >
                  <option value="muse-image-1.0">muse-image-1.0 (Generate &amp; Edit)</option>
                </select>
              </div>
            )}

            <div className="flex items-center gap-1">
              <span className="text-[10px] text-obsidian-muted">Aspect:</span>
              <select
                value={previewAspectRatio}
                disabled={isGeneratingPreview}
                onChange={(e) => setPreviewAspectRatio(e.target.value)}
                className="px-2 py-0.5 rounded bg-panel border border-border text-obsidian-primary text-[10px] font-mono focus:outline-none focus:border-amber-500 disabled:opacity-50"
              >
                <option value="16:9">16:9 Cinema</option>
                <option value="9:16">9:16 Vertical</option>
                <option value="1:1">1:1 Square</option>
                <option value="4:3">4:3 Classic</option>
                <option value="21:9">21:9 Ultrawide</option>
              </select>
            </div>
          </div>

          {/* Live SOCKS5 Android Status Bar inside Drawer */}
          {selectedProvider === "google_flow" && (
            <div className="flex items-center justify-between gap-2 px-2.5 py-1.5 rounded-lg bg-panel border border-border text-[11px] font-mono">
              <div className="flex items-center gap-1.5">
                <span
                  className={cn(
                    "w-2 h-2 rounded-full",
                    proxyStatus?.healthy
                      ? "bg-emerald-500 shadow-[0_0_8px_rgba(16,185,129,0.7)]"
                      : "bg-rose-500 animate-pulse"
                  )}
                />
                <span className="text-obsidian-secondary">SOCKS5 Android:</span>
                <strong className={proxyStatus?.healthy ? "text-emerald-400" : "text-rose-400"}>
                  {proxyStatus?.healthy ? "ONLINE" : "OFFLINE"}
                </strong>
                {proxyStatus?.healthy && proxyStatus.latency_ms && (
                  <span className="text-[10px] text-obsidian-muted font-mono">
                    ({proxyStatus.latency_ms}ms)
                  </span>
                )}
              </div>
              <button
                type="button"
                onClick={handleCheckProxy}
                disabled={isCheckingProxy}
                className="px-2 py-0.5 rounded text-[10px] font-semibold bg-canvas hover:bg-panel text-obsidian-primary border border-border transition disabled:opacity-50"
                title={proxyStatus?.detail || "Cek koneksi SOCKS5 Android"}
              >
                {isCheckingProxy ? "Checking..." : "[Check Connection]"}
              </button>
            </div>
          )}

          {/* SOCKS5 Proxy Offline Alert Banner */}
          {proxyOfflineAlert && (
            <div className="p-3 rounded-lg bg-rose-500/15 border border-rose-500/40 text-xs font-mono text-rose-300 space-y-2 animate-in fade-in">
              <div className="flex items-start gap-2">
                <AlertTriangle className="w-4 h-4 text-rose-400 shrink-0 mt-0.5" />
                <div className="flex-1 space-y-1">
                  <p className="font-bold">⚠️ SOCKS5 Proxy Android Offline</p>
                  <p className="text-[11px] text-obsidian-secondary leading-relaxed">
                    Koneksi tunnel HP Android (127.0.0.1:10808) tidak aktif. Pastikan aplikasi SOCKS5 / reverse tunnel di HP Android sudah dinyalakan.
                  </p>
                  <div className="pt-1 flex items-center gap-2">
                    <button
                      type="button"
                      onClick={async () => {
                        const s = await handleCheckProxy();
                        if (s.healthy) setProxyOfflineAlert(false);
                      }}
                      disabled={isCheckingProxy}
                      className="px-2.5 py-1 rounded bg-emerald-600 hover:bg-emerald-500 text-canvas font-bold text-[10px] flex items-center gap-1 transition"
                    >
                      {isCheckingProxy ? <Loader2 className="w-3 h-3 animate-spin" /> : <RefreshCw className="w-3 h-3" />}
                      <span>Check Connection</span>
                    </button>
                    <button
                      type="button"
                      onClick={() => setProxyOfflineAlert(false)}
                      className="px-2.5 py-1 rounded bg-panel hover:bg-canvas text-obsidian-muted hover:text-obsidian-primary text-[10px] border border-border transition"
                    >
                      Tutup
                    </button>
                  </div>
                </div>
              </div>
            </div>
          )}

          {/* Active Batch / Flow Progress Box */}
          {isGeneratingPreview && (
            <div className="p-3.5 rounded-xl bg-panel/90 border-2 border-amber-500/60 shadow-[0_0_15px_rgba(245,158,11,0.2)] space-y-3 font-mono">
              <div className="flex items-center justify-between gap-2 flex-wrap">
                <div className="flex items-center gap-2">
                  <Loader2 className="w-4 h-4 text-amber-400 animate-spin" />
                  <span className="text-xs font-bold text-amber-300 uppercase tracking-wide">
                    {selectedProvider === "google_flow"
                      ? "Active Flow Batch Generation"
                      : `Active ${selectedProvider.toUpperCase()} Batch Generation`}
                  </span>
                </div>
                <div className="flex items-center gap-2">
                  {selectedProvider === "google_flow" && (
                    <span
                      className={cn(
                        "px-2 py-0.5 rounded text-[10px] font-bold border",
                        proxyStatus?.healthy
                          ? "bg-emerald-500/20 text-emerald-400 border-emerald-500/30"
                          : "bg-rose-500/20 text-rose-400 border-rose-500/30"
                      )}
                    >
                      SOCKS5: {proxyStatus?.healthy ? "ONLINE" : "OFFLINE"}
                    </span>
                  )}
                  <button
                    type="button"
                    onClick={handleCancelBatchGeneration}
                    className="text-[10px] text-obsidian-muted hover:text-rose-400 px-1.5 py-0.5 rounded bg-canvas border border-border transition-colors"
                  >
                    Cancel
                  </button>
                </div>
              </div>

              {batchProgress && (
                <div className="text-[11px] text-obsidian-secondary flex items-center justify-between gap-2">
                  <span className="truncate">{batchProgress.phaseLabel}</span>
                  <span className="text-[10px] text-emerald-400 font-bold shrink-0">
                    {batchProgress.completed}/{batchProgress.total} Shots
                    {batchProgress.failed > 0 ? ` (${batchProgress.failed} failed)` : ""}
                  </span>
                </div>
              )}

              {/* Status Pool */}
              <div className="text-[11px] text-obsidian-secondary flex items-center justify-between">
                <span>
                  {selectedProvider === "google_flow" ? (
                    <>
                      Status Pool:{" "}
                      <strong className="text-obsidian-primary">
                        {activeJob?.status === "processing"
                          ? `Sedang Render di Playwright (Akun #${activeJob.account_id || 1})`
                          : "Menunggu Antrean Worker Pool (Round-Robin Akun Aktif)..."}
                      </strong>
                    </>
                  ) : (
                    <>
                      Engine:{" "}
                      <strong className="text-obsidian-primary">
                        {selectedProvider === "muse_image" ? `Muse Image (${selectedModel})` : "Google Flow"}
                      </strong>
                    </>
                  )}
                </span>
                <span className="text-[10px] text-amber-400 font-bold">
                  ⏱️ {elapsedSec}s
                </span>
              </div>

              {selectedProvider === "google_flow" && activeJob?.account_pool && activeJob.account_pool.need_relogin > 0 && (
                <div className="text-[10px] text-amber-300 bg-amber-500/10 border border-amber-500/20 rounded px-2 py-1">
                  Pool info: {activeJob.account_pool.need_relogin}/{activeJob.account_pool.total} akun butuh relogin
                  ({activeJob.account_pool.active + activeJob.account_pool.busy} aktif/busy).
                </div>
              )}

              {/* Live Batch Progress Bar */}
              <div className="w-full h-1.5 bg-canvas rounded-full overflow-hidden border border-border">
                <div
                  className="h-full bg-gradient-to-r from-amber-500 to-amber-300 transition-all duration-500 ease-linear rounded-full"
                  style={{
                    width: `${
                      batchProgress && batchProgress.total > 0
                        ? Math.min(
                            100,
                            Math.max(
                              8,
                              ((batchProgress.completed + batchProgress.failed) / batchProgress.total) * 100
                            )
                          )
                        : Math.min(100, Math.max(5, (elapsedSec / 180) * 100))
                    }%`,
                  }}
                />
              </div>

              {activeJob?.id && (
                <div className="text-[9px] text-obsidian-muted truncate">
                  Job ID: <span className="font-mono text-obsidian-secondary">{activeJob.id}</span>
                </div>
              )}
            </div>
          )}

          {/* Preview Image or Placeholder */}
          {previewUrl ? (
            <div className="space-y-2">
              <div className="relative rounded-lg overflow-hidden border border-border bg-canvas aspect-video group">
                {failedPreviewUrl === previewUrl ? (
                  <div className="w-full h-full flex flex-col items-center justify-center gap-1.5 p-4 text-center bg-rose-500/5">
                    <AlertTriangle className="w-5 h-5 text-rose-400" />
                    <span className="text-xs font-mono text-rose-300">
                      Preview gagal dimuat (403/404) — silakan regenerasi atau cek izin media.
                    </span>
                  </div>
                ) : (
                  <>
                    {/* eslint-disable-next-line @next/next/no-img-element */}
                    <img
                      src={sanitizeSceneKeyframeUrl(previewUrl) || undefined}
                      alt={`Preview Scene ${scene.scene_number}`}
                      className="w-full h-full object-cover transition-transform duration-300 group-hover:scale-105"
                      onError={() => setFailedPreviewUrl(sanitizeSceneKeyframeUrl(previewUrl))}
                    />
                  </>
                )}
                <div className="absolute inset-0 bg-gradient-to-t from-black/80 via-transparent to-transparent opacity-0 group-hover:opacity-100 transition-opacity flex items-end justify-between p-3">
                  <div className="flex items-center gap-1.5 truncate max-w-[70%]">
                    <span className="text-[10px] text-white/90 font-mono">
                      Scene #{scene.scene_number.toString().padStart(2, "0")} Keyframe
                    </span>
                    <span className="px-1.5 py-0.2 rounded bg-amber-500/80 text-black font-mono font-bold text-[9px] uppercase">
                      {previewProvider}
                    </span>
                  </div>
                  <a
                    href={sanitizeSceneKeyframeUrl(previewUrl) || undefined}
                    target="_blank"
                    rel="noreferrer"
                    className="flex items-center gap-1 text-[10px] text-amber-400 hover:text-amber-300 bg-black/60 px-2 py-1 rounded backdrop-blur-sm"
                  >
                    <ExternalLink className="w-3 h-3" />
                    <span>Full Resolution</span>
                  </a>
                </div>
              </div>

              <div className="flex items-center justify-between pt-1">
                <span className="text-[10px] text-obsidian-muted">
                  Engine: {selectedProvider === "google_flow" ? "GOOGLE FLOW (FREE)" : selectedProvider.toUpperCase()} &bull; 16:9 Cinema &bull; Dynamic Switching Active
                </span>
                <button
                  type="button"
                  onClick={handleGeneratePreview}
                  disabled={isGeneratingPreview}
                  className="flex items-center gap-1.5 px-3 py-1 rounded-lg bg-canvas hover:bg-elevated border border-border text-amber-400 font-bold text-[11px] transition-all disabled:opacity-50"
                >
                  {isGeneratingPreview ? (
                    <>
                      <Loader2 className="w-3.5 h-3.5 animate-spin" />
                      <span>Generating...</span>
                    </>
                  ) : (
                    <>
                      <RefreshCw className="w-3.5 h-3.5" />
                      <span>
                        Regenerate (
                        {selectedProvider === "google_flow" ? "Flow (Free)" : "Muse Image"}
                        )
                      </span>
                    </>
                  )}
                </button>
              </div>
            </div>
          ) : (
            <div className="p-5 rounded-lg border border-dashed border-border bg-canvas/40 flex flex-col items-center justify-center text-center space-y-2.5">
              <div className="w-9 h-9 rounded-full bg-amber-500/10 border border-amber-500/20 flex items-center justify-center text-amber-400">
                <ImageIcon className="w-4 h-4" />
              </div>
              <div className="space-y-0.5">
                <p className="text-obsidian-primary font-semibold text-xs">Belum ada preview visual scene</p>
                <p className="text-obsidian-muted text-[10px] max-w-sm">
                  Generate concept visual keyframe berbasis Hollywood camera, lighting, dan beat cerita scene ini menggunakan{" "}
                  {selectedProvider === "google_flow"
                    ? "Google Flow (Free Account Round-Robin Pool)"
                    : "Muse Image"}
                  .
                </p>
              </div>
              <button
                type="button"
                onClick={handleGeneratePreview}
                disabled={isGeneratingPreview}
                className="flex items-center gap-2 px-3.5 py-1.5 rounded-lg bg-amber-500 hover:bg-amber-600 text-canvas font-bold text-xs shadow-glow transition-all disabled:opacity-50"
              >
                {isGeneratingPreview ? (
                  <>
                    <Loader2 className="w-3.5 h-3.5 animate-spin" />
                    <span>
                      Generating via{" "}
                      {selectedProvider === "google_flow" ? "Google Flow" : "Muse Image"}
                      ...
                    </span>
                  </>
                ) : (
                  <>
                    <Sparkles className="w-3.5 h-3.5" />
                    <span>
                      Generate Preview (
                      {selectedProvider === "google_flow" ? "Google Flow Free" : "Muse Image"}
                      )
                    </span>
                  </>
                )}
              </button>
            </div>
          )}

          {/* Error Banner */}
          {previewError && (
            <div className="p-3 rounded-lg bg-rose-500/10 border border-rose-500/30 flex items-start gap-2.5 text-rose-400 animate-in fade-in duration-150">
              <AlertTriangle className="w-4 h-4 shrink-0 mt-0.5" />
              <div className="text-[11px] leading-relaxed">
                <div className="font-bold">Gagal Generate Visual Preview</div>
                <div className="text-rose-300/90">{previewError}</div>
              </div>
            </div>
          )}

          {/* Character Match Notice (fallback_first_char / establishing / prompt override) */}
          {characterMatchNotice && (
            <div className="p-3 rounded-lg bg-amber-500/10 border border-amber-500/30 flex items-start gap-2.5 text-amber-300 animate-in fade-in duration-150">
              <AlertTriangle className="w-4 h-4 shrink-0 mt-0.5" />
              <div className="text-[11px] leading-relaxed">
                <div className="font-bold">Cast Character Match</div>
                <div className="text-amber-200/90">{characterMatchNotice}</div>
              </div>
            </div>
          )}
        </div>

        {/* Dynamic Dialogue Limiter & J/L-Cut Calibration Waveform */}
        <DialogueCalibrator
          sceneId={scene.id}
          initialDialogue={sceneDialogue}
          speakingCharacter={scene.speaking_character}
          durationTarget={durationTarget}
          initialTransitionType={transitionType}
          initialAudioLead={audioLeadSeconds}
          onDialogueChange={setSceneDialogue}
          onCutStrategyChange={(nextCut, nextLead) => {
            setTransitionType(nextCut);
            setAudioLeadSeconds(nextLead);
          }}
          isNonVerbal={isNonVerbal}
        />

        {/* Shot List Manager */}
        <ShotListManager
          sceneId={scene.id}
          refreshKey={shotsRefreshKey}
          selectedProvider={selectedProvider}
          selectedModel={selectedModel}
          isBatchGenerating={isGeneratingPreview}
          batchShotStatuses={batchShotStatuses}
          batchShotErrors={batchShotErrors}
          onShotsUpdated={() => {
            syncSceneShots();
            onSceneUpdated({ silent: true });
          }}
          onPrimaryShotUpdated={(nextUrl, nextProv) => {
            setPreviewUrl(sanitizeSceneKeyframeUrl(nextUrl));
            setPreviewProvider(nextProv);
          }}
        />

        {/* Polya AI Director Advisor (Non-Destructive 7-Layer Optical & Continuity Guidance) */}
        <div className="p-4 rounded-xl bg-panel border border-border space-y-3 font-sans text-xs">
          <div className="flex flex-wrap items-center justify-between gap-2">
            <div className="flex items-center gap-2">
              <Compass className="w-4 h-4 text-amber-500 shrink-0" />
              <h4 className="font-cinzel text-xs font-bold uppercase tracking-wider text-obsidian-primary">
                Polya Director Advisor
              </h4>
            </div>

            <div className="flex flex-wrap items-center gap-1.5 font-mono">
              {sceneShots.length > 0 && (
                <select
                  value={advisorShotId}
                  onChange={(e) => setAdvisorShotId(e.target.value)}
                  className="px-2 py-1 rounded-lg bg-canvas border border-border text-[10px] text-obsidian-primary focus:outline-none focus:border-amber-500"
                  title="Target shot for optical advisory"
                >
                  {sceneShots.map((sh) => (
                    <option key={sh.id} value={sh.id}>
                      Shot #{sh.shot_number} ({sh.camera_code})
                    </option>
                  ))}
                </select>
              )}

              <select
                value={advisorFocus}
                onChange={(e) => setAdvisorFocus(e.target.value as any)}
                className="px-2 py-1 rounded-lg bg-canvas border border-border text-[10px] text-obsidian-primary focus:outline-none focus:border-amber-500"
              >
                <option value="all">All Axes</option>
                <option value="optics">Optics</option>
                <option value="staging">Staging</option>
                <option value="lighting">Lighting</option>
                <option value="continuity">Continuity</option>
              </select>

              <button
                type="button"
                onClick={handleAskDirectorAdvisor}
                disabled={isAdvising}
                className="flex items-center gap-1.5 px-2.5 py-1 rounded-lg bg-canvas hover:bg-elevated border border-amber-500/40 text-amber-400 text-[10px] font-bold transition-colors disabled:opacity-50"
              >
                {isAdvising ? <Loader2 className="w-3 h-3 animate-spin" /> : <Sparkles className="w-3 h-3" />}
                <span>{isAdvising ? "Advising..." : "Ask Director Advisor"}</span>
              </button>
            </div>
          </div>

          {advisorResult && (
            <div className="space-y-2.5 font-mono">
              <div className="flex flex-wrap items-center gap-1.5 text-[10px] text-obsidian-muted">
                <span className="px-1.5 py-0.5 rounded bg-canvas border border-border text-amber-400">
                  {advisorResult.source}
                </span>
                <span className="px-1.5 py-0.5 rounded bg-canvas border border-border">
                  RAG Hits: {advisorResult.director_rag_hits}
                </span>
                {advisorResult.bible_anchors?.matched_character && (
                  <span className="px-1.5 py-0.5 rounded bg-canvas border border-border text-cyan-300">
                    {advisorResult.bible_anchors.matched_character} ({advisorResult.bible_anchors.active_state_code || "#State 01"})
                  </span>
                )}
                {advisorResult.bible_anchors?.matched_environment && (
                  <span className="px-1.5 py-0.5 rounded bg-canvas border border-border text-emerald-300">
                    Env: {advisorResult.bible_anchors.matched_environment}
                  </span>
                )}
              </div>

              {advisorResult.shot_risk_flags?.length > 0 && (
                <div className="p-2 rounded-lg bg-amber-500/10 border border-amber-500/30 space-y-1 text-[10px] text-amber-300">
                  {advisorResult.shot_risk_flags.map((rf, i) => (
                    <div key={i}>
                      <strong>[{rf.code}]</strong> {rf.detail}
                    </div>
                  ))}
                </div>
              )}

              <div className="space-y-2">
                {advisorResult.recommendations.map((rec) => (
                  <div
                    key={rec.recommendation_id}
                    className="p-3 rounded-lg bg-canvas border border-border space-y-2"
                  >
                    <div className="flex items-start justify-between gap-2">
                      <div>
                        <span className="text-[9px] uppercase text-amber-400 font-bold">{rec.axis}</span>
                        <div className="text-xs font-bold text-obsidian-primary font-sans">{rec.title}</div>
                      </div>
                      <button
                        type="button"
                        onClick={() => handleApplyAdvisorOptics(rec)}
                        disabled={applyingRecId === rec.recommendation_id}
                        className="px-2.5 py-1 rounded bg-amber-500 hover:bg-amber-600 text-canvas font-bold text-[10px] flex items-center gap-1 shrink-0 disabled:opacity-50"
                      >
                        {applyingRecId === rec.recommendation_id ? (
                          <Loader2 className="w-3 h-3 animate-spin" />
                        ) : (
                          <Check className="w-3 h-3" />
                        )}
                        <span>Apply Optics</span>
                      </button>
                    </div>

                    <p className="text-[11px] text-obsidian-secondary font-sans leading-relaxed">{rec.rationale}</p>

                    <div className="flex flex-wrap gap-1 text-[9px]">
                      {[
                        rec.camera_code,
                        rec.lens_code,
                        rec.comp_code,
                        rec.light_code,
                        rec.act_code,
                        rec.speed_code,
                        rec.transition_type,
                      ].map((code, idx) => (
                        <span
                          key={`${rec.recommendation_id}-${idx}`}
                          className="px-1.5 py-0.5 rounded bg-panel border border-border text-obsidian-primary"
                        >
                          {code}
                        </span>
                      ))}
                    </div>

                    {rec.continuity_warnings?.length > 0 && (
                      <div className="text-[10px] text-amber-300/90">
                        Note: {rec.continuity_warnings.join(" ")}
                      </div>
                    )}
                  </div>
                ))}
              </div>
            </div>
          )}
        </div>

        {/* Live Multi-Platform Prompt Compiler Drawer */}
        <div className="rounded-xl bg-panel border border-border overflow-hidden">
          <button
            type="button"
            onClick={() => setCompilerAccordionOpen(!compilerAccordionOpen)}
            className="w-full p-3.5 flex items-center justify-between text-left hover:bg-elevated/40 transition-colors"
          >
            <div className="flex items-center gap-2">
              <Cpu className="w-4 h-4 text-amber-500" />
              <h4 className="font-cinzel text-xs font-bold uppercase tracking-wider text-obsidian-primary">
                Live Multi-Platform Prompt Compiler
              </h4>
            </div>
            {compilerAccordionOpen ? (
              <ChevronDown className="w-4 h-4 text-obsidian-muted" />
            ) : (
              <ChevronRight className="w-4 h-4 text-obsidian-muted" />
            )}
          </button>

          {compilerAccordionOpen && (
            <div className="p-4 border-t border-border space-y-3 font-mono text-xs animate-in fade-in duration-150">
              {/* Engine Switcher */}
              <div className="flex items-center justify-between gap-2">
                <div className="flex items-center gap-1.5 overflow-x-auto pb-1 scrollbar-none">
                  {[
                    { id: "9router", label: "9Router AI" },
                    { id: "flux", label: "FLUX.1 Dev" },
                    { id: "sd35", label: "SD 3.5 Large" },
                    { id: "google_flow", label: "Google Flow" },
                    { id: "veo", label: "Google Veo" },
                    { id: "kling", label: "Kling 1.5" },
                    { id: "seedance", label: "Seedance" },
                    { id: "runway", label: "Runway Gen-3" },
                    { id: "sora", label: "OpenAI Sora" },
                    { id: "comfyui", label: "ComfyUI Wan 2.1" },
                  ].map((eng) => (
                    <button
                      key={eng.id}
                      type="button"
                      onClick={() => setCompilerEngine(eng.id as any)}
                      className={cn(
                        "px-2.5 py-1 rounded-md text-[11px] font-semibold transition-all border shrink-0",
                        compilerEngine === eng.id
                          ? "bg-amber-500/20 text-amber-400 border-amber-500/40 shadow-sm"
                          : "bg-canvas text-obsidian-muted hover:text-obsidian-secondary border-border"
                      )}
                    >
                      {eng.label}
                    </button>
                  ))}
                </div>
                <button
                  type="button"
                  onClick={() => setCompileTrigger((n) => n + 1)}
                  disabled={isCompilingPrompt}
                  className="p-1.5 rounded bg-canvas hover:bg-elevated border border-border text-amber-400 shrink-0 disabled:opacity-50"
                  title="Recompile via Dual-RAG /api/v1/transpile"
                >
                  <RefreshCw className={cn("w-3.5 h-3.5", isCompilingPrompt && "animate-spin")} />
                </button>
              </div>

              {/* Compile Mode Toggle: single block vs time-coded segments */}
              <div className="flex flex-wrap items-center gap-2">
                <span className="text-[9px] uppercase font-bold text-obsidian-muted tracking-wide">
                  Compile Mode
                </span>
                <div className="flex items-center p-0.5 bg-canvas rounded-lg border border-border" role="group" aria-label="Compile mode">
                  {(
                    [
                      { id: "single_block", label: "Single Block" },
                      { id: "timecoded", label: "Time-Coded" },
                    ] as Array<{ id: CompileMode; label: string }>
                  ).map((mode) => (
                    <button
                      key={mode.id}
                      type="button"
                      aria-pressed={compileMode === mode.id}
                      onClick={() => {
                        setCompileMode(mode.id);
                        // Drop stale metadata so a mode mismatch warning can
                        // never flash from the previous mode's response.
                        setCompiledMeta(null);
                        setCopiedSegmentIndex(null);
                      }}
                      className={cn(
                        "px-2.5 py-1 rounded-md text-[11px] font-semibold transition-all",
                        compileMode === mode.id
                          ? "bg-amber-500 text-canvas font-bold"
                          : "text-obsidian-muted hover:text-obsidian-primary"
                      )}
                    >
                      {mode.label}
                    </button>
                  ))}
                </div>
                {compileMode === "timecoded" && (
                  <>
                    <span className="text-[9px] uppercase font-bold text-obsidian-muted tracking-wide">
                      Scope
                    </span>
                    <div className="flex items-center p-0.5 bg-canvas rounded-lg border border-border" role="group" aria-label="Compile scope">
                      {(
                        [
                          { id: "scene", label: "Scene Scope" },
                          { id: "shot", label: "Shot Scope" },
                        ] as Array<{ id: CompileScope; label: string }>
                      ).map((scope) => (
                        <button
                          key={scope.id}
                          type="button"
                          aria-pressed={compileScope === scope.id}
                          title={
                            scope.id === "scene"
                              ? `Full scene span 00:00.0-00:${String(durationTarget).padStart(2, "0")}.0`
                              : "Only the advisor/first shot span"
                          }
                          onClick={() => {
                            setCompileScope(scope.id);
                            setCompiledMeta(null);
                            setCopiedSegmentIndex(null);
                          }}
                          className={cn(
                            "px-2.5 py-1 rounded-md text-[11px] font-semibold transition-all",
                            compileScope === scope.id
                              ? "bg-amber-500 text-canvas font-bold"
                              : "text-obsidian-muted hover:text-obsidian-primary"
                          )}
                        >
                          {scope.label}
                        </button>
                      ))}
                    </div>
                  </>
                )}
              </div>

              {compiledMeta && (
                <div className="flex flex-wrap items-center gap-1.5 text-[9px] text-obsidian-muted">
                  {compiledMeta.characterName && (
                    <span className="px-1.5 py-0.5 rounded bg-blue-500/10 border border-blue-500/30 text-blue-300">
                      DNA: {compiledMeta.characterName} ({compiledMeta.stateCode || "#State 01"})
                    </span>
                  )}
                  <span className="px-1.5 py-0.5 rounded bg-canvas border border-border">
                    Dual-RAG 8765:{compiledMeta.dirHits ?? 0} &bull; 8766:{compiledMeta.swHits ?? 0}
                  </span>
                  {compiledMeta.tokens !== undefined && (
                    <span className="px-1.5 py-0.5 rounded bg-canvas border border-border text-emerald-400">
                      {compiledMeta.tokens} tokens
                    </span>
                  )}
                  {compiledMeta.segmentCount !== undefined && compiledMeta.segmentCount > 0 && (
                    <span className="px-1.5 py-0.5 rounded bg-canvas border border-border text-amber-300">
                      {compiledMeta.segmentCount} segments
                    </span>
                  )}
                </div>
              )}

              {flowDryRun ? <div className="text-[10px] text-emerald-300">Flow dry-run · {flowDryRun.aspect_ratio} · anchors: {flowDryRun.anchor_status}</div> : (compilerEngine === "google_flow" || compilerEngine === "flux") && !isCompilingPrompt ? <div className="text-[10px] text-amber-300">Compiler unavailable</div> : null}
              {/* Compiled Prompt Area */}
              <div className="space-y-1.5">
                <div className="flex items-center justify-between text-[11px]">
                  <span className="text-obsidian-muted uppercase flex items-center gap-1.5">
                    <span>Dual-RAG Compiled Prompt:</span>
                    {isCompilingPrompt && <Loader2 className="w-3 h-3 animate-spin text-amber-400" />}
                  </span>
                  <div className="flex items-center gap-3 shrink-0">
                  <button
                    type="button"
                    onClick={handleCopyPrompt}
                    disabled={isDownloadingCopy || isCopyingAll}
                    title={(() => {
                      const dlRes = resolveSceneAllDownloadTargets({
                        sceneNumber: scene.scene_number,
                        scenePreviewUrl: previewUrl,
                        shots: sceneShots,
                      });
                      return dlRes.targets.length > 0
                        ? `Copy Dual-RAG compiled prompt & auto-download ${dlRes.targets.length} shot image(s)`
                        : "Copy Dual-RAG compiled prompt";
                    })()}
                    className="flex items-center gap-1 text-amber-400 hover:text-amber-300 disabled:opacity-70"
                  >
                    {isDownloadingCopy ? (
                      <>
                        <Loader2 className="w-3 h-3 animate-spin" />
                        <span>Downloading...</span>
                      </>
                    ) : copiedPrompt ? (
                      <>
                        <Check className="w-3 h-3 text-emerald-400" />
                        <span className="text-emerald-400 font-bold">Copied!</span>
                      </>
                    ) : (
                      <>
                        <Copy className="w-3 h-3" />
                        <span>1-Click Copy</span>
                      </>
                    )}
                  </button>
                  <button
                    type="button"
                    onClick={handleCopyAllPrompt}
                    disabled={isCopyingAll || isDownloadingCopy}
                    title="Copy Single Block + Time-Coded Scene & Shot Scope prompts and download all scene/shot images"
                    className="flex items-center gap-1 text-amber-400 hover:text-amber-300 disabled:opacity-70"
                  >
                    {isCopyingAll ? (
                      <>
                        <Loader2 className="w-3 h-3 animate-spin" />
                        <span>Copying...</span>
                      </>
                    ) : copiedAllPrompt ? (
                      <>
                        <Check className="w-3 h-3 text-emerald-400" />
                        <span className="text-emerald-400 font-bold">Copied All!</span>
                      </>
                    ) : (
                      <>
                        <Copy className="w-3 h-3" />
                        <span>Copy All</span>
                      </>
                    )}
                  </button>
                  </div>
                </div>
                {copyFeedback && (
                  <div
                    role="status"
                    className="px-2.5 py-1.5 rounded-lg bg-emerald-500/15 border border-emerald-500/40 text-emerald-300 text-[11px] flex items-center gap-1.5 animate-in fade-in duration-150"
                  >
                    <Check className="w-3.5 h-3.5 text-emerald-400 shrink-0" />
                    <span>{copyFeedback}</span>
                  </div>
                )}
                {copyAllFeedback && (
                  <div
                    role="status"
                    className="px-2.5 py-1.5 rounded-lg bg-emerald-500/15 border border-emerald-500/40 text-emerald-300 text-[11px] flex items-center gap-1.5 animate-in fade-in duration-150"
                  >
                    <Check className="w-3.5 h-3.5 text-emerald-400 shrink-0" />
                    <span>{copyAllFeedback}</span>
                  </div>
                )}
                {compileMode === "timecoded" &&
                  !isCompilingPrompt &&
                  compiledMeta &&
                  compiledMeta.compileMode !== "timecoded" && (
                    <div
                      role="alert"
                      className="px-2.5 py-1.5 rounded-lg bg-amber-500/15 border border-amber-500/40 text-amber-300 text-[11px] flex items-start gap-1.5"
                    >
                      <AlertTriangle className="w-3.5 h-3.5 shrink-0 mt-0.5" />
                      <span>
                        Time-coded mode was requested, but the backend returned{" "}
                        {compiledMeta.compileMode
                          ? `"${compiledMeta.compileMode}" mode`
                          : "no compile_mode metadata"}
                        . The prompt below is single-block — restart or update the backend
                        service (port 8090) and compile again.
                      </span>
                    </div>
                  )}
                {compileMode === "timecoded" &&
                  !isCompilingPrompt &&
                  compiledMeta?.compileMode === "timecoded" &&
                  !compiledMeta.timeSegments?.length && (
                    <div
                      role="alert"
                      className="px-2.5 py-1.5 rounded-lg bg-amber-500/15 border border-amber-500/40 text-amber-300 text-[11px] flex items-start gap-1.5"
                    >
                      <AlertTriangle className="w-3.5 h-3.5 shrink-0 mt-0.5" />
                      <span>
                        Backend returned time-coded mode without segment metadata. Showing the
                        single-block prompt instead — check that this scene has shots with
                        durations, then compile again.
                      </span>
                    </div>
                  )}
                {compileMode === "timecoded" &&
                compiledMeta?.timeSegments &&
                compiledMeta.timeSegments.length > 0 ? (
                  <div className="space-y-1.5 max-h-52 overflow-y-auto pr-0.5">
                    {compiledMeta.timeSegments.map((seg, segIdx) => (
                      <div
                        key={`${seg.start_sec}-${seg.end_sec}-${segIdx}`}
                        className="flex items-start gap-2 p-2 rounded-lg bg-canvas border border-border text-[11px] leading-relaxed"
                      >
                        <span className="px-1.5 py-0.5 rounded bg-amber-500/15 border border-amber-500/30 text-amber-300 font-mono text-[10px] font-bold tabular-nums shrink-0 leading-none mt-0.5">
                          {formatSegmentRange(seg)}
                        </span>
                        <span className="flex-1 min-w-0 text-obsidian-primary">
                          <span className="break-words">{seg.action || "(no action)"}</span>
                          {(seg.camera_motion ||
                            seg.framing ||
                            seg.atmosphere ||
                            seg.speed_code ||
                            seg.sfx ||
                            seg.ambience ||
                            seg.foley ||
                            seg.dialogue) && (
                            <span className="block text-[10px] text-obsidian-muted mt-0.5">
                              {[
                                seg.camera_motion ? `motion: ${seg.camera_motion}` : null,
                                seg.framing ? `framing: ${seg.framing}` : null,
                                seg.atmosphere ? `atmos: ${seg.atmosphere}` : null,
                                seg.speed_code ? `speed: ${seg.speed_code}` : null,
                                seg.ambience ? `ambience: ${seg.ambience}` : null,
                                seg.foley ? `foley: ${seg.foley}` : null,
                                seg.sfx ? `SFX: ${seg.sfx}` : null,
                                seg.dialogue ? `dialogue: ${seg.dialogue}` : null,
                              ]
                                .filter(Boolean)
                                .join(" · ")}
                            </span>
                          )}
                        </span>
                        <button
                          type="button"
                          onClick={() => handleCopySegment(seg, segIdx)}
                          className="p-1 rounded bg-panel border border-border text-obsidian-muted hover:text-amber-400 shrink-0"
                          title="Copy this segment"
                          aria-label={`Copy segment ${formatSegmentRange(seg)}`}
                        >
                          {copiedSegmentIndex === segIdx ? (
                            <Check className="w-3 h-3 text-emerald-400" />
                          ) : (
                            <Copy className="w-3 h-3" />
                          )}
                        </button>
                      </div>
                    ))}
                  </div>
                ) : (
                  <div className="p-3 rounded-lg bg-canvas border border-border text-[11px] text-obsidian-primary leading-relaxed selection:bg-amber-500/30 max-h-36 overflow-y-auto">
                    {getEngineCompiledPrompt()}
                  </div>
                )}
              </div>

              <div className="pt-3 border-t border-border space-y-2.5">
                <div className="flex items-center justify-between gap-2">
                  <div className="flex items-center gap-2">
                    <span className="text-[11px] font-bold uppercase tracking-wider text-obsidian-primary">
                      Manual Flow Package
                    </span>
                    {isLoadingManualFlow && <Loader2 className="w-3 h-3 animate-spin text-amber-400" />}
                  </div>
                  <button
                    type="button"
                    onClick={handleCopyAndDownloadManualFlow}
                    disabled={!manualFlowPkg || isDownloadingManualBundle}
                    className="flex items-center gap-1.5 px-2.5 py-1 rounded bg-amber-500/15 border border-amber-500/40 text-amber-300 hover:bg-amber-500/25 text-[11px] font-medium disabled:opacity-50"
                  >
                    {isDownloadingManualBundle ? (
                      <Loader2 className="w-3 h-3 animate-spin" />
                    ) : (
                      <Download className="w-3 h-3" />
                    )}
                    <span>Copy Visual Prompt + Download Bundle (.zip)</span>
                  </button>
                </div>

                {manualBundleFeedback && (
                  <div
                    role="status"
                    className="px-2.5 py-1.5 rounded bg-emerald-500/10 border border-emerald-500/30 text-emerald-300 text-[11px]"
                  >
                    {manualBundleFeedback}
                  </div>
                )}

                {manualFlowPkg && (
                  <>
                    <div className="space-y-1.5">
                      <div className="text-[10px] uppercase tracking-wider text-obsidian-muted">
                        Scene Cast &amp; Reference Readiness ({manualFlowPkg.detected_entities.length})
                      </div>
                      <div className="grid grid-cols-1 sm:grid-cols-2 gap-1.5">
                        {manualFlowPkg.detected_entities.map((ent, idx) => {
                          const availableRefs = ent.ref_assets.filter((r) => !r.missing && r.url);
                          return (
                            <div
                              key={`${ent.name}-${idx}`}
                              className="p-2 rounded bg-canvas border border-border flex items-start justify-between gap-2 text-[11px]"
                            >
                              <div className="min-w-0 space-y-0.5">
                                <div className="flex items-center gap-1.5 flex-wrap">
                                  <span className="font-semibold text-obsidian-primary truncate">
                                    {ent.name}
                                  </span>
                                  {ent.state_code && (
                                    <span className="px-1 py-0.5 rounded bg-panel border border-border text-[9px] font-mono text-obsidian-muted">
                                      {ent.state_code}
                                    </span>
                                  )}
                                </div>
                                {ent.missing_assets.length > 0 ? (
                                  <div className="text-[10px] text-amber-300 flex items-center gap-1">
                                    <AlertTriangle className="w-3 h-3 shrink-0" />
                                    <span>
                                      {ent.missing_assets.includes("character_sheet")
                                        ? "Missing character sheet"
                                        : `Missing: ${ent.missing_assets.join(", ")}`}
                                    </span>
                                  </div>
                                ) : (
                                  <div className="text-[10px] text-emerald-400">
                                    {availableRefs.length} reference file(s) ready
                                  </div>
                                )}
                              </div>
                              {availableRefs[0]?.url && (
                                <img
                                  src={availableRefs[0].url}
                                  alt={ent.name}
                                  className="w-9 h-9 rounded object-cover border border-border shrink-0"
                                />
                              )}
                            </div>
                          );
                        })}
                      </div>
                    </div>

                    <div className="flex items-center flex-wrap gap-1.5 text-[10px]">
                      <span className="px-1.5 py-0.5 rounded bg-canvas border border-border text-obsidian-muted">
                        Total: {manualFlowPkg.duration_audit.total_seconds}s
                      </span>
                      <span className="px-1.5 py-0.5 rounded bg-canvas border border-border text-obsidian-muted">
                        Intra-shot beats: {manualFlowPkg.duration_audit.intra_shot_beats.length}
                      </span>
                      {manualFlowPkg.duration_audit.short_shots.length > 0 ? (
                        <span className="px-1.5 py-0.5 rounded bg-amber-500/15 border border-amber-500/40 text-amber-300">
                          {manualFlowPkg.duration_audit.short_shots.length} shot(s) &lt; {manualFlowPkg.duration_audit.min_clip_seconds}s
                        </span>
                      ) : (
                        <span className="px-1.5 py-0.5 rounded bg-emerald-500/10 border border-emerald-500/30 text-emerald-300">
                          All shots &ge; {manualFlowPkg.duration_audit.min_clip_seconds}s
                        </span>
                      )}
                    </div>

                    {manualFlowPkg.duration_audit.trim_notes.length > 0 && (
                      <div className="p-2 rounded bg-amber-500/10 border border-amber-500/30 text-[10px] text-amber-200 space-y-0.5">
                        {manualFlowPkg.duration_audit.trim_notes.map((note, idx) => (
                          <div key={idx}>{note}</div>
                        ))}
                      </div>
                    )}

                    <div className="space-y-1.5">
                      <div className="flex items-center gap-1 border-b border-border pb-1">
                        <button
                          type="button"
                          onClick={() => setManualFlowTab("visual")}
                          className={cn(
                            "px-2 py-1 rounded text-[11px] font-medium",
                            manualFlowTab === "visual"
                              ? "bg-amber-500/15 text-amber-300 border border-amber-500/40"
                              : "text-obsidian-muted hover:text-obsidian-primary"
                          )}
                        >
                          Clean Visual Prompt
                        </button>
                        <button
                          type="button"
                          onClick={() => setManualFlowTab("audio")}
                          className={cn(
                            "px-2 py-1 rounded text-[11px] font-medium",
                            manualFlowTab === "audio"
                              ? "bg-amber-500/15 text-amber-300 border border-amber-500/40"
                              : "text-obsidian-muted hover:text-obsidian-primary"
                          )}
                        >
                          Audio &amp; Edit Cue Sheet
                        </button>
                      </div>
                      <div className="p-2.5 rounded bg-canvas border border-border text-[11px] text-obsidian-primary leading-relaxed max-h-36 overflow-y-auto whitespace-pre-wrap">
                        {manualFlowTab === "visual"
                          ? manualFlowPkg.visual_prompt
                          : manualFlowPkg.audio_cue_sheet.formatted_text || "(no audio cues)"}
                      </div>
                    </div>
                  </>
                )}
              </div>
            </div>
          )}
        </div>

        {/* Free Generate Video Portals (Global across all scenes in the project) */}
        {scene.project_id && <FreeGenerateVideoPortals projectId={scene.project_id} />}

        {/* Automated QC Scorecard */}
        <QcScorecard sceneId={scene.id} keyframeUrl={previewUrl} />
      </div>
    </div>
  );
}
