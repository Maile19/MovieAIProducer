"use client";

import React, { useCallback, useEffect, useMemo, useRef, useState } from "react";
import {
  AlertTriangle,
  ArrowDown,
  ArrowRight,
  ArrowUp,
  Bot,
  CheckCircle2,
  ChevronRight,
  Clock,
  Cpu,
  Eye,
  Film,
  Image as ImageIcon,
  Layers,
  Lock,
  Pause,
  Play,
  Plus,
  RefreshCw,
  ShieldCheck,
  Sliders,
  Sparkles,
  Trash2,
  VolumeX,
  X,
} from "lucide-react";
import { cn } from "@/lib/utils";
import { api } from "@/lib/api";
import { parseActiveGenerationRunId } from "@/lib/generationRun";
import { DEFAULT_STYLES } from "@/lib/studio-constants";
import {
  loadLlmConfig,
  toRequestPayload,
  type LlmConfig,
} from "@/lib/llmConfig";
import LlmConfigCard from "@/components/scenes/LlmConfigCard";
import StorylineImportPanel from "@/components/scenes/StorylineImportPanel";
import LiveGenerationLog from "@/components/scenes/LiveGenerationLog";
import ObsidianDropdown from "@/components/ui/ObsidianDropdown";
import ScaleFeasibilityCard from "@/components/scenes/ScaleFeasibilityCard";
import {
  evaluateScaleFeasibility,
  resolveScaleMismatch,
  resolveSyncedSelectedScenes,
} from "@/lib/storyboardScale";

export type DurationMode = "dynamic";
export type StructureType = "3_act" | "4_act" | "youtube_viral" | "5_act";
export type ColdOpenMode =
  | "in_media_res_30s"
  | "thesis_object_prologue"
  | "pastoral_menace_hook"
  | "slapstick_teaser_30s"
  | "sensory_ma_anchor"
  | "extended_spectacle_180s";

export interface RetentionBlockItem {
  block_id: string;
  order_index: number;
  act_number: number;
  scene_anchor: number;
  scene_span?: [number, number] | null;
  mechanic: string;
  hook_type: string;
  enabled: boolean;
  locked?: boolean;
}

export interface CustomReferenceHookItem {
  scene_number: number;
  scene_preview_bg: string;
  shot_backgrounds: {
    "1"?: string;
    "2"?: string;
    "3"?: string;
  };
  director_note: string;
}

export interface BlueprintPresetItem {
  preset_id: string;
  slug: string;
  name: string;
  category: string;
  tagline: string;
  description: string;
  target_archetype: string;
  avoid_when: string;
  emotional_arc_thesis: string;
  kb_grounding: string[];
  aspect_ratio: string;
  contract: Record<string, any>;
}

interface BlueprintModalProps {
  isOpen: boolean;
  onClose: () => void;
  projectId: string;
  onRefreshScenes: () => Promise<void>;
  existingScenesCount: number;
  presetDefaults?: Record<string, any>;
  projectStyleCode?: string;
  /** Storyboard scale confirmed BEFORE opening Blueprint Config (50|100|200|300|400|450). Wins over stale contract totals. */
  initialTotalScenes?: number;
  storyboardScale?: number;
  /** Page-owned scale setter (persisted per project); Step-2 picks write back here. */
  onStoryboardScaleChange?: (count: number) => void;
}

interface RagTelemetryEntry {
  service?: string;
  endpoint?: string;
  status?: string;
  hits?: number;
  error?: string | null;
  latency_ms?: number;
  act_number?: number;
}

interface StageProgress {
  phase: string;
  treatmentGenerated: boolean;
  logline?: string;
  theme?: string;
  totalActs: number;
  actStatuses: Record<number, "pending" | "writing" | "saved" | "error">;
  actFallbacks: Record<number, boolean>;
  actDetails: Record<
    number,
    {
      scenes: number;
      shots: number;
      summary: string;
      repairedScenes?: number[];
      softWarnings?: string[];
      contextWarning?: string | null;
    }
  >;
  errorMsg?: string;
}

const SCENE_OPTIONS = [
  { count: 50, label: "50 Scenes", tier: "Flagship", minutes: "~7 min" },
  { count: 100, label: "100 Scenes", tier: "Featurette / Pilot", minutes: "~13 min" },
  { count: 200, label: "200 Scenes", tier: "Mid-Length Feature", minutes: "~27 min" },
  { count: 300, label: "300 Scenes", tier: "Standard Feature", minutes: "~40 min" },
  { count: 400, label: "400 Scenes", tier: "Epic Feature Film", minutes: "~53 min" },
  { count: 450, label: "450 Scenes", tier: "Grand Epic Cut", minutes: "~60 min" },
];

const DURATION_OPTIONS: Array<{
  id: DurationMode;
  label: string;
  badge: string;
  description: string;
  avgSeconds: number;
  disabled?: boolean;
}> = [
  {
    id: "dynamic",
    label: "Dynamic (Screenwriter v6.1)",
    badge: "Dynamic <10s",
    description:
      "Per-scene durations derive from the Screenwriter v6.1 Blue Screen output (e.g. 7s, 8s, 9s), always strictly under 10 seconds. Flat 5s/10s/15s presets are removed.",
    avgSeconds: 8.0,
  },
];

const COLD_OPEN_MODE_OPTIONS: Array<{
  value: ColdOpenMode;
  title: string;
  description: string;
  badge?: string;
}> = [
  {
    value: "in_media_res_30s",
    title: "30s In-Media-Res Kinetic Teaser",
    badge: "30s / Sc 01–03",
    description: "Immediate kinetic hook withholding core plot exposition.",
  },
  {
    value: "extended_spectacle_180s",
    title: "Extended 150s–180s Visual Spectacle",
    badge: "180s / Sc 01–12",
    description:
      "Pure visual spectacle & world awe (2.5–3 min). Strictly forbids premature core dramatic climax inside Cold Open.",
  },
  {
    value: "thesis_object_prologue",
    title: "Thesis Object Prologue",
    badge: "30s–45s",
    description: "Tactile forensic or symbolic framing before the protagonist's pressure test.",
  },
  {
    value: "pastoral_menace_hook",
    title: "Pastoral-to-Menace Resonance",
    badge: "35s–45s",
    description: "Serene world symmetry fractured by subtle portent or omen.",
  },
  {
    value: "slapstick_teaser_30s",
    title: "Non-Verbal Physical Gag Teaser",
    badge: "30s / Silent",
    description: "Purely visual geometric comic escalation with zero spoken dialogue.",
  },
  {
    value: "sensory_ma_anchor",
    title: "Sensory Ma Contemplative Anchor",
    badge: "40s–45s",
    description: "Tactile natural rhythm establishing environmental texture before motion.",
  },
];

const TRANSITION_OPTIONS = ["J_CUT", "L_CUT", "MATCH_CUT", "HARD_CUT"] as const;

function computeActWindows(totalScenes: number, ratios: number[]) {
  const safeTotal = Math.max(ratios.length, Math.round(totalScenes || 50));
  const sum = ratios.reduce((acc, r) => acc + r, 0) || 1;
  const norm = ratios.map((r) => r / sum);
  let cum = 0;
  let prevEnd = 0;
  return norm.map((r, idx) => {
    cum += r;
    let end: number;
    if (idx === norm.length - 1) {
      end = safeTotal;
    } else {
      end = Math.max(prevEnd + 1, Math.round(safeTotal * cum));
      const remaining = norm.length - 1 - idx;
      if (end > safeTotal - remaining) {
        end = safeTotal - remaining;
      }
    }
    const start = prevEnd + 1;
    prevEnd = end;
    return { actNumber: idx + 1, start, end, count: end - start + 1 };
  });
}

export default function BlueprintModal({
  isOpen,
  onClose,
  projectId,
  onRefreshScenes,
  existingScenesCount,
  presetDefaults,
  projectStyleCode,
  initialTotalScenes,
  storyboardScale,
  onStoryboardScaleChange,
}: BlueprintModalProps) {
  const [wizardStep, setWizardStep] = useState<1 | 2 | 3>(1);

  // Master Preset Catalog & Selected Contract
  const [presets, setPresets] = useState<BlueprintPresetItem[]>([]);
  const [isLoadingPresets, setIsLoadingPresets] = useState<boolean>(false);
  const [presetsError, setPresetsError] = useState<string | null>(null);
  const [selectedPresetId, setSelectedPresetId] = useState<string>("kinetic_retention_propulsion");

  // Core Configuration State
  const [selectedScenes, setSelectedScenes] = useState<number>(
    storyboardScale ??
      initialTotalScenes ??
      presetDefaults?.total_scenes ??
      presetDefaults?.screenwriter_config?.total_scenes ??
      50
  );
  // Dynamic-only: legacy flat presets (flat_5s/flat_10s/flat_15s) normalize to dynamic.
  const [selectedMode, setSelectedMode] = useState<DurationMode>("dynamic");
  const [autoSplitShots, setAutoSplitShots] = useState<boolean>(true);
  const [clearExisting, setClearExisting] = useState<boolean>(false);
  const [premise, setPremise] = useState<string>("");
  // Scale & Duration Feasibility acknowledgement (explicit opt-in only;
  // required when the preflight gate reports HIGH/CRITICAL padding risk
  // or 400+ saga scale without an arc manifest).
  const [acknowledgeScaleStretch, setAcknowledgeScaleStretch] =
    useState<boolean>(false);

  // Modular Overrides (Refinements #1, #2, #5)
  const [targetStyleOverride, setTargetStyleOverride] = useState<string>(
    projectStyleCode || ""
  );
  const [toneShift, setToneShift] = useState<number>(0);
  const [subtextDelta, setSubtextDelta] = useState<number>(0);
  const [wpsMinOverride, setWpsMinOverride] = useState<string>("");
  const [wpsMaxOverride, setWpsMaxOverride] = useState<string>("");

  const [coldOpenEnabled, setColdOpenEnabled] = useState<boolean>(true);
  const [coldOpenMode, setColdOpenMode] = useState<ColdOpenMode>("in_media_res_30s");
  const [coldOpenStart, setColdOpenStart] = useState<number>(1);
  const [coldOpenEnd, setColdOpenEnd] = useState<number>(3);

  const [retentionBlocks, setRetentionBlocks] = useState<RetentionBlockItem[]>([]);
  const [primaryTransition, setPrimaryTransition] = useState<string>("J_CUT");
  const [secondaryTransition, setSecondaryTransition] = useState<string>("L_CUT");
  const [jCutOffsetSec, setJCutOffsetSec] = useState<number>(-1.2);
  const [lCutOffsetSec, setLCutOffsetSec] = useState<number>(1.5);
  const [dialogueCarryOver, setDialogueCarryOver] = useState<boolean>(true);
  const [customMotifProp, setCustomMotifProp] = useState<string>("");

  const [customReferenceHooks, setCustomReferenceHooks] = useState<
    CustomReferenceHookItem[]
  >([]);

  // Phase A 3-Pitch Explorer
  const [treatmentVariants, setTreatmentVariants] = useState<any[]>([]);
  const [selectedVariantIdx, setSelectedVariantIdx] = useState<number>(0);
  const [isLoadingVariants, setIsLoadingVariants] = useState<boolean>(false);
  const [variantsError, setVariantsError] = useState<string | null>(null);

  // Per-request LLM overrides (empty fields = backend .env defaults)
  const [llmConfig, setLlmConfig] = useState<LlmConfig>(() =>
    toRequestPayload(null)
  );
  const [rosterNames, setRosterNames] = useState<string[]>([]);

  // Incremental batch controller (generate-range, max 15 scenes per call)
  const [batchSize, setBatchSize] = useState<5 | 10 | 15>(10);
  const [batchProgress, setBatchProgress] = useState<{
    nextStart: number;
    totalScenes: number;
    batchSize: number;
    running: boolean;
    paused: boolean;
    cancelled: boolean;
    doneCount: number;
  }>({
    nextStart: 1,
    totalScenes: selectedScenes,
    batchSize: 10,
    running: false,
    paused: false,
    cancelled: false,
    doneCount: 0,
  });
  const [batchError, setBatchError] = useState<string | null>(null);
  const [allowStyleGenreMismatch, setAllowStyleGenreMismatch] = useState(false);
  const [batchLabel, setBatchLabel] = useState<string | null>(null);
  const batchNextStartRef = useRef<number>(1);
  const batchPausedRef = useRef<boolean>(false);
  const batchCancelledRef = useRef<boolean>(false);
  const batchAbortRef = useRef<AbortController | null>(null);
  const [singleBatchRunning, setSingleBatchRunning] = useState<boolean>(false);
  const singleBatchRunningRef = useRef<boolean>(false);
  const batchRunningRef = useRef<boolean>(false);
  const generationRunRef = useRef<string | null>(null);
  const currentRunId = (): string => {
    if (!generationRunRef.current) {
      generationRunRef.current =
        typeof crypto !== "undefined" && "randomUUID" in crypto
          ? crypto.randomUUID()
          : `run-${Date.now()}-${Math.random().toString(36).slice(2)}`;
    }
    return generationRunRef.current;
  };
  const releaseCurrentRun = async () => {
    const runId = generationRunRef.current;
    if (!runId) return;
    generationRunRef.current = null;
    try {
      await api.blueprint.releaseGenerationRun(projectId, runId);
    } catch {
      // Best-effort: backend claim also expires after its TTL.
    }
  };
  const treatmentLockedRef = useRef<boolean>(false);
  // Terminal status observed via LiveGenerationLog polling (backend may
  // finish while the long POST response is lost at a proxy hop).
  const backendTerminalRef = useRef<string | null>(null);
  const currentBatchRangeRef = useRef<{ start: number; end: number } | null>(null);

  const resetBatchProgress = (startScene: number, total?: number) => {
    batchNextStartRef.current = startScene;
    batchPausedRef.current = false;
    batchCancelledRef.current = false;
    batchAbortRef.current?.abort();
    batchAbortRef.current = null;
    singleBatchRunningRef.current = false;
    setSingleBatchRunning(false);
    batchRunningRef.current = false;
    treatmentLockedRef.current = false;
    setBatchProgress({
      nextStart: startScene,
      totalScenes: total ?? selectedScenes,
      batchSize,
      running: false,
      paused: false,
      cancelled: false,
      doneCount: 0,
    });
    setBatchError(null);
    setBatchLabel(null);
  };

  // Step 3 Live Dual-Agent Execution + RAG Provenance Telemetry
  const [isGenerating, setIsGenerating] = useState<boolean>(false);
  const [stageProgress, setStageProgress] = useState<StageProgress | null>(null);
  const [ragTelemetry, setRagTelemetry] = useState<RagTelemetryEntry[]>([]);
  const [activeContractSnapshot, setActiveContractSnapshot] = useState<Record<string, any> | null>(
    null
  );

  // Sync preset selection helpers
  const activePreset = useMemo(
    () => presets.find((p) => p.preset_id === selectedPresetId) || presets[0] || null,
    [presets, selectedPresetId]
  );

  const applyContractDefaultsToEditor = (
    contract: Record<string, any>,
    fallbackStyle?: string
  ) => {
    if (!contract) return;
    const sw = contract.screenwriter_config || {};
    const co = sw.cold_open || {};
    const dc = sw.dialogue_calibration || {};
    const tr = contract.transition_rules || {};
    const dm = contract.director_matrix_defaults || {};
    const ov = contract.user_overrides || {};

    setColdOpenEnabled(
      typeof ov.cold_open_enabled === "boolean"
        ? ov.cold_open_enabled
        : typeof co.enabled === "boolean"
        ? co.enabled
        : true
    );
    const nextColdMode = (ov.cold_open_mode || co.mode || "in_media_res_30s") as ColdOpenMode;
    setColdOpenMode(nextColdMode);
    const range = ov.cold_open_scene_range || co.scene_range || [1, 3];
    setColdOpenStart(Number(range[0] || 1));
    setColdOpenEnd(Number(range[1] || (nextColdMode === "extended_spectacle_180s" ? 12 : 3)));

    const _maxAct = contract.screenwriter_config?.freytag_act_distribution?.length || 4;
    const rawBlocks: RetentionBlockItem[] = Array.isArray(contract.retention_blocks)
      ? contract.retention_blocks.map((b: any, i: number) => ({
          block_id: String(b.block_id || `blk_${i + 1}`),
          order_index: typeof b.order_index === "number" ? b.order_index : i,
          act_number: Math.min(Math.max(1, Number(b.act_number || 1)), _maxAct),
          scene_anchor: Number(b.scene_anchor || 1),
          scene_span: Array.isArray(b.scene_span) ? [b.scene_span[0], b.scene_span[1]] : null,
          mechanic: String(b.mechanic || ""),
          hook_type: String(b.hook_type || "zeigarnik_loop"),
          enabled: typeof b.enabled === "boolean" ? b.enabled : true,
          locked: Boolean(b.locked),
        }))
      : [];
    rawBlocks.sort((a, b) => a.order_index - b.order_index);
    setRetentionBlocks(rawBlocks);

    setPrimaryTransition(String(tr.primary_transition || "J_CUT"));
    setSecondaryTransition(String(tr.secondary_transition || "L_CUT"));
    setJCutOffsetSec(typeof tr.j_cut_offset_sec === "number" ? tr.j_cut_offset_sec : -1.2);
    setLCutOffsetSec(typeof tr.l_cut_offset_sec === "number" ? tr.l_cut_offset_sec : 1.5);
    setDialogueCarryOver(
      typeof tr.dialogue_carry_over === "boolean" ? tr.dialogue_carry_over : true
    );

    // Fallback: prefer active contract, otherwise first style
    const activeContractFallback = activeContractSnapshot?.director_matrix_defaults?.default_style_code ||
                                    (presets.length > 0 ? presets[0].contract?.director_matrix_defaults?.default_style_code : "") ||
                                    DEFAULT_STYLES[0].code;

    setTargetStyleOverride(
      ov.target_style_code || dm.default_style_code || activeContractFallback || fallbackStyle || projectStyleCode || ""
    );
    if (dc.spoken_dialogue_allowed === false) {
      setWpsMinOverride("0");
      setWpsMaxOverride("0");
    } else {
      setWpsMinOverride(
        ov.wps_min_override !== undefined && ov.wps_min_override !== null
          ? String(ov.wps_min_override)
          : String(dc.wps_min ?? "")
      );
      setWpsMaxOverride(
        ov.wps_max_override !== undefined && ov.wps_max_override !== null
          ? String(ov.wps_max_override)
          : String(dc.wps_max ?? "")
      );
    }
    if (typeof ov.tone_shift === "number") setToneShift(ov.tone_shift);
    if (typeof ov.subtext_density_delta === "number") setSubtextDelta(ov.subtext_density_delta);
    if (typeof ov.custom_motif_prop === "string") setCustomMotifProp(ov.custom_motif_prop);
    if (Array.isArray(ov.custom_reference_hooks)) {
      setCustomReferenceHooks(
        ov.custom_reference_hooks.map((h: any) => ({
          scene_number: Number(h.scene_number || 1),
          scene_preview_bg: String(h.scene_preview_bg || h.background_url_or_env_code || ""),
          shot_backgrounds: h.shot_backgrounds || {},
          director_note: String(h.director_note || ""),
        }))
      );
    }
  };

  useEffect(() => {
    if (!isOpen || !projectId) return;
    setWizardStep(1);
    setClearExisting(false);
    setLlmConfig(toRequestPayload(loadLlmConfig()));
    // clearExisting defaults to false so existing scenes are never wiped
    // silently; batches start past the current scenes. Checking
    // "Replace existing" moves the start back to 1.
    resetBatchProgress(existingScenesCount + 1);
    // Sync from the backend's authoritative generation status/log so a
    // reopened/refreshed modal never shows a fake stuck spinner: adopt a
    // still-running generation, or land on the monitor step with the
    // finished run's log already loaded.
    api.blueprint
      .getGenerationStatus(projectId)
      .then((res) => {
        const data = res?.data;
        if (!data) return;
        const hasLog = (data.log?.entries?.length || 0) > 0;
        if (data.running) {
          setIsGenerating(true);
          setBatchProgress((prev) => ({ ...prev, running: true }));
          setWizardStep(3);
        } else if (
          hasLog &&
          (data.status === "completed" ||
            data.status === "failed" ||
            data.status === "timeout" ||
            data.status === "cancelled")
        ) {
          setWizardStep(3);
        }
      })
      .catch(() => {
        // Best-effort sync; local state remains the fallback.
      });
    setIsLoadingPresets(true);
    setPresetsError(null);

    api.bible
      .listCharacters(projectId)
      .then((res) => {
        setRosterNames(
          (res?.data || [])
            .map((c) => c?.name)
            .filter((n): n is string => Boolean(n && String(n).trim()))
        );
      })
      .catch(() => setRosterNames([]));

    api.blueprint
      .getPresets(projectId)
      .then((res) => {
        const list = res?.data?.presets || [];
        setPresets(list);
        const active = res?.data?.active_contract;
        const projStyle = res?.data?.project_style_code || projectStyleCode || "";
        if (active && active.preset_id) {
          setSelectedPresetId(active.preset_id);
          applyContractDefaultsToEditor(active, projStyle);
          setActiveContractSnapshot(active);
          if (
            active.screenwriter_config?.total_scenes &&
            storyboardScale == null &&
            initialTotalScenes == null
          ) {
            setSelectedScenes(Number(active.screenwriter_config.total_scenes));
          }
          if (active.user_overrides?.premise) {
            setPremise(String(active.user_overrides.premise));
          }
        } else if (list.length > 0) {
          setSelectedPresetId(list[0].preset_id);
          applyContractDefaultsToEditor(list[0].contract, projStyle);
        }
      })
      .catch((err: any) => {
        setPresetsError(err?.message || "Failed to load Master Blueprint Presets.");
      })
      .finally(() => setIsLoadingPresets(false));
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [isOpen, projectId]);

  // Sync the page-confirmed scale into selectedScenes on open. The
  // useState initializer only runs at first mount, so without this the
  // modal stays stuck at the mount-time scale (usually 50) even when
  // the user picked e.g. 450 on the scenes page. Never overwrites an
  // active generation run; on an actual change, drop stale treatment
  // lock/variants/progress exactly like the Step-2 scale picker does.
  useEffect(() => {
    if (!isOpen) return;
    if (isGenerating || batchRunningRef.current || singleBatchRunningRef.current) return;
    const target = resolveSyncedSelectedScenes({
      storyboardScale,
      initialTotalScenes,
      currentSelectedScenes: selectedScenes,
      isGenerating,
    });
    if (target == null) return;
    setSelectedScenes(target);
    treatmentLockedRef.current = false;
    setTreatmentVariants([]);
    setSelectedVariantIdx(0);
    setStageProgress(null);
    resetBatchProgress(clearExisting ? 1 : existingScenesCount + 1, target);
    // selectedScenes/clearExisting intentionally read as current values
    // without retriggering: reacting to them here would fight Step-2 picks.
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [isOpen, storyboardScale, initialTotalScenes]);

  const handleSelectPreset = (preset: BlueprintPresetItem) => {
    setSelectedPresetId(preset.preset_id);
    setToneShift(0);
    setSubtextDelta(0);
    applyContractDefaultsToEditor(preset.contract, projectStyleCode);
  };

  const handleColdOpenModeChange = (mode: ColdOpenMode) => {
    setColdOpenMode(mode);
    if (mode === "extended_spectacle_180s") {
      setColdOpenStart(1);
      setColdOpenEnd(Math.min(selectedScenes, Math.max(10, Math.round(selectedScenes * 0.2))));
    } else {
      setColdOpenStart(1);
      setColdOpenEnd(3);
    }
  };

  const moveRetentionBlock = (idx: number, direction: -1 | 1) => {
    const targetIdx = idx + direction;
    if (targetIdx < 0 || targetIdx >= retentionBlocks.length) return;
    const next = [...retentionBlocks];
    const [moved] = next.splice(idx, 1);
    next.splice(targetIdx, 0, moved);
    setRetentionBlocks(next.map((b, i) => ({ ...b, order_index: i })));
  };

  const toggleRetentionBlock = (idx: number) => {
    setRetentionBlocks((prev) =>
      prev.map((b, i) => (i === idx ? { ...b, enabled: !b.enabled } : b))
    );
  };

  const updateRetentionAnchor = (idx: number, newAnchor: number) => {
    const clamped = Math.max(1, Math.min(selectedScenes, Math.round(newAnchor || 1)));
    setRetentionBlocks((prev) =>
      prev.map((b, i) => (i === idx ? { ...b, scene_anchor: clamped } : b))
    );
  };

  const addReferenceHookRow = () => {
    setCustomReferenceHooks((prev) => [
      ...prev,
      {
        scene_number: Math.min(selectedScenes, prev.length === 0 ? 1 : prev[prev.length - 1].scene_number + 1),
        scene_preview_bg: "",
        shot_backgrounds: {},
        director_note: "",
      },
    ]);
  };

  const removeReferenceHookRow = (idx: number) => {
    setCustomReferenceHooks((prev) => prev.filter((_, i) => i !== idx));
  };

  const buildUserOverridesPayload = () => {
    const isNonVerbalLocked =
      activePreset?.contract?.screenwriter_config?.dialogue_calibration?.spoken_dialogue_allowed ===
      false;

    const cleanHooks = customReferenceHooks
      .filter(
        (h) =>
          h.scene_preview_bg.trim() ||
          h.shot_backgrounds["1"]?.trim() ||
          h.shot_backgrounds["2"]?.trim() ||
          h.shot_backgrounds["3"]?.trim() ||
          h.director_note.trim()
      )
      .map((h) => ({
        scene_number: h.scene_number,
        scene_preview_bg: h.scene_preview_bg.trim() || null,
        shot_backgrounds: Object.fromEntries(
          Object.entries(h.shot_backgrounds || {}).filter(([, v]) => Boolean(v && v.trim()))
        ),
        director_note: h.director_note.trim() || null,
      }));

    return {
      premise: premise.trim(),
      target_style_code: targetStyleOverride || null,
      allow_style_genre_mismatch: allowStyleGenreMismatch || undefined,
      tone_shift: toneShift,
      subtext_density_delta: subtextDelta,
      wps_min_override: isNonVerbalLocked
        ? 0.0
        : wpsMinOverride !== ""
        ? Number(wpsMinOverride)
        : null,
      wps_max_override: isNonVerbalLocked
        ? 0.0
        : wpsMaxOverride !== ""
        ? Number(wpsMaxOverride)
        : null,
      cold_open_mode: coldOpenMode,
      cold_open_enabled: coldOpenEnabled,
      cold_open_scene_range: [
        Math.max(1, coldOpenStart),
        Math.max(coldOpenStart, Math.min(selectedScenes, coldOpenEnd)),
      ],
      retention_blocks: retentionBlocks.map((b, i) => ({ ...b, order_index: i })),
      reordered_retention_block_ids: retentionBlocks.map((b) => b.block_id),
      transition_rules_override: {
        primary_transition: primaryTransition,
        secondary_transition: secondaryTransition,
        j_cut_offset_sec: jCutOffsetSec,
        l_cut_offset_sec: lCutOffsetSec,
        dialogue_carry_over: dialogueCarryOver,
      },
      custom_motif_prop: customMotifProp.trim() || null,
      custom_reference_hooks: cleanHooks,
      auto_split_shots: autoSplitShots,
      clear_existing: clearExisting,
    };
  };

  // Data-driven act count: the active contract distribution is the single
  // source of truth for preview, payloads, labels, and the live-run loop.
  const activeDist =
    activePreset?.contract?.screenwriter_config?.freytag_act_distribution || [];
  const totalActs = activeDist.length || 4;
  const contractStructureType = activePreset?.contract?.screenwriter_config?.structure_type;
  const structureType: StructureType =
    contractStructureType === "3_act" ||
    contractStructureType === "4_act" ||
    contractStructureType === "5_act" ||
    contractStructureType === "youtube_viral"
      ? contractStructureType
      : totalActs === 3
      ? "3_act"
      : totalActs === 5
      ? "5_act"
      : "4_act";

  // Scale & Duration Feasibility preflight (local mirror of the backend
  // evaluator; the backend gate re-evaluates with the locked cast and
  // returns 409 SCALE_FEASIBILITY_RISK). Evaluated WITHOUT acknowledgement
  // so the card's confirmation checkbox stays visible once checked;
  // generation buttons gate on isBlocked && !acknowledged. Any change to
  // the evaluated inputs (scale/premise/cast roster) resets acknowledgement.
  const scaleReport = useMemo(
    () =>
      evaluateScaleFeasibility({
        totalScenes: selectedScenes,
        durationMode: selectedMode,
        castCount: rosterNames.length,
        premise: premise.trim(),
        structureType,
        presetTotalScenes:
          typeof presetDefaults?.total_scenes === "number"
            ? presetDefaults.total_scenes
            : null,
      }),
    [selectedScenes, selectedMode, rosterNames.length, premise, structureType, presetDefaults]
  );
  const scaleBlocked = scaleReport.isBlocked && !acknowledgeScaleStretch;
  useEffect(() => {
    setAcknowledgeScaleStretch(false);
  }, [selectedScenes, premise, rosterNames.length]);

  // Compute Freytag breakdown preview straight from the contract distribution
  const freytagPreview = useMemo(() => {
    const dist = activeDist;
    if (!dist.length) return [];
    const ratios = dist.map((a: any) => Number(a.ratio || 1 / dist.length));
    const windows = computeActWindows(selectedScenes, ratios);
    return windows.map((w, idx) => {
      const meta = dist[idx] || {};
      return {
        ...w,
        stageName: meta.stage_name || `Act ${w.actNumber}`,
        ratioPct: Math.round((meta.ratio || ratios[idx]) * 100),
        targetDur: Math.min(9.5, Number(meta.target_scene_duration_sec) || 8),
        mandate: meta.dramatic_mandate || "",
      };
    });
  }, [activeDist, selectedScenes]);

  const currentDurOpt =
    DURATION_OPTIONS.find((d) => d.id === selectedMode) || DURATION_OPTIONS[0];
  const avgActDur = useMemo(() => {
    if (freytagPreview.length === 0) {
      return currentDurOpt.avgSeconds;
    }
    const weighted = freytagPreview.reduce(
      (sum, a) => sum + a.count * Math.min(9.5, a.targetDur || 8),
      0
    );
    return Math.min(9.5, weighted / Math.max(1, selectedScenes));
  }, [freytagPreview, selectedScenes, currentDurOpt.avgSeconds]);

  const estTotalSeconds = Math.round(selectedScenes * avgActDur);
  const estMinutes = Math.floor(estTotalSeconds / 60);
  const estRemSeconds = estTotalSeconds % 60;

  const isNonVerbalPreset =
    activePreset?.contract?.screenwriter_config?.dialogue_calibration
      ?.spoken_dialogue_allowed === false;

  // Explicit Replace-vs-Resume guard when the selected scale differs
  // from the scenes already stored for this project.
  const scaleMismatch = resolveScaleMismatch(existingScenesCount, selectedScenes);

  const handleGenerateTreatmentVariants = async () => {
    if (isLoadingVariants || isGenerating) return;
    setIsLoadingVariants(true);
    setVariantsError(null);
    try {
      const res = await api.blueprint.generateTreatmentVariants(projectId, {
        total_scenes: selectedScenes,
        storyboard_scale: selectedScenes,
        duration_mode: selectedMode,
        premise: premise.trim() || undefined,
        clear_existing: clearExisting,
        structure_type: structureType,
        enable_cold_open: coldOpenEnabled,
        preset_id: selectedPresetId,
        user_overrides: buildUserOverridesPayload(),
        llm_config: llmConfig,
        acknowledge_scale_stretch: scaleReport.requiresAcknowledgement
          ? acknowledgeScaleStretch
          : undefined,
      });
      if (res?.data?.variants && Array.isArray(res.data.variants)) {
        setTreatmentVariants(res.data.variants);
        setSelectedVariantIdx(0);
      }
      if (Array.isArray(res?.data?.rag_telemetry)) {
        setRagTelemetry((prev) => [...prev, ...(res.data.rag_telemetry || [])]);
      }
    } catch (err: any) {
      setVariantsError(
        err?.message || "Failed to generate 3 Polya AI treatment pitches."
      );
    } finally {
      setIsLoadingVariants(false);
    }
  };

  const executeSingleAct = async (actNum: number) => {
    setStageProgress((prev) =>
      prev
        ? {
            ...prev,
            phase: `Dual-Agent Act ${actNum}/${totalActs}: Polya Screenwriter × Director Matrix & Linter...`,
            actStatuses: { ...prev.actStatuses, [actNum]: "writing" },
          }
        : prev
    );

    const actRes = await api.blueprint.generateAct(projectId, {
      act_number: actNum,
      total_scenes: selectedScenes,
      storyboard_scale: selectedScenes,
      duration_mode: selectedMode,
      auto_split_shots: autoSplitShots,
      structure_type: structureType,
      enable_cold_open: coldOpenEnabled,
      preset_id: selectedPresetId,
      user_overrides: buildUserOverridesPayload(),
      llm_config: llmConfig,
      generation_run_id: currentRunId(),
      acknowledge_scale_stretch: scaleReport.requiresAcknowledgement
        ? acknowledgeScaleStretch
        : undefined,
    });

    if (Array.isArray(actRes?.data?.rag_telemetry)) {
      const tagged = actRes.data.rag_telemetry.map((t) => ({
        ...t,
        act_number: actNum,
      }));
      setRagTelemetry((prev) => [...prev, ...tagged]);
    }

    const linter = actRes?.data?.linter_summary || {};
    setStageProgress((prev) => {
      if (!prev) return prev;
      return {
        ...prev,
        actStatuses: { ...prev.actStatuses, [actNum]: "saved" },
        actFallbacks: {
          ...prev.actFallbacks,
          [actNum]: Boolean(actRes.data.used_fallback),
        },
        actDetails: {
          ...prev.actDetails,
          [actNum]: {
            scenes: actRes.data.scenes_generated,
            shots: actRes.data.shots_generated,
            summary: actRes.data.act_summary || "",
            repairedScenes: linter.repaired_scenes || [],
            softWarnings: linter.soft_warnings || [],
            contextWarning: linter.context_warning || null,
          },
        },
      };
    });
  };

  const handleRetryAct = async (actNum: number) => {
    if (isGenerating) return;
    setIsGenerating(true);
    try {
      await executeSingleAct(actNum);
      await onRefreshScenes();
    } catch (err: any) {
      setStageProgress((prev) =>
        prev
          ? {
              ...prev,
              actStatuses: { ...prev.actStatuses, [actNum]: "error" },
              errorMsg: err?.message || `Retry failed on Act ${actNum}`,
            }
          : prev
      );
    } finally {
      await releaseCurrentRun();
      setIsGenerating(false);
    }
  };

  const ensureTreatmentLocked = async (options?: { signal?: AbortSignal }) => {
    if (treatmentLockedRef.current) return;
    const chosenVariant =
      treatmentVariants.length > 0 && treatmentVariants[selectedVariantIdx]
        ? treatmentVariants[selectedVariantIdx]
        : undefined;
    const treatRes = await api.blueprint.generateTreatment(projectId, {
      total_scenes: selectedScenes,
      storyboard_scale: selectedScenes,
      duration_mode: selectedMode,
      premise: premise.trim() || undefined,
      clear_existing: clearExisting,
      structure_type: structureType,
      enable_cold_open: coldOpenEnabled,
      selected_treatment: chosenVariant,
      preset_id: selectedPresetId,
      user_overrides: buildUserOverridesPayload(),
      llm_config: llmConfig,
      acknowledge_scale_stretch: scaleReport.requiresAcknowledgement
        ? acknowledgeScaleStretch
        : undefined,
    },
    { signal: options?.signal });
    const treatTelemetry = treatRes?.rag_telemetry;
    if (Array.isArray(treatTelemetry)) {
      setRagTelemetry((prev) => [...prev, ...treatTelemetry]);
    }
    if (treatRes?.blueprint_contract) {
      setActiveContractSnapshot(treatRes.blueprint_contract);
    }
    treatmentLockedRef.current = true;
    const treatment = treatRes?.data || {};
    setStageProgress((prev) =>
      prev
        ? {
            ...prev,
            treatmentGenerated: true,
            logline: treatment.logline,
            theme: treatment.theme,
          }
        : prev
    );
  };

  const handleGenerationStatusChange = useCallback(
    (info: { status: string; running: boolean }) => {
      if (info.running) {
        setIsGenerating(true);
        return;
      }
      const localActive = Boolean(
        batchAbortRef.current || singleBatchRunningRef.current || batchRunningRef.current
      );
      if (!localActive) return;
      if (info.status === "failed" || info.status === "timeout" || info.status === "cancelled") {
        backendTerminalRef.current = info.status;
        batchAbortRef.current?.abort();
        return;
      }
      if (info.status === "completed") {
        // Only abort the in-flight POST when the backend log proves THIS
        // batch committed (a previous batch's completed status observed
        // between auto-run batches must never abort the next batch).
        void api.blueprint
          .getGenerationStatus(projectId)
          .then((res) => {
            const data = res?.data;
            const range = currentBatchRangeRef.current;
            if (!data || data.running || data.status !== "completed" || !range) return;
            const marker = `Scene ${range.start}–${range.end}`;
            const committed = (data.log?.entries || []).some(
              (e) => e.stage === "commit" && e.message.includes(marker)
            );
            if (committed) {
              backendTerminalRef.current = "completed";
              batchAbortRef.current?.abort();
            }
          })
          .catch(() => {});
      }
    },
    [projectId]
  );

  const recoverCommittedBatch = async (start: number, end: number): Promise<boolean> => {
    try {
      const res = await api.blueprint.getGenerationStatus(projectId);
      const data = res?.data;
      if (!data || data.running || data.status !== "completed") return false;
      const marker = `Scene ${start}–${end}`;
      return (data.log?.entries || []).some(
        (e) => e.stage === "commit" && e.message.includes(marker)
      );
    } catch {
      return false;
    }
  };

  const applyRecoveredBatch = async (
    start: number,
    end: number,
    total: number,
    size: number
  ) => {
    const next = end + 1;
    batchNextStartRef.current = next;
    setBatchProgress((prev) => ({
      ...prev,
      nextStart: next,
      totalScenes: total,
      batchSize: size,
      doneCount: prev.doneCount + (end - start + 1),
    }));
    setStageProgress((prev) =>
      prev
        ? {
            ...prev,
            phase:
              next > total
                ? `Complete: All ${total} scenes generated and saved.`
                : `Generating Scene ${next} to Scene ${Math.min(next + size - 1, total)} of ${total}`,
            errorMsg: undefined,
          }
        : prev
    );
    await onRefreshScenes();
  };

  const runRangeBatch = async (size: number): Promise<boolean> => {
    const total = selectedScenes;
    const start = batchNextStartRef.current;
    if (start > total) return false;
    const end = Math.min(start + size - 1, total);
    const label = `Generating Scene ${start} to Scene ${end} of ${total}`;
    setBatchLabel(label);
    setBatchError(null);
    backendTerminalRef.current = null;
    currentBatchRangeRef.current = { start, end };
    setWizardStep(3);
    setStageProgress((prev) =>
      prev
        ? { ...prev, phase: label, errorMsg: undefined }
        : {
            phase: label,
            treatmentGenerated: false,
            totalActs,
            actStatuses: Object.fromEntries(
              Array.from({ length: totalActs }, (_, i) => [i + 1, "pending"])
            ),
            actFallbacks: {},
            actDetails: {},
          }
    );

    const controller = new AbortController();
    batchAbortRef.current = controller;
    try {
      if (start === 1 && !treatmentLockedRef.current) {
        await ensureTreatmentLocked({ signal: controller.signal });
      }
      const rangePayload = {
        start_scene: start,
        end_scene: end,
        total_scenes: total,
        storyboard_scale: total,
        structure_type: structureType,
        duration_mode: selectedMode,
        auto_split_shots: autoSplitShots,
        enable_cold_open: coldOpenEnabled,
        preset_id: selectedPresetId,
        user_overrides: buildUserOverridesPayload(),
        llm_config: llmConfig,
        batch_size: size,
        generation_run_id: currentRunId(),
        acknowledge_scale_stretch: scaleReport.requiresAcknowledgement
          ? acknowledgeScaleStretch
          : undefined,
        allow_style_genre_mismatch: allowStyleGenreMismatch || undefined,
      };
      const callGenerateRange = () =>
        api.blueprint.generateRange(projectId, rangePayload, { signal: controller.signal });
      let res: Awaited<ReturnType<typeof callGenerateRange>>;
      try {
        res = await callGenerateRange();
      } catch (firstErr: any) {
        // Stale claim from a tab closed mid-Auto-Run: the backend 409 names
        // the active run. Release exactly that run, then retry this batch
        // once under our own run id (the backend also takes over claims
        // that are idle past its stale window with no live task).
        const activeRunId = parseActiveGenerationRunId(firstErr);
        if (!activeRunId || activeRunId === rangePayload.generation_run_id || controller.signal.aborted) {
          throw firstErr;
        }
        await api.blueprint.releaseGenerationRun(projectId, activeRunId).catch(() => {});
        res = await callGenerateRange();
      }
      const generated =
        typeof res?.data?.scenes_generated === "number"
          ? res.data.scenes_generated
          : end - start + 1;
      const sceneFailures = Array.isArray(res?.data?.scene_failures)
        ? (res.data.scene_failures as Array<{ scene_number?: number; error?: string }>)
        : [];
      if (sceneFailures.length > 0) {
        // Partial batch: successful scenes are saved; stop Auto-Run at the
        // first failed scene so retrying re-requests only scene(s) that
        // failed instead of discarding or skipping the kept successes.
        const failedNums = sceneFailures
          .map((f) => f.scene_number)
          .filter((n): n is number => typeof n === "number");
        const firstFailed = failedNums.length ? Math.min(...failedNums) : start;
        batchNextStartRef.current = firstFailed;
        const detail = sceneFailures
          .map((f) => `Scene ${f.scene_number}: ${f.error ?? "generation failed"}`)
          .join("; ");
        const message = `Partial batch: ${generated} scene(s) saved; failed — ${detail}. Retry from Scene ${firstFailed}.`;
        setBatchError(message);
        setStageProgress((prev) =>
          prev ? { ...prev, phase: `Partial batch: ${message}`, errorMsg: message } : prev
        );
        setBatchProgress((prev) => ({
          ...prev,
          nextStart: firstFailed,
          totalScenes: total,
          batchSize: size,
          doneCount: prev.doneCount + generated,
        }));
        await onRefreshScenes();
        return false;
      }
      const next = start + Math.max(0, generated);
      batchNextStartRef.current = next;
      const rangeTelemetry = res?.data?.rag_telemetry;
      if (Array.isArray(rangeTelemetry)) {
        setRagTelemetry((prev) => [...prev, ...rangeTelemetry]);
      }
      setBatchProgress((prev) => ({
        ...prev,
        nextStart: next,
        totalScenes: total,
        batchSize: size,
        doneCount: prev.doneCount + generated,
      }));
      setStageProgress((prev) =>
        prev
          ? {
              ...prev,
              phase:
                next > total
                  ? `Complete: All ${total} scenes generated and saved.`
                  : label,
            }
          : prev
      );
      await onRefreshScenes();
      return true;
    } catch (err: any) {
      const terminal = backendTerminalRef.current;
      backendTerminalRef.current = null;
      if (!batchCancelledRef.current && (await recoverCommittedBatch(start, end))) {
        // The long POST response was lost (proxy timeout/abort) but the
        // backend committed this batch: reconcile from backend status/log
        // instead of leaving the modal spinning on a dead request.
        await applyRecoveredBatch(start, end, total, size);
        return true;
      }
      if (
        !batchCancelledRef.current &&
        (terminal === "failed" || terminal === "timeout")
      ) {
        const message = `Backend generation ${terminal} untuk Scene ${start}–${end} — lihat Live Generation Log untuk detailnya.`;
        setBatchError(message);
        setStageProgress((prev) =>
          prev ? { ...prev, phase: `Batch failed: ${message}`, errorMsg: message } : prev
        );
        return false;
      }
      if (batchCancelledRef.current || err?.name === "AbortError") {
        batchCancelledRef.current = true;
        setBatchProgress((prev) => ({ ...prev, running: false, paused: false, cancelled: true }));
        setStageProgress((prev) =>
          prev
            ? {
                ...prev,
                phase: `Cancelled at Scene ${start} — completed batches are kept.`,
                errorMsg: undefined,
              }
            : prev
        );
        return false;
      }
      let message = err?.message || `Batch generation failed at Scene ${start}.`;
      if (!batchCancelledRef.current) {
        try {
          const stRes = await api.blueprint.getGenerationStatus(projectId);
          if (stRes?.data?.running) {
            message =
              "Generation already in progress in the background — watch Live Generation Log or cancel the active run before retrying.";
          }
        } catch {
          // keep original error message
        }
      }
      setBatchError(message);
      setStageProgress((prev) =>
        prev ? { ...prev, phase: `Batch failed: ${message}`, errorMsg: message } : prev
      );
      return false;
    } finally {
      if (batchAbortRef.current === controller) {
        batchAbortRef.current = null;
      }
      if (
        currentBatchRangeRef.current?.start === start &&
        currentBatchRangeRef.current?.end === end
      ) {
        currentBatchRangeRef.current = null;
      }
    }
  };

  const runSingleBatch = async (size: number) => {
    if (isGenerating || batchRunningRef.current || singleBatchRunningRef.current) return;
    batchCancelledRef.current = false;
    batchPausedRef.current = false;
    singleBatchRunningRef.current = true;
    setSingleBatchRunning(true);
    setBatchProgress((prev) => ({ ...prev, running: false, paused: false, cancelled: false }));
    setIsGenerating(true);
    try {
      await runRangeBatch(size);
    } finally {
      await releaseCurrentRun();
      singleBatchRunningRef.current = false;
      setSingleBatchRunning(false);
      setIsGenerating(false);
      setBatchProgress((prev) => ({
        ...prev,
        running: false,
        paused: batchPausedRef.current && !batchCancelledRef.current,
        cancelled: batchCancelledRef.current,
      }));
    }
  };

  const handleGenerateNextBatch = async () => {
    await runSingleBatch(batchSize);
  };

  const handleGenerateSingleScene = async () => {
    await runSingleBatch(1);
  };

  const handleAutoRunAllBatches = async () => {
    if (batchRunningRef.current) return;
    batchRunningRef.current = true;
    batchPausedRef.current = false;
    batchCancelledRef.current = false;
    setIsGenerating(true);
    setBatchProgress((prev) => ({
      ...prev,
      running: true,
      paused: false,
      cancelled: false,
      totalScenes: selectedScenes,
      batchSize,
    }));
    try {
      while (batchNextStartRef.current <= selectedScenes) {
        if (batchPausedRef.current || batchCancelledRef.current) break;
        const ok = await runRangeBatch(batchSize);
        if (!ok) break;
      }
    } finally {
      batchRunningRef.current = false;
      if (batchNextStartRef.current > selectedScenes || batchCancelledRef.current) {
        await releaseCurrentRun();
      }
      setIsGenerating(false);
      setBatchProgress((prev) => ({
        ...prev,
        running: false,
        paused: batchPausedRef.current && !batchCancelledRef.current,
        cancelled: batchCancelledRef.current,
      }));
    }
  };

  const handlePauseAutoRun = () => {
    batchPausedRef.current = true;
    setBatchProgress((prev) => ({ ...prev, paused: true }));
  };

  const handleCancelAutoRun = async () => {
    const controller = batchAbortRef.current;
    // No in-flight fetch and no Auto-Run loop between batches: stale click
    // after the request already finished. Don't flip a completed batch to
    // "cancelled" or POST cancel to an idle backend generation.
    if (!controller && !batchRunningRef.current) return;
    batchCancelledRef.current = true;
    batchPausedRef.current = false;
    controller?.abort();
    setBatchProgress((prev) => ({
      ...prev,
      running: false,
      paused: false,
      cancelled: true,
    }));
    setStageProgress((prev) =>
      prev
        ? { ...prev, phase: "Cancelled — completed batches are kept.", errorMsg: undefined }
        : prev
    );
    try {
      await api.blueprint.cancelGeneration(projectId);
    } catch {
      // Local abort already stopped the fetch; backend status is best-effort.
    }
  };

  const handleResumeAutoRun = () => {
    void handleAutoRunAllBatches();
  };

  if (!isOpen) return null;

  const contractPreview = activeContractSnapshot || activePreset?.contract || {};
  const dmPreview = contractPreview.director_matrix_defaults || {};
  const qcPreview = contractPreview.qc_thresholds || {};
  const styleOptions = DEFAULT_STYLES.map((s) => ({
    value: s.code,
    title: `${s.code} — ${s.name}`,
    description: s.desc,
  }));

  const degradedCount = ragTelemetry.filter(
    (t) => t.status && t.status !== "ok"
  ).length;
  const totalRagHits = ragTelemetry.reduce(
    (sum, t) => sum + Number(t.hits || 0),
    0
  );

  return (
    <div className="fixed inset-0 z-50 flex items-center justify-center p-4 bg-black/80 backdrop-blur-sm">
      <div className="relative w-full max-w-4xl bg-panel border border-border rounded-2xl shadow-2xl overflow-hidden animate-in fade-in zoom-in-95 duration-200 flex flex-col max-h-[92vh]">
        {/* Header */}
        <div className="px-6 py-4 bg-elevated border-b border-border flex items-center justify-between shrink-0">
          <div className="flex items-center gap-3">
            <div className="p-2 rounded-xl bg-amber-500/15 border border-amber-500/30 text-amber-400">
              <Sparkles className="w-5 h-5" />
            </div>
            <div>
              <div className="flex items-center gap-2">
                <h2 className="text-base font-bold text-obsidian-primary">
                  Blueprint Config — Polya AI Master Control Plane
                </h2>
                <span className="text-[10px] px-2 py-0.5 rounded bg-amber-500/15 text-amber-300 border border-amber-500/30 font-semibold">
                  Director RAG 8765
                </span>
              </div>
              <p className="text-xs text-obsidian-muted">
                Select Master Blueprint Preset, calibrate {totalActs}-Act Freytag overrides &amp; shot reference hooks, then monitor live Dual-Agent execution.
              </p>
            </div>
          </div>
          <button
            type="button"
            onClick={onClose}
            disabled={isGenerating}
            className="p-1.5 rounded-lg text-obsidian-muted hover:text-obsidian-primary hover:bg-canvas transition-colors disabled:opacity-40"
          >
            <X className="w-5 h-5" />
          </button>
        </div>

        {/* Stepper Bar */}
        <div className="px-6 py-2.5 bg-canvas/80 border-b border-border flex items-center justify-between text-xs shrink-0">
          <div className="flex items-center gap-2">
            <button
              type="button"
              disabled={isGenerating}
              onClick={() => setWizardStep(1)}
              className={cn(
                "px-2.5 py-1 rounded-lg font-semibold flex items-center gap-1.5 transition-colors",
                wizardStep === 1
                  ? "bg-amber-500/15 text-amber-300 border border-amber-500/40"
                  : "text-obsidian-muted hover:text-obsidian-primary"
              )}
            >
              <span className="w-4 h-4 rounded-full bg-amber-500/20 text-amber-300 text-[10px] flex items-center justify-center font-bold">
                1
              </span>
              <span>Master Preset &amp; Matrix · Blueprint Catalog (read-only)</span>
            </button>
            <ChevronRight className="w-3.5 h-3.5 text-obsidian-muted" />
            <button
              type="button"
              disabled={isGenerating}
              onClick={() => setWizardStep(2)}
              className={cn(
                "px-2.5 py-1 rounded-lg font-semibold flex items-center gap-1.5 transition-colors",
                wizardStep === 2
                  ? "bg-amber-500/15 text-amber-300 border border-amber-500/40"
                  : "text-obsidian-muted hover:text-obsidian-primary"
              )}
            >
              <span className="w-4 h-4 rounded-full bg-amber-500/20 text-amber-300 text-[10px] flex items-center justify-center font-bold">
                2
              </span>
              <span>Overrides, Sequencer &amp; Hooks</span>
            </button>
            <ChevronRight className="w-3.5 h-3.5 text-obsidian-muted" />
            <button
              type="button"
              disabled={!stageProgress}
              onClick={() => stageProgress && setWizardStep(3)}
              className={cn(
                "px-2.5 py-1 rounded-lg font-semibold flex items-center gap-1.5 transition-colors disabled:opacity-40",
                wizardStep === 3
                  ? "bg-amber-500/15 text-amber-300 border border-amber-500/40"
                  : "text-obsidian-muted hover:text-obsidian-primary"
              )}
            >
              <span className="w-4 h-4 rounded-full bg-amber-500/20 text-amber-300 text-[10px] flex items-center justify-center font-bold">
                3
              </span>
              <span>Live Dual-Agent Monitor</span>
            </button>
          </div>
          {activePreset && (
            <div className="hidden sm:flex items-center gap-2 text-[11px] text-obsidian-secondary">
              <span className="text-obsidian-muted">Active Preset:</span>
              <span className="font-bold text-amber-300">{activePreset.name}</span>
            </div>
          )}
        </div>

        {/* Scrollable Body */}
        <form
          onSubmit={(e) => e.preventDefault()}
          className="p-6 space-y-5 overflow-y-auto flex-1 custom-scrollbar"
        >
          {/* ================================================================= */}
          {/* STEP 1: MASTER PRESET CATALOG & CONTRACT PREVIEW                  */}
          {/* ================================================================= */}
          {wizardStep === 1 && (
            <div className="space-y-5">
              {presetsError && (
                <div className="p-3 rounded-xl bg-rose-500/10 border border-rose-500/30 text-xs text-rose-300 flex items-center gap-2">
                  <AlertTriangle className="w-4 h-4 shrink-0" />
                  <span>{presetsError}</span>
                </div>
              )}

              <div>
                <div className="flex items-center justify-between mb-2">
                  <label className="text-xs font-semibold text-obsidian-primary flex items-center gap-1.5">
                    <Bot className="w-3.5 h-3.5 text-amber-400" />
                    <span>Polya AI Canonical 5-Preset Master Catalog</span>
                  </label>
                  <span className="text-[11px] text-obsidian-muted">
                    {presets.length} Presets · Tri-Layer Hybrid RAG Grounded
                  </span>
                </div>

                {isLoadingPresets ? (
                  <div className="p-6 rounded-xl bg-canvas border border-border flex items-center justify-center gap-2 text-xs text-obsidian-muted">
                    <RefreshCw className="w-4 h-4 animate-spin text-amber-400" />
                    <span>Loading Master Blueprint Presets from SQLite Registry...</span>
                  </div>
                ) : (
                  <div className="grid grid-cols-1 md:grid-cols-2 gap-3">
                    {presets.map((preset) => {
                      const active = preset.preset_id === selectedPresetId;
                      const dc = preset.contract?.screenwriter_config?.dialogue_calibration;
                      const isSilent = dc?.spoken_dialogue_allowed === false;
                      return (
                        <button
                          key={preset.preset_id}
                          type="button"
                          onClick={() => handleSelectPreset(preset)}
                          className={cn(
                            "p-3.5 rounded-xl border text-left transition-all space-y-2",
                            active
                              ? "bg-amber-500/10 border-amber-500 shadow-glow"
                              : "bg-canvas border-border hover:border-amber-500/40"
                          )}
                        >
                          <div className="flex items-start justify-between gap-2">
                            <div>
                              <div className="text-xs font-bold text-obsidian-primary flex items-center gap-1.5">
                                {preset.name}
                                {isSilent && (
                                  <span className="inline-flex items-center gap-1 text-[9px] px-1.5 py-0.5 rounded bg-indigo-500/20 text-indigo-300 border border-indigo-500/30">
                                    <VolumeX className="w-2.5 h-2.5" /> 0.0 WPS Silent
                                  </span>
                                )}
                              </div>
                              <div className="text-[11px] text-amber-300/90 mt-0.5">
                                {preset.tagline}
                              </div>
                            </div>
                            <span className="text-[10px] px-1.5 py-0.5 rounded bg-elevated border border-border text-obsidian-secondary shrink-0">
                              {preset.contract?.director_matrix_defaults?.default_style_code ||
                                "#Style"}
                            </span>
                          </div>
                          <p className="text-[11px] text-obsidian-muted leading-relaxed">
                            {preset.description}
                          </p>
                          <div className="text-[10px] text-obsidian-secondary pt-1 border-t border-border/50 flex items-center justify-between gap-2">
                            <span className="truncate">
                              <strong>Arc:</strong> {preset.emotional_arc_thesis}
                            </span>
                          </div>
                        </button>
                      );
                    })}
                  </div>
                )}
              </div>

              <LlmConfigCard
                projectId={projectId}
                onConfigChange={setLlmConfig}
              />
              <StorylineImportPanel
                projectId={projectId}
                totalScenes={selectedScenes}
                rosterNames={rosterNames}
                onImported={onRefreshScenes}
              />

              {/* Active Preset Psychological Contract, Freytag Bar (data-driven act count), 7-Layer Matrix & QC */}
              {activePreset && (
                <div className="p-4 rounded-xl bg-elevated/60 border border-border space-y-4">
                  <div className="grid grid-cols-1 md:grid-cols-2 gap-3 text-xs">
                    <div className="p-3 rounded-lg bg-panel border border-border/80 space-y-1">
                      <div className="text-[10px] uppercase tracking-wider font-bold text-emerald-400">
                        Optimal Target Archetype
                      </div>
                      <p className="text-[11px] text-obsidian-secondary leading-relaxed">
                        {activePreset.target_archetype}
                      </p>
                    </div>
                    <div className="p-3 rounded-lg bg-panel border border-border/80 space-y-1">
                      <div className="text-[10px] uppercase tracking-wider font-bold text-rose-400">
                        Avoid When
                      </div>
                      <p className="text-[11px] text-obsidian-secondary leading-relaxed">
                        {activePreset.avoid_when}
                      </p>
                    </div>
                  </div>

                  {/* Freytag Pyramid Live Scale Allocation (data-driven act count) */}
                  <div className="space-y-2">
                    <div className="flex items-center justify-between">
                      <span className="text-[11px] font-bold text-obsidian-primary flex items-center gap-1.5">
                        <Layers className="w-3.5 h-3.5 text-amber-400" />
                        <span>
                          {totalActs}-Act Freytag&apos;s Pyramid Allocation ({selectedScenes} Scenes)
                        </span>
                      </span>
                      <span className="text-[10px] text-obsidian-muted">
                        Scaled proportionally with zero gaps
                      </span>
                    </div>
                    <div className={`grid grid-cols-1 gap-2 ${totalActs === 3 ? "sm:grid-cols-3" : totalActs === 5 ? "sm:grid-cols-5" : "sm:grid-cols-4"}`}>
                      {freytagPreview.map((act) => (
                        <div
                          key={act.actNumber}
                          className="p-2.5 rounded-lg bg-panel border border-border space-y-1"
                        >
                          <div className="flex items-center justify-between text-[10px] font-bold text-amber-300">
                            <span>Act {act.actNumber}</span>
                            <span>{act.ratioPct}%</span>
                          </div>
                          <div className="text-[10px] font-semibold text-obsidian-primary truncate">
                            {act.stageName}
                          </div>
                          <div className="text-[10px] text-obsidian-muted">
                            Sc {act.start}–{act.end} ({act.count}sc · {act.targetDur}s)
                          </div>
                        </div>
                      ))}
                    </div>
                  </div>

                  {/* 7-Layer DaVinci Matrix + KB Grounding + Gatekeeper QC */}
                  <div className="grid grid-cols-1 md:grid-cols-2 gap-3">
                    <div className="p-3 rounded-lg bg-panel border border-border/80 space-y-2">
                      <div className="text-[10px] uppercase tracking-wider font-bold text-indigo-300 flex items-center gap-1.5">
                        <Film className="w-3 h-3" />
                        <span>7-Layer DaVinci Obsidian Director Matrix</span>
                      </div>
                      <div className="flex flex-wrap gap-1.5 text-[10px]">
                        <span className="px-2 py-0.5 rounded bg-canvas border border-border">
                          #Style: {targetStyleOverride || dmPreview.default_style_code}
                        </span>
                        <span className="px-2 py-0.5 rounded bg-canvas border border-border">
                          #Cam: {(dmPreview.allowed_cams || []).slice(0, 3).join(", ")}
                        </span>
                        <span className="px-2 py-0.5 rounded bg-canvas border border-border">
                          #Lens: {(dmPreview.allowed_lenses || []).slice(0, 3).join(", ")}
                        </span>
                        <span className="px-2 py-0.5 rounded bg-canvas border border-border">
                          #Comp: {(dmPreview.allowed_comps || []).slice(0, 2).join(", ")}
                        </span>
                        <span className="px-2 py-0.5 rounded bg-canvas border border-border">
                          #Light: {(dmPreview.allowed_lights || []).slice(0, 2).join(", ")}
                        </span>
                        <span className="px-2 py-0.5 rounded bg-canvas border border-border">
                          #Act: {(dmPreview.allowed_acts || []).slice(0, 2).join(", ")}
                        </span>
                      </div>
                      <div className="flex flex-wrap gap-1 pt-1">
                        {(activePreset.kb_grounding || []).map((kb, i) => (
                          <span
                            key={i}
                            className="text-[9px] px-1.5 py-0.5 rounded bg-indigo-500/10 text-indigo-300 border border-indigo-500/20"
                          >
                            {kb}
                          </span>
                        ))}
                      </div>
                    </div>

                    <div className="p-3 rounded-lg bg-panel border border-border/80 space-y-2">
                      <div className="text-[10px] uppercase tracking-wider font-bold text-emerald-400 flex items-center gap-1.5">
                        <ShieldCheck className="w-3 h-3" />
                        <span>Master Gatekeeper QC Floors (Strict Lock)</span>
                      </div>
                      <div className="grid grid-cols-3 gap-1.5 text-[10px] text-obsidian-secondary">
                        <div className="p-1.5 rounded bg-canvas border border-border">
                          <div className="text-obsidian-muted">InsightFace</div>
                          <div className="font-bold text-emerald-300">
                            &ge; {qcPreview.insightface_min ?? 0.85}
                          </div>
                        </div>
                        <div className="p-1.5 rounded bg-canvas border border-border">
                          <div className="text-obsidian-muted">CLIP</div>
                          <div className="font-bold text-emerald-300">
                            &ge; {qcPreview.clip_min ?? 0.8}
                          </div>
                        </div>
                        <div className="p-1.5 rounded bg-canvas border border-border">
                          <div className="text-obsidian-muted">LAION</div>
                          <div className="font-bold text-emerald-300">
                            &ge; {qcPreview.laion_min ?? 8.0}
                          </div>
                        </div>
                        <div className="p-1.5 rounded bg-canvas border border-border">
                          <div className="text-obsidian-muted">Jitter</div>
                          <div className="font-bold text-emerald-300">
                            &le; {qcPreview.optical_flow_jitter_max ?? 0.1}
                          </div>
                        </div>
                        <div className="p-1.5 rounded bg-canvas border border-border">
                          <div className="text-obsidian-muted">Audio SNR</div>
                          <div className="font-bold text-emerald-300">
                            &ge; {qcPreview.audio_snr_db_min ?? 32} dB
                          </div>
                        </div>
                        <div className="p-1.5 rounded bg-canvas border border-border">
                          <div className="text-obsidian-muted">DNA Freeze</div>
                          <div className="font-bold text-emerald-300 flex items-center gap-1">
                            <Lock className="w-2.5 h-2.5" /> Active
                          </div>
                        </div>
                      </div>
                    </div>
                  </div>
                </div>
              )}

              <div className="flex items-center justify-between pt-2 border-t border-border">
                <span className="text-[11px] text-obsidian-muted">
                  Next: Configure Scene Count, Cold Open mode, Full {totalActs}-Act Retention Sequencer &amp; Reference Hooks.
                </span>
                <button
                  type="button"
                  onClick={() => setWizardStep(2)}
                  className="flex items-center gap-2 px-5 py-2 rounded-lg bg-amber-500 hover:bg-amber-600 text-canvas text-xs font-bold transition-colors"
                >
                  <span>Configure Overrides &amp; Sequencer</span>
                  <ArrowRight className="w-3.5 h-3.5" />
                </button>
              </div>
            </div>
          )}

          {/* ================================================================= */}
          {/* STEP 2: MODULAR OVERRIDES, RETENTION SEQUENCER & REFERENCE HOOKS  */}
          {/* ================================================================= */}
          {wizardStep === 2 && (
            <div className="space-y-5">
              {/* Scene Scale & Duration Pacing */}
              <div className="grid grid-cols-1 md:grid-cols-2 gap-4">
                <div>
                  <label className="text-xs font-semibold text-obsidian-primary flex items-center gap-1.5 mb-2">
                    <Layers className="w-3.5 h-3.5 text-amber-400" />
                    <span>Storyboard Scale (50–450 Scenes)</span>
                  </label>
                  <div className="grid grid-cols-3 gap-2">
                    {SCENE_OPTIONS.map((opt) => (
                      <button
                        key={opt.count}
                        type="button"
                        disabled={isGenerating}
                        onClick={() => {
                          setSelectedScenes(opt.count);
                          // Single source of truth: page picker + persistence follow Step-2 picks.
                          onStoryboardScaleChange?.(opt.count);
                          // New scale = new configuration: clear stale 50-scene
                          // treatment lock, pitch variants, and stage progress
                          // so no partial act/scene state leaks across scales.
                          treatmentLockedRef.current = false;
                          setTreatmentVariants([]);
                          setSelectedVariantIdx(0);
                          setStageProgress(null);
                          resetBatchProgress(
                            clearExisting ? 1 : existingScenesCount + 1,
                            opt.count
                          );
                        }}
                        className={cn(
                          "p-2.5 rounded-xl border text-left transition-all",
                          selectedScenes === opt.count
                            ? "bg-amber-500/15 border-amber-500 text-amber-300"
                            : "bg-canvas border-border text-obsidian-secondary hover:border-border/80"
                        )}
                      >
                        <div className="text-xs font-bold">{opt.label}</div>
                        <div className="text-[10px] opacity-75">{opt.tier}</div>
                      </button>
                    ))}
                  </div>
                </div>

                <div>
                  <label className="text-xs font-semibold text-obsidian-primary flex items-center gap-1.5 mb-2">
                    <Clock className="w-3.5 h-3.5 text-amber-400" />
                    <span>Pacing Envelope Mode (Dynamic, &lt;10s per scene)</span>
                  </label>
                  <div className="grid grid-cols-2 gap-2">
                    {DURATION_OPTIONS.map((opt) => (
                      <button
                        key={opt.id}
                        type="button"
                        disabled={Boolean(opt.disabled)}
                        title={
                          opt.disabled
                            ? "15s tidak didukung provider video"
                            : opt.description
                        }
                        onClick={() => {
                          if (!opt.disabled) setSelectedMode(opt.id);
                        }}
                        className={cn(
                          "p-2.5 rounded-xl border text-left transition-all",
                          opt.disabled
                            ? "bg-canvas/40 border-border/50 text-obsidian-muted/50 cursor-not-allowed opacity-65"
                            : selectedMode === opt.id
                            ? "bg-amber-500/15 border-amber-500 text-amber-300"
                            : "bg-canvas border-border text-obsidian-secondary hover:border-border/80"
                        )}
                      >
                        <div className="flex items-center justify-between gap-1 flex-wrap">
                          <span className="text-xs font-bold">{opt.label}</span>
                          <span
                            className={cn(
                              "text-[9px] px-1.5 py-0.5 rounded font-semibold",
                              opt.disabled
                                ? "bg-rose-500/15 text-rose-400 border border-rose-500/30"
                                : opt.id === "dynamic"
                                ? "bg-emerald-500/15 text-emerald-300 border border-emerald-500/30"
                                : "bg-elevated text-obsidian-muted border border-border"
                            )}
                          >
                            {opt.badge}
                          </span>
                        </div>
                        <div className="text-[10px] opacity-75 mt-0.5 line-clamp-2">
                          {opt.description}
                        </div>
                      </button>
                    ))}
                  </div>
                </div>
              </div>

              {/* Scale & Duration Feasibility preflight (before treatment/generation) */}
              <ScaleFeasibilityCard
                report={scaleReport}
                acknowledged={acknowledgeScaleStretch}
                onAcknowledgedChange={setAcknowledgeScaleStretch}
                disabled={isGenerating}
              />

              {/* Core Premise + 3-Pitch Polya AI Treatment Explorer */}
              <div className="p-4 rounded-xl bg-canvas border border-border space-y-3">
                <div className="flex items-center justify-between">
                  <label className="text-xs font-semibold text-obsidian-primary">
                    Creative Premise &amp; 3-Pitch Explorer (Optional Override)
                  </label>
                  <button
                    type="button"
                    onClick={handleGenerateTreatmentVariants}
                    disabled={isLoadingVariants || scaleBlocked}
                    title={
                      scaleBlocked
                        ? "Acknowledge the scale-feasibility risk in the Scale & Duration Feasibility card first"
                        : undefined
                    }
                    className="flex items-center gap-1.5 px-3 py-1 rounded-lg bg-amber-500/15 hover:bg-amber-500/25 border border-amber-500/30 text-amber-300 text-[11px] font-semibold transition-colors disabled:opacity-50"
                  >
                    {isLoadingVariants ? (
                      <>
                        <RefreshCw className="w-3 h-3 animate-spin" />
                        <span>Generating pitches...</span>
                      </>
                    ) : (
                      <>
                        <Sparkles className="w-3 h-3" />
                        <span>Generate 3 Pitches</span>
                      </>
                    )}
                  </button>
                </div>
                <textarea
                  value={premise}
                  onChange={(e) => setPremise(e.target.value)}
                  rows={2}
                  placeholder="Optional creative direction or logline tweak layered on top of the Story Bible..."
                  className="w-full px-3 py-2 rounded-lg bg-panel border border-border text-xs text-obsidian-primary placeholder:text-obsidian-muted focus:outline-none focus:border-amber-500/60"
                />
                {variantsError && (
                  <p className="text-[11px] text-rose-400">{variantsError}</p>
                )}
                {treatmentVariants.length > 0 && (
                  <div className="grid grid-cols-1 md:grid-cols-3 gap-2 pt-1">
                    {treatmentVariants.map((v, idx) => (
                      <button
                        key={idx}
                        type="button"
                        onClick={() => setSelectedVariantIdx(idx)}
                        className={cn(
                          "p-2.5 rounded-lg border text-left space-y-1 transition-all",
                          selectedVariantIdx === idx
                            ? "bg-amber-500/15 border-amber-500"
                            : "bg-panel border-border hover:border-amber-500/40"
                        )}
                      >
                        <div className="text-[11px] font-bold text-amber-300">
                          {v.angle_name || `Pitch #${idx + 1}`}
                        </div>
                        <div className="text-[10px] text-obsidian-secondary line-clamp-3">
                          {v.logline || v.theme}
                        </div>
                      </button>
                    ))}
                  </div>
                )}
              </div>

              {/* Refinement #1: Configurable Cold Open Architecture */}
              <div className="p-4 rounded-xl bg-canvas border border-border space-y-3">
                <div className="flex items-center justify-between">
                  <div className="flex items-center gap-2">
                    <Sparkles className="w-4 h-4 text-amber-400" />
                    <div>
                      <div className="text-xs font-bold text-obsidian-primary">
                        Cold Open Architecture (30s Teaser vs. Extended 180s Visual Spectacle)
                      </div>
                      <div className="text-[10px] text-obsidian-muted">
                        Cold Open strictly withholds premature core dramatic conflict peak and anchors pure visual spectacle / hook.
                      </div>
                    </div>
                  </div>
                  <label className="flex items-center gap-2 text-xs font-semibold cursor-pointer">
                    <input
                      type="checkbox"
                      checked={coldOpenEnabled}
                      onChange={(e) => setColdOpenEnabled(e.target.checked)}
                      className="rounded border-border bg-panel text-amber-500"
                    />
                    <span className="text-obsidian-primary">Enabled</span>
                  </label>
                </div>

                {coldOpenEnabled && (
                  <div className="grid grid-cols-1 md:grid-cols-3 gap-3 pt-2 border-t border-border/60">
                    <div className="md:col-span-2">
                      <ObsidianDropdown
                        label="Cold Open Mode"
                        size="sm"
                        value={coldOpenMode}
                        onChange={(v) => handleColdOpenModeChange(v as ColdOpenMode)}
                        options={COLD_OPEN_MODE_OPTIONS}
                      />
                    </div>
                    <div className="grid grid-cols-2 gap-2">
                      <div>
                        <label className="block text-[10px] font-semibold text-obsidian-muted mb-1">
                          Start Scene
                        </label>
                        <input
                          type="number"
                          min={1}
                          max={selectedScenes}
                          value={coldOpenStart}
                          onChange={(e) =>
                            setColdOpenStart(Math.max(1, Number(e.target.value || 1)))
                          }
                          className="w-full px-2.5 py-1.5 rounded-lg bg-panel border border-border text-xs text-obsidian-primary"
                        />
                      </div>
                      <div>
                        <label className="block text-[10px] font-semibold text-obsidian-muted mb-1">
                          End Scene
                        </label>
                        <input
                          type="number"
                          min={coldOpenStart}
                          max={selectedScenes}
                          value={coldOpenEnd}
                          onChange={(e) =>
                            setColdOpenEnd(
                              Math.max(coldOpenStart, Number(e.target.value || coldOpenStart))
                            )
                          }
                          className="w-full px-2.5 py-1.5 rounded-lg bg-panel border border-border text-xs text-obsidian-primary"
                        />
                      </div>
                    </div>
                  </div>
                )}
              </div>

              {/* Style, Verbal Envelope & Transition Grammar (Refinement #2) */}
              <div className="grid grid-cols-1 md:grid-cols-2 gap-4">
                <div className="p-4 rounded-xl bg-canvas border border-border space-y-3">
                  <div className="text-xs font-bold text-obsidian-primary flex items-center gap-1.5">
                    <Sliders className="w-3.5 h-3.5 text-amber-400" />
                    <span>Aesthetic Style &amp; Verbal Calibration</span>
                  </div>
                  <ObsidianDropdown
                    label="Director #Style Override"
                    size="sm"
                    value={targetStyleOverride}
                    onChange={(val) => setTargetStyleOverride(val)}
                    options={styleOptions}
                    placeholder="Preset Default Style"
                  />
                  <div className="grid grid-cols-2 gap-2 text-xs">
                    <div>
                      <div className="flex justify-between text-[10px] text-obsidian-muted mb-1">
                        <span>Tone Shift</span>
                        <span>{toneShift.toFixed(1)}</span>
                      </div>
                      <input
                        type="range"
                        min={-1}
                        max={1}
                        step={0.1}
                        value={toneShift}
                        onChange={(e) => setToneShift(Number(e.target.value))}
                        className="w-full accent-amber-500"
                      />
                    </div>
                    <div>
                      <div className="flex justify-between text-[10px] text-obsidian-muted mb-1">
                        <span>Subtext Delta</span>
                        <span>{subtextDelta.toFixed(2)}</span>
                      </div>
                      <input
                        type="range"
                        min={-0.2}
                        max={0.2}
                        step={0.05}
                        value={subtextDelta}
                        onChange={(e) => setSubtextDelta(Number(e.target.value))}
                        className="w-full accent-amber-500"
                      />
                    </div>
                  </div>
                  <div className="grid grid-cols-2 gap-2">
                    <div>
                      <label className="block text-[10px] text-obsidian-muted mb-1">
                        WPS Min {isNonVerbalPreset && "(Locked 0.0)"}
                      </label>
                      <input
                        type="number"
                        step="0.1"
                        min={0}
                        max={3.5}
                        disabled={isNonVerbalPreset}
                        value={isNonVerbalPreset ? "0" : wpsMinOverride}
                        onChange={(e) => setWpsMinOverride(e.target.value)}
                        className="w-full px-2.5 py-1.5 rounded-lg bg-panel border border-border text-xs text-obsidian-primary disabled:opacity-50"
                      />
                    </div>
                    <div>
                      <label className="block text-[10px] text-obsidian-muted mb-1">
                        WPS Max {isNonVerbalPreset && "(Locked 0.0)"}
                      </label>
                      <input
                        type="number"
                        step="0.1"
                        min={0}
                        max={3.5}
                        disabled={isNonVerbalPreset}
                        value={isNonVerbalPreset ? "0" : wpsMaxOverride}
                        onChange={(e) => setWpsMaxOverride(e.target.value)}
                        className="w-full px-2.5 py-1.5 rounded-lg bg-panel border border-border text-xs text-obsidian-primary disabled:opacity-50"
                      />
                    </div>
                  </div>
                </div>

                <div className="p-4 rounded-xl bg-canvas border border-border space-y-3">
                  <div className="text-xs font-bold text-obsidian-primary flex items-center gap-1.5">
                    <Film className="w-3.5 h-3.5 text-amber-400" />
                    <span>Transition Grammar (Match / J-Cut / L-Cut / Motif)</span>
                  </div>
                  <div className="grid grid-cols-2 gap-2">
                    <div>
                      <label className="block text-[10px] text-obsidian-muted mb-1">
                        Primary Transition
                      </label>
                      <select
                        value={primaryTransition}
                        onChange={(e) => setPrimaryTransition(e.target.value)}
                        className="w-full px-2.5 py-1.5 rounded-lg bg-panel border border-border text-xs text-obsidian-primary"
                      >
                        {TRANSITION_OPTIONS.map((t) => (
                          <option key={t} value={t}>
                            {t}
                          </option>
                        ))}
                      </select>
                    </div>
                    <div>
                      <label className="block text-[10px] text-obsidian-muted mb-1">
                        Secondary Transition
                      </label>
                      <select
                        value={secondaryTransition}
                        onChange={(e) => setSecondaryTransition(e.target.value)}
                        className="w-full px-2.5 py-1.5 rounded-lg bg-panel border border-border text-xs text-obsidian-primary"
                      >
                        {TRANSITION_OPTIONS.map((t) => (
                          <option key={t} value={t}>
                            {t}
                          </option>
                        ))}
                      </select>
                    </div>
                  </div>
                  <div className="grid grid-cols-2 gap-2">
                    <div>
                      <label className="block text-[10px] text-obsidian-muted mb-1">
                        J-Cut Pre-lap (sec)
                      </label>
                      <input
                        type="number"
                        step="0.1"
                        min={-5}
                        max={0}
                        value={jCutOffsetSec}
                        onChange={(e) => setJCutOffsetSec(Number(e.target.value || -1.2))}
                        className="w-full px-2.5 py-1.5 rounded-lg bg-panel border border-border text-xs text-obsidian-primary"
                      />
                    </div>
                    <div>
                      <label className="block text-[10px] text-obsidian-muted mb-1">
                        L-Cut Trail (sec)
                      </label>
                      <input
                        type="number"
                        step="0.1"
                        min={0}
                        max={5}
                        value={lCutOffsetSec}
                        onChange={(e) => setLCutOffsetSec(Number(e.target.value || 1.5))}
                        className="w-full px-2.5 py-1.5 rounded-lg bg-panel border border-border text-xs text-obsidian-primary"
                      />
                    </div>
                  </div>
                  <div className="flex items-center justify-between gap-2 pt-1">
                    <label className="flex items-center gap-1.5 text-[11px] text-obsidian-secondary cursor-pointer">
                      <input
                        type="checkbox"
                        checked={dialogueCarryOver}
                        onChange={(e) => setDialogueCarryOver(e.target.checked)}
                        className="rounded border-border bg-panel text-amber-500"
                      />
                      <span>Prior Dialogue Carry-Over</span>
                    </label>
                    <input
                      type="text"
                      value={customMotifProp}
                      onChange={(e) => setCustomMotifProp(e.target.value)}
                      placeholder="Recurring Visual Motif prop..."
                      className="flex-1 px-2.5 py-1 rounded-lg bg-panel border border-border text-[11px] text-obsidian-primary placeholder:text-obsidian-muted"
                    />
                  </div>
                </div>
              </div>

              {/* Refinement #2: Creator Retention Sequencer (data-driven act count) */}
              <div className="p-4 rounded-xl bg-canvas border border-border space-y-3">
                <div className="flex items-center justify-between">
                  <div>
                    <div className="text-xs font-bold text-obsidian-primary">
                      Modular Retention Sequencer (Full {totalActs}-Act Reorder &amp; Anchor Control)
                    </div>
                    <div className="text-[10px] text-obsidian-muted">
                      Reorder, toggle, or re-anchor retention blocks across all {totalActs} acts before Screenwriter synthesis.
                    </div>
                  </div>
                  <span className="text-[10px] px-2 py-0.5 rounded bg-elevated border border-border text-obsidian-secondary">
                    {retentionBlocks.filter((b) => b.enabled).length}/{retentionBlocks.length} Enabled
                  </span>
                </div>

                <div className="space-y-1.5 max-h-52 overflow-y-auto pr-1">
                  {retentionBlocks.map((block, idx) => (
                    <div
                      key={block.block_id}
                      className={cn(
                        "p-2 rounded-lg border flex items-center justify-between gap-2 text-xs transition-colors",
                        block.enabled
                          ? "bg-panel border-border"
                          : "bg-panel/40 border-border/50 opacity-60"
                      )}
                    >
                      <div className="flex items-center gap-2 min-w-0 flex-1">
                        <input
                          type="checkbox"
                          checked={block.enabled}
                          onChange={() => toggleRetentionBlock(idx)}
                          className="rounded border-border bg-canvas text-amber-500"
                        />
                        <span className="text-[10px] px-1.5 py-0.5 rounded bg-amber-500/15 text-amber-300 font-bold shrink-0">
                          Act {block.act_number}
                        </span>
                        <span className="text-[11px] font-medium text-obsidian-primary truncate">
                          {block.mechanic}
                        </span>
                        <span className="text-[9px] px-1.5 py-0.5 rounded bg-elevated text-obsidian-muted shrink-0">
                          {block.hook_type}
                        </span>
                      </div>
                      <div className="flex items-center gap-1.5 shrink-0">
                        <span className="text-[10px] text-obsidian-muted">Sc</span>
                        <input
                          type="number"
                          min={1}
                          max={selectedScenes}
                          value={block.scene_anchor}
                          onChange={(e) =>
                            updateRetentionAnchor(idx, Number(e.target.value || 1))
                          }
                          className="w-12 px-1.5 py-0.5 rounded bg-canvas border border-border text-[11px] text-center text-obsidian-primary"
                        />
                        <button
                          type="button"
                          disabled={idx === 0}
                          onClick={() => moveRetentionBlock(idx, -1)}
                          className="p-1 rounded hover:bg-elevated text-obsidian-muted hover:text-obsidian-primary disabled:opacity-30"
                          title="Move earlier"
                        >
                          <ArrowUp className="w-3 h-3" />
                        </button>
                        <button
                          type="button"
                          disabled={idx === retentionBlocks.length - 1}
                          onClick={() => moveRetentionBlock(idx, 1)}
                          className="p-1 rounded hover:bg-elevated text-obsidian-muted hover:text-obsidian-primary disabled:opacity-30"
                          title="Move later"
                        >
                          <ArrowDown className="w-3 h-3" />
                        </button>
                      </div>
                    </div>
                  ))}
                </div>
              </div>

              {/* Refinement #5: Shot-Granular Background & Visual Reference Hooks */}
              <div className="p-4 rounded-xl bg-canvas border border-border space-y-3">
                <div className="flex items-center justify-between">
                  <div>
                    <div className="text-xs font-bold text-obsidian-primary flex items-center gap-1.5">
                      <ImageIcon className="w-3.5 h-3.5 text-amber-400" />
                      <span>Shot-Granular Visual &amp; Background Reference Hooks</span>
                    </div>
                    <div className="text-[10px] text-obsidian-muted">
                      Bind Scene preview backgrounds &amp; per-shot URLs (&quot;1&quot;, &quot;2&quot;, &quot;3&quot;) directly into Shot fg_bg_layers.
                    </div>
                  </div>
                  <button
                    type="button"
                    onClick={addReferenceHookRow}
                    className="flex items-center gap-1 px-2.5 py-1 rounded-lg bg-elevated hover:bg-amber-500/15 border border-border text-[11px] font-semibold text-amber-300"
                  >
                    <Plus className="w-3 h-3" />
                    <span>Add Scene Hook</span>
                  </button>
                </div>

                {customReferenceHooks.length > 0 && (
                  <div className="space-y-2">
                    {customReferenceHooks.map((hook, idx) => (
                      <div
                        key={idx}
                        className="p-2.5 rounded-lg bg-panel border border-border space-y-2 text-xs"
                      >
                        <div className="grid grid-cols-1 sm:grid-cols-12 gap-2 items-center">
                          <div className="sm:col-span-2">
                            <label className="block text-[9px] text-obsidian-muted">Scene #</label>
                            <input
                              type="number"
                              min={1}
                              max={selectedScenes}
                              value={hook.scene_number}
                              onChange={(e) =>
                                setCustomReferenceHooks((prev) =>
                                  prev.map((row, i) =>
                                    i === idx
                                      ? { ...row, scene_number: Number(e.target.value || 1) }
                                      : row
                                  )
                                )
                              }
                              className="w-full px-2 py-1 rounded bg-canvas border border-border text-[11px]"
                            />
                          </div>
                          <div className="sm:col-span-5">
                            <label className="block text-[9px] text-obsidian-muted">
                              Scene Preview BG URL / Ref
                            </label>
                            <input
                              type="text"
                              value={hook.scene_preview_bg}
                              placeholder="https://.../scene_bg.png or #Env code"
                              onChange={(e) =>
                                setCustomReferenceHooks((prev) =>
                                  prev.map((row, i) =>
                                    i === idx ? { ...row, scene_preview_bg: e.target.value } : row
                                  )
                                )
                              }
                              className="w-full px-2 py-1 rounded bg-canvas border border-border text-[11px]"
                            />
                          </div>
                          <div className="sm:col-span-4">
                            <label className="block text-[9px] text-obsidian-muted">
                              Director Note
                            </label>
                            <input
                              type="text"
                              value={hook.director_note}
                              placeholder="Lighting / continuity lock..."
                              onChange={(e) =>
                                setCustomReferenceHooks((prev) =>
                                  prev.map((row, i) =>
                                    i === idx ? { ...row, director_note: e.target.value } : row
                                  )
                                )
                              }
                              className="w-full px-2 py-1 rounded bg-canvas border border-border text-[11px]"
                            />
                          </div>
                          <div className="sm:col-span-1 flex justify-end pt-3">
                            <button
                              type="button"
                              onClick={() => removeReferenceHookRow(idx)}
                              className="p-1 rounded text-rose-400 hover:bg-rose-500/10"
                              title="Remove hook"
                            >
                              <Trash2 className="w-3.5 h-3.5" />
                            </button>
                          </div>
                        </div>
                        <div className="grid grid-cols-3 gap-2">
                          {(["1", "2", "3"] as const).map((shotKey) => (
                            <input
                              key={shotKey}
                              type="text"
                              value={hook.shot_backgrounds?.[shotKey] || ""}
                              placeholder={`Shot ${shotKey} BG URL...`}
                              onChange={(e) =>
                                setCustomReferenceHooks((prev) =>
                                  prev.map((row, i) =>
                                    i === idx
                                      ? {
                                          ...row,
                                          shot_backgrounds: {
                                            ...row.shot_backgrounds,
                                            [shotKey]: e.target.value,
                                          },
                                        }
                                      : row
                                  )
                                )
                              }
                              className="px-2 py-1 rounded bg-canvas border border-border text-[10px]"
                            />
                          ))}
                        </div>
                      </div>
                    ))}
                  </div>
                )}
              </div>

              {/* Execution Flags & Runtime Summary */}
              <div className="p-3.5 rounded-xl bg-elevated/70 border border-border/80 space-y-3">
                <div className="flex flex-wrap items-center justify-between gap-3">
                  <label className="flex items-center gap-2 text-xs cursor-pointer">
                    <input
                      type="checkbox"
                      checked={autoSplitShots}
                      onChange={(e) => setAutoSplitShots(e.target.checked)}
                      className="rounded border-border bg-panel text-amber-500"
                    />
                    <span className="font-semibold text-obsidian-primary">
                      Auto-Split Dynamic Shots (7-Layer Matrix per shot)
                    </span>
                  </label>
                  {existingScenesCount > 0 && (
                    <label className="flex items-center gap-2 text-xs cursor-pointer text-rose-400 font-semibold">
                      <input
                        type="checkbox"
                        checked={clearExisting}
                        onChange={(e) => {
                          const checked = e.target.checked;
                          setClearExisting(checked);
                          if (checked) {
                            treatmentLockedRef.current = false;
                          }
                          if (batchProgress.doneCount === 0) {
                            resetBatchProgress(
                              checked ? 1 : existingScenesCount + 1
                            );
                          }
                        }}
                        className="rounded border-border bg-panel text-rose-500"
                      />
                      <span>Replace existing {existingScenesCount} scenes</span>
                    </label>
                  )}
                </div>
                {clearExisting && existingScenesCount > 0 && (
                  <p className="flex items-center gap-1.5 text-[11px] text-rose-300">
                    <AlertTriangle className="w-3.5 h-3.5 shrink-0" />
                    <span>
                      Warning: the existing {existingScenesCount} scenes will
                      be deleted after the new treatment is successfully
                      created.
                    </span>
                  </p>
                )}
                {scaleMismatch.mismatch && (
                  <div
                    role="alert"
                    className="p-3 rounded-xl border border-amber-500/40 bg-amber-500/10 space-y-2"
                  >
                    <p className="flex items-start gap-1.5 text-[11px] text-amber-200">
                      <AlertTriangle className="w-3.5 h-3.5 shrink-0 mt-0.5" />
                      <span>
                        Scale mismatch: this project already has{" "}
                        {existingScenesCount} scenes, but Blueprint Config is
                        set to {selectedScenes} scenes.
                        {scaleMismatch.canResume
                          ? ` Resuming would continue at Scene ${existingScenesCount + 1} under the new ${selectedScenes}-scene scale/treatment; replacing restarts cleanly at Scene 1. Choose explicitly:`
                          : ` Resuming is not possible because the existing scene count already meets or exceeds the selected scale; replacing restarts cleanly at Scene 1:`}
                      </span>
                    </p>
                    <div className="flex flex-wrap items-center gap-2">
                      <button
                        type="button"
                        disabled={isGenerating}
                        onClick={() => {
                          setClearExisting(true);
                          treatmentLockedRef.current = false;
                          if (batchProgress.doneCount === 0) {
                            resetBatchProgress(1, selectedScenes);
                          }
                        }}
                        className="px-2.5 py-1.5 rounded-lg bg-rose-500/15 border border-rose-500/40 text-rose-300 text-[11px] font-bold hover:bg-rose-500/25 transition-colors disabled:opacity-50"
                      >
                        Replace existing {existingScenesCount} scenes (start at Scene 1)
                      </button>
                      {scaleMismatch.canResume && (
                        <button
                          type="button"
                          disabled={isGenerating}
                          onClick={() => {
                            setClearExisting(false);
                            if (batchProgress.doneCount === 0) {
                              resetBatchProgress(existingScenesCount + 1, selectedScenes);
                            }
                          }}
                          className="px-2.5 py-1.5 rounded-lg bg-canvas border border-amber-500/40 text-amber-300 text-[11px] font-bold hover:bg-elevated transition-colors disabled:opacity-50"
                        >
                          Resume from Scene {existingScenesCount + 1} (keep existing)
                        </button>
                      )}
                    </div>
                  </div>
                )}

                <div className="grid grid-cols-3 gap-2 text-center">
                  <div className="p-2 rounded-lg bg-panel border border-border">
                    <div className="text-sm font-bold text-amber-400">{selectedScenes}</div>
                    <div className="text-[10px] text-obsidian-muted">{totalActs}-Act Scenes</div>
                  </div>
                  <div className="p-2 rounded-lg bg-panel border border-border">
                    <div className="text-sm font-bold text-indigo-300">
                      {autoSplitShots ? Math.round(selectedScenes * 2.1) : selectedScenes}
                    </div>
                    <div className="text-[10px] text-obsidian-muted">Est. Matrix Shots</div>
                  </div>
                  <div className="p-2 rounded-lg bg-panel border border-border">
                    <div className="text-sm font-bold text-emerald-400">
                      {estMinutes}m {estRemSeconds}s
                    </div>
                    <div className="text-[10px] text-obsidian-muted">Target Runtime</div>
                  </div>
                </div>
              </div>

              {/* Incremental Batch Generation (generate-range, max 15 scenes per call) */}
              <div className="p-3.5 rounded-xl bg-elevated/70 border border-border/80 space-y-3">
                <div className="flex flex-wrap items-center justify-between gap-3">
                  <span className="text-xs font-bold text-obsidian-primary flex items-center gap-1.5">
                    <Layers className="w-3.5 h-3.5 text-amber-400" />
                    <span>Incremental Batch Generation</span>
                  </span>
                  <div className="flex items-center gap-1.5" role="group" aria-label="Batch size">
                    <span className="text-[11px] text-obsidian-muted mr-1">Batch size</span>
                    {([5, 10, 15] as const).map((size) => (
                      <button
                        key={size}
                        type="button"
                        disabled={isGenerating}
                        onClick={() => setBatchSize(size)}
                        className={cn(
                          "px-2.5 py-1 rounded-lg border text-[11px] font-bold transition-colors disabled:opacity-50",
                          batchSize === size
                            ? "bg-amber-500/15 border-amber-500 text-amber-300"
                            : "bg-canvas border-border text-obsidian-secondary hover:border-amber-500/40"
                        )}
                      >
                        {size}
                      </button>
                    ))}
                  </div>
                </div>

                <p className="text-[11px] text-obsidian-muted">
                  {batchProgress.nextStart > selectedScenes
                    ? `All ${selectedScenes} scenes generated.`
                    : `Next Batch: Scene ${batchProgress.nextStart} to Scene ${Math.min(
                        batchProgress.nextStart + batchSize - 1,
                        selectedScenes
                      )}`}
                  {batchProgress.doneCount > 0
                    ? ` · ${batchProgress.doneCount} of ${selectedScenes} scenes done`
                    : ""}
                  {batchLabel ? ` · ${batchLabel}` : ""}
                </p>

                {batchError && (
                  <div className="flex flex-wrap items-center justify-between gap-2 px-3 py-2 rounded-lg bg-rose-500/10 border border-rose-500/30 text-xs text-rose-300">
                    <div className="flex items-center gap-2">
                      <AlertTriangle className="w-4 h-4 shrink-0" />
                      <span>{batchError}</span>
                    </div>
                    {batchError.toLowerCase().includes("coherence") && !allowStyleGenreMismatch && (
                      <button
                        type="button"
                        onClick={() => {
                          setAllowStyleGenreMismatch(true);
                          setBatchError(null);
                        }}
                        className="px-2.5 py-1 rounded bg-amber-500/20 hover:bg-amber-500/30 border border-amber-500/40 text-amber-200 font-semibold transition-colors"
                      >
                        Allow Style/Genre Override
                      </button>
                    )}
                    {(batchError.toLowerCase().includes("already in progress") ||
                      batchError.toLowerCase().includes("concurrent generation")) && (
                      <div className="flex items-center gap-1.5">
                        <button
                          type="button"
                          onClick={async () => {
                            await api.blueprint.cancelGeneration(projectId).catch(() => {});
                            await releaseCurrentRun();
                            await onRefreshScenes();
                            setBatchError(null);
                          }}
                          className="px-2.5 py-1 rounded bg-amber-500/20 hover:bg-amber-500/30 border border-amber-500/40 text-amber-200 font-semibold transition-colors"
                        >
                          Cancel Active Run &amp; Refresh
                        </button>
                      </div>
                    )}
                  </div>
                )}

                <div className="flex flex-wrap items-center gap-2">
                  <button
                    type="button"
                    disabled={isGenerating || scaleBlocked || batchProgress.nextStart > selectedScenes}
                    title={scaleBlocked ? "Acknowledge the scale-feasibility risk in Blueprint Config (Step 2) first" : undefined}
                    onClick={handleGenerateSingleScene}
                    className="px-3.5 py-2 rounded-lg bg-canvas hover:bg-elevated border border-border text-obsidian-secondary text-xs font-bold transition-colors disabled:opacity-50"
                  >
                    Generate Single Scene
                  </button>
                  <button
                    type="button"
                    disabled={isGenerating || scaleBlocked || batchProgress.nextStart > selectedScenes}
                    title={scaleBlocked ? "Acknowledge the scale-feasibility risk in Blueprint Config (Step 2) first" : undefined}
                    onClick={handleGenerateNextBatch}
                    className="flex items-center gap-2 px-4 py-2 rounded-lg bg-amber-500 hover:bg-amber-600 text-canvas text-xs font-bold shadow-glow transition-colors disabled:opacity-50"
                  >
                    <Sparkles className="w-3.5 h-3.5" />
                    <span>Generate Next Batch</span>
                  </button>
                  <button
                    type="button"
                    disabled={isGenerating || scaleBlocked || batchProgress.nextStart > selectedScenes}
                    title={scaleBlocked ? "Acknowledge the scale-feasibility risk in Blueprint Config (Step 2) first" : undefined}
                    onClick={handleAutoRunAllBatches}
                    className="flex items-center gap-2 px-4 py-2 rounded-lg bg-canvas hover:bg-elevated border border-amber-500/40 text-amber-300 text-xs font-bold transition-colors disabled:opacity-50"
                  >
                    <Play className="w-3.5 h-3.5" />
                    <span>Auto-Run All Batches</span>
                  </button>
                  {batchProgress.running && !batchProgress.paused && (
                    <button
                      type="button"
                      onClick={handlePauseAutoRun}
                      className="flex items-center gap-1.5 px-3 py-2 rounded-lg bg-canvas hover:bg-elevated border border-border text-obsidian-secondary text-xs font-bold transition-colors"
                    >
                      <Pause className="w-3.5 h-3.5" />
                      <span>Pause</span>
                    </button>
                  )}
                  {(batchProgress.running || singleBatchRunning) && (
                    <button
                      type="button"
                      onClick={() => void handleCancelAutoRun()}
                      className="flex items-center gap-1.5 px-3 py-2 rounded-lg bg-canvas hover:bg-elevated border border-rose-500/40 text-rose-300 text-xs font-bold transition-colors"
                    >
                      <X className="w-3.5 h-3.5" />
                      <span>Cancel</span>
                    </button>
                  )}
                  {batchProgress.paused && !batchProgress.running && (
                    <button
                      type="button"
                      disabled={batchProgress.nextStart > selectedScenes}
                      onClick={handleResumeAutoRun}
                      className="flex items-center gap-1.5 px-3 py-2 rounded-lg bg-canvas hover:bg-elevated border border-amber-500/40 text-amber-300 text-xs font-bold transition-colors disabled:opacity-50"
                    >
                      <Play className="w-3.5 h-3.5" />
                      <span>Resume</span>
                    </button>
                  )}
                </div>
              </div>

              <div className="flex items-center justify-between pt-2 border-t border-border">
                <button
                  type="button"
                  onClick={() => setWizardStep(1)}
                  className="px-4 py-2 rounded-lg bg-canvas hover:bg-elevated border border-border text-obsidian-secondary text-xs font-bold"
                >
                  Back to Presets
                </button>
                <button
                  type="button"
                  onClick={onClose}
                  className="px-4 py-2 rounded-lg bg-canvas hover:bg-elevated border border-border text-obsidian-secondary text-xs font-bold"
                >
                  Cancel
                </button>
              </div>
            </div>
          )}

          {/* ================================================================= */}
          {/* STEP 3: LIVE DUAL-AGENT MONITOR, TELEMETRY & PER-ACT RETRY         */}
          {/* ================================================================= */}
          {wizardStep === 3 && (
            <LiveGenerationLog
              projectId={projectId}
              onStatusChange={handleGenerationStatusChange}
            />
          )}
          {wizardStep === 3 && stageProgress && (
            <div className="space-y-4">
              <div className="p-4 rounded-xl bg-canvas border border-border space-y-3">
                <div className="flex items-center justify-between">
                  <div className="flex items-center gap-2 text-xs font-bold text-obsidian-primary">
                    {isGenerating ? (
                      <RefreshCw className="w-4 h-4 text-amber-400 animate-spin" />
                    ) : stageProgress.errorMsg ? (
                      <AlertTriangle className="w-4 h-4 text-rose-400" />
                    ) : (
                      <CheckCircle2 className="w-4 h-4 text-emerald-400" />
                    )}
                    <span>{stageProgress.phase}</span>
                  </div>
                  <span className="text-[11px] font-semibold text-amber-400">
                    {
                      Object.values(stageProgress.actStatuses).filter(
                        (s) => s === "saved"
                      ).length
                    }{" "}
                    / {stageProgress.totalActs} Acts Committed
                  </span>
                </div>

                <p className="text-[11px] text-obsidian-muted">
                  {batchProgress.doneCount} of {selectedScenes} scenes generated this session
                  {batchProgress.nextStart <= selectedScenes
                    ? ` · Next Batch: Scene ${batchProgress.nextStart} to Scene ${Math.min(
                        batchProgress.nextStart + batchSize - 1,
                        selectedScenes
                      )}`
                    : " · All batches complete"}
                  {batchProgress.cancelled ? " · Cancelled" : batchProgress.paused ? " · Paused" : ""}
                </p>

                {stageProgress.logline && (
                  <div className="p-3 rounded-lg bg-panel border border-border text-xs space-y-1">
                    <div className="text-[10px] font-bold uppercase text-amber-400">
                      Locked {totalActs}-Act Treatment
                    </div>
                    <p className="text-obsidian-primary font-medium">
                      {stageProgress.logline}
                    </p>
                    {stageProgress.theme && (
                      <p className="text-[11px] text-obsidian-muted">
                        Theme: {stageProgress.theme}
                      </p>
                    )}
                  </div>
                )}

                <div className="space-y-2">
                  {Array.from({ length: stageProgress.totalActs }, (_, i) => i + 1).map((actNum) => {
                    const status = stageProgress.actStatuses[actNum] || "pending";
                    const details = stageProgress.actDetails[actNum];
                    const usedFallback = stageProgress.actFallbacks[actNum];
                    return (
                      <div
                        key={actNum}
                        className={cn(
                          "p-3 rounded-lg border transition-all space-y-1",
                          status === "saved"
                            ? "bg-emerald-500/10 border-emerald-500/30"
                            : status === "writing"
                            ? "bg-amber-500/10 border-amber-500/40"
                            : status === "error"
                            ? "bg-rose-500/10 border-rose-500/40"
                            : "bg-panel border-border opacity-70"
                        )}
                      >
                        <div className="flex items-center justify-between gap-2 text-xs">
                          <div className="flex items-center gap-2">
                            {status === "writing" && (
                              <RefreshCw className="w-3.5 h-3.5 text-amber-400 animate-spin" />
                            )}
                            {status === "saved" && (
                              <CheckCircle2 className="w-3.5 h-3.5 text-emerald-400" />
                            )}
                            {status === "error" && (
                              <AlertTriangle className="w-3.5 h-3.5 text-rose-400" />
                            )}
                            <span className="font-bold text-obsidian-primary">
                              Act {actNum} — {freytagPreview[actNum - 1]?.stageName || `Act ${actNum}`}
                            </span>
                            {usedFallback && (
                              <span className="text-[10px] px-1.5 py-0.5 rounded bg-amber-500/20 text-amber-300 border border-amber-500/30">
                                Degraded Fallback Notice
                              </span>
                            )}
                          </div>
                          <div className="flex items-center gap-2 text-[11px]">
                            {details && (
                              <span className="text-emerald-300 font-semibold">
                                {details.scenes} scenes · {details.shots} shots
                              </span>
                            )}
                            {status === "error" && !isGenerating && (
                              <button
                                type="button"
                                onClick={() => handleRetryAct(actNum)}
                                className="px-2 py-0.5 rounded bg-amber-500 text-canvas font-bold text-[10px]"
                              >
                                Retry Act {actNum}
                              </button>
                            )}
                          </div>
                        </div>
                        {details && (
                          <div className="text-[10px] text-obsidian-secondary space-y-0.5 pl-5">
                            {details.repairedScenes && details.repairedScenes.length > 0 && (
                              <div className="text-amber-300">
                                Forensic Linter deterministic/retry repaired scenes:{" "}
                                {details.repairedScenes.join(", ")}
                              </div>
                            )}
                            {details.contextWarning && (
                              <div className="text-amber-300">
                                Bible Context Warning: {details.contextWarning}
                              </div>
                            )}
                            {details.softWarnings && details.softWarnings.length > 0 && (
                              <div className="text-amber-300/90">
                                Soft warnings ({details.softWarnings.length}):{" "}
                                {details.softWarnings.slice(0, 2).join(" | ")}
                              </div>
                            )}
                          </div>
                        )}
                      </div>
                    );
                  })}
                </div>
              </div>

              {/* RAG Provenance Telemetry Strip (Eliminates Silent Degradation) */}
              <div className="p-4 rounded-xl bg-canvas border border-border space-y-2">
                <div className="flex items-center justify-between text-xs">
                  <span className="font-bold text-obsidian-primary flex items-center gap-1.5">
                    <Cpu className="w-3.5 h-3.5 text-indigo-400" />
                    <span>Live Polya Hybrid RAG Provenance Telemetry</span>
                  </span>
                  <span className="text-[11px] text-obsidian-secondary">
                    {ragTelemetry.length} Queries · {totalRagHits} KB Hits
                    {degradedCount > 0 && (
                      <span className="ml-2 text-amber-400 font-bold">
                        ({degradedCount} degraded)
                      </span>
                    )}
                  </span>
                </div>
                {ragTelemetry.length === 0 ? (
                  <p className="text-[11px] text-obsidian-muted">
                    Waiting for Port 8765 (Director) RAG telemetry...
                  </p>
                ) : (
                  <div className="grid grid-cols-1 sm:grid-cols-2 gap-1.5 max-h-40 overflow-y-auto">
                    {ragTelemetry.map((entry, idx) => (
                      <div
                        key={idx}
                        className={cn(
                          "px-2.5 py-1.5 rounded border text-[10px] flex items-center justify-between gap-2",
                          entry.status === "ok"
                            ? "bg-panel border-border text-obsidian-secondary"
                            : "bg-amber-500/10 border-amber-500/30 text-amber-300"
                        )}
                      >
                        <span className="truncate font-mono">
                          {entry.act_number ? `A${entry.act_number} ` : ""}
                          {entry.service}:{entry.endpoint}
                        </span>
                        <span className="shrink-0 font-semibold">
                          {entry.status === "ok"
                            ? `${entry.hits ?? 0} hits (${entry.latency_ms ?? 0}ms)`
                            : `${entry.status || "error"}: ${entry.error || "failed"}`}
                        </span>
                      </div>
                    ))}
                  </div>
                )}
              </div>

              {stageProgress.errorMsg && (
                <div className="p-3 rounded-xl bg-rose-500/10 border border-rose-500/30 text-xs text-rose-300 flex items-center gap-2">
                  <AlertTriangle className="w-4 h-4 shrink-0" />
                  <span>{stageProgress.errorMsg}</span>
                </div>
              )}

              <div className="flex items-center justify-end gap-2.5 pt-2 border-t border-border">
                {(batchProgress.running || singleBatchRunning) && (
                  <button
                    type="button"
                    onClick={() => void handleCancelAutoRun()}
                    className="flex items-center gap-1.5 px-4 py-2 rounded-lg bg-canvas hover:bg-elevated border border-rose-500/40 text-rose-300 text-xs font-bold transition-colors"
                  >
                    <X className="w-3.5 h-3.5" />
                    <span>Cancel</span>
                  </button>
                )}
                {!isGenerating && (
                  <button
                    type="button"
                    onClick={() => setWizardStep(2)}
                    className="px-4 py-2 rounded-lg bg-canvas hover:bg-elevated border border-border text-obsidian-secondary text-xs font-bold"
                  >
                    Adjust Overrides
                  </button>
                )}
                <button
                  type="button"
                  disabled={isGenerating}
                  onClick={onClose}
                  className="flex items-center gap-2 px-5 py-2 rounded-lg bg-amber-500 hover:bg-amber-600 text-canvas text-xs font-bold disabled:opacity-50"
                >
                  <Eye className="w-3.5 h-3.5" />
                  <span>
                    {isGenerating ? "Dual-Agent Pipeline Running..." : "Close & Inspect Storyboard"}
                  </span>
                </button>
              </div>
            </div>
          )}
        </form>
      </div>
    </div>
  );
}
